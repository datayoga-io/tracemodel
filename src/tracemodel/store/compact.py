"""Compaction: the tail of a model's index becomes a sorted Parquet segment, and segments merge when they pile up.

The sequence (plan KTD7). `index/compact.lock` lets one process compact at a time; the others skip.

1. Under the writer lock: remove leftovers, seal the current tail (the manifest lists it and a new, empty current
   tail; its `offset`, `last_commit`, `last_id` and `last_seq` say where the sealed rows end).
2. Without the writer lock: write a sorted segment from the sealed tail(s) to a temporary name, then rename it.
3. Under the writer lock again, briefly: the manifest lists the segment and no longer lists the sealed tail(s).
   Then the sealed tail files are removed.
4. While more than `merge_after_segments` segments exist, the smallest few (at most `MERGE_FANOUT`, and while their
   rows together fit the memory budget; never fewer than two) are rewritten as one the same way
   (write, rename, publish). The files it replaced stay for `GRACE` seconds so a reader holding the old manifest can
   finish; the next compaction (or `cleanup`) removes them.

Memory is a budget (`StoreConfig.compact_memory_mb`), not a function of the tail, the segments or their number. The tail
is validated block by block (`index.scan_tails`, which keeps only a summary per block). DuckDB writes each segment with
`memory_limit` set and a spill directory inside the index directory (`.compact-tmp-*`, owner only, removed afterwards),
so the sort goes to disk when it does not fit. A tail bigger than the budget becomes several segments, one per slice of
blocks of about the budget's size; any number of segments is valid for readers, and merges bring the count down.

A file the manifest lists is never removed. A crash at any step leaves every row readable: before step 3's publish the
sealed tail is still listed, after it the segment is. The next compaction finishes a sealed tail it finds listed, and
removes `*.tmp` files and index files the manifest does not list. The log is never touched.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from ..lockfile import DEFAULT_TIMEOUT, StoreBusy, WriterLock
from . import index as ix
from .events import emit
from .index import DEFAULT_CONFIG, IndexNotBuilt, IndexProblem, Manifest

MB = 1024 * 1024
MIN_MEMORY_MB = 64
MERGE_FANOUT = 8   # segments one merge reads at once, at most
THREADS = 2        # threads DuckDB uses to write a segment (each keeps its own buffers)
SPILL_PREFIX = ".compact-tmp-"
GRACE = 5.0   # seconds a segment the manifest no longer lists stays, for readers that read the manifest before
COMPACT_LOCK = "compact.lock"
_PART = re.compile(r"(\d{6})\.")
# rows in a segment are sorted by the table, then the columns that name the item or key a read looks for
_SORT = ("t", "item", "key", "kind", "name", "check_id", "run_key", "src_item", "src_key", "dst_kind", "dst_item",
         "dst_key", "ordinal", "ord", "commit", "id")
_hook: Callable[[str], None] | None = None   # tests set this to fail at a step: "sealed", "segment_written", "published",
#                                              "merge_written", "merge_published"


def _step(name: str) -> None:
    if _hook is not None:
        _hook(name)


# == configuration =============================================================
@dataclass(frozen=True)
class StoreConfig:
    """When a tail is compacted and segments are merged, and the memory a compaction may use (`compact_memory_mb`:
    DuckDB's `memory_limit` while it writes a segment; what does not fit spills to disk, and a tail larger than the
    budget is written as several segments). Kept in the manifest, so every process uses the same."""

    compact_after_commits: int = DEFAULT_CONFIG["compact_after_commits"]
    compact_after_bytes: int = DEFAULT_CONFIG["compact_after_bytes"]
    merge_after_segments: int = DEFAULT_CONFIG["merge_after_segments"]
    compact_memory_mb: int = DEFAULT_CONFIG["compact_memory_mb"]   # the memory budget of a compaction or merge, in MiB

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a whole number of at least 1, not {value!r}")
        if self.compact_memory_mb < MIN_MEMORY_MB:   # DuckDB's JSON reader alone keeps buffers of this order
            raise ValueError(f"compact_memory_mb must be at least {MIN_MEMORY_MB}, not {self.compact_memory_mb}")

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


_COMMIT_KEY = b',"t":"commit",'   # a quote inside a value is escaped, so this is a row's own key


def tail_size(model_dir: str | Path, m: Manifest) -> tuple[int, int]:
    """The commits and bytes the manifest's tail files hold (commits counted from their rows, bytes from the files).
    The files are read a megabyte at a time."""
    idx = ix.index_dir(model_dir)
    commits = size = 0
    keep = len(_COMMIT_KEY) - 1
    for name in m.tails:
        try:
            with open(idx / name, "rb") as f:
                carry = b""
                while chunk := f.read(MB):
                    size += len(chunk)
                    data = carry + chunk
                    commits += data.count(_COMMIT_KEY)
                    carry = data[-keep:]   # a key cut by the chunk's end is counted with the next chunk (it is shorter
                    #                        than the key, so it cannot hold one itself)
        except FileNotFoundError:
            continue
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
_JSON_COLUMNS = ", ".join(f"'{c}': '{ix.column_type(c)}'" for c in ("b", "t", *ix.COLUMNS))


def _sql_path(p: Path) -> str:
    return "'" + str(p.resolve()).replace("'", "''") + "'"   # a path this module made, quoted as a string literal


def _slice_bytes(config: StoreConfig) -> int:
    """The most tail bytes one segment is written from: a tail bigger than this becomes several segments."""
    return config.compact_memory_mb * MB // 8   # sorting a wide row (every table's columns) takes a few times its bytes


ROW_BYTES = 1600   # what sorting one row takes (every table's columns are in it), with room to spare


def _merge_rows(config: StoreConfig) -> int:
    """The most rows one merge sorts."""
    return config.compact_memory_mb * MB // ROW_BYTES


@contextmanager
def _spill(idx: Path) -> Iterator[Path]:
    """A directory for DuckDB to spill into and for slices of a tail: inside the index directory, owner only, removed."""
    path = Path(tempfile.mkdtemp(prefix=f"{SPILL_PREFIX}{os.getpid()}-", dir=idx))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _write_sorted(idx: Path, final: Path, fill: Callable[[Any], str], config: StoreConfig, spill: Path) -> int:
    """Write the rows `fill(connection)` names (a table or view) as one sorted Parquet file at `final`, through a
    temporary name that is renamed. DuckDB streams: its memory is limited to the budget and the sort spills into
    `spill`. Returns the number of rows (no file when there are none). Names are fixed in this module."""
    con = ix.connect(idx, THREADS, memory_limit=config.compact_memory_mb * MB, temp_dir=spill)
    tmp = final.with_name(f"{final.name}.{secrets.token_hex(6)}.tmp")   # a name nobody can know beforehand
    if tmp.exists() or tmp.is_symlink():   # DuckDB would write through a link that is already there
        raise IndexProblem(f"{tmp.name} exists: a temporary segment file is made new, never reused")
    try:
        source = fill(con)
        order = ", ".join(f'"{c}"' for c in _SORT)
        rows = con.execute(f"COPY (SELECT {_SELECT} FROM {source} ORDER BY {order}) TO {_sql_path(tmp)} "
                           "(FORMAT parquet)").fetchall()[0][0]
        if rows:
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


def _from_file(path: Path) -> Callable[[Any], str]:
    def fill(con: Any) -> str:
        # A table, not a view: DuckDB spills a table to the spill directory, but a sort fed straight from the JSON
        # reader runs out of its budget (the reader keeps 32 MB buffers per thread that nothing can spill).
        con.execute(f"CREATE TABLE slice_rows AS SELECT {_SELECT} FROM read_json({_sql_path(path)}, "
                    f"format = 'newline_delimited', columns = {{{_JSON_COLUMNS}}})")
        return "slice_rows"
    return fill


def _from_segments(paths: list[Path]) -> Callable[[Any], str]:
    def fill(con: Any) -> str:
        con.read_parquet([str(p.resolve()) for p in paths], union_by_name=True).create_view("segment_rows")
        return "segment_rows"
    return fill


def _slices(spans: list[ix.TailBlock], limit: int) -> list[list[ix.TailBlock]]:
    """The blocks that hold, in order, in groups of about `limit` bytes (a block is never split)."""
    out: list[list[ix.TailBlock]] = []
    size = 0
    for span in spans:
        if not out or size + (span.end - span.start) > limit:
            out.append([])
            size = 0
        out[-1].append(span)
        size += span.end - span.start
    return out


def _copy_rows(spans: list[ix.TailBlock], dest: Path) -> None:
    """The rows of the blocks (not their markers) as one file, copied a megabyte at a time."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        for span in spans:
            with open(span.path, "rb") as f:
                f.seek(span.start)
                left = span.end - span.start
                while left > 0:
                    chunk = f.read(min(left, MB))
                    if not chunk:
                        raise IndexProblem(f"{span.path.name} is shorter than its scan said")
                    out.write(chunk)
                    left -= len(chunk)


def _finish_tails(model_dir: Path, idx: Path, held: WriterLock | None, timeout: float, sealed: list[str],
                  stats: dict[str, int]) -> str:
    """Write segments from the sealed tails (one per slice of their blocks) and publish them. Returns the first
    segment's name ("" if there was none)."""
    m = ix.read_manifest(model_dir)
    config = StoreConfig.from_data(m.config)
    _, paths = ix.manifest_paths(model_dir, replace(m, tails=sealed))
    scan = ix.scan_tails(paths)
    names: list[str] = []
    with _spill(idx) as spill:
        for n, group in enumerate(_slices(scan.spans, _slice_bytes(config))):
            piece = spill / f"slice-{n}.ndjson"
            _copy_rows(group, piece)
            name = _next_segment(idx, replace(m, segments=[*m.segments, *names]))
            rows = _write_sorted(idx, idx / ix.SEGMENTS_DIR / name, _from_file(piece), config, spill)
            piece.unlink(missing_ok=True)
            if rows:
                names.append(name)
                stats["rows"] += rows
    _step("segment_written")
    with _writer(model_dir, held, timeout):
        m = ix.read_manifest(model_dir)
        if not all(t in m.tails for t in sealed):   # the index was rebuilt meanwhile: what we made is of no use
            for name in names:
                (idx / ix.SEGMENTS_DIR / name).unlink(missing_ok=True)
            return ""
        ix.write_manifest(model_dir, replace(m, segments=[*m.segments, *names],
                                             tails=[t for t in m.tails if t not in sealed]))
        _step("published")
        for t in sealed:
            (idx / t).unlink(missing_ok=True)
    return names[0] if names else ""


def _group(model_dir: Path, m: Manifest) -> list[str]:
    """The segments one merge reads: the smallest ones (by rows), at most `MERGE_FANOUT`, while their rows together are
    no more than a merge sorts within the budget. Empty when not even the two smallest fit: a merge is never bigger than
    the budget, so the segments stay as they are (readers do not mind how many there are)."""
    idx = ix.index_dir(model_dir)
    paths, _ = ix.manifest_paths(model_dir, m)
    con = ix.connect(idx, 1)
    try:
        sizes = dict(con.execute("SELECT file_name, num_rows FROM parquet_file_metadata(?)",
                                 [[str(p.resolve()) for p in paths]]).fetchall())
    finally:
        con.close()
    rows = {s: sizes[str(p.resolve())] for s, p in zip(m.segments, paths, strict=True)}
    order = sorted(m.segments, key=lambda s: (rows[s], s))
    limit = _merge_rows(StoreConfig.from_data(m.config))
    group, total = [], 0
    for s in order[:MERGE_FANOUT]:
        if total + rows[s] > limit:
            break
        group.append(s)
        total += rows[s]
    return group if len(group) >= 2 else []


def _merge(model_dir: Path, idx: Path, held: WriterLock | None, timeout: float, grace: float, stats: dict[str, int]) -> str:
    """Rewrite a bounded group of the smallest segments as one. Returns the new segment's name ("" if it was not
    published)."""
    m = ix.read_manifest(model_dir)
    old = _group(model_dir, m)
    if not old:
        return ""
    segments, _ = ix.manifest_paths(model_dir, replace(m, segments=old))
    name = _next_segment(idx, m)
    with _spill(idx) as spill:
        rows = _write_sorted(idx, idx / ix.SEGMENTS_DIR / name, _from_segments(segments),
                             StoreConfig.from_data(m.config), spill)
    _step("merge_written")
    with _writer(model_dir, held, timeout):
        m = ix.read_manifest(model_dir)
        if not all(s in m.segments for s in old) or not rows:
            (idx / ix.SEGMENTS_DIR / name).unlink(missing_ok=True)
            return ""
        stats["rows"] = rows
        first = min(m.segments.index(s) for s in old)
        kept = [s for s in m.segments if s not in old]
        ix.write_manifest(model_dir, replace(m, segments=[*kept[:first], name, *kept[first:]]))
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
        for p in idx.glob(f"{SPILL_PREFIX}*"):   # a compaction that was killed (we hold the only compact lock)
            shutil.rmtree(p, ignore_errors=True)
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
        started = time.monotonic()
        before = len(ix.read_manifest(model_dir).segments)
        stats = {"rows": 0}
        segment = _finish_tails(model_dir, idx, held, timeout, sealed, stats) if sealed else ""
        if sealed:
            now = len(ix.read_manifest(model_dir).segments)
            seconds = time.monotonic() - started
            emit(logging.INFO, "compact", model_dir.name, f"{model_dir.name}: compacted {stats['rows']} rows, segments "
                 f"{before} -> {now}, {seconds:.3f}s", rows=stats["rows"], segments_before=before, segments_after=now,
                 seconds=round(seconds, 4))
        merged = ""
        while True:   # one bounded group at a time, until the count is within the threshold
            m = ix.read_manifest(model_dir)
            if len(m.segments) <= StoreConfig.from_data(m.config).merge_after_segments:
                break
            began = time.monotonic()
            stats = {"rows": 0, "before": len(m.segments)}
            made = _merge(model_dir, idx, held, timeout, grace, stats)
            if not made:
                break
            merged = made
            seconds = time.monotonic() - began
            now = len(ix.read_manifest(model_dir).segments)
            emit(logging.INFO, "merge", model_dir.name, f"{model_dir.name}: merged {stats['rows']} rows, segments "
                 f"{stats['before']} -> {now}, {seconds:.3f}s", rows=stats["rows"], segments_before=stats["before"],
                 segments_after=now, seconds=round(seconds, 4))
        return CompactResult(True, segment, merged)
    finally:
        lock.release()


def sweep_idle(model_dir: Path) -> list[str]:
    """Remove what a compaction or a write that died left in the index directory: spill directories, and segment and
    manifest temporary files. Only when the leftovers are there to see, and only while no compaction (its lock) or write (the
    writer lock) is running, which is asked without waiting; else nothing is touched. Returns the names removed."""
    idx = ix.index_dir(model_dir)
    seg = idx / ix.SEGMENTS_DIR
    spills = [p for p in idx.glob(f"{SPILL_PREFIX}*") if p.is_dir() and not p.is_symlink()]
    tmps = [p for d in (idx, seg) if d.is_dir() for p in d.iterdir() if p.name.endswith(".tmp") and (p.is_file() or p.is_symlink())]
    if not spills and not tmps:
        return []
    try:
        with WriterLock(idx / COMPACT_LOCK, timeout=0), WriterLock(model_dir / "lock", timeout=0):
            removed = []
            for p in spills:
                shutil.rmtree(p, ignore_errors=True)
                removed.append(p.name)
            for p in tmps:
                p.unlink(missing_ok=True)
                removed.append(p.name)
            return removed
    except (StoreBusy, OSError):
        return []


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
