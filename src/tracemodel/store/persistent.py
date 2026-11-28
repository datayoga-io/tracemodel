"""The persistent store: models kept in one file on disk, with calculated values kept beside the entered ones (built on SQLite).

A file holds any number of models. SQLite runs in WAL mode: any number of readers (in any process) never wait for the
writer, and a writer appends while they read, so no buffer file stands beside the data. Each model is stored as its parts:

    model(name, title, position, calc_commit, def_version, cell_count)
                                    one row per model; `calc_commit` is the commit its calculated values and failing
                                    checks are current as of
    dimension / item / check_def    the definition, one row per part (`def` is JSON text)
    commit_info(model, commit_id, message, at)
                                    the commits, oldest first
    cell(model, item, ckey, coords, value, commit_id)
                                    the current entered value of each cell, one row each. `coords` is the cell's labels
                                    as a JSON object ({dimension: label}, stored as JSONB), `ckey` the same labels as a
                                    JSON list in the item's dimension order, which is the key and the paging order.
                                    A missing cell has no row; a cell entered as nil has a row whose value is NULL; a
                                    cell formula is a JSON object ({"formula": ...}).
    version(model, item, ckey, commit_id, coords, value, source)
                                    every value ever entered, append-only: a cell's history. Reading current values
                                    never touches it.
    calc(model, item, ckey, coords, state, value, err, commit_id)
                                    the current calculated value of a formula cell. `state` is value, nil, error,
                                    missing or entered (a tombstone: the cell has no calculated value now).
    edge(model, src_*, dst_*)       which cell or check run reads which cell: the dependency graph
    check_run(model, check_id, run_key, passed, why, cells, commit_id)
                                    a check run's current result

Dimensions are indexed (an expression index on `json_extract(coords, '$."<dimension>"')`, led by the model and item), so
asking for the cells where a dimension has some labels is a seek, and a page of an item is a key range.

Writing works like Excel. A write adds a commit, finds the cells that read the changed ones through `edge`, calculates
only those (from the stored values of what they read, never replaying commits), and stores their new values and the
affected checks under the new commit, all in one transaction that also sets `calc_commit`. Loading a model is the same
write run as a large batch onto an empty model. Reading never calculates.

The log. With `keep_log` (the default) every write is also appended, first, to a JSONL log beside the file
(`<file>.log`): the record that lets the file be dropped and rebuilt (`PersistentStore.rebuild`), for a new schema or a
new storage format, and that repairs the file after a crash between the two. A write is a group of lines (a head, its
rows in chunks, an end marker); a group without an end marker was cut short and is dropped. Without `keep_log` the
file is the only record. The setting is made when the store is created; it can be turned off later, never back on.

Needs SQLite 3.45 or newer for JSONB (older SQLite stores the coordinates as JSON text instead).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tracemodel as tm

from .. import dates
from ..values import NIL
from . import NotCalculated, Store, UnknownModel, calc, fastjson

FORMAT = "tracemodel/2"                  # the definition's format
FILE_FORMAT = "tracemodel-store/1"      # the file's schema
LOG_FORMAT = "tracemodel-store-log/1"
MAX_CALC_CELLS = 5_000_000   # a calculated item over more combinations than this is refused: an untracked cell would leave its readers wrong
CHUNK = calc.CHUNK
LOG_CHUNK = 1000             # rows to a log line
BATCH = 5000                 # rows to an insert
BUSY_MS = 30_000             # how long a writer waits for another before it gives up
HINT_SHARE = 0.2             # a filter that keeps at most this share of a dimension's labels is read through that dimension's index

_JSONB = sqlite3.sqlite_version_info >= (3, 45, 0)
_COORDS_IN = "jsonb(?)" if _JSONB else "?"
_FORMULA = "coalesce(json_type(value), '') = 'object'"   # a cell formula (as stored)

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS model(name TEXT PRIMARY KEY, title TEXT, position INT, calc_commit INT, def_version INT, cell_count INT NOT NULL DEFAULT 0) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dimension(model TEXT, position INT, name TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS item(model TEXT, position INT, name TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS check_def(model TEXT, position INT, id TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS commit_info(model TEXT, commit_id INT, message TEXT, at TEXT, PRIMARY KEY (model, commit_id)) WITHOUT ROWID",
    # cell and calc are rowid tables: a dimension index then holds the 8-byte id, not the whole key (the key is 15 labels long in a
    # wide model: 13 indexes took 1.7 KB of a 3.2 KB cell). Reading by key goes through the unique index, as paging does.
    ("CREATE TABLE IF NOT EXISTS cell(id INTEGER PRIMARY KEY, model TEXT, item TEXT, ckey TEXT, coords BLOB, value TEXT, commit_id INT, "
     "UNIQUE (model, item, ckey))"),
    ("CREATE TABLE IF NOT EXISTS version(model TEXT, item TEXT, ckey TEXT, commit_id INT, coords BLOB, value TEXT, source TEXT, "
     "PRIMARY KEY (model, item, ckey, commit_id)) WITHOUT ROWID"),
    ("CREATE TABLE IF NOT EXISTS calc(id INTEGER PRIMARY KEY, model TEXT, item TEXT, ckey TEXT, coords BLOB, state TEXT, value TEXT, "
     "err TEXT, commit_id INT, UNIQUE (model, item, ckey))"),
    ("CREATE TABLE IF NOT EXISTS edge(model TEXT, src_item TEXT, src_key TEXT, dst_kind TEXT, dst_item TEXT, dst_key TEXT, "
     "PRIMARY KEY (model, src_item, src_key, dst_kind, dst_item, dst_key)) WITHOUT ROWID"),
    "CREATE INDEX IF NOT EXISTS edge_dst ON edge(model, dst_kind, dst_item, dst_key)",
    ("CREATE TABLE IF NOT EXISTS check_run(model TEXT, check_id TEXT, run_key TEXT, passed INT, why TEXT, cells TEXT, commit_id INT, "
     "PRIMARY KEY (model, check_id, run_key)) WITHOUT ROWID"),
)
TABLES = {"meta", "model", "dimension", "item", "check_def", "commit_info", "cell", "version", "calc", "edge", "check_run"}
PER_MODEL = ("dimension", "item", "check_def", "cell", "version", "commit_info", "calc", "edge", "check_run")

Key = calc.Key
ckey = calc.ckey

_LOCKS: dict[str, threading.RLock] = {}
_DIM_OK = re.compile(r"""[^"'\\\x00-\x1f]+\Z""")   # a dimension name that can sit in a quoted JSON path


class LogProblem(tm.TraceModelError):
    """The log and the store file do not agree in a way the store cannot repair."""


def _private(path: Path) -> None:
    """Make the store file now, readable by its owner only: SQLite makes its -wal and -shm files with the same mode."""
    if not path.exists():
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))


def _lock_for(path: Path) -> threading.RLock:
    """One lock per file, so two stores on the same file in a process write one at a time."""
    return _LOCKS.setdefault(str(path.resolve()), threading.RLock())


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(v: Any) -> str | None:
    """A value as stored: JSON text, or None (SQL NULL) for nil."""
    return None if v is None else fastjson.dumps(v)


def _path(dim: str) -> str:
    if not _DIM_OK.match(dim):
        raise ValueError(f"dimension name {dim!r} cannot be used in a query (it holds a quote, a backslash or a control character)")
    return f'$."{dim}"'


def _index_name(table: str, dim: str) -> str:
    return f"{table}_by_{hashlib.sha1(dim.encode()).hexdigest()[:12]}"


# == the log ==================================================================================================
class _Log:
    """The JSONL log beside a store: a header line, then groups of lines (head, rows..., end), each line one JSON object."""

    def __init__(self, path: Path):
        self.path = path
        self._start: int | None = None
        self._f: Any = None

    HEADER = (fastjson.dumps({"format": LOG_FORMAT}) + "\n").encode()

    def create(self) -> int:
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if self.path.read_bytes() == self.HEADER:   # a first open that stopped before it finished
                return len(self.HEADER)
            raise LogProblem(f"{self.path.name} exists, but the store file beside it is new: move the log away or restore the file") from None
        with os.fdopen(fd, "wb") as f:
            f.write(self.HEADER)
            f.flush()
            os.fsync(f.fileno())
        return len(self.HEADER)

    def size(self) -> int:
        return self.path.stat().st_size

    def begin(self) -> int:
        self._f = open(self.path, "ab")   # noqa: SIM115 - closed by commit() or rollback()
        self._start = self._f.tell()
        return self._start

    def write(self, obj: Mapping[str, Any]) -> None:
        self._f.write((fastjson.dumps(obj) + "\n").encode())

    def commit(self) -> int:
        self._f.flush()
        os.fsync(self._f.fileno())
        end = self._f.tell()
        self._f.close()
        self._f = None
        return end   # `_start` stays until `release()`: a rollback after this (the file's commit failed) cuts the group again

    def release(self) -> None:
        """The file's commit succeeded: the group is the record now, and a later rollback must not cut it."""
        self._start = None

    def rollback(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None
        if self._start is not None and self.path.exists():
            os.truncate(self.path, self._start)
        self._start = None

    def scan(self, start: int) -> int:
        """The end of the last complete group at or after `start`: what follows it was cut short (a crash leaves a torn tail, never a
        bad line with more written after it). Raises LogProblem on a line that is not JSON and is followed by anything else: that is
        damage, and cutting the log there would destroy the groups after it."""
        end = start
        open_group = False
        with open(self.path, "rb") as f:
            f.seek(start)
            while True:
                line = f.readline()
                if not line or not line.endswith(b"\n"):
                    break
                try:
                    obj = fastjson.loads(line)
                except json.JSONDecodeError:
                    if f.readline():
                        raise LogProblem(f"{self.path}: a line at byte {f.tell() - len(line)} is not JSON and more follows it") from None
                    break   # a cut-short last line is the same as no line
                op = obj.get("op")
                if op in ("import", "append"):
                    open_group = True
                elif op == "end" and open_group:
                    open_group = False
                    end = f.tell()
        return end

    def truncate(self, to: int) -> None:
        if self.path.stat().st_size > to:
            os.truncate(self.path, to)

    def groups(self, start: int, end: int) -> Iterator[tuple[dict[str, Any], Iterator[dict[str, Any]], dict[str, int]]]:
        """Each complete group from `start` to `end`: (head, its rows lazily, a dict that gets `end` once they are read).
        The rows of one group must be read before the next group is asked for."""
        with open(self.path, "rb") as f:
            f.seek(start)
            while f.tell() < end:
                head = fastjson.loads(f.readline())
                done: dict[str, int] = {}

                def rows(f: Any = f, done: dict[str, int] = done) -> Iterator[dict[str, Any]]:
                    while True:
                        obj = fastjson.loads(f.readline())
                        if obj["op"] == "end":
                            done["end"] = f.tell()
                            return
                        yield from obj["rows"]

                it = rows()
                yield head, it, done
                for _ in it:   # a consumer that stopped early
                    pass


# == the store ================================================================================================
class PersistentStore(Store):
    """A file of models. Opened read-only unless `write=True`, which makes the file if it is missing.

    `keep_log` (a new file: True by default) keeps the JSONL log beside the file; see the module's text.
    `index_dimensions` names the dimensions that get an index (default: every dimension of every model imported)."""

    def __init__(self, path: str | Path, *, write: bool = False, keep_log: bool | None = None,
                 index_dimensions: Collection[str] | None = None):
        self.path = Path(path)
        self.log_path = self.path.with_name(self.path.name + ".log")
        if not write and not self.path.is_file():
            raise FileNotFoundError(f"no store file at {self.path}")
        self._setup(index_dimensions)
        if write:
            _private(self.path)
            self.con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=BUSY_MS / 1000)
            self._init_writer(keep_log)
        else:
            self._check_file()
            with self._read() as cur:
                self.keep_log = self._meta(cur, "keep_log") == "1"

    # -- opening --
    def _check_file(self) -> None:
        try:
            with self._read() as cur:
                tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
                if not TABLES <= tables or self._meta(cur, "format") != FILE_FORMAT:
                    raise ValueError(f"{self.path.name} is not a tracemodel store (missing {', '.join(sorted(TABLES - tables)) or 'its format mark'})")
        except sqlite3.DatabaseError as e:
            raise ValueError(f"{self.path.name} is not a tracemodel store: {e}") from None

    def _setup(self, index_dimensions: Collection[str] | None) -> None:
        """The attributes a store has before it is opened, for `__init__` and for the store `rebuild` makes."""
        self._lock = _lock_for(self.path)
        self._defs: dict[str, calc.Definition] = {}
        self._index_dimensions = None if index_dimensions is None else set(index_dimensions)
        self._log: _Log | None = None
        self.con: sqlite3.Connection | None = None
        self.keep_log = True
        self._label_counts: dict[tuple[str, int], dict[str, int]] = {}   # (model, definition version) -> labels per dimension

    def _enter_wal(self) -> None:
        """Switch the file to WAL. SQLite does not wait for a lock for this one, so another process doing its first open at the
        same moment makes it fail at once: try again until the busy time is up."""
        deadline = time.monotonic() + BUSY_MS / 1000
        while True:
            try:
                self.con.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or time.monotonic() > deadline:
                    raise
                time.sleep(0.01)

    def _init_writer(self, keep_log: bool | None) -> None:
        """Open for writing: make the schema if the file is new, and bring the file and its log together. All of it under the writer
        lock, so that two processes making the same new store at once do not see each other half done."""
        c = self.con
        assert c is not None
        self._enter_wal()
        c.execute("PRAGMA synchronous = FULL")
        c.execute("BEGIN IMMEDIATE")
        try:
            existing = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            if existing and not TABLES <= existing:
                raise ValueError(f"{self.path.name} is not a tracemodel store (missing {', '.join(sorted(TABLES - existing))})")
            for sql in SCHEMA:
                c.execute(sql)
            fresh = c.execute("SELECT 1 FROM meta WHERE key = 'format'").fetchone() is None
            if not fresh and self._meta(c, "format") != FILE_FORMAT:
                raise ValueError(f"{self.path.name} is not a tracemodel store")
            stored = self._meta(c, "keep_log")
            if keep_log is None:
                keep = True if stored is None else stored == "1"
            else:
                keep = bool(keep_log)
                if stored == "0" and keep:
                    raise ValueError(f"{self.path.name} was made without a log (or its log was turned off), so a log could not hold its history; "
                                     "make a new store with keep_log=True")
            self.keep_log = keep
            if fresh:
                self._set_meta(c, "format", FILE_FORMAT)
                self._set_meta(c, "log_offset", "0")
                self._set_meta(c, "log_tx", "0")
                if keep:
                    self._set_meta(c, "log_offset", str(_Log(self.log_path).create()))
            self._set_meta(c, "keep_log", "1" if keep else "0")
            if keep:
                if not self.log_path.is_file():
                    raise LogProblem(f"{self.log_path.name} is missing: the store was made with a log")
                self._log = _Log(self.log_path)
                self._sync_log()
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    @staticmethod
    def _meta(cur: Any, key: str) -> str | None:
        row = cur.execute("SELECT value FROM meta WHERE key = ?", [key]).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _set_meta(cur: Any, key: str, value: str) -> None:
        cur.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", [key, value])

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """A read-only connection for one read: it sees what is committed, never waits for the writer, and every statement of the
        read sees the same commit (one read transaction, so a write in between cannot show half of itself)."""
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=BUSY_MS / 1000, isolation_level=None)
        try:
            con.execute("PRAGMA query_only = ON")
            con.execute("BEGIN")
            yield con
        finally:
            con.close()

    def close(self) -> None:
        if self.con is not None:
            self.con.close()
            self.con = None

    # == the log and the file agree ==
    def _sync_log(self) -> None:
        """Inside a write transaction: apply the groups the log holds past what the file has applied (a writer that stopped between the
        two), and drop a group cut short. Raises if the file is ahead of the log."""
        if self._log is None:
            return
        c = self.con
        applied = int(self._meta(c, "log_offset") or 0)
        size = self._log.size()
        if applied > size:
            raise LogProblem(f"{self.log_path.name} is {size} bytes, shorter than the {applied} the store has applied: the log was cut or replaced")
        if size == applied:
            return
        end = self._log.scan(applied)
        self._log.truncate(end)
        self._replay(applied, end)

    def _replay(self, start: int, end: int) -> None:
        """Apply the complete groups of the log between two offsets, inside the open transaction."""
        assert self._log is not None
        for head, rows, done in self._log.groups(start, end):
            name = head["model"]
            if head["op"] == "import":
                self._do_import(name, head["definition"], head["title"], head["commits"], rows, head["at"])
            else:
                d = self._definition_in_txn(name)
                self._do_append(name, d, ({self._key_of(d, r): r for r in batch} for batch in _batches(rows, BATCH)),
                                head["message"], head["at"])
            self._set_meta(self.con, "log_offset", str(done["end"]))
            self._set_meta(self.con, "log_tx", str(max(int(self._meta(self.con, "log_tx") or 0), head["tx"])))

    @classmethod
    def rebuild(cls, path: str | Path, *, index_dimensions: Collection[str] | None = None) -> PersistentStore:
        """Replace the store file with one made from its log, and return the store (opened for writing). The log is the record, so
        this is how a new schema or format is adopted: change the code, then rebuild. The old file is kept, with its -wal, as
        `<file>.before-rebuild` (or `.before-rebuild.1` and so on if that is taken). Other writers wait while it runs; close them first."""
        path = Path(path)
        log_path = path.with_name(path.name + ".log")
        if not log_path.is_file():
            raise LogProblem(f"{log_path.name} is missing: nothing to rebuild from")
        log = _Log(log_path)
        # No other writer while the file is replaced: hold the live file's writer lock until the new one is in place.
        live = None
        if path.exists():
            live = sqlite3.connect(path, isolation_level=None, timeout=BUSY_MS / 1000)
            live.execute("BEGIN IMMEDIATE")
        try:
            return cls._rebuild_locked(path, log_path, log, index_dimensions)
        finally:
            if live is not None:
                live.close()

    @classmethod
    def _rebuild_locked(cls, path: Path, log_path: Path, log: _Log, index_dimensions: Collection[str] | None) -> PersistentStore:
        end = log.scan(len(_Log.HEADER))
        tmp = path.with_name(path.name + ".rebuilding")
        for suffix in ("", "-wal", "-shm"):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
        fresh = cls.__new__(cls)
        fresh.path, fresh.log_path = tmp, log_path
        fresh._setup(index_dimensions)
        fresh._log = _Log(log_path)
        _private(tmp)
        fresh.con = sqlite3.connect(tmp, isolation_level=None, check_same_thread=False, timeout=BUSY_MS / 1000)
        c = fresh.con
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("PRAGMA synchronous = OFF")   # a rebuild is thrown away if it fails
        for sql in SCHEMA:
            c.execute(sql)
        c.execute("BEGIN IMMEDIATE")
        try:
            first = len(_Log.HEADER)
            for k, v in (("format", FILE_FORMAT), ("keep_log", "1"), ("log_offset", str(first)), ("log_tx", "0")):
                fresh._set_meta(c, k, v)
            fresh._replay(first, end)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            c.close()
            for suffix in ("", "-wal", "-shm"):   # a failed rebuild leaves nothing behind
                Path(str(tmp) + suffix).unlink(missing_ok=True)
            raise
        c.execute("PRAGMA synchronous = FULL")
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()
        if path.exists():
            # the old file is kept whole (its -wal holds committed data a checkpoint has not moved), under a name not taken before
            backup = path.with_name(path.name + ".before-rebuild")
            n = 0
            while backup.exists():
                n += 1
                backup = path.with_name(f"{path.name}.before-rebuild.{n}")
            for suffix in ("", "-wal", "-shm"):
                if Path(str(path) + suffix).exists():
                    os.replace(str(path) + suffix, str(backup) + suffix)
        os.replace(tmp, path)
        for suffix in ("-wal", "-shm"):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
        return cls(path, write=True, index_dimensions=index_dimensions)

    # == the definition, without values ==
    def _definition(self, name: str) -> calc.Definition:
        """The model's definition as a `Model` with no values, kept for this store. Raises `UnknownModel`."""
        with self._read() as cur:
            row = cur.execute("SELECT def_version FROM model WHERE name = ?", [name]).fetchone()
            if row is None:
                raise UnknownModel(name)
            got = self._defs.get(name)
            if got is None or got.version != row[0]:   # another connection may have replaced the model since
                got = self._defs[name] = self._make_definition(self._definition_data(cur, name), row[0])
            return got

    @staticmethod
    def _make_definition(data: dict[str, Any], version: int) -> calc.Definition:
        return calc.Definition(tm.Model.from_dict(data), {i["name"]: list(i["dims"]) for i in data["items"]}, version, {})

    def _definition_in_txn(self, name: str) -> calc.Definition:
        """The same, as the open write transaction sees it (a model imported earlier in it is there)."""
        row = self.con.execute("SELECT def_version FROM model WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        got = self._defs.get(name)
        if got is None or got.version != row[0]:
            got = self._defs[name] = self._make_definition(self._definition_data(self.con, name), row[0])
        return got

    # == writing ==
    def _need_write(self) -> sqlite3.Connection:
        if self.con is None:
            raise PermissionError(f"{self.path.name} is open read-only")
        return self.con

    def _next_tx(self) -> int:
        tx = int(self._meta(self.con, "log_tx") or 0) + 1
        self._set_meta(self.con, "log_tx", str(tx))
        return tx

    def import_model(self, name: str, definition: dict[str, Any], values: Iterable[dict[str, Any]], title: str | None = None,
                     commits: list[str] | None = None) -> int:
        """Store a model (`Model.to_dict()` data and `to_jsonl` rows) under `name`, replacing one of that name, and
        calculate it. Returns the number of cells.

        This is a large batch write onto an empty model: the cells go in, then every calculated cell and check is
        worked out in chunks, each from the values it reads, so the model is never held whole.

        `commits` are the messages of its commits, oldest first. A value row may say which one it belongs to
        (`"commit": 1` is the first); a cell entered again in a later commit keeps its earlier values as history."""
        if definition.get("format") != FORMAT:
            raise ValueError(f"not a tracemodel definition (format {definition.get('format')!r}, expected {FORMAT!r})")
        c = self._need_write()
        said = list(commits or [])
        with self._lock:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._sync_log()
                at = _now()
                rows: Iterable[dict[str, Any]] = values
                if self._log is not None:
                    tx = self._next_tx()
                    self._log.begin()
                    self._log.write({"tx": tx, "op": "import", "model": name, "title": title or name, "definition": definition,
                                     "commits": said, "at": at})
                    rows = self._logged(values, tx)
                n = self._do_import(name, definition, title or name, said, rows, at)
                if self._log is not None:
                    self._log.write({"tx": tx, "op": "end", "cells": n})
                    self._set_meta(c, "log_offset", str(self._log.commit()))
                c.execute("COMMIT")
                if self._log is not None:
                    self._log.release()
            except BaseException:
                self._abort(name)
                raise
        return n

    def _abort(self, name: str) -> None:
        try:
            if self.con.in_transaction:
                self.con.execute("ROLLBACK")
        finally:
            self._defs.pop(name, None)
            if self._log is not None:
                self._log.rollback()

    def _logged(self, rows: Iterable[dict[str, Any]], tx: int) -> Iterator[dict[str, Any]]:
        """The rows, written to the log in chunks as they are read."""
        chunk: list[dict[str, Any]] = []
        for r in rows:
            chunk.append(r)
            if len(chunk) >= LOG_CHUNK:
                self._log.write({"tx": tx, "op": "rows", "rows": chunk})
                chunk = []
            yield r
        if chunk:
            self._log.write({"tx": tx, "op": "rows", "rows": chunk})

    def _do_import(self, name: str, definition: dict[str, Any], title: str, said: list[str], rows: Iterable[dict[str, Any]], at: str) -> int:
        c = self.con
        kept = c.execute("SELECT position, def_version FROM model WHERE name = ?", [name]).fetchall()   # a re-import keeps its place
        for t in PER_MODEL:
            c.execute(f"DELETE FROM {t} WHERE model = ?", [name])
        c.execute("DELETE FROM model WHERE name = ?", [name])
        self._defs.pop(name, None)
        position = kept[0][0] if kept else c.execute("SELECT coalesce(max(position), 0) + 1 FROM model").fetchone()[0]
        version = int(self._meta(c, "def_seq") or 0) + 1   # never reused, even by a model dropped and made again
        self._set_meta(c, "def_seq", str(version))
        c.execute("INSERT INTO model VALUES (?, ?, ?, NULL, ?, 0)", [name, title, position, version])
        for table, key, parts in (("dimension", "name", definition["dimensions"]), ("item", "name", definition["items"]),
                                  ("check_def", "id", definition["checks"])):
            c.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?)", [(name, i, p[key], fastjson.dumps(p)) for i, p in enumerate(parts)])
        dims = {i["name"]: list(i["dims"]) for i in definition["items"]}
        n = self._cells(name, dims, rows, commit=None)
        latest = c.execute("SELECT coalesce(max(commit_id), 1) FROM version WHERE model = ?", [name]).fetchone()[0]
        latest = max(latest, len(said))
        c.executemany("INSERT INTO commit_info VALUES (?, ?, ?, ?)", [(name, i, said[i - 1] if i <= len(said) else "", at) for i in range(1, latest + 1)])
        # the current value of each cell is its latest version
        made = c.execute("INSERT INTO cell(model, item, ckey, coords, value, commit_id) SELECT model, item, ckey, coords, value, commit_id FROM version v WHERE model = ? AND commit_id = "
                         "(SELECT max(commit_id) FROM version w WHERE w.model = v.model AND w.item = v.item AND w.ckey = v.ckey)", [name]).rowcount
        c.execute("UPDATE model SET cell_count = ? WHERE name = ?", [made, name])
        d = self._definition_in_txn(name)
        self._load_calculated(name, d, latest)
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [latest, name])
        self._index(definition)
        return n

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` (`to_jsonl` rows) to a stored model, and return its number.

        The writer finds the cells that read the changed ones, down the chain, through the stored dependency graph,
        calculates only those from the stored values of what they read, and stores the new values and the checks
        they reach under the new commit. Nothing is replayed and the model is not loaded. Two rows for one cell in the
        same write: the last one counts. All or nothing."""
        c = self._need_write()
        with self._lock:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._sync_log()
                d = self._definition_in_txn(name)
                at = _now()
                tx = 0
                if self._log is not None:
                    tx = self._next_tx()
                    self._log.begin()
                    self._log.write({"tx": tx, "op": "append", "model": name, "message": message, "at": at})
                commit, n = self._do_append(name, d, self._validated_chunks(d, values, tx), message, at)
                if self._log is not None:
                    self._log.write({"tx": tx, "op": "end", "cells": n})
                    self._set_meta(c, "log_offset", str(self._log.commit()))
                c.execute("COMMIT")
                if self._log is not None:
                    self._log.release()
            except BaseException:
                self._abort(name)
                raise
        return commit

    def _validated_chunks(self, d: calc.Definition, values: Iterable[dict[str, Any]], tx: int) -> Iterator[dict[Key, dict[str, Any]]]:
        """The rows, `BATCH` at a time: checked as `set_value` checks them, and written to the log as they go. Only a batch is held."""
        for batch in _batches(values, BATCH):
            entered = self._validated(d, batch)
            if self._log is not None:
                vals = list(entered.values())
                for i in range(0, len(vals), LOG_CHUNK):
                    self._log.write({"tx": tx, "op": "rows", "rows": vals[i:i + LOG_CHUNK]})
            yield entered

    def _do_append(self, name: str, d: calc.Definition, chunks: Iterable[dict[Key, dict[str, Any]]], message: str, at: str) -> tuple[int, int]:
        """Write a commit from `chunks` of validated rows (one per cell in a chunk; a later chunk's row for a cell wins), then
        recalculate what it reached. Returns (the commit's number, the rows written). A chunk at a time is held."""
        c = self.con
        commit = c.execute("SELECT coalesce(max(commit_id), 0) + 1 FROM commit_info WHERE model = ?", [name]).fetchone()[0]
        c.execute("INSERT INTO commit_info VALUES (?, ?, ?, ?)", [name, commit, message, at])   # the key refuses a taken number
        state = _State(c, name, d)
        state.begin_write()
        n = 0
        for chunk in chunks:
            keys = list(chunk)
            # a cell that holds a formula of its own, before this chunk or now: its edges are rewritten
            known, had_formula = self._known(name, keys)
            state.note(keys, had_formula | {k for k, row in chunk.items() if "formula" in row})
            self._cells(name, d.dims, chunk.values(), commit=commit)
            c.execute("UPDATE model SET cell_count = cell_count + ? WHERE name = ?", [len(chunk) - known, name])   # the cells that are new
            n += len(chunk)
        for w in calc.recalculate(state, commit):
            self._apply(name, d, w)   # stored before the next chunk, which reads it
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [commit, name])
        return commit, n

    @staticmethod
    def _key_of(d: calc.Definition, row: Mapping[str, Any]) -> Key:
        item = row["line_item"]
        return item, tuple(str(row["coords"][x]) for x in d.dims[item])

    def _validated(self, d: calc.Definition, rows: list[dict[str, Any]]) -> dict[Key, dict[str, Any]]:
        """The rows checked as `set_value` checks them (labels, types, dates, formulas), in the form that is stored,
        one per cell: the last of several for the same cell."""
        model, out = d.model, {}
        try:
            for r in rows:
                value = r["formula"] if "formula" in r else r["value"]
                if isinstance(value, dict):   # a formula as stored: {"python": ..., "env": ...}
                    value = tm.model._value_from_data({"formula": value})
                model.set_value(r["line_item"], r["coords"], tm.NIL if value is None else value, r.get("source"))
                key, full = model._key(r["line_item"], r["coords"])
                e = model._entries[key]
                data = e.value.to_data() if isinstance(e.value, tm.formula.FormulaBase) else {"value": None if e.value is NIL else dates.to_json(e.value)}
                out[key] = {"line_item": key[0], "coords": full, "source": e.source, **data}
        finally:
            model.seed(replace=True)   # what set_value recorded was only for checking
        return out

    def _cells(self, name: str, dims: dict[str, list[str]], rows: Iterable[dict[str, Any]], commit: int | None) -> int:
        """Insert version rows (and, for a commit, the cell's current row); `commit` None takes each row's own (`"commit"`, default 1)
        and leaves the current rows to be made from the versions."""
        c = self.con
        n = 0
        versions: list[tuple] = []
        current: list[tuple] = []

        def flush() -> None:
            if versions:
                c.executemany(f"INSERT OR REPLACE INTO version VALUES (?, ?, ?, ?, {_COORDS_IN}, ?, ?)", versions)
                versions.clear()
            if current:
                c.executemany(f"INSERT INTO cell(model, item, ckey, coords, value, commit_id) VALUES (?, ?, ?, {_COORDS_IN}, ?, ?) "
                              "ON CONFLICT(model, item, ckey) DO UPDATE SET coords = excluded.coords, value = excluded.value, "
                              "commit_id = excluded.commit_id", current)
                current.clear()

        for row in rows:
            item = row["line_item"]
            try:
                labels = [str(row["coords"][x]) for x in dims[item]]
            except KeyError as e:
                raise ValueError(f"value for {item!r}: coords {row.get('coords')!r} do not match its dims {dims.get(item)}") from e
            data = {k: v for k, v in row.items() if k not in ("line_item", "coords", "source", "overrides_formula", "commit")}
            value = _json(data if "formula" in data else data["value"])
            k = ckey(labels)
            coords = fastjson.dumps(dict(zip(dims[item], labels, strict=True)))
            cid = commit if commit is not None else row.get("commit", 1)
            versions.append((name, item, k, cid, coords, value, _json(row.get("source"))))
            if commit is not None:
                current.append((name, item, k, coords, value, cid))
            n += 1
            if len(versions) >= BATCH:
                flush()
        flush()
        return n

    def _index(self, definition: Mapping[str, Any]) -> None:
        """An index on each dimension's label, for the entered and for the calculated cells, made once per dimension name; then
        statistics, which the planner needs to use them."""
        c = self.con
        want = {d["name"] for d in definition["dimensions"]}
        if self._index_dimensions is not None:
            want &= self._index_dimensions
        for dim in sorted(want):
            if not _DIM_OK.match(dim):
                continue
            for table in ("cell", "calc"):
                name = _index_name(table, dim)
                if c.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", [name]).fetchone() is None:
                    c.execute(f"CREATE INDEX {name} ON {table}(model, item, json_extract(coords, '{_path(dim)}'))")
        c.execute("PRAGMA analysis_limit = 2000")
        c.execute("ANALYZE")

    # == calculating, as a batch and as a change ==
    def _load_calculated(self, name: str, d: calc.Definition, commit: int) -> None:
        """Calculate a model just loaded: every formula cell and every check run, in chunks. Items go in dependency
        order where that is known, but any order is correct: a chunk calculates what it reads and has not been
        calculated yet."""
        c = self.con
        reader = _State(c, name, d)
        model = d.model
        done: set[str] = set()
        c.execute("DROP TABLE IF EXISTS temp._written")   # cells calculated early as something's input, of the item being worked on
        c.execute("CREATE TEMP TABLE _written(item TEXT, ckey TEXT, PRIMARY KEY (item, ckey)) WITHOUT ROWID")

        def settled(k: Key) -> bool:
            return k[0] in done or c.execute("SELECT 1 FROM _written WHERE item = ? AND ckey = ?", [k[0], ckey(k[1])]).fetchone() is not None

        def has_own(item: str) -> bool:
            return c.execute(f"SELECT 1 FROM cell WHERE model = ? AND item = ? AND {_FORMULA} LIMIT 1", [name, item]).fetchone() is not None

        def is_own(k: Key) -> bool:
            return c.execute(f"SELECT 1 FROM cell WHERE model = ? AND item = ? AND ckey = ? AND {_FORMULA}", [name, k[0], ckey(k[1])]).fetchone() is not None

        def cells_of(item: str) -> Iterable[Key]:
            it = model.items[item]
            if it.formula is not None:
                labels = [model.dimensions[x].coords for x in it.dims]
                total = 1
                for x in labels:
                    total *= len(x)
                if total > MAX_CALC_CELLS:
                    raise ValueError(f"{name}: {item} has {total:,} cells to calculate, over the limit of {MAX_CALC_CELLS:,} "
                                     "(raise tracemodel.store.persistent.MAX_CALC_CELLS): a cell that is not tracked would leave "
                                     "the cells that read it wrong")
                for combo in itertools.product(*labels):
                    yield item, tuple(str(x) for x in combo)
            for (k,) in c.execute(f"SELECT ckey FROM cell WHERE model = ? AND item = ? AND {_FORMULA} ORDER BY ckey", [name, item]):
                yield item, tuple(fastjson.loads(k))

        for item in calc.item_order(model):
            if model.items[item].formula is None and not has_own(item):
                done.add(item)
                continue
            todo = iter(cells_of(item))
            while True:
                batch = list(itertools.islice(todo, CHUNK))
                if not batch:
                    break
                early = {kk for (kk,) in c.execute("SELECT ckey FROM _written WHERE item = ? AND ckey IN (SELECT value FROM json_each(?))",
                                                   [item, fastjson.dumps([ckey(k[1]) for k in batch])])}
                chunk = [k for k in batch if ckey(k[1]) not in early]   # not already calculated as something's input
                if not chunk:
                    continue
                cell_results, _, reads, _ = calc.compute(reader, d, set(chunk), [], lambda k: not settled(k))
                cell_results = {k: v for k, v in cell_results.items() if not settled(k)}   # an input calculated early is written once
                calc.refuse_loops(cell_results, is_own)
                c.executemany("INSERT OR IGNORE INTO _written VALUES (?, ?)", [(k[0], ckey(k[1])) for k in cell_results])
                self._apply(name, d, calc.cell_writes(reader, commit, cell_results, reads, fresh=True, formula_changed=()))
            done.add(item)
            c.execute("DELETE FROM _written WHERE item = ?", [item])

        for check in model.checks.values():
            runs = [(check.id, at) for at in check.runs()]
            for i in range(0, len(runs), CHUNK):
                _, run_results, _, run_reads = calc.compute(reader, d, set(), runs[i:i + CHUNK], lambda k: False)
                self._apply(name, d, calc.run_writes(reader, commit, run_results, run_reads, fresh=True))

    def _known(self, name: str, keys: list[Key]) -> tuple[int, set[Key]]:
        """Of these cells: how many already have a value, and which of those hold a formula of their own (before the write)."""
        known, formulas = 0, set()
        for item, ks in _by_item(keys).items():
            for kk, own in self.con.execute(
                    f"SELECT ckey, {_FORMULA} FROM cell WHERE model = ? AND item = ? AND ckey IN (SELECT value FROM json_each(?))",
                    [name, item, fastjson.dumps([ckey(k[1]) for k in ks])]).fetchall():
                known += 1
                if own:
                    formulas.add((item, tuple(fastjson.loads(kk))))
        return known, formulas

    def _apply(self, name: str, d: calc.Definition, w: calc.CellWrites | calc.RunWrites) -> None:
        """Store what the calculation returned for a chunk."""
        c = self.con
        if isinstance(w, calc.CellWrites):
            c.executemany(
                f"INSERT INTO calc(model, item, ckey, coords, state, value, err, commit_id) VALUES (?, ?, ?, {_COORDS_IN}, ?, ?, ?, ?) "
                "ON CONFLICT(model, item, ckey) DO UPDATE SET coords = excluded.coords, state = excluded.state, value = excluded.value, "
                "err = excluded.err, commit_id = excluded.commit_id",
                [(name, r["item"], r["ckey"], fastjson.dumps(dict(zip(d.dims[r["item"]], fastjson.loads(r["ckey"]), strict=True))),
                  r["state"], _json(r["value"]), r["err"], r["commit_id"]) for r in w.rows])
            if w.drop_edges_to:
                c.executemany("DELETE FROM edge WHERE model = ? AND dst_kind = 'cell' AND dst_item = ? AND dst_key = ?",
                              [(name, k[0], ckey(k[1])) for k in w.drop_edges_to])
        else:
            c.executemany("INSERT OR REPLACE INTO check_run VALUES (?, ?, ?, ?, ?, ?, ?)",
                          [(name, r["check_id"], r["run_key"], int(r["passed"]), r["why"], r["cells"], r["commit_id"]) for r in w.rows])
        c.executemany("INSERT OR IGNORE INTO edge VALUES (?, ?, ?, ?, ?, ?)",
                      [(name, e["src_item"], e["src_key"], e["dst_kind"], e["dst_item"], e["dst_key"]) for e in w.edges])

    # == reading ==
    def models(self) -> list[dict[str, Any]]:
        """The models in the file: name, title and how big each is."""
        with self._read() as cur:
            rows = cur.execute(
                "SELECT m.name, m.title, "
                "(SELECT count(*) FROM dimension d WHERE d.model = m.name), (SELECT count(*) FROM item i WHERE i.model = m.name), "
                "(SELECT count(*) FROM check_def c WHERE c.model = m.name), m.cell_count "
                "FROM model m ORDER BY m.position, m.name").fetchall()
        return [{"name": n, "title": t, "dimensions": d, "items": i, "checks": c, "cells": v} for n, t, d, i, c, v in rows]

    def definition(self, name: str) -> dict[str, Any]:
        with self._read() as cur:
            return self._definition_data(cur, name)

    @staticmethod
    def _definition_data(cur: Any, name: str) -> dict[str, Any]:
        if cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchone() is None:
            raise UnknownModel(name)

        def parts(table: str) -> list[Any]:
            return [fastjson.loads(r[0]) for r in cur.execute(f"SELECT def FROM {table} WHERE model = ? ORDER BY position", [name]).fetchall()]

        return {"format": FORMAT, "dimensions": parts("dimension"), "items": parts("item"), "checks": parts("check_def")}

    @staticmethod
    def _dims(cur: Any, name: str, items: Iterable[str] | None = None) -> dict[str, list[str]]:
        """The dimensions of items (default: all), in order."""
        if items is None:
            rows = cur.execute("SELECT name, def FROM item WHERE model = ?", [name]).fetchall()
        else:
            rows = cur.execute("SELECT name, def FROM item WHERE model = ? AND name IN (SELECT value FROM json_each(?))",
                               [name, fastjson.dumps(list(items))]).fetchall()
        return {n: list(fastjson.loads(d)["dims"]) for n, d in rows}

    def cells(self, name: str, commit: int | None = None) -> list[dict[str, Any]]:
        """The latest value of each cell, as the rows of a values file; or the cells entered in one commit."""
        with self._read() as cur:
            if cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchone() is None:
                raise UnknownModel(name)
            dims = self._dims(cur, name)
            if commit is not None:
                rows = cur.execute("SELECT item, ckey, value, source FROM version WHERE model = ? AND commit_id = ?", [name, commit]).fetchall()
            else:
                rows = cur.execute("SELECT c.item, c.ckey, c.value, v.source FROM cell c JOIN version v "
                                   "ON v.model = c.model AND v.item = c.item AND v.ckey = c.ckey AND v.commit_id = c.commit_id "
                                   "WHERE c.model = ?", [name]).fetchall()
        out = []
        for item, k, value, source in rows:
            v = None if value is None else fastjson.loads(value)
            row = {"line_item": item, "coords": dict(zip(dims[item], fastjson.loads(k), strict=True)), "source": fastjson.loads(source) if source else None}
            out.append(row | (v if isinstance(v, dict) else {"value": v}))
        return out

    def commits(self, name: str) -> list[tuple[int, str]]:
        """The model's commits, oldest first, as (id, message)."""
        with self._read() as cur:
            if cur.execute("SELECT 1 FROM model WHERE name = ?", [name]).fetchone() is None:
                raise UnknownModel(name)
            rows = cur.execute("SELECT commit_id, message FROM commit_info WHERE model = ? ORDER BY commit_id", [name]).fetchall()
        return [(i, m or "") for i, m in rows] or [(1, "")]

    # == asking, without loading the model ==
    @staticmethod
    def _current(cur: Any, name: str) -> None:
        """Refuse a model whose calculated values are not current as of its latest commit."""
        row = cur.execute("SELECT calc_commit, (SELECT max(commit_id) FROM commit_info c WHERE c.model = m.name) "
                          "FROM model m WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        if row[0] is None or (row[1] is not None and row[0] < row[1]):
            raise NotCalculated(f"{name}: calculated values are current as of commit {row[0]}, the latest is {row[1]}")

    def read_cells(self, name: str, items: Iterable[str], *, where: Mapping[str, Iterable[str]] | None = None,
                   after: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, each as `{item, coords, v}` (and `nil` for a cell entered or
        calculated as nil, `err` for a formula that could not be worked out), in the order of (item, ckey).

        `where` keeps the cells whose coordinates have, for each dimension named, one of the labels given (a cell with no such
        dimension is left out; a dimension whose name holds a quote, a backslash or a control character cannot be filtered on: ValueError).
        `after` is `cursor()` of the last cell of the page before, and `limit` the page's size: a
        page is a seek and a read of `limit` cells, whatever the item holds. Only the rows asked for are read."""
        wanted = sorted(set(items))
        start: tuple[str, str] | None = None
        if after is not None:
            try:
                item_, key_ = fastjson.loads(after)
                start = (str(item_), str(key_))
            except (ValueError, TypeError, IndexError, KeyError):
                raise ValueError(f"{after!r} is not a cursor from this store") from None
        with self._read() as cur:
            self._current(cur, name)
            flt, fargs = "", {}
            wanted_where = {dim: [str(x) for x in labels] for dim, labels in (where or {}).items()}
            for i, (dim, labels) in enumerate(wanted_where.items()):
                flt += f" AND json_extract(coords, '{_path(dim)}') IN (SELECT value FROM json_each(:w{i}))"
                fargs[f"w{i}"] = fastjson.dumps(labels)
            hint_cell, hint_calc = self._index_hints(cur, name, wanted_where)
            rows: list[Any] = []
            # One statement per item, with the item a single bound value: that is what lets the planner seek the dimension's
            # index (an item list as a subquery makes it scan the item), and a page is a key range of each item in turn.
            for item in wanted:
                if start and item < start[0]:
                    continue
                left = None if limit is None else limit - len(rows)
                if left is not None and left <= 0:
                    break
                args = {**fargs, "m": name, "i": item, "limit": left}
                page = ""
                if start and item == start[0]:
                    page, args["a_key"] = " AND ckey > :a_key", start[1]
                order = " ORDER BY ckey LIMIT :limit" if left is not None else ""
                # The entered cells and the calculated ones are two statements, merged here: one statement over both with an outer
                # ORDER BY makes the planner read the item in key order instead of seeking the dimension's index.
                entered = cur.execute(
                    f"SELECT item, ckey, json(coords), value, value IS NULL, NULL FROM cell{hint_cell} "
                    f"WHERE model = :m AND item = :i AND NOT {_FORMULA}{flt}{page}{order}", args).fetchall()
                calculated = cur.execute(
                    f"SELECT item, ckey, json(coords), value, state = 'nil', CASE WHEN state = 'error' THEN err END FROM calc c{hint_calc} "
                    "WHERE model = :m AND item = :i AND state NOT IN ('missing', 'entered')"
                    " AND NOT EXISTS (SELECT 1 FROM cell e WHERE e.model = c.model AND e.item = c.item AND e.ckey = c.ckey "
                    f"AND NOT coalesce(json_type(e.value), '') = 'object'){flt}{page}{order}", args).fetchall()
                merged = sorted(entered + calculated, key=lambda r: r[1])
                rows += merged if left is None else merged[:left]
        return [{"item": item, "coords": fastjson.loads(c), "v": fastjson.loads(v) if v is not None else None,
                 **({"nil": True} if nil else {}), **({"err": err} if err is not None else {})} for item, _k, c, v, nil, err in rows]

    def _index_hints(self, cur: Any, name: str, where: Mapping[str, list[str]]) -> tuple[str, str]:
        """`INDEXED BY` clauses for the cell and the calculated-cell tables, naming the index of the most selective filter.

        With one filter the planner seeks the dimension's index, but with two or more it falls back to reading the whole item (it
        cannot size an `IN` over a subquery): 243 ms instead of 7 ms at 4M cells. So the store chooses: the dimension whose labels
        keep the smallest share of its labels, if that is a small share and the dimension has an index."""
        if not where:
            return "", ""
        version = cur.execute("SELECT def_version FROM model WHERE name = ?", [name]).fetchone()[0]
        sizes = self._label_counts.get((name, version))
        if sizes is None:
            sizes = self._label_counts[(name, version)] = dict(cur.execute(
                "SELECT name, json_array_length(def, '$.coords') FROM dimension WHERE model = ?", [name]).fetchall())
        best: tuple[float, str] | None = None
        for dim, labels in where.items():
            n = sizes.get(dim)
            if n and _DIM_OK.match(dim):
                share = len(set(labels)) / n
                if share <= HINT_SHARE and (best is None or share < best[0]):
                    best = (share, dim)
        if best is None:
            return "", ""
        names = [_index_name("cell", best[1]), _index_name("calc", best[1])]
        have = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)", names)}
        return (f" INDEXED BY {names[0]}" if names[0] in have else "", f" INDEXED BY {names[1]}" if names[1] in have else "")

    @staticmethod
    def cursor(cell: Mapping[str, Any]) -> str:
        """The `after` that continues a page from this cell (one `read_cells` returned). Opaque: pass it back, do not build one."""
        return fastjson.dumps([cell["item"], ckey(cell["coords"].values())])

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what is behind it: its history (every value entered, oldest first, with its source and commit),
        or, when calculated, its formula and the cells it reads with their current values."""
        with self._read() as cur:
            self._current(cur, name)
            row = cur.execute("SELECT def FROM item WHERE model = ? AND name = ?", [name, item]).fetchone()
            if row is None:
                raise tm.UnknownItem(f"{name}: no item {item!r}")
            definition = fastjson.loads(row[0])
            if set(coords) != set(definition["dims"]):
                raise ValueError(f"{item} takes coords for ({', '.join(definition['dims'])}), got ({', '.join(coords)})")
            k = ckey(str(coords[x]) for x in definition["dims"])
            messages = dict(cur.execute("SELECT commit_id, message FROM commit_info WHERE model = ?", [name]).fetchall())
            history = [{"commit": c, "message": messages.get(c) or "", "value": None if v is None else fastjson.loads(v), "nil": v is None,
                        "source": fastjson.loads(src) if src else None}
                       for c, v, src in cur.execute("SELECT commit_id, value, source FROM version WHERE model = ? AND item = ? AND ckey = ? "
                                                    "ORDER BY commit_id", [name, item, k]).fetchall()]
            last = history[-1] if history else None
            own = last["value"] if last and isinstance(last["value"], dict) else None
            out: dict[str, Any] = {"item": item, "coords": coords, "history": history,
                                   "formula": calc.formula_text(own["formula"]) if own else calc.formula_text(definition.get("formula"))}
            if own is not None or (last is None and definition.get("formula") is not None):   # calculated: by its own formula or the item's
                got = cur.execute("SELECT state, value, err FROM calc WHERE model = ? AND item = ? AND ckey = ?", [name, item, k]).fetchone()
                state, value, err = got if got else ("missing", None, None)
                out |= {"kind": "calc", "v": fastjson.loads(value) if value else None, "err": err, "reads": [],
                        **({"nil": True} if state == "nil" else {})}
                with self._lock:   # the definition model is shared with the writer
                    model = self._definition(name).model
                    model.seed(replace=True)
                    if own is not None:
                        model.seed(entered=[(item, coords, tm.model._value_from_data({"formula": own["formula"]}))])
                    reads = model.cell_reads(item, **{x: str(coords[x]) for x in definition["dims"]})
                    model.seed(replace=True)
                    sources = [(s_item, dict(zip(model.items[s_item].dims, s_labels, strict=True)), s_labels) for s_item, s_labels in reads]
                for s_item, s_coords, s_labels in sources:
                    out["reads"].append({"item": s_item, "coords": s_coords, **self._latest(cur, name, s_item, ckey(s_labels))})
                return out
        out |= {"kind": "entered", "v": last["value"] if last else None, **({"nil": True} if last and last["nil"] else {}),
                "source": last["source"] if last else None}
        return out

    @staticmethod
    def _latest(cur: Any, name: str, item: str, k: str) -> dict[str, Any]:
        """The current value of one cell, entered or calculated: {"v": ...}."""
        r = cur.execute("SELECT value, coalesce(json_type(value), '') = 'object' FROM cell WHERE model = ? AND item = ? AND ckey = ?",
                        [name, item, k]).fetchone()
        if r and not r[1]:
            return {"v": None if r[0] is None else fastjson.loads(r[0]), **({"nil": True} if r[0] is None else {})}
        c = cur.execute("SELECT state, value, err FROM calc WHERE model = ? AND item = ? AND ckey = ?", [name, item, k]).fetchone()
        if c and c[0] not in ("missing", "entered"):
            return {"v": fastjson.loads(c[1]) if c[1] else None, **({"err": c[2]} if c[0] == "error" else {})}
        return {"v": None}

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks as of its latest commit: `{check_id, at, why, cells}`."""
        with self._read() as cur:
            self._current(cur, name)
            rows = cur.execute("SELECT check_id, run_key, why, cells FROM check_run WHERE model = ? AND NOT passed", [name]).fetchall()
        return [{"check_id": c, "at": dict(fastjson.loads(rk)), "why": why, "cells": fastjson.loads(cells)} for c, rk, why, cells in rows]


class _Dirty:
    """The cells a write reaches, kept in a temporary table and handed out a chunk at a time."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self._after = ("", "")

    def next(self, n: int) -> set[Key]:
        rows = self.con.execute("SELECT item, ckey FROM _dirty WHERE done = 0 AND (item, ckey) > (?, ?) ORDER BY item, ckey LIMIT ?",
                                [*self._after, n]).fetchall()
        if rows:
            self._after = rows[-1]
        return {(i, tuple(fastjson.loads(k))) for i, k in rows}

    def unsettled(self, key: Key) -> bool:
        return self.con.execute("SELECT 1 FROM _dirty WHERE item = ? AND ckey = ? AND done = 0", [key[0], ckey(key[1])]).fetchone() is not None

    def settle(self, keys: Iterable[Key]) -> None:
        self.con.executemany("UPDATE _dirty SET done = 1 WHERE item = ? AND ckey = ?", [(k[0], ckey(k[1])) for k in keys])

    def own(self, keys: Collection[Key]) -> set[Key]:
        out: set[Key] = set()
        for item, ks in _by_item(keys).items():
            for (kk,) in self.con.execute("SELECT ckey FROM _own WHERE item = ? AND ckey IN (SELECT value FROM json_each(?))",
                                          [item, fastjson.dumps([ckey(k[1]) for k in ks])]).fetchall():
                out.add((item, tuple(fastjson.loads(kk))))
        return out

    def runs(self, n: int) -> Iterator[list[calc.Run]]:
        last = 0
        while rows := self.con.execute("SELECT id, check_id, run_key FROM _runs WHERE id > ? ORDER BY id LIMIT ?", [last, n]).fetchall():
            last = rows[-1][0]
            yield [(cid, dict(fastjson.loads(rk))) for _i, cid, rk in rows]


def _batches(rows: Iterable[Any], n: int) -> Iterator[list[Any]]:
    it = iter(rows)
    while batch := list(itertools.islice(it, n)):
        yield batch


def _by_item(keys: Iterable[Key]) -> dict[str, list[Key]]:
    by_item: dict[str, list[Key]] = {}
    for k in keys:
        by_item.setdefault(k[0], []).append(k)
    return by_item


class _State:
    """The calculation's view of a model's stored state: queries over the tables of the writer's connection."""

    def __init__(self, con: sqlite3.Connection, name: str, d: calc.Definition):
        self.con, self.name, self.d = con, name, d

    def definition(self) -> calc.Definition:
        return self.d

    def entered(self, keys: Collection[Key]) -> dict[Key, Any]:
        out: dict[Key, Any] = {}
        for item, ks in _by_item(keys).items():
            for kk, text, obj in self.con.execute(
                    f"SELECT ckey, value, {_FORMULA} FROM cell WHERE model = ? AND item = ? AND ckey IN (SELECT value FROM json_each(?))",
                    [self.name, item, fastjson.dumps([ckey(k[1]) for k in ks])]).fetchall():
                out[(item, tuple(fastjson.loads(kk)))] = NIL if text is None and not obj else fastjson.loads(text)
        return out

    def calculated(self, keys: Collection[Key]) -> dict[Key, tuple[str, Any]]:
        out: dict[Key, tuple[str, Any]] = {}
        for item, ks in _by_item(keys).items():
            for kk, state, v, err in self.con.execute(
                    "SELECT ckey, state, value, err FROM calc WHERE model = ? AND item = ? AND ckey IN (SELECT value FROM json_each(?))",
                    [self.name, item, fastjson.dumps([ckey(k[1]) for k in ks])]).fetchall():
                out[(item, tuple(fastjson.loads(kk)))] = (state, err if state == "error" else (fastjson.loads(v) if v else None))
        return out

    def begin_write(self) -> None:
        """Start noting what a write changes (in temporary tables, not in memory)."""
        c = self.con
        for t in ("_changed", "_own", "_dirty", "_runs"):
            c.execute(f"DROP TABLE IF EXISTS temp.{t}")
        c.execute("CREATE TEMP TABLE _changed(item TEXT, ckey TEXT, PRIMARY KEY (item, ckey)) WITHOUT ROWID")
        c.execute("CREATE TEMP TABLE _own(item TEXT, ckey TEXT, PRIMARY KEY (item, ckey)) WITHOUT ROWID")

    def note(self, changed: Collection[Key], own: Collection[Key]) -> None:
        """A chunk of the write's cells, and those of them with a formula of their own."""
        self.con.executemany("INSERT OR IGNORE INTO _changed VALUES (?, ?)", [(k[0], ckey(k[1])) for k in changed])
        self.con.executemany("INSERT OR IGNORE INTO _own VALUES (?, ?)", [(k[0], ckey(k[1])) for k in own])

    def dirty(self) -> _Dirty:
        c = self.con
        c.execute("CREATE TEMP TABLE _dirty(item TEXT, ckey TEXT, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (item, ckey)) WITHOUT ROWID")
        c.execute("INSERT INTO _dirty(item, ckey) WITH RECURSIVE d(item, ckey) AS ("
                  "SELECT item, ckey FROM _changed UNION "
                  "SELECT e.dst_item, e.dst_key FROM edge e JOIN d ON e.src_item = d.item AND e.src_key = d.ckey "
                  "WHERE e.model = ? AND e.dst_kind = 'cell') SELECT item, ckey FROM d", [self.name])
        c.execute("CREATE TEMP TABLE _runs(id INTEGER PRIMARY KEY, check_id TEXT, run_key TEXT)")
        c.execute("INSERT INTO _runs(check_id, run_key) SELECT DISTINCT e.dst_item, e.dst_key FROM edge e JOIN _dirty d "
                  "ON e.src_item = d.item AND e.src_key = d.ckey WHERE e.model = ? AND e.dst_kind = 'check'", [self.name])
        return _Dirty(c)

    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        by_check: dict[str, list[str]] = {}
        for cid, rk in keys:
            by_check.setdefault(cid, []).append(rk)
        out = {}
        for cid, rks in by_check.items():
            for rk, passed, why, cells in self.con.execute(
                    "SELECT run_key, passed, why, cells FROM check_run WHERE model = ? AND check_id = ? "
                    "AND run_key IN (SELECT value FROM json_each(?))", [self.name, cid, fastjson.dumps(rks)]).fetchall():
                out[(cid, rk)] = (bool(passed), why, cells)
        return out


__all__ = ["LogProblem", "PersistentStore"]
