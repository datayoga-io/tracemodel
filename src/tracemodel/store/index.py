"""A model's derived index: rows made from its log, kept beside it as a tail, and read through in-memory DuckDB.

The log is the record; this is derived from it and can always be rebuilt (see docs/decisions/0001). The index
lives in `<model dir>/index/`:

    manifest.json              replaced atomically: versions, the log offset covered, the files, heads, config
    segments/seg-NNNNNN.parquet   sealed rows (written by compaction, not here)
    tail-NNNNNN.ndjson         rows appended since, in blocks that each end with a marker line

Every row says what it is in `t` and carries the commit that wrote it. The tables:

    commit      id, ordinal, parent, depth, author, at, message, count, last, info (approval info), log_off (where its
                changes start in the log)
    ref_move    id, ordinal, name, expected, target, author, at, note
    review      id, ordinal, branch, scope, action, actor, at, head, note
    definition  kind (dimension, item, check), name, definition, commit, ord, removed, error, n (order in the commit)
    cell        item, key, value, source, commit, ord, cleared  (entered values; a formula cell's value is {"formula": ...})
    calc        item, key, state, value, error, commit, ord     (calculated values; state as in `calc.StateReader`)
    edge        src_item, src_key, dst_kind, dst_item, dst_key, commit, ord
                (what the destination reads; a row with no source says the destination reads nothing now)
    check_run   check_id, run_key, passed, why, cells, commit, ord

`ord` is the `ordinal` of the commit that wrote the row (its place in the log). A parent always has a smaller ordinal
than its child, so along one lineage the greatest `ord` is the latest.

`key` is the JSON list of a cell's labels in its item's dimension order. All rows are append-only; a read as of a
head takes, for each cell, the latest row among the commits in that head's ancestry (see the plan, KTD3).

A tail block is its row lines, then one marker line: `{"t": "marker", "b": seq, "offset": the log offset the block
covers, "last": the last commit, "last_id": the last log record, "n": rows, "sha": sha256 of the row lines}`. A reader
takes the blocks that have a marker whose checksum holds, in order from the first, and stops at the first that does not.
A block with no marker (a crash while writing it) or a damaged one is absent, and the index is then `Behind`.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import re
import secrets
import shlex
import shutil
from collections.abc import Callable, Collection, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, Self

import tracemodel as tm

from .. import errors, ops
from ..errors import TraceModelError
from ..lockfile import DEFAULT_TIMEOUT, make_live_dir, sweep_dead_dirs
from ..log import FORMAT as LOG_FORMAT
from ..log import ROOT, Change, Commit, LogError, LogFile, Ref, Review, _data, _line, _parse, chain_id
from ..ops import Op
from ..values import NIL
from . import calc

FORMAT = "tracemodel-index/1"   # the manifest and tail layout
# The calculation and the row shape: when this changes, an index built before is reported Stale and is rebuilt.
# 2: every derived row (definition, cell, calc, edge, check_run) carries `ord`, the ordinal of its commit, so a read as of
# a head is an integer predicate on `ord` and not a join on commit ids. The project is alpha and has no migration: an
# index of engine 1 is rebuilt from the log.
# 3: a commit row carries `log_off`, the log offset where its first change starts, so a read of one commit's ops goes to
# the log at that offset and reads nothing else. An index of engine 2 has no such column: it is reported Stale.
ENGINE = 3
DEFAULT_CONFIG = {"compact_after_commits": 500, "compact_after_bytes": 32 * 1024 * 1024, "merge_after_segments": 8,
                  "compact_memory_mb": 256}
BLOCK_COMMITS = 100             # a block of a build ends after this many commits...
BLOCK_ROWS = 50_000             # ...or this many rows
BUILD_REBASE_COMMITS = 500       # ...and takes what it holds in memory from the index on disk after this many commits
BUILD_CHUNK_BYTES = 2 * 1024 * 1024   # a from-scratch build reads the log this much at a time (a commit is never split)
OPEN_RETRIES = 4                # a reader that finds a listed file gone reads the manifest again this many times
MAX_CALC_CELLS = 5_000_000      # an item with more cells than this is refused, as in the old store

INDEX_DIR, SEGMENTS_DIR, MANIFEST = "index", "segments", "manifest.json"
_SEGMENT = re.compile(r"seg-\d{6}\.parquet\Z")
_TAIL = re.compile(r"tail-\d{6}\.ndjson\Z")

# The columns of every table. A name has one type everywhere, so a segment can be one file of all the tables.
TABLES: dict[str, tuple[str, ...]] = {
    "commit": ("id", "ordinal", "parent", "depth", "author", "at", "message", "count", "last", "info", "log_off"),
    "ref_move": ("id", "ordinal", "name", "expected", "target", "author", "at", "note"),
    "review": ("id", "ordinal", "branch", "scope", "action", "actor", "at", "head", "note"),
    "definition": ("kind", "name", "definition", "commit", "ord", "removed", "error", "n"),
    "cell": ("item", "key", "value", "source", "commit", "ord", "cleared"),
    "calc": ("item", "key", "state", "value", "error", "commit", "ord"),
    "edge": ("src_item", "src_key", "dst_kind", "dst_item", "dst_key", "commit", "ord"),
    "check_run": ("check_id", "run_key", "passed", "why", "cells", "commit", "ord"),
}
COLUMN_TYPES: dict[str, str] = {
    "b": "BIGINT", "ordinal": "BIGINT", "ord": "BIGINT", "depth": "BIGINT", "count": "BIGINT", "n": "BIGINT",
    "log_off": "BIGINT",
    "info": "JSON", "definition": "JSON", "value": "JSON", "source": "JSON", "cells": "JSON",
    "removed": "BOOLEAN", "cleared": "BOOLEAN", "passed": "BOOLEAN",
}
COLUMNS: tuple[str, ...] = tuple(dict.fromkeys(c for cols in TABLES.values() for c in cols))


def column_type(column: str) -> str:
    return COLUMN_TYPES.get(column, "VARCHAR")


# == problems ==================================================================
class IndexProblem(TraceModelError):
    """The index can't be used as it is."""


class IndexNotBuilt(IndexProblem):
    """The model has no index: it has not been built, or it was deleted."""


class IndexBehind(IndexProblem):
    """The log has records the index does not cover."""


class IndexStale(IndexProblem):
    """The index was made by another version of the calculation: its calculated values may be wrong."""


class ManifestError(IndexProblem):
    """The manifest can't be read, is of another format, or names a file it must not."""


class ManifestTooNew(ManifestError):
    """The manifest was written by a newer tracemodel: upgrade tracemodel, do not rebuild over it."""


class IndexBuildError(IndexProblem):
    """The log can't be turned into an index, e.g. an op that does not replay."""


class Health(Enum):
    NotIndexed = "NotIndexed"   # no manifest
    Behind = "Behind"           # the log is past the newest valid marker
    Stale = "Stale"             # the engine version differs
    Current = "Current"


@dataclass(frozen=True)
class HealthReport:
    state: Health
    reason: str = ""
    covered: int = 0            # the log offset the newest valid marker covers
    last_commit: str = ""
    valid_seq: int = 0          # the newest block that holds

    def require_current(self) -> None:
        """Raise the problem this report is, unless the index is current."""
        if self.state is Health.NotIndexed:
            raise IndexNotBuilt(self.reason)
        if self.state is Health.Behind:
            raise IndexBehind(self.reason)
        if self.state is Health.Stale:
            raise IndexStale(self.reason)


# == the manifest ==============================================================
@dataclass
class Manifest:
    """What the index is made of, and where it stands. `segments` and `tails` are bare file names."""

    offset: int = 0                 # the log offset the index covered when this was written
    last_commit: str = ""
    last_seq: int = 0               # the newest tail block when this was written
    segments: list[str] = field(default_factory=list)
    tails: list[str] = field(default_factory=list)
    branches: dict[str, str] = field(default_factory=dict)
    last_change: str = ROOT         # the chain heads of the log (what the next record is named after)
    last_ref: str = ROOT
    last_review: str = ROOT
    commits: int = 0
    config: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_CONFIG))
    format: str = FORMAT
    engine: int = field(default_factory=lambda: ENGINE)
    log_format: str = LOG_FORMAT
    last_id: str = ""               # the last log record the index covered when this was written (compaction sets it)

    def to_data(self) -> dict[str, Any]:
        return {"format": self.format, "engine": self.engine, "log_format": self.log_format, "offset": self.offset,
                "last_commit": self.last_commit, "last_seq": self.last_seq, "segments": self.segments,
                "tails": self.tails, "branches": self.branches, "last_change": self.last_change,
                "last_ref": self.last_ref, "last_review": self.last_review, "commits": self.commits,
                "config": self.config, "last_id": self.last_id}

    @classmethod
    def from_data(cls, data: Any, where: str = "manifest") -> Manifest:
        if not isinstance(data, dict):
            raise ManifestError(f"{where}: not a manifest")
        if data.get("format") != FORMAT:
            found = data.get("format")
            number = re.fullmatch(r"tracemodel-index/(\d+)", found) if isinstance(found, str) else None
            if number and int(number.group(1)) > int(FORMAT.rsplit("/", 1)[1]):
                raise ManifestTooNew(f"{where}: format {found!r} was written by a newer tracemodel; this version reads "
                                     f"{FORMAT!r}: upgrade tracemodel (do not rebuild over it)")
            raise ManifestError(f"{where}: format {found!r}, this version reads {FORMAT!r}")
        if data.get("log_format") != LOG_FORMAT:
            raise ManifestError(f"{where}: the index was made for {data.get('log_format')!r} logs, this version reads "
                                f"{LOG_FORMAT!r} logs")
        try:
            m = cls(int(data["offset"]), str(data["last_commit"]), int(data["last_seq"]), list(data["segments"]),
                    list(data["tails"]), dict(data["branches"]), str(data["last_change"]), str(data["last_ref"]),
                    str(data["last_review"]), int(data["commits"]), dict(data["config"]),
                    engine=int(data["engine"]), log_format=str(data["log_format"]), last_id=str(data.get("last_id", "")))
        except (KeyError, TypeError, ValueError) as e:
            raise ManifestError(f"{where}: damaged ({type(e).__name__}: {e})") from None
        validate_names(m)
        return m


def validate_names(m: Manifest) -> None:
    """Every file the manifest names must be a bare name of the right shape. Raises ManifestError, before any file
    is opened or deleted, for a separator, `..`, an absolute path, a URL, or anything else."""
    for kind, names, pattern in (("segment", m.segments, _SEGMENT), ("tail", m.tails, _TAIL)):
        for name in names:
            if not isinstance(name, str) or not pattern.match(name):
                raise ManifestError(f"the manifest names a {kind} file {name!r}: "
                                    f"only bare names like {'seg-000001.parquet' if kind == 'segment' else 'tail-000001.ndjson'} "
                                    "are allowed")


def index_dir(model_dir: str | Path) -> Path:
    return Path(model_dir) / INDEX_DIR


def rebuild_command(model_dir: str | Path) -> str:
    """The command that rebuilds this model's index from its log (the model directory is `<root>/<name>`)."""
    p = Path(model_dir).absolute()
    return f"python -m tracemodel.store rebuild {shlex.quote(str(p.parent))} {shlex.quote(p.name)}"


def manifest_paths(model_dir: str | Path, m: Manifest) -> tuple[list[Path], list[Path]]:
    """The segment and tail files a manifest lists, as paths inside the index directory. Validates every name first
    and refuses a symbolic link."""
    validate_names(m)
    idx = index_dir(model_dir)
    segments = [idx / SEGMENTS_DIR / n for n in m.segments]
    tails = [idx / n for n in m.tails]
    for p in (*segments, *tails):
        if p.is_symlink():
            raise ManifestError(f"{p.name} is a symbolic link; index files must be plain files")
    return segments, tails


def read_manifest(model_dir: str | Path) -> Manifest:
    """The manifest as it stands. Raises IndexNotBuilt when there is none and ManifestError when it is not usable.
    It is replaced as a whole, so this is the old one or the new one, never part of either."""
    path = index_dir(model_dir) / MANIFEST
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise IndexNotBuilt(f"{Path(model_dir).name or model_dir} has no index: build it from the log with "
                            f"`{rebuild_command(model_dir)}`") from None
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ManifestError(f"{path}: not JSON ({e}): rebuild it with `{rebuild_command(model_dir)}`") from None
    try:
        return Manifest.from_data(data, str(path))
    except ManifestTooNew:
        raise
    except ManifestError as e:
        raise ManifestError(f"{e}: rebuild the index from the log with `{rebuild_command(model_dir)}`") from None


def write_manifest(model_dir: str | Path, m: Manifest) -> None:
    """Write the manifest to a temporary file in the index directory, sync it and replace the manifest with it."""
    validate_names(m)
    idx = index_dir(model_dir)
    final, tmp = idx / MANIFEST, idx / f"{MANIFEST}.{secrets.token_hex(6)}.tmp"   # a name nobody can know beforehand
    data = json.dumps(m.to_data(), indent=1).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def prepare(model_dir: str | Path) -> Path:
    """The model's index directory, made (owner only) if it is missing."""
    idx = index_dir(model_dir)
    for d in (idx, idx / SEGMENTS_DIR):
        if d.is_symlink():   # chmod would follow it, and the index would be written wherever it leads
            raise IndexProblem(f"{d} is a symbolic link: the index directory must be a plain directory of the model")
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        d.chmod(0o700)
    return idx


def sweep_leftovers(model_dir: str | Path) -> list[str]:
    """Remove what an index build or a compaction that died left in the model's index directory: the staging directories
    of builds whose owner is gone, and (if no compaction or write is running now) a compaction's spill directories and
    temporary files. Looks for nothing it cannot see at once and takes no lock otherwise. Returns the names removed."""
    from . import compact

    idx = index_dir(model_dir)
    if not idx.is_dir() or idx.is_symlink():
        return []
    return sweep_dead_dirs(idx, ".build-") + compact.sweep_idle(Path(model_dir))


def delete_unlisted(model_dir: str | Path, m: Manifest) -> list[str]:
    """Remove files in the index directory that look like index files but are not in the manifest (leftovers of a
    rebuild or a crash). A listed file is never removed; nothing else is touched. Returns the names removed."""
    validate_names(m)
    idx = index_dir(model_dir)
    removed = []
    for folder, pattern, listed in ((idx, _TAIL, set(m.tails)), (idx / SEGMENTS_DIR, _SEGMENT, set(m.segments))):
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            unlisted = (pattern.match(p.name) and p.name not in listed) or p.name.endswith(".tmp")
            if unlisted and (p.is_file() or p.is_symlink()):
                p.unlink(missing_ok=True)
                removed.append(p.name)
    return removed


# == the tail ==================================================================
def _encode(row: dict[str, Any]) -> bytes:
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"


class TailWriter:
    """Appends blocks to a tail file: the rows, then a marker with the log offset, the last commit and a checksum.

    The file is created owner-only. It is not synced: the log is the record and the tail can be rebuilt from it."""

    def __init__(self, path: str | Path, seq: int = 0):
        self.path, self.seq = Path(path), seq   # `seq` is the newest block written so far
        self.fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)

    def append_block(self, rows: Iterable[dict[str, Any]], offset: int, last_commit: str, last_id: str) -> int:
        """Write one block and its marker in one write; returns the block's number."""
        seq = self.seq + 1
        lines = [_encode({"b": seq, **row}) for row in rows]
        body = b"".join(lines)
        marker = {"t": "marker", "b": seq, "offset": offset, "last": last_commit, "last_id": last_id,
                  "n": len(lines), "sha": hashlib.sha256(body).hexdigest()}
        data = body + _encode(marker)
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view):]
        self.seq = seq
        return seq

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@dataclass(frozen=True)
class TailBlock:
    """One block that holds, by its place in a tail file: its rows are the bytes `start` to `end`, its marker follows."""

    path: Path
    seq: int
    start: int
    end: int
    rows: int


@dataclass
class TailScan:
    """What the tail files hold that can be trusted. Only a summary per block is kept, never the rows."""

    valid_seq: int = 0                          # the newest block that holds (0: none)
    marker: dict[str, Any] | None = None        # its marker
    blocks: int = 0
    damaged: str = ""                           # why the scan stopped before the end of a file, if it did
    spans: list[TailBlock] = field(default_factory=list)   # the blocks that hold, in order


def scan_tails(paths: Iterable[Path]) -> TailScan:
    """Walk the tail files in order, a line at a time, and find the blocks that hold: each ends with a marker whose
    count and checksum match its rows and whose number follows the one before. The scan stops at the first that does
    not. Rows after the last marker (a block being written, or cut short) are not blocks. Memory is a line's and a
    block's summary, whatever the size of the files."""
    scan = TailScan()
    for path in paths:
        try:
            _scan_file(scan, path)
        except FileNotFoundError:
            scan.damaged = f"{path.name} is missing"
        if scan.damaged:
            return scan
    return scan


def _scan_file(scan: TailScan, path: Path) -> None:
    with open(path, "rb") as f:
        digest, rows, start, pos = hashlib.sha256(), 0, 0, 0
        for line in f:
            if not line.endswith(b"\n"):
                break   # a cut-short line: the block it belongs to has no marker
            if not line.startswith(b'{"t":"marker"'):
                digest.update(line)
                rows += 1
                pos += len(line)
                continue
            try:
                marker = json.loads(line)
            except ValueError:
                scan.damaged = f"{path.name}: a marker is not JSON"
                return
            if (marker.get("n") != rows or marker.get("sha") != digest.hexdigest()
                    or (scan.valid_seq and marker.get("b") != scan.valid_seq + 1)):
                scan.damaged = f"{path.name}: block {marker.get('b')} does not match its marker"
                return
            scan.valid_seq, scan.marker, scan.blocks = marker["b"], marker, scan.blocks + 1
            scan.spans.append(TailBlock(path, marker["b"], start, pos, rows))
            pos += len(line)
            digest, rows, start = hashlib.sha256(), 0, pos


# == health ====================================================================
def _last_line_id(path: Path, offset: int) -> str | None:
    """The id of the log record whose line ends at `offset`, None for the header or when it can't be read."""
    if offset <= 0:
        return None
    with open(path, "rb") as f:
        size = 65536
        while True:
            start = max(0, offset - size)
            f.seek(start)
            piece = f.read(offset - start)
            cut = piece[:-1].rfind(b"\n")   # the line's own newline is the last byte
            if cut >= 0 or start == 0:
                break
            size *= 4
    data = _parse(piece[cut + 1:])
    return None if data is None else data.get("id")


def _health(model_dir: Path, m: Manifest, scan: TailScan) -> HealthReport:
    """Where the index stands against the log, from its manifest and the tail scan."""
    marker = scan.marker
    covered, last, last_id = (marker["offset"], marker["last"], marker["last_id"]) if marker else (0, "", None)
    valid_seq = scan.valid_seq
    if marker is None and not scan.damaged and m.last_seq > 0:
        # a compaction sealed everything into segments and the new tail has no block yet: the manifest says where it ends
        covered, last, last_id, valid_seq = m.offset, m.last_commit, m.last_id or None, m.last_seq
        marker = {"from_manifest": True}   # a baseline to check the log against, like a marker
    base = {"covered": covered, "last_commit": last, "valid_seq": valid_seq}
    if m.engine != ENGINE:
        return HealthReport(Health.Stale, f"the index was made by engine {m.engine}, this is engine {ENGINE}: rebuild it "
                                    f"with `{rebuild_command(model_dir)}`", **base)
    path = model_dir / "log.ndjson"
    size = path.stat().st_size if path.exists() else 0
    if size < covered:
        return HealthReport(Health.Behind, f"the log is shorter ({size} bytes) than the index covers ({covered})", **base)
    if marker and _last_line_id(path, covered) != last_id:
        return HealthReport(Health.Behind, "the log does not match the index where it says it ends", **base)
    if scan.damaged:
        return HealthReport(Health.Behind, scan.damaged, **base)
    more, _ = LogFile(path, model_dir / "lock").read_from(covered)
    if more:
        return HealthReport(Health.Behind, f"the log has {len(more)} records past the index (offset {covered})", **base)
    if m.offset > covered:
        return HealthReport(Health.Behind, "the tail holds less than the manifest says it covers", **base)
    return HealthReport(Health.Current, "", **base)


def check_health(model_dir: str | Path) -> HealthReport:
    """NotIndexed when there is no manifest, Stale when the engine differs, Behind when the log is past the newest
    block that holds, else Current. Reads the manifest, the tail and the end of the log; takes no lock."""
    model_dir = Path(model_dir)
    try:
        m = read_manifest(model_dir)
    except IndexNotBuilt as e:
        return HealthReport(Health.NotIndexed, str(e))
    _, tails = manifest_paths(model_dir, m)
    return _health(model_dir, m, scan_tails(tails))


# == reading ===================================================================
class IndexReader:
    """An in-memory DuckDB connection over the model's segments and tails, as the manifest lists them.

    Views `commit`, `ref_move`, `review`, `definition`, `cell`, `calc`, `edge` and `check_run` (quote `commit`: it is
    an SQL word). Tail rows come only from blocks that hold. External access and extension autoloading are off, so
    the connection reads only the index directory; no database file is made. Pass values to queries as parameters."""

    def __init__(self, con: Any, manifest: Manifest, report: HealthReport):
        self.con, self.manifest, self.report = con, manifest, report

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _column_list(columns: Iterable[str]) -> str:
    return ", ".join(f'"{c}"' for c in columns)   # identifiers fixed in this module, never from a caller


class _FileGone(Exception):
    """A file the manifest listed is not there: the manifest was replaced after it was read."""


def connect(idx: Path, threads: int | None = None, *, memory_limit: int | None = None,
            temp_dir: Path | None = None) -> Any:
    """An in-memory DuckDB connection that can reach only the index directory `idx` (no database file is made).
    `threads` limits the threads it uses (each keeps its own buffers). `memory_limit` (bytes) bounds its memory, and
    `temp_dir` (inside `idx`) is where it spills what does not fit."""
    import duckdb

    con = duckdb.connect(":memory:", config={"autoinstall_known_extensions": False, "autoload_known_extensions": False})
    try:
        if threads is not None:
            con.execute("SET threads = ?", [threads])
        if memory_limit is not None:
            con.execute("SET memory_limit = ?", [f"{max(1, memory_limit // 1024)}KB"])
            con.execute("SET preserve_insertion_order = false")
        if temp_dir is not None:
            con.execute("SET temp_directory = ?", [str(temp_dir.resolve())])
        con.execute("SET allowed_directories = ?", [[str(idx.resolve())]])
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")   # nothing run on it can turn external access or autoloading back on
    except BaseException:
        con.close()
        raise
    return con


def load_tail_rows(con: Any, files: list[str], valid_seq: int) -> None:
    """Make the table `tail_rows` of the rows of blocks 1..`valid_seq` in the tail `files` (absolute paths)."""
    spec = ", ".join(f"'{c}': '{column_type(c)}'" for c in ("b", "t", *COLUMNS))
    if files:   # ignore_errors: a line cut short by a crash is not JSON, and is in no block that holds
        con.execute(f"CREATE TABLE tail_rows AS SELECT {_column_list(('t', *COLUMNS))} FROM read_json(?, "
                    f"format = 'newline_delimited', ignore_errors = true, columns = {{{spec}}}) "
                    "WHERE t <> 'marker' AND b <= ?", [files, valid_seq])
    else:
        con.execute("CREATE TABLE tail_rows(" + ", ".join(f'"{c}" {column_type(c)}' for c in ("t", *COLUMNS)) + ")")


def _open_once(model_dir: Path, strict: bool, threads: int | None = None) -> IndexReader:
    m = read_manifest(model_dir)
    segments, tails = manifest_paths(model_dir, m)
    if strict and not all(p.exists() for p in (*segments, *tails)):
        raise _FileGone
    scan = scan_tails(tails)
    report = _health(model_dir, m, scan)
    con = connect(index_dir(model_dir), threads)
    try:
        load_tail_rows(con, [str(p.resolve()) for p in tails if not strict or p.exists()], scan.valid_seq)
        if segments:
            con.read_parquet([str(p.resolve()) for p in segments], union_by_name=True).create_view("segment_rows")
            con.execute(f"CREATE VIEW rows_all AS SELECT {_column_list(('t', *COLUMNS))} FROM segment_rows "
                        f"UNION ALL SELECT {_column_list(('t', *COLUMNS))} FROM tail_rows")
        else:
            con.execute("CREATE VIEW rows_all AS SELECT * FROM tail_rows")
        for table, cols in TABLES.items():   # table names and columns are fixed in this module
            con.execute(f'CREATE VIEW "{table}" AS SELECT {_column_list(cols)} FROM rows_all WHERE t = \'{table}\'')
        if strict and not all(p.exists() for p in (*segments, *tails)):   # files are only removed: all were there
            raise _FileGone
    except BaseException:
        con.close()
        raise
    return IndexReader(con, m, report)


def open_reader(model_dir: str | Path, threads: int | None = None) -> IndexReader:
    """Open the index for reading, whether or not it is current (`reader.report` says). Every manifest entry is
    checked before any file is opened. Raises IndexNotBuilt, or ManifestError for a manifest that is not usable.

    Compaction replaces files and unlists the old ones. A reader that finds a listed file gone has read a manifest
    that was replaced meanwhile, so it reads the manifest again and retries (a few times, then once more without the
    strict check)."""
    import duckdb

    model_dir = Path(model_dir)
    for _ in range(OPEN_RETRIES):   # a busy writer can replace the manifest again before the retry gets to its files
        try:
            return _open_once(model_dir, strict=True, threads=threads)
        except (_FileGone, duckdb.IOException):
            continue
    return _open_once(model_dir, strict=False, threads=threads)


# == the builder ===============================================================
Key = calc.Key
_CLEARED = object()
_NONE: frozenset[Any] = frozenset()
_DEFINITION_KIND = {"dimension": "dimension", "coords": "dimension", "item": "item", "check": "check"}


class _Versioned:
    """Values by key, each written under a commit. The latest one in a lineage is the one asked for.

    A writer resumes from an index that is already on disk: `fetch(keys)` then answers, for keys this object holds no
    value for, the latest persisted value in the persisted lineage (the builder's own commits are always newer)."""

    def __init__(self, fetch: Callable[[list[Any]], dict[Any, Any]] | None = None) -> None:
        self.d: dict[Any, list[tuple[str, Any]]] = {}
        self.fetch = fetch
        self._cache: dict[Any, Any] = {}   # persisted answers for the current persisted lineage

    def put(self, key: Any, commit: str, value: Any) -> None:
        self.d.setdefault(key, []).append((commit, value))

    def reset(self) -> None:
        """The persisted lineage changed: what was fetched for the old one no longer holds."""
        self._cache.clear()

    def _memory(self, key: Any, lineage: set[str]) -> Any:
        for commit, value in reversed(self.d.get(key, ())):
            if commit in lineage:
                return value
        return None

    def latest(self, key: Any, lineage: set[str]) -> Any:
        """The newest value written in `lineage` (a set of commits), None when there is none. Commits are added in
        the log's order, so a later entry is from a later commit of the same line."""
        got = self._memory(key, lineage)
        if got is None and self.fetch is not None:
            got = self._persisted([key]).get(key)
        return got

    def latest_many(self, keys: Iterable[Any], lineage: set[str]) -> dict[Any, Any]:
        """`latest` for each key that has a value, with the persisted ones fetched together."""
        out: dict[Any, Any] = {}
        miss: list[Any] = []
        for k in dict.fromkeys(keys):
            got = self._memory(k, lineage)
            if got is None:
                miss.append(k)
            else:
                out[k] = got
        if miss and self.fetch is not None:
            out.update(self._persisted(miss))
        return out

    def _persisted(self, keys: list[Any]) -> dict[Any, Any]:
        miss = [k for k in keys if k not in self._cache]
        for i in range(0, len(miss), calc.CHUNK):
            part = miss[i:i + calc.CHUNK]
            got = self.fetch(part)   # type: ignore[misc]
            for k in part:
                self._cache[k] = got.get(k)
        return {k: self._cache[k] for k in keys if self._cache[k] is not None}


class _Def:
    """The definition at a commit, as a model with no values, and what is known about it."""

    def __init__(self, formulas: dict[str, Any]):
        self.model = tm.Model()
        self.refused: dict[str, str] = {}   # item -> why the guard refused its formula
        self.cd = calc.Definition(self.model, {}, 0, formulas)
        self._coords: dict[str, set[str]] | None = None
        self._runs: set[tuple[str, str]] | None = None

    @classmethod
    def build(cls, formulas: dict[str, Any], data: dict[str, Any], refused: dict[str, str]) -> _Def:
        """The definition `data` (`Model.to_dict()` shape) as a `_Def`, with the items whose formula the guard refused."""
        d = cls(formulas)
        d.model = tm.Model.from_dict(data)
        d.refused = dict(refused)
        d.cd = calc.Definition(d.model, {}, 0, formulas)
        return d

    def changed(self) -> None:
        self._coords = self._runs = None

    def valid(self, key: Key) -> bool:
        """The cell is one the definition has: its item exists and each label is a coordinate."""
        item = self.model.items.get(key[0])
        if item is None or len(item.dims) != len(key[1]):
            return False
        if self._coords is None:
            self._coords = {n: set(d.coords) for n, d in self.model.dimensions.items()}
        return all(label in self._coords[d] for d, label in zip(item.dims, key[1], strict=True))

    def run_keys(self) -> set[tuple[str, str]]:
        if self._runs is None:
            self._runs = {(c.id, json.dumps(list(at.items()))) for c in self.model.checks.values() for at in c.runs()}
        return self._runs


def _finite(v: Any) -> bool:
    return not (isinstance(v, float) and (math.isnan(v) or v in (float("inf"), float("-inf"))))


class _State:
    """The calculation's view of the state built so far: `calc.StateReader` over versioned maps, as of the lineage
    of the commit being worked on."""

    def __init__(self, b: IndexBuilder):
        self.b = b

    def definition(self) -> calc.Definition:
        return self.b.cur.cd

    def entered(self, keys: Collection[Key]) -> dict[Key, Any]:
        out: dict[Key, Any] = {}
        for k, got in self.b.entered.latest_many(keys, self.b.lineage).items():
            if got is not _CLEARED:
                out[k] = NIL if got[1] is None and got[0] == "v" else got[1]
        return out

    def calculated(self, keys: Collection[Key]) -> dict[Key, tuple[str, Any]]:
        return self.b.calc.latest_many(keys, self.b.lineage)

    def dependents(self, changed: Collection[Key]) -> tuple[set[Key], list[calc.Run]]:
        seen: set[Key] = set()
        todo = list(changed)
        base = self.b.base
        while todo:
            level = [k for k in dict.fromkeys(todo) if k not in seen]
            seen.update(level)
            reached: set[Key] = set()
            for k in level:
                reached.update(self.b.readers.get(k, ()))
            if base is not None and level:
                reached |= self.b.base_readers(level)
            todo = [d for d in reached if d not in seen]
        cur = self.b.cur
        wanted = set(changed)
        dirty = {k for k in seen if k in wanted or cur.valid(k)}
        valid_runs = cur.run_keys()
        runs = {r for k in seen for r in self.b.run_readers.get(k, ()) if r in valid_runs}
        if base is not None and seen:
            runs |= {r for r in self.b.base_run_readers(list(seen)) if r in valid_runs}
        return dirty, [(cid, dict(json.loads(rk))) for cid, rk in sorted(runs)]

    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        return self.b.runs.latest_many(keys, self.b.lineage)


class Persisted(Protocol):
    """What a builder that resumes from an index on disk asks of it (see `store.persisted.PersistedState`). Every
    answer is as of the persisted lineage most recently given to `set_lineage`, in the forms `_Versioned` holds."""

    parents: dict[str, str]
    depths: dict[str, int]

    def set_lineage(self, top: str) -> None: ...
    def definition(self) -> tuple[dict[str, Any], dict[str, str]]: ...
    def entered(self, keys: list[Key]) -> dict[Key, Any]: ...
    def calc(self, keys: list[Key]) -> dict[Key, tuple[str, Any]]: ...
    def runs(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]: ...
    def formula_keys(self) -> list[Key]: ...
    def calc_candidates(self, items: Collection[str]) -> list[Key]: ...
    def failing_runs(self) -> list[tuple[str, str]]: ...
    def readers(self, keys: Collection[Key]) -> set[Key]: ...
    def run_readers(self, keys: Collection[Key]) -> set[tuple[str, str]]: ...
    def readers_by(self, keys: Collection[Key]) -> dict[Key, set[Key]]: ...
    def run_readers_by(self, keys: Collection[Key]) -> dict[Key, set[tuple[str, str]]]: ...


class IndexBuilder:
    """Turns log records, in order, into blocks of derived rows. Feed it the records; it calls `sink(rows, offset,
    last_commit, last_id)` for each block, at a record boundary.

    A builder given `base` (a `Persisted`) resumes from an index on disk instead of an empty one: what it has not
    written itself it asks `base`, so a writer's memory is its commit's, not the model's. Its counters, chain heads and
    commits come from `base` through `resume`. The derivation is this one class either way, so a commit written by a
    writer and a log built from scratch cannot differ.

    It checks every record's id against the chain as it goes (as `Log.add` does) and keeps what it needs of the state:
    the entered and calculated values by commit (so a commit on any branch is calculated against its own parent's
    state), the commits' parents, and the definition ops of each commit (to rebuild a definition when the log moves
    to another branch). Calculation is `calc.recalculate` over `_State`."""

    def __init__(self, sink: Callable[[list[dict[str, Any]], int, str, str], None], base: Persisted | None = None):
        self.sink, self.base = sink, base
        # A builder that streams (see `build_index`): after each block is written it calls `rebase()` for a `Persisted`
        # over the index as it now is, and forgets what it held in memory, which `base` now answers.
        self.rebase: Callable[[], Persisted] | None = None
        self.block_commits, self.block_rows = BLOCK_COMMITS, BLOCK_ROWS
        self.rows: list[dict[str, Any]] = []
        self.offset = 0
        self.last_id = ""
        self.last_commit = ""
        self.commit_count = 0
        self.ordinal = 0
        self.ref_ordinal = 0
        self.review_ordinal = 0
        self.last = {"change": ROOT, "ref": ROOT, "review": ROOT}
        self.heads: dict[str, str] = {}
        self.pending: list[Change] = []
        self.pending_at: list[int] = []   # the log offset each pending change starts at
        self._block_commits = 0
        self._unbased_commits = self._unbased_rows = 0   # written since `base` last was opened (a streaming build)
        # the commits
        self.parent: dict[str, str] = {}
        self.depth: dict[str, int] = {ROOT: 0}
        self.def_ops: dict[str, list[Op]] = {}
        # the lineage the state is positioned at
        self.cursor = ROOT
        self.lineage: set[str] = set()
        self._formulas: dict[str, Any] = {}
        self.cur = _Def(self._formulas)
        # versioned state
        self.entered = _Versioned(base.entered if base else None)   # key -> ("v", value) | ("f", {"formula": ...}) | _CLEARED
        self.calc = _Versioned(base.calc if base else None)         # key -> (state, value or error text)
        self.runs = _Versioned(base.runs if base else None)         # (check id, run key) -> (passed, why, cells text)
        self.readers: dict[Key, set[Key]] = {}                   # source -> cells that ever read it (a superset is safe)
        self.run_readers: dict[Key, set[tuple[str, str]]] = {}
        self._base_readers: dict[Key, Collection[Key]] = {}   # what `base` says, for the lineage it is at (asked once each)
        self._base_run_readers: dict[Key, Collection[tuple[str, str]]] = {}
        self.state = _State(self)
        if base is not None:
            self.parent.update(base.parents)
            self.depth.update(base.depths)

    def base_readers(self, keys: Collection[Key]) -> set[Key]:
        """`base.readers(keys)`, each key asked of `base` once while its lineage stays the same."""
        assert self.base is not None
        miss = [k for k in keys if k not in self._base_readers]
        if miss:
            got = self.base.readers_by(miss)
            self._base_readers.update((k, got.get(k, _NONE)) for k in miss)
        return set().union(*(self._base_readers[k] for k in keys))

    def base_run_readers(self, keys: Collection[Key]) -> set[tuple[str, str]]:
        assert self.base is not None
        miss = [k for k in keys if k not in self._base_run_readers]
        if miss:
            got = self.base.run_readers_by(miss)
            self._base_run_readers.update((k, got.get(k, _NONE)) for k in miss)
        return set().union(*(self._base_run_readers[k] for k in keys))

    def resume(self, offset: int, last_id: str, last_commit: str, counts: dict[str, int], last: dict[str, str],
               heads: dict[str, str]) -> None:
        """Start from an index that covers the log up to `offset` (the record `last_id`, the commit `last_commit`) and
        holds `counts` of commits, ref moves and reviews, the chain heads `last` and the branch `heads`."""
        self.offset, self.last_id, self.last_commit = offset, last_id, last_commit
        self.commit_count, self.ref_ordinal, self.review_ordinal = counts["commit"], counts["ref"], counts["review"]
        self.last, self.heads = dict(last), dict(heads)

    # -- records ---------------------------------------------------------------
    def feed(self, records: Iterable[Any], start: int, *, consume: bool = False) -> None:
        """Process `records`, which begin at log offset `start`. With `consume`, `records` is a list that is emptied as
        it goes (each record is let go of once processed), so a big piece of the log is not held while it is calculated."""
        if not consume:
            records = list(records)
        self.offset = start + (len(_line({"kind": "header", "format": LOG_FORMAT})) if start == 0 and records else 0)
        for i, r in enumerate(records):
            if consume:
                records[i] = None   # type: ignore[index]
            at = self.offset
            self.offset += len(_line(_data(r)))
            self.last_id = r.id
            if isinstance(r, Change):
                self._chain(r, self.last["change"])
                self.last["change"] = r.id
                self.pending.append(r)
                self.pending_at.append(at)
            elif isinstance(r, Commit):
                self._chain(r, r.parent)
                self._commit(r)
            elif isinstance(r, Ref):
                self._chain(r, self.last["ref"])
                self.last["ref"] = r.id
                self.ref_ordinal += 1
                self.heads[r.name] = r.target
                self.rows.append({"t": "ref_move", "id": r.id, "ordinal": self.ref_ordinal, "name": r.name,
                                  "expected": r.expected, "target": r.target, "author": r.author, "at": r.at, "note": r.note})
            elif isinstance(r, Review):
                self._chain(r, self.last["review"])
                self.last["review"] = r.id
                self.review_ordinal += 1
                self.rows.append({"t": "review", "id": r.id, "ordinal": self.review_ordinal, "branch": r.branch,
                                  "scope": r.scope, "action": r.action, "actor": r.actor, "at": r.at, "head": r.head,
                                  "note": r.note})
            if not self.pending and (self._block_commits >= self.block_commits or len(self.rows) >= self.block_rows):
                self.flush()

    def flush(self) -> None:
        """Write what has been made so far as one block, if there is any."""
        if self.pending:
            raise IndexBuildError("a block can't end inside a commit")
        if self.rows or self._block_commits:
            self.sink(self.rows, self.offset, self.last_commit, self.last_id)
            self._unbased_commits += self._block_commits
            self._unbased_rows += len(self.rows)
            self.rows, self._block_commits = [], 0
            if self.rebase is not None and (self._unbased_commits >= BUILD_REBASE_COMMITS
                                            or self._unbased_rows >= self.block_rows):
                self._rebase()

    def _rebase(self) -> None:
        """Everything written so far is on disk: drop the versions, readers and definition ops held in memory (before
        `rebase()` does its work, so the two are not held together), then take the `Persisted` it returns as `base`
        and position again from it before the next commit."""
        for v in (self.entered, self.calc, self.runs):
            v.d.clear()
            v.fetch = None
            v.reset()
        self.readers.clear()
        self.run_readers.clear()
        self._base_readers.clear()
        self._base_run_readers.clear()
        self.def_ops.clear()
        self.cursor = "\0"   # not a commit: the next one positions from `base`
        self._unbased_commits = self._unbased_rows = 0
        self.base = base = self.rebase()   # type: ignore[misc]
        self.entered.fetch, self.calc.fetch, self.runs.fetch = base.entered, base.calc, base.runs

    @staticmethod
    def _chain(record: Any, previous: str) -> None:
        expected = chain_id(previous, record.payload())
        if record.id != expected:
            raise LogError(f"record {record.id[:8]} doesn't match its contents (expected {expected[:8]}): "
                           "the log was changed after it was written")

    # -- a commit ----------------------------------------------------------------
    def _commit(self, c: Commit) -> None:
        if c.parent != ROOT and c.parent not in self.parent:
            raise LogError(f"commit {c.id[:8]} follows an unknown commit {c.parent[:8]}")
        ids = [ch.id for ch in self.pending]
        if c.last not in ids or ids.index(c.last) + 1 < c.count:
            raise LogError(f"commit {c.id[:8]} names {c.count} changes ending at {c.last[:8]}, which aren't open")
        end = ids.index(c.last) + 1
        changes, self.pending = self.pending[end - c.count:end], self.pending[:end - c.count] + self.pending[end:]
        log_off = self.pending_at[end - c.count]
        self.pending_at = self.pending_at[:end - c.count] + self.pending_at[end:]
        self.commit_count += 1
        self._block_commits += 1
        self.parent[c.id] = c.parent
        self.depth[c.id] = self.depth[c.parent] + 1
        mine = len(self.rows) + 1   # the rows after the commit's own are its derived rows
        self.rows.append({"t": "commit", "id": c.id, "ordinal": self.commit_count, "parent": c.parent,
                          "depth": self.depth[c.id], "author": c.author, "at": c.at, "message": c.message,
                          "count": c.count, "last": c.last, "info": c.info or None, "log_off": log_off})
        self._position(c.parent)
        self.lineage.add(c.id)
        try:
            self._apply(c, changes)
        except (TraceModelError, ValueError, KeyError) as e:
            if isinstance(e, IndexBuildError | LogError):
                raise
            raise IndexBuildError(f"commit {c.id[:8]} can't be calculated: {type(e).__name__}: {e}") from e
        for row in self.rows[mine:]:
            row["ord"] = self.commit_count
        self.cursor = c.id
        self.last_commit = c.id

    def _position(self, parent: str) -> None:
        """Make the lineage and the definition those of `parent`: nothing to do when it is the last commit made; on
        another branch, walk its ancestry and replay the definition ops along it."""
        if parent == self.cursor:
            return
        chain, c = [], parent
        while c != ROOT:
            chain.append(c)
            c = self.parent[c]
        self.lineage = set(chain)
        base = self.base
        top = ROOT   # the newest commit of the chain that is on disk: what `base` answers for
        if base is not None:
            top = next((c for c in chain if c in base.parents), ROOT)
            chain = chain[:chain.index(top)] if top != ROOT else chain
            base.set_lineage(top)
            for v in (self.entered, self.calc, self.runs):
                v.reset()
            self._base_readers.clear()
            self._base_run_readers.clear()
            self.cur = _Def.build(self._formulas, *base.definition())
        else:
            self.cur = _Def(self._formulas)
        for c in reversed(chain):
            if self.def_ops.get(c):
                with self.cur.model.transaction():   # a commit's ops apply together, as in `_apply`
                    for op in self.def_ops[c]:
                        self._definition_op(op, c)
        self.cursor = parent

    def _definition_op(self, op: Op, commit: str) -> None:
        """Apply a definition op to the current definition. An item formula the guard refuses is left off the item and
        the reason is kept: that item's cells are then errors, with the guard's message (see `_refused_errors`)."""
        d = self.cur
        if op.kind in ("item.add", "item.update") and op.new.get("formula") is not None:
            try:
                ops._item_formula(op.new)
            except errors.TraceModelError as e:
                d.refused[op.key] = f"{type(e).__name__}: {e}"
                op = Op(op.kind, op.key, op.old, {k: v for k, v in op.new.items() if k not in ("formula", "env")})
            else:
                d.refused.pop(op.key, None)
        elif op.kind == "item.remove" or (op.kind == "item.update" and op.new.get("formula") is None):
            d.refused.pop(op.key, None)
        try:
            ops.apply(d.model, op)
        except errors.TraceModelError as e:
            raise IndexBuildError(f"commit {commit[:8]}: {op!r} does not replay: {e}") from e
        d.changed()

    def _key(self, op: Op) -> Key:
        item = self.cur.model.items[op.key["item"]]
        return item.name, tuple(str(op.key["coords"][x]) for x in item.dims)

    def _apply(self, c: Commit, changes: list[Change]) -> None:
        d = self.cur
        d.model.seed(replace=True)   # what the last calculation seeded is not part of the definition
        if self.base is not None:   # one question for the cells the commit enters, not one each
            self.entered.latest_many(self._entered_keys(changes), self.lineage)
        changed: dict[Key, None] = {}
        had_formula: dict[Key, bool] = {}
        cells: dict[Key, dict[str, Any]] = {}
        def_rows: list[dict[str, Any]] = []
        def_ops: list[Op] = []
        # the commit's definition ops apply together, as `Repo` replays them: a formula may read an item added after it
        grouped = d.model.transaction() if any(c.op.kind not in ("value.set", "value.clear") for c in changes) else nullcontext()
        with grouped:
            self._apply_changes(c, changes, changed, had_formula, cells, def_rows, def_ops)
        if def_ops:
            self.def_ops[c.id] = def_ops
        self.rows.extend(def_rows)
        self.rows.extend(cells.values())
        self._calculate(c, changed, had_formula, def_ops)

    def _apply_changes(self, c: Commit, changes: list[Change], changed: dict[Key, None], had_formula: dict[Key, bool],
                       cells: dict[Key, dict[str, Any]], def_rows: list[dict[str, Any]], def_ops: list[Op]) -> None:
        """Enter the commit's values as rows and apply its definition ops to the current definition."""
        for change in changes:
            op = change.op
            if op.kind in ("value.set", "value.clear"):
                key = self._key(op)
                if key not in had_formula:
                    before = self.entered.latest(key, self.lineage)
                    had_formula[key] = before is not None and before is not _CLEARED and before[0] == "f"
                if op.kind == "value.clear":
                    self.entered.put(key, c.id, _CLEARED)
                    row = {"value": None, "source": None, "cleared": True}
                elif "formula" in op.new:
                    value = {k: v for k, v in op.new.items() if k != "source"}
                    self.entered.put(key, c.id, ("f", value))
                    row = {"value": value, "source": op.new.get("source"), "cleared": False}
                else:
                    self.entered.put(key, c.id, ("v", op.new["value"]))
                    row = {"value": op.new["value"], "source": op.new.get("source"), "cleared": False}
                changed[key] = None
                cells[key] = {"t": "cell", "item": key[0], "key": calc.ckey(key[1]), **row, "commit": c.id}
            else:
                self._definition_op(op, c.id)
                def_ops.append(op)
                kind = _DEFINITION_KIND[op.kind.split(".")[0]]
                shown = op.new if op.new is not None else op.old
                refused = self.cur.refused.get(op.key) if kind == "item" and op.new is not None else None
                def_rows.append({"t": "definition", "kind": kind, "name": op.key, "definition": shown, "commit": c.id,
                                 "removed": op.new is None, "error": refused, "n": len(def_rows)})

    def _calculate(self, c: Commit, changed: dict[Key, None], had_formula: dict[Key, bool], def_ops: list[Op]) -> None:
        """Calculate what the commit's values and definition changes reach, and write the rows."""
        d = self.cur
        own = {k for k in changed if had_formula[k] or self._formula_now(k)}
        cell_pass = any(op.kind not in ("check.set", "check.remove") for op in def_ops)
        todo = [k for k in changed if d.valid(k)]   # a cell entered and then dropped in this commit is not calculated
        refused = self._refused_cells() if cell_pass else set()
        if cell_pass:
            live = self._live_formula_cells()
            self._vanish(live | refused, c.id, def_ops)
            todo = list(dict.fromkeys([*todo, *sorted(live)]))
            own |= live
        try:
            if todo:
                for w in calc.recalculate(self.state, c.id, todo, own):
                    self._store(w, c.id)
            self._refused_errors(refused | {k for k in changed if k[0] in d.refused}, c.id)
            if def_ops:
                self._check_pass(c.id)
        except errors.DefinitionError as e:
            raise IndexBuildError(f"commit {c.id[:8]}: {e}") from e

    def _entered_keys(self, changes: list[Change]) -> list[Key]:
        """The cells the value ops of a commit name that the definition (as it stands) has."""
        out = []
        for ch in changes:
            key = ch.op.key
            if ch.op.kind in ("value.set", "value.clear") and isinstance(key, dict):
                item = self.cur.model.items.get(key.get("item"))
                coords = key.get("coords")
                if item is not None and isinstance(coords, dict) and all(x in coords for x in item.dims):
                    out.append((item.name, tuple(str(coords[x]) for x in item.dims)))
        return out

    def _formula_now(self, k: Key) -> bool:
        got = self.entered.latest(k, self.lineage)
        return got is not None and got is not _CLEARED and got[0] == "f"

    # -- what is calculated ------------------------------------------------------------
    def _live_formula_cells(self) -> set[Key]:
        """Every cell the definition and the entered values say a formula calculates."""
        d = self.cur
        out: set[Key] = set()
        for name, item in d.model.items.items():
            if item.formula is None:
                continue
            labels = [d.model.dimensions[x].coords for x in item.dims]
            total = 1
            for x in labels:
                total *= len(x)
            if total > MAX_CALC_CELLS:
                raise IndexBuildError(f"{name} has {total:,} cells to calculate, over the limit of {MAX_CALC_CELLS:,}")
            out.update((name, tuple(str(x) for x in combo)) for combo in itertools.product(*labels))
        candidates = [*self.entered.d, *(self.base.formula_keys() if self.base is not None else ())]
        for k, got in self.entered.latest_many(candidates, self.lineage).items():
            if got is not _CLEARED and got[0] == "f" and d.valid(k):
                out.add(k)
        return out

    def _refused_cells(self) -> set[Key]:
        """The cells of items whose formula the guard refused."""
        d = self.cur
        out: set[Key] = set()
        for name in d.refused:
            item = d.model.items.get(name)
            if item is not None:
                out.update((name, tuple(str(x) for x in combo))
                           for combo in itertools.product(*(d.model.dimensions[x].coords for x in item.dims)))
        return out

    def _refused_errors(self, keys: Iterable[Key], commit: str) -> None:
        """A cell of an item whose formula was refused is an error, unless a value was entered over it."""
        for k in sorted(keys):
            why = self.cur.refused.get(k[0])
            got = self.entered.latest(k, self.lineage)
            if why is None or (got is not None and got is not _CLEARED):
                continue
            if self.calc.latest(k, self.lineage) != ("error", why):
                self.calc.put(k, commit, ("error", why))
                self.rows.append({"t": "calc", "item": k[0], "key": calc.ckey(k[1]), "state": "error", "value": None,
                                  "error": why, "commit": commit})

    def _vanish(self, live: set[Key], commit: str, def_ops: list[Op]) -> None:
        """A calculated cell the definition no longer has (its item or coordinate was removed) gets a missing row.
        On disk only the cells of the items this commit's definition ops reach can have gone: those are asked for."""
        candidates = list(self.calc.d)
        if self.base is not None:
            d = self.cur.model
            kind = [(op.kind.split(".")[0], op.key) for op in def_ops]
            items = {k for t, k in kind if t == "item"}
            dims = {k for t, k in kind if t in ("dimension", "coords")}
            items |= {n for n, it in d.items.items() if dims.intersection(it.dims)}
            candidates = list(dict.fromkeys([*candidates, *self.base.calc_candidates(items)]))
        for i in range(0, len(candidates), calc.CHUNK):
            chunk = candidates[i:i + calc.CHUNK]
            for k, got in self.calc.latest_many(chunk, self.lineage).items():
                if got[0] not in ("missing", "entered") and k not in live:
                    self.calc.put(k, commit, ("missing", None))
                    self.rows.append({"t": "calc", "item": k[0], "key": calc.ckey(k[1]), "state": "missing",
                                      "value": None, "error": None, "commit": commit})
                    self.rows.append(self._edge_none("cell", k[0], calc.ckey(k[1]), commit))

    @staticmethod
    def _edge_none(kind: str, item: str, key: str, commit: str) -> dict[str, Any]:
        return {"t": "edge", "src_item": None, "src_key": None, "dst_kind": kind, "dst_item": item, "dst_key": key,
                "commit": commit}

    def _store(self, w: calc.CellWrites | calc.RunWrites, commit: str) -> None:
        """Keep what the calculation returned for a chunk: as rows, and in the state the next chunk reads."""
        if isinstance(w, calc.CellWrites):
            for r in w.rows:
                k = (r["item"], tuple(json.loads(r["ckey"])))
                state, value, err = r["state"], r["value"], r["err"]
                if state == "value" and not _finite(value):
                    state, value, err = "error", None, f"non-finite number {value}"
                self.calc.put(k, commit, (state, err if state == "error" else value))
                self.rows.append({"t": "calc", "item": k[0], "key": r["ckey"], "state": state, "value": value,
                                  "error": err, "commit": commit})
            has = set()
            for e in w.edges:
                dst = (e["dst_item"], tuple(json.loads(e["dst_key"])))
                has.add(dst)
                self.readers.setdefault((e["src_item"], tuple(json.loads(e["src_key"]))), set()).add(dst)
                self.rows.append({"t": "edge", **e, "commit": commit})
            self.rows.extend(self._edge_none("cell", k[0], calc.ckey(k[1]), commit) for k in sorted(w.drop_edges_to - has))
        else:
            for r in w.rows:
                self._run_row(r, commit)
            self._run_edges(w.edges, commit)

    def _run_row(self, r: dict[str, Any], commit: str) -> None:
        cells = json.loads(r["cells"]) if r["cells"] else None
        self.runs.put((r["check_id"], r["run_key"]), commit, (r["passed"], r["why"], r["cells"]))
        self.rows.append({"t": "check_run", "check_id": r["check_id"], "run_key": r["run_key"], "passed": r["passed"],
                          "why": r["why"], "cells": cells, "commit": commit})

    def _run_edges(self, edges: list[dict[str, Any]], commit: str) -> None:
        for e in edges:
            self.run_readers.setdefault((e["src_item"], tuple(json.loads(e["src_key"]))), set()).add(
                (e["dst_item"], e["dst_key"]))
            self.rows.append({"t": "edge", **e, "commit": commit})

    def _check_pass(self, commit: str) -> None:
        """After a definition change: run every check, so a new, changed or removed check has its runs and their
        edges, and a run that no longer exists stops failing."""
        d = self.cur
        runs = [(c.id, at) for c in d.model.checks.values() for at in c.runs()]
        for i in range(0, len(runs), calc.CHUNK):
            _, results, _, reads = calc.compute(self.state, d.cd, set(), runs[i:i + calc.CHUNK], lambda k: False)
            for r in calc.run_writes(self.state, commit, results, reads, fresh=False).rows:
                self._run_row(r, commit)
            edges = calc.run_writes(self.state, commit, results, reads, fresh=True).edges
            self._run_edges(edges, commit)
            fed = {(e["dst_item"], e["dst_key"]) for e in edges}
            self.rows.extend(self._edge_none("check", cid, rk, commit) for cid, rk in sorted(set(results) - fed))
        current = d.run_keys()
        candidates = [*self.runs.d, *(self.base.failing_runs() if self.base is not None else ())]
        for k, got in self.runs.latest_many(candidates, self.lineage).items():
            if not got[0] and k not in current:
                self._run_row({"check_id": k[0], "run_key": k[1], "passed": True, "why": None, "cells": None}, commit)


# == building ==================================================================
def _next_tail(idx: Path, listed: Iterable[str]) -> int:
    numbers = [int(n[5:11]) for n in (*listed, *(p.name for p in idx.iterdir())) if _TAIL.match(n)]
    return max(numbers, default=0) + 1


def _feed_log(builder: IndexBuilder, log: LogFile, start: int) -> int:
    """Feed the log from byte `start` to the end of its settled records, a bounded piece at a time (never inside a
    commit). Returns the offset reached."""
    offset = start
    while True:
        records, end = log.read_from(offset, BUILD_CHUNK_BYTES)
        if records:
            builder.feed(records, offset, consume=True)
        if end == offset:
            return offset
        offset = end


class _Staging:
    """A build's index while it is made: a model directory of its own inside the index directory (`<idx>/.build-XXXX`,
    with its own `index/`, lock and manifest), so the old index keeps answering until the new one is moved in whole.
    Blocks go to its tail, `compact.maybe_compact` seals and merges it as it grows, and the builder reads earlier state
    back from it through `PersistedState`."""

    def __init__(self, idx: Path, config: dict[str, int], timeout: float):
        self.dir, self._alive = make_live_dir(".build-", idx)
        self.timeout, self.seq = timeout, 0
        self.reader: Any = None
        prepare(self.dir)
        name = "tail-000001.ndjson"
        TailWriter(index_dir(self.dir) / name).close()
        write_manifest(self.dir, Manifest(0, "", 0, [], [name], {}, ROOT, ROOT, ROOT, 0, dict(config)))

    def close_reader(self) -> None:
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    def sink(self, rows: list[dict[str, Any]], offset: int, last: str, last_id: str) -> None:
        tail = index_dir(self.dir) / read_manifest(self.dir).tails[-1]
        with TailWriter(tail, self.seq) as w:
            w.append_block(rows, offset, last, last_id)
            self.seq = w.seq

    def open(self) -> Any:
        """Seal and compact the staging tail if it has grown, and open it for the next commits."""
        from . import compact
        from .persisted import PersistedState

        self.close_reader()
        compact.maybe_compact(self.dir, timeout=self.timeout, grace=0.0)
        self.reader = open_reader(self.dir, threads=1)   # (its health, against a log that isn't here, is not asked)
        return PersistedState(self.reader)

    def publish(self, idx: Path, old: Manifest | None) -> tuple[list[str], list[str]]:
        """Move the files the staging manifest lists into the index directory under names no listed file has.
        Returns (segments, tails), in order. Call it with the writer lock held."""
        m = read_manifest(self.dir)
        src = index_dir(self.dir)
        tails, segments = [], []
        n = _next_tail(idx, old.tails if old else ())
        for t in m.tails:
            tails.append(f"tail-{n:06d}.ndjson")
            os.replace(src / t, idx / tails[-1])
            n += 1
        seg_dir = idx / SEGMENTS_DIR
        names = [*(old.segments if old else ()), *(p.name for p in seg_dir.iterdir())]
        n = max((int(x[4:10]) for x in names if _SEGMENT.match(x)), default=0) + 1
        for g in m.segments:
            segments.append(f"seg-{n:06d}.parquet")
            os.replace(src / SEGMENTS_DIR / g, seg_dir / segments[-1])
            n += 1
        return segments, tails

    def discard(self) -> None:
        self.close_reader()
        os.close(self._alive)
        shutil.rmtree(self.dir, ignore_errors=True)


def build_index(model_dir: str | Path, *, config: dict[str, int] | None = None, timeout: float = DEFAULT_TIMEOUT) -> Manifest:
    """Build the model's index from its log, replacing the one that is there.

    The log is read once, a bounded piece at a time, and calculated commit by commit without the lock. A block is
    written for every `BLOCK_COMMITS` commits to a staging index (its tail is compacted as it grows, with the thresholds
    of `config`), and the commits after it read earlier state back from there, so memory is a block's and a commit's,
    not the log's or the model's. Then the writer lock (`<model dir>/lock`) is taken to read whatever was appended
    meanwhile, move the staged files in, write the manifest and remove what the new manifest does not list. Raises
    LogError for a log that does not verify and IndexBuildError for one that does not replay."""
    model_dir = Path(model_dir)
    idx = prepare(model_dir)
    try:
        old = read_manifest(model_dir)
    except (IndexNotBuilt, ManifestError):
        old = None   # no index, or one that can't be trusted to say what it lists: only index-shaped files are removed
    config = {**DEFAULT_CONFIG, **(config or (old.config if old else {}))}
    log = LogFile(model_dir / "log.ndjson", model_dir / "lock", timeout)
    stage = _Staging(idx, config, timeout)
    try:
        builder = IndexBuilder(stage.sink)
        builder.rebase = stage.open
        end = _feed_log(builder, log, 0)
        with log.lock():   # what a writer appended while we calculated is calculated now, then the index is published
            end2 = _feed_log(builder, log, end)
            builder.rebase = None   # nothing follows: the last block is written and left as the tail
            builder.flush()
            if builder.last_id and builder.offset != end2:
                raise IndexBuildError(f"the log ends at {end2} but its records add up to {builder.offset}")
            stage.close_reader()
            segments, tails = stage.publish(idx, old)
            # a log with no records (just its header) has no block and no marker to say where it ends: the
            # index covers nothing, offset 0, and is Current while the log has no records past that
            manifest = Manifest(end2 if builder.last_id else 0, builder.last_commit, stage.seq, segments, tails,
                                {k: v for k, v in builder.heads.items() if v != ROOT}, builder.last["change"],
                                builder.last["ref"], builder.last["review"], builder.commit_count, config,
                                last_id=builder.last_id)
            write_manifest(model_dir, manifest)
            delete_unlisted(model_dir, manifest)
    finally:
        stage.discard()
    return manifest


__all__ = [
    "COLUMNS", "DEFAULT_CONFIG", "ENGINE", "FORMAT", "TABLES", "Health", "HealthReport", "IndexBehind", "IndexBuildError",
    "IndexBuilder", "IndexNotBuilt", "IndexProblem", "IndexReader", "IndexStale", "Manifest", "ManifestError", "ManifestTooNew",
    "TailBlock", "TailScan", "TailWriter", "build_index", "check_health", "connect", "delete_unlisted", "index_dir", "load_tail_rows",
    "manifest_paths", "open_reader", "prepare", "read_manifest", "rebuild_command", "scan_tails", "validate_names", "write_manifest",
]
