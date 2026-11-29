"""The persistent store: models kept in one file on disk, with calculated values kept beside the entered ones.

A file holds any number of models, kept as SQLite in WAL mode: any number of readers (in any process) never wait for the writer, and
a writer appends while they read, so no buffer file stands beside the data. The store is two parts with one seam between them.

The engine (this module) keeps the file, its log, the commits, the definitions and the transactions, and decides how a write is
checked, applied and recalculated:

    model(name, title, position, calc_commit, def_version, cell_count)
                                    one row per model; `calc_commit` is the commit its calculated values and failing
                                    checks are current as of; `def_version` is unique and never reused
    dimension / item / check_def    the definition, one row per part (`def` is JSON text)
    commit_info(model, commit_id, message, at)
                                    the commits, oldest first

The layout (`tracemodel.store.layouts`: the interface, and a folder for each layout, `sqlite/` for the one that ships) keeps the cells: the current entered values, their
history, the calculated values, the dependency edges and the check results, in whatever arrangement it likes, behind the `Layout`
interface. The layout is chosen when a store is made and written into its file. A different arrangement (a columnar file, Parquet
segments, a sparse-array engine) is a new `Layout`, not a change to this module.

Writing works like Excel. A write adds a commit, finds the cells that read the changed ones through the stored dependency graph,
calculates only those (from the stored values of what they read, never replaying commits), and stores their new values and the
affected checks under the new commit, all in one transaction that also sets `calc_commit`. Loading a model is the same
write run as a large batch onto an empty model. Reading never calculates.

The log. With `keep_log` (the default) every write is also appended, first, to a JSONL log beside the file
(`<file>.log`): the record that lets the file be dropped and rebuilt (`PersistentStore.rebuild`), for a new schema or a
new storage format, and that repairs the file after a crash between the two. A write is a group of lines (a head, its
rows in chunks, an end marker); a group without an end marker was cut short and is dropped. Without `keep_log` the
file is the only record. The setting is made when the store is created; it can be turned off later, never back on.
"""

from __future__ import annotations

import math
import os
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
from ..errors import DefinitionError, InvalidValue, MissingValue
from ..ops import Op
from ..ops import apply as apply_op
from ..values import NIL
from . import NotCalculated, Store, UnknownModel, calc, fastjson, layouts
from .layouts import Entry, Layout

FORMAT = "tracemodel/2"                  # the definition's format
FILE_FORMAT = "tracemodel-store/1"      # the file's schema
LOG_FORMAT = "tracemodel-store-log/1"
MAX_CALC_CELLS = 5_000_000   # a calculated item over more combinations than this is refused: an untracked cell would leave its readers wrong
LOG_CHUNK = 1000             # rows to a log line
BATCH = 5000                 # rows to an insert
MAX_COMMIT = 100_000          # the highest commit number a value row may name (each number up to it is a commit)
BUSY_MS = 30_000             # how long a writer waits for another before it gives up

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS model(name TEXT PRIMARY KEY, title TEXT, position INT, calc_commit INT, def_version INT, cell_count INT NOT NULL DEFAULT 0) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dimension(model TEXT, position INT, name TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS item(model TEXT, position INT, name TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE INDEX IF NOT EXISTS item_by_name ON item(model, name)",
    "CREATE TABLE IF NOT EXISTS check_def(model TEXT, position INT, id TEXT, def TEXT, PRIMARY KEY (model, position)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS commit_info(model TEXT, commit_id INT, message TEXT, at TEXT, PRIMARY KEY (model, commit_id)) WITHOUT ROWID",
)
TABLES = {"meta", "model", "dimension", "item", "check_def", "commit_info"}
PER_MODEL = ("dimension", "item", "check_def", "commit_info")

Key = calc.Key

_LOCKS: dict[str, threading.RLock] = {}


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
            hint = " (an interrupted rebuild left `.rebuilding`: rename it to the store's name)" if self.path.with_name(self.path.name.removesuffix(".log") + ".rebuilding").exists() else ""
            raise LogProblem(f"{self.path.name} exists, but the store file beside it is new: move the log away or restore the file{hint}") from None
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

    def applied(self, offset: int) -> bool:
        """Has the file applied the group in progress, given the log offset it holds? (A group that was written but not committed
        leaves the file's offset where the group began.)"""
        return self._start is not None and offset > self._start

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
                except (ValueError, RecursionError):   # not JSON, not UTF-8, or too deep: damage, unless it is the cut tail
                    if f.readline():
                        raise LogProblem(f"{self.path}: a line at byte {f.tell() - len(line)} is not JSON and more follows it") from None
                    break   # a cut-short last line is the same as no line
                op = obj.get("op")
                if op in ("import", "append", "apply"):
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
    `index_dimensions` names the dimensions that get an index (default: every dimension of every model imported). `layout` is how the
    cells are kept: a layout's name (`tracemodel.store.layouts.names()`) or an instance. A new file's default is "sqlite"; an existing file is
    opened by the layout that made it."""

    def __init__(self, path: str | Path, *, write: bool = False, keep_log: bool | None = None,
                 index_dimensions: Collection[str] | None = None, layout: Layout | str | None = None):
        self.path = Path(path)
        self.log_path = self.path.with_name(self.path.name + ".log")
        if not write and not self.path.is_file():
            raise FileNotFoundError(f"no store file at {self.path}")
        self._setup(index_dimensions, layout)
        if write:
            _private(self.path)
            self.con = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=BUSY_MS / 1000)
            try:
                self._init_writer(keep_log)
            except BaseException:
                self.close()
                raise
        else:
            self._check_file()
            with self._read() as cur:
                self.keep_log = self._meta(cur, "keep_log") == "1"

    # -- opening --
    def _check_file(self) -> None:
        try:
            with self._read() as cur:
                tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
                need = TABLES | self._layout.tables
                if not need <= tables or self._meta(cur, "format") != FILE_FORMAT:
                    raise ValueError(f"{self.path.name} is not a tracemodel store (missing {', '.join(sorted(need - tables)) or 'its format mark'}); "
                                     "a file made by an earlier build is rebuilt from its log (`PersistentStore.rebuild`)")
                self._check_layout(cur)
        except sqlite3.DatabaseError as e:
            raise ValueError(f"{self.path.name} is not a tracemodel store: {e}") from None

    def _setup(self, index_dimensions: Collection[str] | None, layout: Layout | str | None = None) -> None:
        """The attributes a store has before it is opened, for `__init__` and for the store `rebuild` makes."""
        self._lock = _lock_for(self.path)
        self._defs: dict[str, calc.Definition] = {}
        self._reader_models: dict[str, tuple[int, tm.Model]] = {}   # a model of its own for `read_cell`, so a read never waits for a write
        self._read_lock = threading.Lock()
        self._index_dimensions = None if index_dimensions is None else set(index_dimensions)
        self._layout: Layout = self._resolve_layout(layout)
        self._log: _Log | None = None
        self.con: sqlite3.Connection | None = None
        self.keep_log = True

    def _resolve_layout(self, layout: Layout | str | None) -> Layout:
        """The layout to use: the one given (an instance, or a name), else the one the file was made with, else the default."""
        if isinstance(layout, Layout):
            return layout
        return layouts.create(layout or self.stored_layout(self.path) or "sqlite")

    @staticmethod
    def stored_layout(path: str | Path) -> str | None:
        """The name of the layout a store file was made with, or None for a file that is not there yet (or is not a store)."""
        path = Path(path)
        if not path.is_file():
            return None
        try:
            con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                row = con.execute("SELECT value FROM meta WHERE key = 'layout'").fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return None
        return None if row is None else row[0]

    def _check_layout(self, cur: Any) -> None:
        stored = self._meta(cur, "layout")
        if stored is not None and stored != self._layout.name:
            raise ValueError(f"{self.path.name} keeps its cells in the {stored!r} layout, not {self._layout.name!r}")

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
            need = TABLES | self._layout.tables
            if existing and not need <= existing:
                raise ValueError(f"{self.path.name} is not a tracemodel store (missing {', '.join(sorted(need - existing))})")
            for sql in SCHEMA:
                c.execute(sql)
            self._layout.create(c)
            fresh = c.execute("SELECT 1 FROM meta WHERE key = 'format'").fetchone() is None
            if not fresh and self._meta(c, "format") != FILE_FORMAT:
                raise ValueError(f"{self.path.name} is not a tracemodel store")
            self._check_layout(c)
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
                self._set_meta(c, "layout", self._layout.name)
                self._set_meta(c, "log_offset", "0")
                self._set_meta(c, "log_tx", "0")
                if keep:
                    self._set_meta(c, "log_offset", str(_Log(self.log_path).create()))
            self._set_meta(c, "keep_log", "1" if keep else "0")
            self._layout.recover(c, {n: cc or 0 for n, cc in c.execute("SELECT name, calc_commit FROM model")})
            self._layout.begin()
            if keep:
                if not self.log_path.is_file():
                    raise LogProblem(f"{self.log_path.name} is missing: the store was made with a log")
                self._log = _Log(self.log_path)
                self._sync_log()
            c.execute("COMMIT")
            self._layout.release()
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            self._layout.abort()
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
        con = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=BUSY_MS / 1000, isolation_level=None)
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
            elif head["op"] == "apply":
                for _ in rows:   # an apply group has no rows: reading on to its end marker tells where the group ends
                    pass
                self._do_apply(name, [Op.from_data(o) for o in head["ops"]], head["message"], head["at"])
            else:
                d = self._definition_in_txn(name)
                self._do_append(name, d, ({self._key_of(d, r): r for r in batch} for batch in fastjson.batches(rows, BATCH)),
                                head["message"], head["at"])
            self._set_meta(self.con, "log_offset", str(done["end"]))
            self._set_meta(self.con, "log_tx", str(max(int(self._meta(self.con, "log_tx") or 0), head["tx"])))

    @classmethod
    def rebuild(cls, path: str | Path, *, index_dimensions: Collection[str] | None = None, layout: Layout | str | None = None) -> PersistentStore:
        """Replace the store file with one made from its log, and return the store (opened for writing). The log is the record, so
        this is how a new schema or format is adopted: change the code, then rebuild. The old file is kept, with its -wal, as
        `<file>.before-rebuild` (or `.before-rebuild.1` and so on if that is taken). Other writers wait while it runs; close them first."""
        path = Path(path)
        log_path = path.with_name(path.name + ".log")
        if not log_path.is_file():
            raise LogProblem(f"{log_path.name} is missing: nothing to rebuild from")
        log = _Log(log_path)
        if layout is None:
            layout = cls.stored_layout(path)   # rebuilt by the layout that made it
        # No other writer while the file is replaced: hold the live file's writer lock until the new one is in place.
        live = None
        if path.exists():
            live = sqlite3.connect(path, isolation_level=None, timeout=BUSY_MS / 1000)
            live.execute("BEGIN IMMEDIATE")
        try:
            return cls._rebuild_locked(path, log_path, log, index_dimensions, layout)
        finally:
            if live is not None:
                live.close()

    @classmethod
    def _rebuild_locked(cls, path: Path, log_path: Path, log: _Log, index_dimensions: Collection[str] | None, layout: Layout | str | None) -> PersistentStore:
        end = log.scan(len(_Log.HEADER))
        tmp = path.with_name(path.name + ".rebuilding")
        for suffix in ("", "-wal", "-shm"):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
        fresh = cls.__new__(cls)
        fresh.path, fresh.log_path = tmp, log_path
        fresh._setup(index_dimensions, layout)
        fresh._log = _Log(log_path)
        _private(tmp)
        fresh.con = sqlite3.connect(tmp, isolation_level=None, check_same_thread=False, timeout=BUSY_MS / 1000)
        c = fresh.con
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("PRAGMA synchronous = OFF")   # a rebuild is thrown away if it fails
        for sql in SCHEMA:
            c.execute(sql)
        fresh._layout.create(c)
        c.execute("BEGIN IMMEDIATE")
        fresh._layout.begin()
        try:
            first = len(_Log.HEADER)
            for k, v in (("format", FILE_FORMAT), ("layout", fresh._layout.name), ("keep_log", "1"), ("log_offset", str(first)), ("log_tx", "0")):
                fresh._set_meta(c, k, v)
            fresh._replay(first, end)
            c.execute("COMMIT")
            fresh._layout.release()
        except BaseException:
            try:
                if c.in_transaction:
                    c.execute("ROLLBACK")
            finally:   # whatever went wrong, a failed rebuild leaves nothing behind and the first error is the one raised
                fresh._layout.abort()
                c.close()
                for suffix in ("", "-wal", "-shm"):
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
        return cls(path, write=True, index_dimensions=index_dimensions, layout=layout)

    # == the definition, without values ==
    def _definition(self, name: str, cur: Any = None) -> calc.Definition:
        """The model's definition as a `Model` with no values, kept for this store (in the read `cur` is given, else in a read of its
        own). Raises `UnknownModel`."""
        if cur is None:
            with self._read() as own:
                return self._definition(name, own)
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
        return self._definition(name, self.con)

    def _reader_model(self, name: str, version: int, cur: Any) -> tm.Model:
        """The model `read_cell` seeds to find what a cell reads: built once for a definition version, for readers only."""
        got = self._reader_models.get(name)
        if got is None or got[0] != version:
            got = self._reader_models[name] = (version, tm.Model.from_dict(self._definition_data(cur, name)))
        return got[1]

    # == writing ==
    def _need_write(self) -> sqlite3.Connection:
        if self.con is None:
            raise PermissionError(f"{self.path.name} is open read-only")
        return self.con

    def _next_seq(self) -> int:
        seq = int(self._meta(self.con, "log_tx") or 0) + 1
        self._set_meta(self.con, "log_tx", str(seq))
        return seq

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
            try:
                c.execute("BEGIN IMMEDIATE")
                self._layout.begin()
                self._sync_log()
                at = _now()
                rows: Iterable[dict[str, Any]] = values
                if self._log is not None:
                    seq = self._next_seq()
                    self._log.begin()
                    self._log.write({"tx": seq, "op": "import", "model": name, "title": title or name, "definition": definition,
                                     "commits": said, "at": at})
                    rows = self._logged(values, seq)
                n = self._do_import(name, definition, title or name, said, rows, at)
                if self._log is not None:
                    self._log.write({"tx": seq, "op": "end", "cells": n})
                    self._set_meta(c, "log_offset", str(self._log.commit()))
                c.execute("COMMIT")
                if self._log is not None:
                    self._log.release()
                self._layout.release()
            except BaseException:
                self._abort(name)
                raise
        return n

    def _abort(self, name: str) -> None:
        """The write failed or was interrupted. Roll it back, unless the file had already committed it: an interrupt that lands after
        the COMMIT must not cut from the log a group the file has applied (the store would then refuse every open)."""
        committed = False
        try:
            if self.con.in_transaction:
                if self._log is not None:
                    self._log.rollback()   # cut while the file's write lock is still ours: no other writer can have appended after the group
                self.con.execute("ROLLBACK")
            elif self._log is not None:
                # no transaction: either the COMMIT went through or the file rolled itself back; the file says which
                committed = self._log.applied(int(self._meta(self.con, "log_offset") or 0))
        finally:
            self._defs.pop(name, None)
            if committed:
                self._layout.release()
                self._log.release()
            else:
                self._layout.abort()
                if self._log is not None:
                    self._log.rollback()

    def _logged(self, rows: Iterable[dict[str, Any]], seq: int) -> Iterator[dict[str, Any]]:
        """The rows, written to the log in chunks as they are read."""
        chunk: list[dict[str, Any]] = []
        for r in rows:
            chunk.append(r)
            if len(chunk) >= LOG_CHUNK:
                self._log.write({"tx": seq, "op": "rows", "rows": chunk})
                chunk = []
            yield r
        if chunk:
            self._log.write({"tx": seq, "op": "rows", "rows": chunk})

    def _do_import(self, name: str, definition: dict[str, Any], title: str, said: list[str], rows: Iterable[dict[str, Any]], at: str) -> int:
        c = self.con
        kept = c.execute("SELECT position, def_version FROM model WHERE name = ?", [name]).fetchall()   # a re-import keeps its place
        if kept and kept[0][1] is not None:
            self._layout.drop_model(c, kept[0][1])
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
        d = self._definition_in_txn(name)
        self._layout.create_model(c, d)
        state = self._layout.state(c, d)
        n, top = 0, 1

        label_sets = {x: {str(c) for c in dim.coords} for x, dim in d.model.dimensions.items()}

        def entries() -> Iterator[Entry]:
            nonlocal n, top
            for r in rows:
                commit = r.get("commit", 1)
                if type(commit) is not int or not 1 <= commit <= MAX_COMMIT:
                    raise ValueError(f"value for {r.get('line_item')!r}: commit must be a whole number from 1 to {MAX_COMMIT:,}, got {commit!r}")
                e = self._entry(d.dims, r, commit)
                for x, label in zip(d.dims[e.key[0]], e.key[1], strict=True):
                    if label not in label_sets[x]:
                        raise ValueError(f"value for {e.key[0]!r}: {label!r} is not a label of {x}")
                n += 1
                top = max(top, e.commit)
                yield e

        state.put(entries(), track=False)
        latest = max(top, len(said))
        c.executemany("INSERT INTO commit_info VALUES (?, ?, ?, ?)", [(name, i, said[i - 1] if i <= len(said) else "", at) for i in range(1, latest + 1)])
        c.execute("UPDATE model SET cell_count = ? WHERE name = ?", [self._layout.cell_count(c, d.version), name])
        calc.load(state, state.apply, latest, name, MAX_CALC_CELLS)
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [latest, name])
        self._layout.finish_model(c, d, self._index_dimensions)
        return n

    def append(self, name: str, values: Iterable[dict[str, Any]], message: str = "") -> int:
        """Add a commit of `values` (`to_jsonl` rows) to a stored model, and return its number.

        The writer finds the cells that read the changed ones, down the chain, through the stored dependency graph,
        calculates only those from the stored values of what they read, and stores the new values and the checks
        they reach under the new commit. Nothing is replayed and the model is not loaded. Two rows for one cell in the
        same write: the last one counts. All or nothing."""
        c = self._need_write()
        with self._lock:
            try:
                c.execute("BEGIN IMMEDIATE")
                self._layout.begin()
                self._sync_log()
                d = self._definition_in_txn(name)
                at = _now()
                seq = 0
                if self._log is not None:
                    seq = self._next_seq()
                    self._log.begin()
                    self._log.write({"tx": seq, "op": "append", "model": name, "message": message, "at": at})
                commit, n = self._do_append(name, d, self._validated_chunks(d, values, seq), message, at)
                if self._log is not None:
                    self._log.write({"tx": seq, "op": "end", "cells": n})
                    self._set_meta(c, "log_offset", str(self._log.commit()))
                c.execute("COMMIT")
                if self._log is not None:
                    self._log.release()
                self._layout.release()
            except BaseException:
                self._abort(name)
                raise
        return commit

    def _validated_chunks(self, d: calc.Definition, values: Iterable[dict[str, Any]], seq: int) -> Iterator[dict[Key, dict[str, Any]]]:
        """The rows, `BATCH` at a time: checked as `set_value` checks them, and written to the log as they go. Only a batch is held."""
        for batch in fastjson.batches(values, BATCH):
            entered = self._validated(d, batch)
            if self._log is not None:
                vals = list(entered.values())
                for i in range(0, len(vals), LOG_CHUNK):
                    self._log.write({"tx": seq, "op": "rows", "rows": vals[i:i + LOG_CHUNK]})
            yield entered

    def _do_append(self, name: str, d: calc.Definition, chunks: Iterable[dict[Key, dict[str, Any]]], message: str, at: str) -> tuple[int, int]:
        """Write a commit from `chunks` of validated rows (one per cell in a chunk; a later chunk's row for a cell wins), then
        recalculate what it reached. Returns (the commit's number, the rows written). A chunk at a time is held."""
        c = self.con
        commit = c.execute("SELECT coalesce(max(commit_id), 0) + 1 FROM commit_info WHERE model = ?", [name]).fetchone()[0]
        c.execute("INSERT INTO commit_info VALUES (?, ?, ?, ?)", [name, commit, message, at])   # the key refuses a taken number
        state = self._layout.state(c, d)
        state.begin_write()
        n = 0
        for chunk in chunks:
            new = state.put((self._entry(d.dims, row, commit) for row in chunk.values()), track=True)
            c.execute("UPDATE model SET cell_count = cell_count + ? WHERE name = ?", [new, name])   # the cells that are new
            n += len(chunk)
        for w in calc.recalculate(state, commit):
            state.apply(w)   # stored before the next chunk, which reads it
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [commit, name])
        return commit, n

    def apply(self, name: str, ops: Iterable[Any], message: str = "", *, keep_passing: bool = False) -> int:
        """Change a stored model with `ops` (any of the kinds in `tracemodel.ops.KINDS`, as `Op`s or their data, in order, each seeing
        the ones before it) as one commit, and return its number. All or nothing: what `Model` refuses for these ops it refuses here,
        with the file and its log as they were.

        Values (`value.set`, `value.clear`) cost what `append` costs: the cells reached are recalculated and nothing else. A change of
        the definition (dimensions, labels, items, formulas, checks) makes a new version of the model: its entered values, with their
        commits and history, are carried over (those of a removed item or label are not) and every formula and check is calculated
        again, which costs the size of the model. The log records the ops, so a rebuild repeats the change. With `keep_passing` the call is
        refused, with nothing changed, when it makes a check run fail that passed before (of a check the model already had)."""
        parsed = [o if isinstance(o, Op) else Op.from_data(o) for o in ops]
        if not parsed:
            raise ValueError("apply needs at least one op")
        c = self._need_write()
        with self._lock:
            try:
                c.execute("BEGIN IMMEDIATE")
                self._layout.begin()
                self._sync_log()
                at = _now()
                if self._log is not None:
                    seq = self._next_seq()
                    self._log.begin()
                    self._log.write({"tx": seq, "op": "apply", "model": name, "message": message, "ops": [o.to_data() for o in parsed], "at": at})
                commit, n = self._do_apply(name, parsed, message, at, keep_passing)
                if self._log is not None:
                    self._log.write({"tx": seq, "op": "end", "cells": n})
                    self._set_meta(c, "log_offset", str(self._log.commit()))
                c.execute("COMMIT")
                if self._log is not None:
                    self._log.release()
                self._layout.release()
            except BaseException:
                self._abort(name)
                raise
        return commit

    def _do_apply(self, name: str, ops: list[Op], message: str, at: str, keep_passing: bool = False) -> tuple[int, int]:
        """Check `ops` on the model's definition (a `Model` with no values: the library's own rules decide), then write them as one
        commit. Returns (the commit's number, the cells written)."""
        c = self.con
        d = self._definition_in_txn(name)
        failing = {(cid, rk) for cid, rk, _why, _cells in self._layout.check_failures(c, d.version)} if keep_passing else set()
        had = set(d.model.checks) if keep_passing else set()
        values_only = all(o.kind in ("value.set", "value.clear") for o in ops)
        # Values are checked on the model this store keeps for the definition (built once, with no values, as `append` does); a change of the
        # definition is made on a copy, since the model is kept as it was if the change is refused.
        old = None if values_only else self._definition_data(c, name)
        scratch = d.model if values_only else tm.Model.from_dict(old)
        state = self._layout.state(c, d)
        rows: dict[Key, dict[str, Any]] = {}      # what the ops enter, by cell (the last of several for one cell)
        cleared: set[Key] = set()                 # the cells the ops clear (a stored cell, or one entered earlier in the same call)
        gone_items: set[str] = set()
        gone_labels: set[tuple[str, str]] = set()
        tx = scratch.transaction()
        try:
            for op in ops:
                before = None if values_only else ({i for i in scratch.items}, {x: set(dim.coords) for x, dim in scratch.dimensions.items()})
                if op.kind == "value.clear":
                    key, full = scratch._key(op.key["item"], op.key["coords"])
                    if key in scratch._entries:
                        apply_op(scratch, op)
                    elif key in cleared or key[0] not in d.dims or not state.entered([key]):
                        raise MissingValue(f"{key[0]}{[full[x] for x in d.dims.get(key[0], [])]!r} has no value to clear")
                    cleared.add(key)
                    rows.pop(key, None)
                    continue
                apply_op(scratch, op)
                if op.kind == "value.set":
                    key, _full = scratch._key(op.key["item"], op.key["coords"])
                    cleared.discard(key)
                    rows[key] = {}
                if before is not None:
                    gone_items |= before[0] - set(scratch.items)
                    for x, labels in before[1].items():
                        if x in scratch.dimensions:   # a removed dimension has no cells
                            gone_labels |= {(x, label) for label in labels - set(scratch.dimensions[x].coords)}
            if values_only:
                for name_, starts in list(tx._pending):   # what needs the whole picture, as `_validated` checks it
                    if starts is not None and name_ in scratch.items:
                        scratch._check_reads(name_, starts)
            else:
                tx.commit()
            for key in rows:
                e = scratch._entries.get(key)
                if e is None:     # entered and then removed with its item or label in the same call
                    continue
                full = dict(zip(scratch.items[key[0]].dims, key[1], strict=True))
                data = e.value.to_data() if isinstance(e.value, tm.formula.FormulaBase) else {"value": None if e.value is NIL else dates.to_json(e.value)}
                rows[key] = {"line_item": key[0], "coords": full, "source": e.source, **data}
            new = None if values_only else scratch.to_dict()
        finally:
            if tx.open:
                tx.rollback()
            if values_only:
                scratch.seed(replace=True)   # what the ops entered was only for checking
        rows = {k: r for k, r in rows.items() if r}
        commit = c.execute("SELECT coalesce(max(commit_id), 0) + 1 FROM commit_info WHERE model = ?", [name]).fetchone()[0]
        c.execute("INSERT INTO commit_info VALUES (?, ?, ?, ?)", [name, commit, message, at])   # the key refuses a taken number
        newly_failing: set[tuple[str, str]] = set()   # the check runs this write calculated, that fail
        if new is None or new == old:
            self._write_values(name, d, state, rows, cleared, commit, newly_failing)
        else:
            self._write_definition(name, d, new, rows, cleared, gone_items, gone_labels, commit, newly_failing)
        if keep_passing:
            broken = sorted(run for run in newly_failing if run[0] in had and run not in failing)
            if broken:
                runs = "; ".join(f"{cid}{dict(fastjson.loads(rk))}" for cid, rk in broken[:10])
                raise DefinitionError(f"this batch makes checks fail that passed before: {runs}")
        return commit, len(rows) + len(cleared)

    def _write_values(self, name: str, d: calc.Definition, state: Any, rows: dict[Key, dict[str, Any]], cleared: set[Key], commit: int,
                      failed: set[tuple[str, str]]) -> None:
        """The values of a call that left the definition as it was: stored as `append` stores them, then the cells they reach recalculated."""
        c = self.con
        state.begin_write()
        added = state.put((self._entry(d.dims, row, commit) for row in rows.values()), track=True)
        removed = state.clear(sorted(cleared), track=True)
        c.execute("UPDATE model SET cell_count = cell_count + ? WHERE name = ?", [added - removed, name])
        for w in calc.recalculate(state, commit):
            state.apply(w)   # stored before the next chunk, which reads it
            failed.update((r["check_id"], r["run_key"]) for r in getattr(w, "rows", ()) if "check_id" in r and not r["passed"])
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [commit, name])

    def _write_definition(self, name: str, d: calc.Definition, new: dict[str, Any], rows: dict[Key, dict[str, Any]], cleared: set[Key],
                          gone_items: set[str], gone_labels: set[tuple[str, str]], commit: int,
                          failed: set[tuple[str, str]]) -> None:
        """A call that changed the definition: the model gets a new version, the entered values (every commit's, with their sources) that
        still have a cell are carried over, this call's values are entered as its commit, and everything is calculated again."""
        c = self.con
        version = int(self._meta(c, "def_seq") or 0) + 1   # never reused
        self._set_meta(c, "def_seq", str(version))
        for t in ("dimension", "item", "check_def"):
            c.execute(f"DELETE FROM {t} WHERE model = ?", [name])
        for table, key, parts in (("dimension", "name", new["dimensions"]), ("item", "name", new["items"]), ("check_def", "id", new["checks"])):
            c.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?)", [(name, i, p[key], fastjson.dumps(p)) for i, p in enumerate(parts)])
        c.execute("UPDATE model SET def_version = ?, calc_commit = NULL WHERE name = ?", [version, name])
        self._defs.pop(name, None)
        fresh = self._definition_in_txn(name)
        self._layout.create_model(c, fresh)
        state = self._layout.state(c, fresh)
        labels = {x: {str(label) for label in dim.coords} for x, dim in fresh.model.dimensions.items()}

        def alive(key: Key) -> bool:
            item, at = key
            if item not in fresh.dims or item in gone_items:
                return False
            return all(label in labels[x] and (x, label) not in gone_labels for x, label in zip(fresh.dims[item], at, strict=True))

        def carried() -> Iterator[Entry]:
            for (commit_id,) in c.execute("SELECT commit_id FROM commit_info WHERE model = ? AND commit_id < ? ORDER BY commit_id", [name, commit]).fetchall():
                for key, value, source in self._layout.entries(c, d.version, commit_id):
                    if alive(key):
                        yield Entry(key, value, source, commit_id)
            for row in rows.values():
                yield self._entry(fresh.dims, row, commit)

        state.put(carried(), track=False)
        earlier = [k for k in self._layout.cleared(c, d.version) if k not in rows]   # cleared before this call, and not entered again in it
        state.clear([k for k in sorted(cleared | set(earlier)) if alive(k)], track=False)
        self._layout.drop_model(c, d.version)
        c.execute("UPDATE model SET cell_count = ? WHERE name = ?", [self._layout.cell_count(c, fresh.version), name])
        def store(w: Any) -> None:
            state.apply(w)
            failed.update((r["check_id"], r["run_key"]) for r in getattr(w, "rows", ()) if "check_id" in r and not r["passed"])

        calc.load(state, store, commit, name, MAX_CALC_CELLS)
        c.execute("UPDATE model SET calc_commit = ? WHERE name = ?", [commit, name])
        self._layout.finish_model(c, fresh, self._index_dimensions)

    @staticmethod
    def _entry(dims: dict[str, list[str]], row: Mapping[str, Any], commit: int) -> Entry:
        """A value row as the layout stores it: its cell, its value and source as JSON text, and its commit."""
        item = row["line_item"]
        try:
            labels = tuple(str(row["coords"][x]) for x in dims[item])
        except KeyError as e:
            raise ValueError(f"value for {item!r}: coords {row.get('coords')!r} do not match its dims {dims.get(item)}") from e
        if "formula" in row:
            payload: Any = {"formula": row["formula"]}   # a row that carries both is its formula, as `append` stores it
        elif "value" in row:
            payload = row["value"]
            if isinstance(payload, float) and not math.isfinite(payload):
                raise InvalidValue(f"{item} {row.get('coords')!r}: {payload!r} is not a number a store can keep (use nil for no value)")
        else:
            raise ValueError(f"value for {item!r}: coords {row.get('coords')!r} have neither a value nor a formula")
        return Entry((item, labels), fastjson.dumps_or_none(payload), fastjson.dumps_or_none(row.get("source")), commit)

    @staticmethod
    def _key_of(d: calc.Definition, row: Mapping[str, Any]) -> Key:
        item = row["line_item"]
        return item, tuple(str(row["coords"][x]) for x in d.dims[item])

    def _validated(self, d: calc.Definition, rows: list[dict[str, Any]]) -> dict[Key, dict[str, Any]]:
        """The rows checked as `set_value` checks them (labels, types, dates, formulas), in the form that is stored,
        one per cell: the last of several for the same cell.

        The loop check of a cell formula is not made here: this model holds no values, so it cannot know that a cell the formula reads is
        overridden by a value (which cuts the loop), and would refuse what the store accepts when it calculates. The calculation makes
        that check on the real state (`calc.refuse_loops`) and refuses the write then; what a formula reads is still checked here."""
        model, out = d.model, {}
        tx = model.transaction()   # defers the checks that need the whole picture, and undoes what set_value recorded
        try:
            for r in rows:
                value = r["formula"] if "formula" in r else r["value"]
                if isinstance(value, dict):   # a formula as stored: {"formula": source text, "env": ...}
                    value = tm.model._value_from_data({"formula": value})
                model.set_value(r["line_item"], r["coords"], tm.NIL if value is None else value, r.get("source"))
                key, full = model._key(r["line_item"], r["coords"])
                e = model._entries[key]
                data = e.value.to_data() if isinstance(e.value, tm.formula.FormulaBase) else {"value": None if e.value is NIL else dates.to_json(e.value)}
                out[key] = {"line_item": key[0], "coords": full, "source": e.source, **data}
            for name, starts in list(tx._pending):
                if starts is not None and name in model.items:
                    model._check_reads(name, starts)
        finally:
            if tx.open:
                tx.rollback()
            model.seed(replace=True)   # what set_value recorded was only for checking
        return out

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
    def _dims(cur: Any, name: str) -> dict[str, list[str]]:
        """The dimensions of each item of a model, in order."""
        rows = cur.execute("SELECT name, def FROM item WHERE model = ?", [name]).fetchall()
        return {n: list(fastjson.loads(d)["dims"]) for n, d in rows}

    def cells(self, name: str, commit: int | None = None) -> list[dict[str, Any]]:
        """The latest value of each cell, as the rows of a values file; or the cells entered in one commit."""
        with self._read() as cur:
            version = self._current_version(cur, name)
            dims = self._dims(cur, name)
            found = self._layout.entries(cur, version, commit)
        out = []
        for (item, labels), value, source in found:
            v = None if value is None else fastjson.loads(value)
            row = {"line_item": item, "coords": dict(zip(dims[item], labels, strict=True)), "source": fastjson.loads(source) if source else None}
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
    def _current_version(cur: Any, name: str) -> int:
        """The definition version the model's cells are keyed by. Raises `UnknownModel`."""
        row = cur.execute("SELECT def_version FROM model WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        return row[0]

    @staticmethod
    def _current(cur: Any, name: str) -> int:
        """Refuse a model whose calculated values are not current as of its latest commit; else its definition version."""
        row = cur.execute("SELECT calc_commit, (SELECT max(commit_id) FROM commit_info c WHERE c.model = m.name), def_version "
                          "FROM model m WHERE name = ?", [name]).fetchone()
        if row is None:
            raise UnknownModel(name)
        if row[0] is None or (row[1] is not None and row[0] < row[1]):
            raise NotCalculated(f"{name}: calculated values are current as of commit {row[0]}, the latest is {row[1]}")
        return row[2]

    def read_cells(self, name: str, items: Iterable[str], *, where: Mapping[str, Iterable[str]] | None = None,
                   after: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, each as `{item, coords, v}` (and `nil` for a cell entered or
        calculated as nil, `err` for a formula that could not be worked out), item by item and, within an item, in a stable order
        (the order its coordinates were first stored).

        `where` keeps the cells whose coordinates have, for each dimension named, one of the labels given (a list; a cell with no such
        dimension is left out). `after` is `cursor()` of the last cell of the page before, and `limit` the page's size (a whole number,
        0 or more): a page is a seek and a read of `limit` cells, whatever the item holds. Only the rows asked for are read. An item
        the model does not have raises `tm.UnknownItem`."""
        if isinstance(items, (str, bytes)):
            raise TypeError(f"items is a list of item names, not text: got {items!r}")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError(f"limit is a whole number, 0 or more, or None: got {limit!r}")
        for dim, labels in (where or {}).items():
            if isinstance(labels, (str, bytes)):
                raise TypeError(f"where[{dim!r}] is a list of labels, not text: got {labels!r}")
        start: Key | None = None
        if after is not None:
            try:   # the inverse of `cursor()`: [item, the labels as JSON text]
                item_, key_ = fastjson.loads(after)
                start = (str(item_), tuple(str(x) for x in fastjson.loads(key_)))
            except (ValueError, TypeError, IndexError, KeyError, RecursionError):
                raise ValueError(f"{after!r} is not a cursor from this store") from None
        wanted_where = {dim: [str(x) for x in labels] for dim, labels in (where or {}).items()}
        asked = list(dict.fromkeys(items))
        with self._read() as cur:
            version = self._current(cur, name)
            known = {r[0] for r in cur.execute("SELECT name FROM item WHERE model = ? AND name IN (SELECT value FROM json_each(?))", [name, fastjson.dumps(asked)])}
            if len(known) != len(asked):
                raise tm.UnknownItem(f"{name}: no item {next(x for x in asked if x not in known)!r}")
            return self._layout.read_cells(cur, version, asked, wanted_where, start, min(limit, 2**62) if limit is not None else None)

    @staticmethod
    def cursor(cell: Mapping[str, Any]) -> str:
        """The `after` that continues a page from this cell (one `read_cells` returned). Opaque: pass it back, do not build one."""
        return fastjson.dumps([cell["item"], fastjson.dumps([str(x) for x in cell["coords"].values()])])

    def read_cell(self, name: str, item: str, coords: dict[str, str]) -> dict[str, Any]:
        """One cell with what is behind it: its history (every value entered, oldest first, with its source and commit),
        or, when calculated, its formula and the cells it reads with their current values. A cell that has no value reads as an empty
        one (no history, `v` None), whether or not the labels are the dimension's."""
        with self._read() as cur:
            version = self._current(cur, name)
            row = cur.execute("SELECT def FROM item WHERE model = ? AND name = ?", [name, item]).fetchone()
            if row is None:
                raise tm.UnknownItem(f"{name}: no item {item!r}")
            definition = fastjson.loads(row[0])
            if set(coords) != set(definition["dims"]):
                raise ValueError(f"{item} takes coords for ({', '.join(definition['dims'])}), got ({', '.join(coords)})")
            key: Key = (item, tuple(str(coords[x]) for x in definition["dims"]))
            messages = dict(cur.execute("SELECT commit_id, message FROM commit_info WHERE model = ?", [name]).fetchall())
            history = [{"commit": c, "message": messages.get(c) or "", "value": None if v is None else fastjson.loads(v), "nil": v is None,
                        "source": fastjson.loads(src) if src else None}
                       for c, v, src in self._layout.history(cur, version, key)]
            held = self._layout.entered_commit(cur, version, key)   # a cleared cell keeps its history but has no value now
            last = next((h for h in history if h["commit"] == held), None)
            own = last["value"] if last and isinstance(last["value"], dict) else None
            out: dict[str, Any] = {"item": item, "coords": coords, "history": history,
                                   "formula": calc.formula_text(own["formula"]) if own else calc.formula_text(definition.get("formula"))}
            if own is not None or (last is None and definition.get("formula") is not None):   # calculated: by its own formula or the item's
                got = self._layout.calc_state(cur, version, key)
                state, value, err = got if got else ("missing", None, None)
                out |= {"kind": "calc", "v": fastjson.loads(value) if value else None, "err": err, "reads": [],
                        **({"nil": True} if state == "nil" else {})}
                with self._read_lock:   # a model of its own, not the writer's: a read of a cell never waits for a write
                    model = self._reader_model(name, version, cur)
                    model.seed(replace=True)
                    if own is not None:
                        model.seed(entered=[(item, coords, tm.model._value_from_data({"formula": own["formula"]}))])
                    reads = model.cell_reads(item, **{x: str(coords[x]) for x in definition["dims"]})
                    model.seed(replace=True)
                    sources = [(s_item, dict(zip(model.items[s_item].dims, s_labels, strict=True)), tuple(str(x) for x in s_labels))
                               for s_item, s_labels in reads]
                for s_item, s_coords, s_labels in sources:
                    out["reads"].append({"item": s_item, "coords": s_coords, **self._layout.current(cur, version, (s_item, s_labels))})
                return out
        out |= {"kind": "entered", "v": last["value"] if last else None, **({"nil": True} if last and last["nil"] else {}),
                "source": last["source"] if last else None}
        return out

    def check_failures(self, name: str) -> list[dict[str, Any]]:
        """The failing runs of the model's checks as of its latest commit: `{check_id, at, why, cells}`."""
        with self._read() as cur:
            rows = self._layout.check_failures(cur, self._current(cur, name))
        return [{"check_id": c, "at": dict(fastjson.loads(rk)), "why": why, "cells": fastjson.loads(cells)} for c, rk, why, cells in rows]


__all__ = ["LogProblem", "PersistentStore"]
