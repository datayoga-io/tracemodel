"""Compaction: the tail of a model's index becomes a sorted Parquet segment, and segments merge when they pile up.

The sequence (plan KTD7). `index/compact.lock` lets one process compact at a time; the others skip.

1. Under the writer lock: remove leftovers, seal the current tail (the manifest lists it and a new, empty current
   tail; its `offset`, `last_commit`, `last_id` and `last_seq` say where the sealed rows end).
2. Without the writer lock: write a sorted segment from the sealed tail(s) to a temporary name, then rename it.
3. Under the writer lock again, briefly: the manifest lists the segment and no longer lists the sealed tail(s).
   Then the sealed tail files are removed.
4. When more than `merge_after_segments` segments exist, all of them are rewritten as one the same way (write, rename,
   publish). The files it replaced stay for `GRACE` seconds so a reader holding the old manifest can finish; the next
   compaction (or `cleanup`) removes them.

A file the manifest lists is never removed. A crash at any step leaves every row readable: before step 3's publish the
sealed tail is still listed, after it the segment is. The next compaction finishes a sealed tail it finds listed, and
removes `*.tmp` files and index files the manifest does not list. The log is never touched.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from ..lockfile import DEFAULT_TIMEOUT, StoreBusy, WriterLock
from . import index as ix
from .index import DEFAULT_CONFIG, IndexNotBuilt, IndexProblem, Manifest

GRACE = 5.0   # seconds a segment the manifest no longer lists stays, for readers that read the manifest before
COMPACT_LOCK = "compact.lock"
_PART = re.compile(r"(\d{6})\.")
# rows in a segment are sorted by the table, then the columns that name the item or key a read looks for
_SORT = ("t", "item", "key", "kind", "name", "check_id", "run_key", "src_item", "src_key", "dst_kind", "dst_item",
         "dst_key", "ordinal", "commit", "id")
_hook: Callable[[str], None] | None = None   # tests set this to fail at a step: "sealed", "segment_written", "published",
#                                              "merge_written", "merge_published"


def _step(name: str) -> None:
    if _hook is not None:
        _hook(name)


# == configuration =============================================================
@dataclass(frozen=True)
class StoreConfig:
    """When a tail is compacted and segments are merged. Kept in the manifest, so every process uses the same."""

    compact_after_commits: int = DEFAULT_CONFIG["compact_after_commits"]
    compact_after_bytes: int = DEFAULT_CONFIG["compact_after_bytes"]
    merge_after_segments: int = DEFAULT_CONFIG["merge_after_segments"]

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a whole number of at least 1, not {value!r}")

    def to_data(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> StoreConfig:
        return cls(**{k: v for k, v in data.items() if k in DEFAULT_CONFIG})


def read_config(model_dir: str | Path) -> StoreConfig:
    return StoreConfig.from_data(ix.read_manifest(model_dir).config)


def set_config(model_dir: str | Path, config: StoreConfig | None = None, *, timeout: float = DEFAULT_TIMEOUT,
               **changes: int) -> StoreConfig:
    """Change the thresholds of a store: pass a whole `StoreConfig`, or the ones to change by name. Every process
    that reads the manifest afterwards uses them."""
    model_dir = Path(model_dir)
    with WriterLock(model_dir / "lock", timeout):
        m = ix.read_manifest(model_dir)
        new = config if config is not None else replace(StoreConfig.from_data(m.config), **changes)
        m.config = {**m.config, **new.to_data()}
        ix.write_manifest(model_dir, m)
    return new


# == what compaction did =======================================================
@dataclass(frozen=True)
class CompactResult:
    ran: bool = False       # False: another process was compacting, or there was nothing to do
    segment: str = ""       # the segment written from the tail, if any
    merged: str = ""        # the segment all segments were merged into, if they were


# == the steps =================================================================
@contextmanager
def _writer(model_dir: Path, held: WriterLock | None, timeout: float) -> Iterator[None]:
    """The writer lock: the caller's, if it holds it (and keeps it), else one taken and released here."""
    if held is not None:
        if not held.held or held.path != model_dir / "lock":
            raise IndexProblem(f"compaction was given a lock that isn't held on {model_dir / 'lock'}")
        yield
        return
    with WriterLock(model_dir / "lock", timeout):
        yield


def _number(name: str) -> int:
    return int(_PART.search(name).group(1))  # type: ignore[union-attr]  # names are validated by the manifest


def _next_segment(idx: Path, m: Manifest) -> str:
    seg_dir = idx / ix.SEGMENTS_DIR
    names = [*m.segments, *(p.name for p in seg_dir.iterdir() if p.name.startswith("seg-"))]
    return f"seg-{max((_number(n) for n in names if ix._SEGMENT.match(n)), default=0) + 1:06d}.parquet"


def tail_size(model_dir: str | Path, m: Manifest) -> tuple[int, int]:
    """The commits and bytes the manifest's tail files hold (commits counted from their rows, bytes from the files)."""
    idx = ix.index_dir(model_dir)
    commits = size = 0
    for name in m.tails:
        try:
            raw = (idx / name).read_bytes()
        except FileNotFoundError:
            continue
        size += len(raw)
        commits += raw.count(b',"t":"commit",')   # a quote inside a value is escaped, so this is a row's own key
    return commits, size


def _over(model_dir: Path, m: Manifest) -> tuple[bool, bool]:
    """(is the tail past its limits or is there a sealed tail to finish, are there more segments than allowed)."""
    cfg = StoreConfig.from_data(m.config)
    commits, size = tail_size(model_dir, m)
    tail = len(m.tails) > 1 or commits >= cfg.compact_after_commits or size >= cfg.compact_after_bytes
    return tail, len(m.segments) > cfg.merge_after_segments


def cleanup(model_dir: str | Path, m: Manifest | None = None, *, grace: float | None = None) -> list[str]:
    """Remove `*.tmp` files, tails the manifest does not list (older than its newest listed tail, so a build in
    progress is left alone) and segments it does not list that have been unlisted for `grace` seconds. A listed file is
    never removed. Call it with the writer lock held. Returns the names removed."""
    model_dir = Path(model_dir)
    m = m or ix.read_manifest(model_dir)
    ix.validate_names(m)
    grace = GRACE if grace is None else grace
    idx, now, removed = ix.index_dir(model_dir), time.time(), []
    newest = max((_number(n) for n in m.tails), default=0)
    for folder in (idx, idx / ix.SEGMENTS_DIR):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            if not (p.is_file() or p.is_symlink()):
                continue
            if p.name.endswith(".tmp"):
                drop = True
            elif ix._TAIL.match(p.name):
                drop = p.name not in m.tails and _number(p.name) < newest
            elif ix._SEGMENT.match(p.name):
                drop = p.name not in m.segments and now - p.lstat().st_mtime >= grace
            else:
                drop = False
            if drop:
                p.unlink(missing_ok=True)
                removed.append(p.name)
    return removed


def _seal(model_dir: Path, m: Manifest) -> Manifest | None:
    """List the current tail as sealed and start a new one; None when the current tail holds no block or can't be
    trusted. Call it with the writer lock held."""
    idx = ix.index_dir(model_dir)
    _, tails = ix.manifest_paths(model_dir, m)
    scan = ix.scan_tails(tails)
    if scan.damaged or scan.marker is None or ix.scan_tails(tails[-1:]).blocks == 0:
        return None
    name = f"tail-{ix._next_tail(idx, m.tails):06d}.ndjson"
    ix.TailWriter(idx / name).close()   # creates the empty file, owner only
    marker = scan.marker
    sealed = replace(m, tails=[*m.tails, name], last_seq=scan.valid_seq, offset=marker["offset"],
                     last_commit=marker["last"], last_id=marker["last_id"])
    ix.write_manifest(model_dir, sealed)
    return sealed


_SELECT = ", ".join(f'"{c}"' for c in ("t", *ix.COLUMNS))


def _write_sorted(idx: Path, final: Path, fill: Callable[[Any], str]) -> int:
    """Write the rows `fill(connection)` names (a table or view) as one sorted Parquet file at `final`, through a
    temporary name that is renamed. Returns the number of rows. Names are fixed in this module; the files are
    bound as parameters."""
    con = ix.connect(idx)
    tmp = final.with_name(f"{final.name}.{os.getpid()}.tmp")
    try:
        source = fill(con)
        order = ", ".join(f'"{c}"' for c in _SORT)
        rows = con.execute(f"SELECT count(*) FROM {source}").fetchall()[0][0]
        if rows:
            con.sql(f"SELECT {_SELECT} FROM {source} ORDER BY {order}").write_parquet(str(tmp))
            os.chmod(tmp, 0o600)
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, final)
        return rows
    finally:
        con.close()
        tmp.unlink(missing_ok=True)


def _from_tails(paths: list[Path], valid_seq: int) -> Callable[[Any], str]:
    def fill(con: Any) -> str:
        ix.load_tail_rows(con, [str(p.resolve()) for p in paths], valid_seq)
        return "tail_rows"
    return fill


def _from_segments(paths: list[Path]) -> Callable[[Any], str]:
    def fill(con: Any) -> str:
        con.read_parquet([str(p.resolve()) for p in paths], union_by_name=True).create_view("segment_rows")
        return "segment_rows"
    return fill


def _finish_tails(model_dir: Path, idx: Path, held: WriterLock | None, timeout: float, sealed: list[str]) -> str:
    """Write a segment from the sealed tails and publish it. Returns the segment's name ("" if there was none)."""
    m = ix.read_manifest(model_dir)
    _, paths = ix.manifest_paths(model_dir, replace(m, tails=sealed))
    scan = ix.scan_tails(paths)
    name = _next_segment(idx, m)
    rows = _write_sorted(idx, idx / ix.SEGMENTS_DIR / name, _from_tails(paths, scan.valid_seq))
    name = name if rows else ""
    _step("segment_written")
    with _writer(model_dir, held, timeout):
        m = ix.read_manifest(model_dir)
        if not all(t in m.tails for t in sealed):   # the index was rebuilt meanwhile: what we made is of no use
            if name:
                (idx / ix.SEGMENTS_DIR / name).unlink(missing_ok=True)
            return ""
        ix.write_manifest(model_dir, replace(m, segments=[*m.segments, *([name] if name else [])],
                                             tails=[t for t in m.tails if t not in sealed]))
        _step("published")
        for t in sealed:
            (idx / t).unlink(missing_ok=True)
    return name


def _merge(model_dir: Path, idx: Path, held: WriterLock | None, timeout: float, grace: float) -> str:
    """Rewrite every segment as one. Returns the new segment's name."""
    m = ix.read_manifest(model_dir)
    old = list(m.segments)
    segments, _ = ix.manifest_paths(model_dir, m)
    name = _next_segment(idx, m)
    rows = _write_sorted(idx, idx / ix.SEGMENTS_DIR / name, _from_segments(segments))
    _step("merge_written")
    with _writer(model_dir, held, timeout):
        m = ix.read_manifest(model_dir)
        if not all(s in m.segments for s in old) or not rows:
            (idx / ix.SEGMENTS_DIR / name).unlink(missing_ok=True)
            return ""
        ix.write_manifest(model_dir, replace(m, segments=[name, *(s for s in m.segments if s not in old)]))
        for s in old:   # the clock for the grace period starts now
            os.utime(idx / ix.SEGMENTS_DIR / s)
        _step("merge_published")
        cleanup(model_dir, grace=grace)
    return name


def _run(model_dir: Path, held: WriterLock | None, timeout: float, grace: float, *, only_if_over: bool) -> CompactResult:
    idx = ix.prepare(model_dir)
    try:
        lock = WriterLock(idx / COMPACT_LOCK, timeout=0).acquire()
    except StoreBusy:
        return CompactResult()
    try:
        with _writer(model_dir, held, timeout):
            m = ix.read_manifest(model_dir)
            cleanup(model_dir, m, grace=grace)
            tail_over, merge_over = _over(model_dir, m)
            if only_if_over and not (tail_over or merge_over):   # another process compacted while we waited
                return CompactResult()
            sealed = m.tails[:-1]
            made = _seal(model_dir, m) if tail_over or not only_if_over else None
            if made is not None:
                sealed = made.tails[:-1]
        _step("sealed")
        segment = _finish_tails(model_dir, idx, held, timeout, sealed) if sealed else ""
        merged = ""
        m = ix.read_manifest(model_dir)
        if len(m.segments) > StoreConfig.from_data(m.config).merge_after_segments:
            merged = _merge(model_dir, idx, held, timeout, grace)
        return CompactResult(True, segment, merged)
    finally:
        lock.release()


# == the entry points ==========================================================
def compact(model_dir: str | Path, *, held: WriterLock | None = None, timeout: float = DEFAULT_TIMEOUT,
            grace: float | None = None) -> CompactResult:
    """Compact now: seal the tail (if it holds a block), turn sealed tails into a segment, merge if there are too
    many segments. Returns at once with `ran=False` if another process is compacting."""
    return _run(Path(model_dir), held, timeout, GRACE if grace is None else grace, only_if_over=False)


def maybe_compact(model_dir: str | Path, held: WriterLock | None = None, *, timeout: float = DEFAULT_TIMEOUT,
                  grace: float | None = None) -> CompactResult:
    """Compact when the tail holds `compact_after_commits` commits or `compact_after_bytes` bytes, a sealed tail was
    left by a crash, or there are more than `merge_after_segments` segments. Call it after an append, with or without
    the writer lock (pass it as `held` if the caller holds it). Does nothing, and says so, when a limit is not
    reached or another process is compacting."""
    model_dir = Path(model_dir)
    try:
        m = ix.read_manifest(model_dir)
    except IndexNotBuilt:
        return CompactResult()
    if not any(_over(model_dir, m)):
        return CompactResult()
    return _run(model_dir, held, timeout, GRACE if grace is None else grace, only_if_over=True)


__all__ = ["COMPACT_LOCK", "GRACE", "CompactResult", "StoreConfig", "cleanup", "compact", "maybe_compact", "read_config",
           "set_config", "tail_size"]
