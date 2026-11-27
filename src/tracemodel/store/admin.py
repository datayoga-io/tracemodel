"""Looking after a store: `verify`, `rebuild`, `convert` (the plan's U10). `python -m tracemodel.store` exposes them.

    verify(root, name)    the log, the index's coverage and the stored calculated values, against a fresh build
    rebuild(root, name)   the index again from the log, swapped in whole
    convert(root, name, definition, values)   a model file and its values file as one load commit

`verify` is the integrity check of the plan's KTD5: the log is the record, the index is derived, and a derived value that
differs from what the log makes is a divergence. It does not sign or anchor the log (see the plan's open questions): a
chain id catches an altered record, not a log rewritten from its start.

Memory of `verify` (what it is bounded by):
  * the log is read one line at a time; what is kept is the chain heads, the set of commit ids (a few dozen bytes per
    commit) and the ids of the changes of the commit being read (one commit: a bulk load is one commit, so this is the
    number of its changes);
  * the fresh index is built by `build_index`, which holds a block and a commit, never the model;
  * the comparison is DuckDB's, with `memory_limit` set (`memory_mb`, default 256) and `temp_directory` inside the
    temporary build directory, so a join or sort larger than that spills to disk;
  * Python holds eight bytes per commit (the parent of each, to walk a head's ancestry) and at most `examples`
    divergences. So it scales with the number of commits and the configured examples, not with the number of cells.
The temporary directory (`<model>/.verify-XXXX`: the symlinked log, the fresh index and the spill; owner only, and it holds
a lock its run keeps) is removed when verify returns or fails, and by the next open of the model if the process was killed. It is on the model's disk and holds about the size of the index.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from array import array
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import DefinitionError, TraceModelError
from ..lockfile import make_live_dir
from ..log import FORMAT as LOG_FORMAT
from ..log import ROOT, Change, Commit, LogError, _parse, _record, chain_id
from . import UnknownModel, load
from . import index as ix
from .events import emit
from .log_store import LogStore, log_path, model_dir

__all__ = ["Problem", "RebuildResult", "VerifyReport", "convert", "rebuild", "verify", "verify_dir"]

DEFAULT_EXAMPLES = 10
DEFAULT_MEMORY_MB = 256
RETRIES = 3             # tries when a compaction replaces files while the stored index is read


# == the report ================================================================
@dataclass
class Problem:
    """One thing `verify` found. `kind` is log, torn_tail, index, divergence or rebuild; `offset` is the log byte offset of
    the first damaged record (kind log); `count` and `examples` say how many rows differ and show some of them."""

    kind: str
    message: str
    offset: int | None = None
    count: int = 0
    examples: list[dict[str, Any]] = field(default_factory=list)

    def __str__(self) -> str:
        lines = [f"{self.kind}: {self.message}"]
        for e in self.examples:
            lines.append(f"    {e['table']} {e['key']}: stored {e['stored']}, fresh {e['fresh']}")
        if self.count > len(self.examples):
            lines.append(f"    ... {self.count - len(self.examples)} more")
        return "\n".join(lines)


@dataclass
class VerifyReport:
    problems: list[Problem] = field(default_factory=list)
    records: int = 0           # log records checked
    commits: int = 0
    heads: int = 0             # branch heads whose values were compared
    health: str = ""           # Current, Behind, Stale or NotIndexed
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.problems

    def __str__(self) -> str:
        head = (f"{'ok' if self.ok else 'NOT ok'}: {self.records} log records, {self.commits} commits, index {self.health}, "
                f"{self.heads} branch heads compared, {self.seconds:.1f}s")
        return "\n".join([head, *(str(p) for p in self.problems)])


# == the log ===================================================================
def _scan_log(path: Path, report: VerifyReport) -> bool:
    """Check every record of the log, one line at a time: its checksum, its shape, its chain id (named after the record
    before it of its kind) and, for a commit, its parent and the changes it names. Adds the first damage to `report` and
    returns False, else True. A torn tail (a crash mid-write) is a `torn_tail` problem and the log up to it is fine."""
    prev = {"change": ROOT, "ref": ROOT, "review": ROOT}
    commits: set[str] = set()
    pending, last_change = 0, ""
    offset = 0
    try:
        f = open(path, "rb")  # noqa: SIM115 - closed below
    except OSError as e:
        report.problems.append(Problem("log", f"{path}: cannot be read ({e})"))
        return False
    with f:
        for number, line in enumerate(f, 1):
            def damaged(why: str, at: int = offset, n: int = number) -> bool:
                report.problems.append(Problem("log", f"record {n} at byte offset {at}: {why}", offset=at))
                return False
            data = _parse(line)
            if data is None:
                if not line.endswith(b"\n"):
                    report.problems.append(Problem("torn_tail", f"the last line (byte offset {offset}) is cut short: a "
                                                   "write was interrupted; the next writer cuts it", offset=offset))
                    return True
                return damaged("its checksum or layout does not match: the record was changed or damaged")
            if number == 1:
                found = data.get("format")
                if data.get("kind") != "header" or not str(found).startswith("tracemodel-log/"):
                    return damaged(f"not a tracemodel log (header {data!r})")
                if found != LOG_FORMAT:
                    return damaged(f"this is a {found} log and this version reads {LOG_FORMAT}; "
                                   "logs in earlier formats are not read")
                offset += len(line)
                continue
            try:
                record = _record(data)
            except (LogError, TraceModelError, KeyError, TypeError, ValueError, AttributeError) as e:
                return damaged(f"it is not a valid record ({type(e).__name__}: {e})")
            previous = record.parent if isinstance(record, Commit) else prev[record.kind]
            expected = chain_id(previous, record.payload())
            if record.id != expected:
                return damaged(f"record {record.id[:8]} does not match its contents (expected {expected[:8]}): "
                               "the log was changed after it was written")
            if isinstance(record, Change):
                prev["change"] = record.id
                pending += 1
                last_change = record.id
            elif isinstance(record, Commit):
                if record.parent != ROOT and record.parent not in commits:
                    return damaged(f"commit {record.id[:8]} follows an unknown commit {record.parent[:8]}")
                if record.count < 1 or record.count > pending or record.last != last_change:
                    return damaged(f"commit {record.id[:8]} names {record.count} changes ending at {record.last[:8]}, "
                                   "which are not the changes just before it")
                pending -= record.count
                commits.add(record.id)
                report.commits += 1
            else:
                prev[record.kind] = record.id
            report.records += 1
            offset += len(line)
    if pending:
        report.problems.append(Problem("torn_tail", f"{pending} changes at the end of the log have no commit after them "
                                       "(an interrupted commit): the next writer cuts them", offset=offset))
    return True


# == the comparison ============================================================
def _lit(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _side(con: Any, md: Path, p: str) -> None:
    """Views `<p>_<table>` over the model's index as a reader sees it: its segments and the tail blocks that hold."""
    m = ix.read_manifest(md)
    segments, tails = ix.manifest_paths(md, m)
    scan = ix.scan_tails(tails)
    spec = ", ".join(f"'{c}': '{ix.column_type(c)}'" for c in ("b", "t", *ix.COLUMNS))
    cols = ", ".join(_q(c) for c in ("t", *ix.COLUMNS))
    parts = []
    if tails:
        files = "[" + ", ".join(_lit(str(t.resolve())) for t in tails) + "]"
        parts.append(f"SELECT {cols} FROM read_json({files}, format = 'newline_delimited', ignore_errors = true, "
                     f"columns = {{{spec}}}) WHERE t <> 'marker' AND b <= {int(scan.valid_seq)}")
    if segments:
        files = "[" + ", ".join(_lit(str(s.resolve())) for s in segments) + "]"
        parts.append(f"SELECT {cols} FROM read_parquet({files}, union_by_name = true)")
    if not parts:
        parts.append(f"SELECT {', '.join(f'NULL::{ix.column_type(c)} AS {_q(c)}' for c in ('t', *ix.COLUMNS))} WHERE false")
    con.execute(f"CREATE VIEW {p}_rows AS " + " UNION ALL ".join(parts))
    for table, columns in ix.TABLES.items():
        con.execute(f"CREATE VIEW {p}_{table} AS SELECT {', '.join(_q(c) for c in columns)} FROM {p}_rows "
                    f"WHERE t = {_lit(table)}")


# table -> (how a row is named, the columns that must agree, whether a head's ancestry decides what is seen)
_VERSIONED = {   # the latest row of each key within a head's ancestry
    "cell": (("item", "key"), ("value", "source", "commit", "cleared")),
    "calc": (("item", "key"), ("state", "value", "error", "commit")),
    "check_run": (("check_id", "run_key"), ("passed", "why", "cells", "commit")),
}
_FOLDED = {   # every row of the ancestry, since a definition is the fold of them all in order
    "definition": (("kind", "name", "ord", "n"), ("definition", "removed", "error", "commit")),
}
_GLOBAL = {   # not a head's: every row up to the ordinal the stored index reaches
    "commit": (("id",), ("ordinal", "parent", "depth", "author", "at", "message", "count", "last", "info", "log_off")),
    "ref_move": (("id",), ("ordinal", "name", "expected", "target", "author", "at", "note")),
    "review": (("id",), ("ordinal", "branch", "scope", "action", "actor", "at", "head", "note")),
}


def _visible(p: str, table: str, keys: tuple[str, ...], mode: str, bound: int) -> str:
    if mode == "versioned":
        return (f'SELECT * EXCLUDE (rn) FROM (SELECT x.*, row_number() OVER (PARTITION BY {", ".join(map(_q, keys))} '
                f'ORDER BY "ord" DESC) AS rn FROM {p}_{table} x WHERE "ord" IN (SELECT "ord" FROM anc)) WHERE rn = 1')
    if mode == "folded":
        return f'SELECT * FROM {p}_{table} WHERE "ord" IN (SELECT "ord" FROM anc)'
    return f'SELECT * FROM {p}_{table} WHERE "ordinal" <= {int(bound)}'


def _diff(table: str, keys: tuple[str, ...], values: tuple[str, ...], mode: str, bound: int, limit: int
          ) -> str:
    """SQL for the rows the stored and the fresh index disagree on (one has it and the other not, or a column differs),
    each as the key columns, then the stored value columns, then the fresh ones, with the total in the last column."""
    on = " AND ".join(f"s.{_q(k)} = f.{_q(k)}" for k in keys)
    differ = " OR ".join(f"s.{_q(v)} IS DISTINCT FROM f.{_q(v)}" for v in values)
    first = _q(keys[0])
    select = ", ".join([*(f"coalesce(s.{_q(k)}, f.{_q(k)})::VARCHAR AS {_q('k_' + k)}" for k in keys),
                        f"(s.{first} IS NOT NULL) AS in_stored", f"(f.{first} IS NOT NULL) AS in_fresh",
                        *(f"s.{_q(v)}::VARCHAR AS {_q('s_' + v)}" for v in values),
                        *(f"f.{_q(v)}::VARCHAR AS {_q('f_' + v)}" for v in values)])
    sql = (f"WITH s AS ({_visible('s', table, keys, mode, bound)}), f AS ({_visible('f', table, keys, mode, bound)}) "
           f"SELECT {select}, count(*) OVER () AS total FROM s FULL OUTER JOIN f ON {on} "
           f"WHERE s.{first} IS NULL OR f.{first} IS NULL OR {differ} LIMIT {int(limit)}")
    return sql


def _say(v: Any) -> str:
    return "(none)" if v is None else str(v)


def _differences(con: Any, table: str, keys: tuple[str, ...], values: tuple[str, ...], mode: str, bound: int,
                 examples: int) -> tuple[int, list[dict[str, Any]]]:
    # LIMIT 0 would hide the total, so ask for at least one row
    sql = _diff(table, keys, values, mode, bound, max(examples, 1))
    rows = con.execute(sql).fetchall()
    if not rows:
        return 0, []
    total = int(rows[0][-1])
    shown = []
    for r in rows[:examples]:
        n = len(keys)
        key = str(r[0]) if n == 1 else "[" + ", ".join(str(r[i]) for i in range(n)) + "]"
        flags = r[n:n + 2]
        stored_vals = r[n + 2:n + 2 + len(values)]
        fresh_vals = r[n + 2 + len(values):n + 2 + 2 * len(values)]
        if not flags[0] or not flags[1]:
            stored = "(no such row)" if not flags[0] else ", ".join(f"{v}={_say(x)}" for v, x in zip(values, stored_vals, strict=True))
            fresh = "(no such row)" if not flags[1] else ", ".join(f"{v}={_say(x)}" for v, x in zip(values, fresh_vals, strict=True))
        else:
            parts = [(v, a, b) for v, a, b in zip(values, stored_vals, fresh_vals, strict=True) if a != b]
            stored = ", ".join(f"{v}={_say(a)}" for v, a, _ in parts)
            fresh = ", ".join(f"{v}={_say(b)}" for v, _, b in parts)
        shown.append({"table": table, "key": key, "stored": stored, "fresh": fresh})
    return total, shown


def _connect(allowed: list[Path], spill: Path, memory_mb: int, threads: int) -> Any:
    import duckdb

    con = duckdb.connect(":memory:", config={"autoinstall_known_extensions": False, "autoload_known_extensions": False})
    try:
        con.execute("SET threads = ?", [threads])
        con.execute("SET memory_limit = ?", [f"{int(memory_mb)}MB"])
        con.execute("SET preserve_insertion_order = false")
        con.execute("SET temp_directory = ?", [str(spill.resolve())])
        con.execute("SET allowed_directories = ?", [[str(p.resolve()) for p in allowed]])
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
    except BaseException:
        con.close()
        raise
    return con


def _ancestry(parents: array, head: int) -> list[int]:
    ords = []
    while head:
        ords.append(head)
        head = parents[head]
    return ords


def _compare(md: Path, fresh: Path, report: VerifyReport, examples: int, memory_mb: int, spill: Path) -> None:
    """Compare what a reader sees in the stored index (`md`) with the fresh one (`fresh`), as of every branch head the
    stored index lists, and the commit, ref move and review rows as a whole."""
    stored = ix.read_manifest(md)
    con = _connect([ix.index_dir(md), ix.index_dir(fresh), spill], spill, memory_mb, threads=2)
    try:
        _side(con, md, "s")
        _side(con, fresh, "f")
        for table, (keys, values) in _GLOBAL.items():
            bound = con.execute(f'SELECT coalesce(max("ordinal"), 0) FROM s_{table}').fetchone()[0]
            count, shown = _differences(con, table, keys, values, "global", bound, examples)
            if count:
                report.problems.append(Problem("divergence", f"{table} rows differ from a fresh build of the log: {count}",
                                               count=count, examples=shown))
        # the parent of each commit by ordinal, 8 bytes each: how a head's ancestry is walked
        parents = array("q", [0])
        cur = con.execute('SELECT c."ordinal", coalesce(p."ordinal", 0) FROM s_commit c LEFT JOIN s_commit p '
                          'ON c."parent" = p."id" ORDER BY c."ordinal"')
        while rows := cur.fetchmany(100_000):
            for ordinal, parent in rows:
                while len(parents) <= ordinal:
                    parents.append(0)
                parents[ordinal] = parent
        seen: set[str] = set()
        # the heads to compare come from the fresh build, which is the log's own account of them: the stored manifest's
        # branch heads are a snapshot from when it was built, and are empty after a bulk load
        heads = {**stored.branches, **ix.read_manifest(fresh).branches}
        for branch, head in sorted(heads.items()):
            if head in seen:
                continue
            seen.add(head)
            row = con.execute('SELECT "ordinal" FROM s_commit WHERE "id" = ?', [head]).fetchone()
            if row is None:
                report.problems.append(Problem("index", f"branch {branch!r} points at {head[:12]}, "
                                               "a commit the index does not hold"))
                continue
            ords = _ancestry(parents, row[0])
            con.execute('CREATE OR REPLACE TEMP TABLE anc AS SELECT unnest(?::BIGINT[]) AS "ord"', [ords])
            del ords
            report.heads += 1
            for mode, tables in (("versioned", _VERSIONED), ("folded", _FOLDED)):
                for table, (keys, values) in tables.items():
                    count, shown = _differences(con, table, keys, values, mode, 0, examples)
                    if count:
                        report.problems.append(Problem(
                            "divergence", f"{table} rows as of branch {branch!r} ({head[:12]}) differ from a fresh build "
                            f"of the log: {count}", count=count, examples=shown))
    finally:
        con.close()


# == verify ====================================================================
def verify_dir(model_dir: str | Path, *, examples: int = DEFAULT_EXAMPLES, memory_mb: int = DEFAULT_MEMORY_MB) -> VerifyReport:
    """Verify the model in `model_dir` (`<root>/<name>`): the log, the index's coverage and the stored calculated values.

    1. the log, record by record (chain ids and structure), reporting the first damaged record and its offset; a damaged
       log is not read further and no value check is made;
    2. the index against the log's end (`check_health`: NotIndexed, Behind, Stale);
    3. unless the index is NotIndexed or Stale, a fresh index of the same log is built in a temporary directory (the log is
       read through a link and is not copied or written) and compared, with DuckDB set operations, with the stored index as
       of every branch head: the cell, calc, definition and check_run rows, and the commit, ref move and review rows.
    Each divergence is reported with its row and both values (up to `examples` shown, with the total). Takes no lock.
    Memory is bounded as the module's docstring says: `memory_mb` for DuckDB, the rest by the number of commits."""
    model_dir = Path(model_dir)
    report = VerifyReport()
    started = time.time()
    log = log_path(model_dir)
    if not log.is_file():
        raise UnknownModel(model_dir.name)
    log_ok = _scan_log(log, report)
    health = ix.check_health(model_dir) if _has_manifest(model_dir) else None
    if health is None:
        report.health = "NotIndexed"
        report.problems.append(Problem("index", f"{model_dir.name} has no index: build it with "
                                       f"`{ix.rebuild_command(model_dir)}`"))
    else:
        report.health = health.state.value
        if health.state is not ix.Health.Current:
            report.problems.append(Problem("index", f"index {health.state.value}: {health.reason}"))
    if log_ok and health is not None and health.state is not ix.Health.Stale:
        _values(model_dir, report, examples, memory_mb)
    report.seconds = time.time() - started
    name = model_dir.name
    emit(logging.INFO, "verify", name, f"{name}: verify {'ok' if report.ok else 'found problems'}: {report.records} records, "
         f"{report.commits} commits, {len(report.problems)} problems, {report.seconds:.3f}s", ok=report.ok,
         records=report.records, commits=report.commits, problems=len(report.problems), seconds=round(report.seconds, 4))
    for problem in report.problems:   # what each says may name rows; only its kind and count are logged
        emit(logging.WARNING, "verify_problem", name, f"{name}: verify found a {problem.kind} problem", kind=problem.kind,
             count=problem.count)
    return report


def _has_manifest(model_dir: Path) -> bool:
    try:
        ix.read_manifest(model_dir)
    except ix.IndexNotBuilt:
        return False
    except ix.ManifestError as e:
        raise ix.ManifestError(str(e)) from None
    return True


def _values(model_dir: Path, report: VerifyReport, examples: int, memory_mb: int) -> None:
    import duckdb

    tmp, alive = make_live_dir(".verify-", model_dir)
    try:
        fresh = tmp / "fresh"
        fresh.mkdir(mode=0o700)
        (fresh / "log.ndjson").symlink_to((model_dir / "log.ndjson").resolve())
        spill = tmp / "spill"
        spill.mkdir(mode=0o700)
        try:
            ix.build_index(fresh)
        except (LogError, ix.IndexProblem) as e:
            report.problems.append(Problem("rebuild", f"a fresh build of the log fails: {type(e).__name__}: {e}"))
            return
        for attempt in range(RETRIES):
            before = len(report.problems)
            heads = report.heads
            try:
                _compare(model_dir, fresh, report, examples, memory_mb, spill)
                return
            except (duckdb.IOException, FileNotFoundError, ix.IndexNotBuilt):
                # a compaction replaced files between the manifest and the read: read the manifest again
                del report.problems[before:]
                report.heads = heads
                if attempt == RETRIES - 1:
                    raise
    finally:
        os.close(alive)
        shutil.rmtree(tmp, ignore_errors=True)


def verify(root: str | Path, name: str, *, examples: int = DEFAULT_EXAMPLES,
           memory_mb: int = DEFAULT_MEMORY_MB) -> VerifyReport:
    """Verify model `name` of the store at `root` (see `verify_dir`). Raises ModelNameError or UnknownModel."""
    return verify_dir(_model(root, name), examples=examples, memory_mb=memory_mb)


def _model(root: str | Path, name: str) -> Path:
    path = model_dir(root, name)
    if not log_path(path).is_file():
        raise UnknownModel(f"{name} (no model of that name under {root})")
    return path


# == rebuild ===================================================================
@dataclass(frozen=True)
class RebuildResult:
    commits: int
    offset: int
    removed: list[str]


def rebuild_dir(model_dir: str | Path, *, timeout: float | None = None) -> RebuildResult:
    model_dir = Path(model_dir)
    if not log_path(model_dir).is_file():
        raise UnknownModel(model_dir.name)
    kwargs = {} if timeout is None else {"timeout": timeout}
    started = time.monotonic()
    before = _listed(model_dir)
    manifest = ix.build_index(model_dir, **kwargs)
    now = _listed(model_dir)
    removed = sorted(before - now) + load.sweep(model_dir)   # and what a run that was killed left, whoever it was
    seconds = time.monotonic() - started
    emit(logging.INFO, "rebuild", model_dir.name, f"{model_dir.name}: rebuilt the index: {manifest.commits} commits, covers "
         f"the log to byte {manifest.offset}, {len(removed)} files removed, {seconds:.3f}s", commits=manifest.commits,
         offset=manifest.offset, removed=len(removed), seconds=round(seconds, 4))
    return RebuildResult(manifest.commits, manifest.offset, removed)


def _listed(model_dir: Path) -> set[str]:
    idx = ix.index_dir(model_dir)
    return {str(p.relative_to(idx)) for p in idx.rglob("*") if p.is_file()} if idx.is_dir() else set()


def rebuild(root: str | Path, name: str, *, timeout: float | None = None) -> RebuildResult:
    """Build the model's index again from its log, and swap it in whole.

    `build_index` reads the log once into a staging index, bounded in memory, and only then takes the writer lock to
    move the new files in, write the manifest and remove the files it does not list. A failure or a kill before that
    leaves the old index in place and readable (the staging directory is removed, or swept by a later rebuild). It is the
    cure for Stale (the engine version changed: every derived row is calculated again, because the build calculates
    from the log, so there is no separate calculation mode) and for NotIndexed. Raises UnknownModel, ModelNameError,
    LogError for a log that does not verify, IndexBuildError for one that does not replay, StoreBusy."""
    return rebuild_dir(_model(root, name), timeout=timeout)


# == convert ===================================================================
def _rows_of(path: Path) -> Iterator[dict[str, Any]]:
    """The rows of a values file (`Model.to_jsonl`), one line at a time: nothing is read until the load asks."""
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as e:
                raise DefinitionError(f"{path}, line {number}: not JSON ({e})") from None
            if not isinstance(row, dict):
                raise DefinitionError(f"{path}, line {number}: a value row is a JSON object")
            yield row


def convert(root: str | Path, name: str, definition: str | Path | Mapping[str, Any],
            values: str | Path | Iterable[Mapping[str, Any]], message: str | None = None, author: str = "convert") -> int:
    """Load a model definition and its values into model `name` (made if there is none) as ONE commit; returns the number
    of cells.

    `definition` is a file `Model.save` wrote, or the dict `Model.to_dict()` gives; `values` is a file `Model.to_jsonl`
    wrote (read as a stream, a line at a time, never whole), or any iterable of its rows. This is `LogStore.load`: the model
    must be empty (a model that already has a definition is refused, and nothing is written), the rows are checked as
    `set_value` checks them, and a row or definition that does not apply writes nothing. Memory is a chunk's however many
    rows there are. `message` defaults to "Load <name>"."""
    model_dir(root, name)   # a name the store will not use is refused before any file is read
    if isinstance(definition, str | Path):
        try:
            data = json.loads(Path(definition).read_text(encoding="utf-8"))
        except ValueError as e:
            raise DefinitionError(f"{definition}: not JSON ({e})") from None
        if not isinstance(data, dict):
            raise DefinitionError(f"{definition}: a model definition is a JSON object")
        definition = data
    rows: Iterable[Mapping[str, Any]]
    if isinstance(values, str | Path):
        if not Path(values).is_file():
            raise FileNotFoundError(f"{values}: no such values file")
        rows = _rows_of(Path(values))
    else:
        rows = values
    with LogStore(root) as store:
        return store.load(name, definition, rows, message, author=author).cells
