"""Reads over one model's derived index: as of a branch or a commit, filtered, paged, aggregated; check history.

`Query` answers for one model directory. It opens the index through `index.open_reader` (no lock, no writes, no
calculation), and for each head asked about it works out which commit ordinals are its ancestry, kept until the manifest,
a tail or the log changes. Every derived row carries `ord`, the ordinal of its commit, and along one lineage a later
commit has a greater ordinal. A read as of a head takes, for each cell, the row with the greatest `ord` among the commits
of that ancestry (the plan's KTD3): entered cells, calculated cells and definitions all resolve that way. The ancestry
is a few runs of consecutive ordinals (one run for a line of history), asked as `ord BETWEEN a AND b`, which Parquet
statistics can skip with and which joins nothing; a lineage of more than `_RUNS` runs is a small table of integers.

Every value that comes from a caller, the log or the index (labels, item, dimension and branch names, commit prefixes,
filters) reaches DuckDB as a bound parameter. Only identifiers fixed in this module (table names, and the ancestry
tables it names itself) and integers (ordinal bounds, positions) are put in SQL text.
"""

from __future__ import annotations

import bisect
import functools
import itertools
import json
import math
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import tracemodel as tm

from .. import errors
from ..errors import TraceModelError
from ..log import ROOT
from . import index as ix
from .calc import ckey

HOW = ("sum", "count", "min", "max", "avg")
_NUMERIC = ("int", "float")
_ANCESTRIES = 8   # heads whose ancestry is kept per model
_RUNS = 16   # an ancestry of this many runs of ordinals or fewer is asked as ranges; more, as a table of ordinals
_PINNED = 500   # a filter that names every dimension is a list of keys when it names this many cells or fewer


class QueryError(TraceModelError):
    """A read that can't be answered as asked."""


class UnknownRef(QueryError):
    """No branch, commit id or commit prefix of that name."""


class AmbiguousRef(UnknownRef):
    """A commit prefix that more than one commit starts with."""


class UnknownDimension(QueryError, errors.UnknownCoord):
    """A dimension the item (or the model) does not have."""


class CommitRow(NamedTuple):
    """One commit as the index holds it: no ops, which are read from the log at `log_off` (`count` changes)."""

    id: str
    parent: str
    depth: int
    author: str
    at: str
    message: str
    count: int
    last: str
    info: dict[str, Any]
    log_off: int | None


class ReviewRow(NamedTuple):
    """One review: who ruled (`action`: accept, reject or comment) on what (`scope`) of a branch, at which head."""

    id: str
    ordinal: int
    branch: str
    scope: str
    action: str
    actor: str
    at: str
    head: str
    note: str


_COMMIT_COLUMNS = 'id, parent, depth, author, "at", message, "count", "last", info, log_off'


def _commit_row(r: tuple) -> CommitRow:
    i, p, d, a, at, m, n, last, info, off = r
    return CommitRow(i, p, d, a, at, m or "", n, last, _decode(info) or {}, off)


class Defn:
    """A model's definition as of one head: dimensions, items and checks by name, in the order they were added."""

    def __init__(self, dimensions: dict[str, dict], items: dict[str, dict], checks: dict[str, dict], partial: bool = False):
        self.dimensions, self.items, self.checks = dimensions, items, checks
        self.partial = partial   # only the named items, and the dimension names with no labels: enough to filter and decode
        self._model: tm.Model | None = None

    def to_dict(self) -> dict[str, Any]:
        assert not self.partial, "a partial definition is not the whole model"
        return {"format": tm.model.FORMAT, "dimensions": list(self.dimensions.values()),
                "items": list(self.items.values()), "checks": list(self.checks.values())}

    def item(self, name: str) -> dict:
        try:
            return self.items[name]
        except KeyError:
            raise errors.UnknownItem(f"no item {name!r}; declared: {', '.join(self.items) or 'none'}") from None

    def model(self) -> tm.Model:
        """The definition as a `Model` with no values (built once; the caller seeds and resets it)."""
        if self._model is None:
            self._model = tm.Model.from_dict(self.to_dict())
        return self._model


@dataclass
class _Head:
    """What is kept for one head: the runs of commit ordinals that are its ancestry (or, past `_RUNS`, a table of them)
    and its definition."""

    id: str
    runs: list[tuple[int, int]]
    table: str | None = None
    defn: Defn | None = None

    def within(self, column: str) -> str:
        """SQL: `column` (an integer column named in this module) is the ordinal of a commit in the ancestry."""
        if self.table is not None:
            return f'{column} IN (SELECT ord FROM "{self.table}")'
        if not self.runs:
            return "false"
        return "(" + " OR ".join(f"{column} BETWEEN {int(a)} AND {int(b)}" for a, b in self.runs) + ")"


def _decode(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def _formula_text(f: Any) -> str | None:
    if isinstance(f, dict):
        return f.get("python") or f.get("source")
    return f


def _reading(fn: Callable[..., Any]) -> Callable[..., Any]:
    """A read: takes the model's lock and opens the index if it changed, once for the call and the reads it makes. A file
    the manifest listed can be gone when a merge replaced it after the reader opened: then open again and go once more.
    `on_behind` ("read", the default, or "raise") says what to do when the log is ahead of the index."""
    @functools.wraps(fn)
    def wrapper(self: Query, *args: Any, on_behind: str = "read", **kwargs: Any) -> Any:
        import duckdb

        if on_behind not in ("read", "raise"):
            raise QueryError(f"on_behind must be 'read' or 'raise', not {on_behind!r}")
        with self._lock:
            if self._depth:
                return fn(self, *args, **kwargs)
            for attempt in (0, 1):
                self._open(strict=on_behind == "raise")
                self._depth += 1
                try:
                    return fn(self, *args, **kwargs)
                except duckdb.IOException:
                    if attempt:
                        raise
                    self._drop()
                finally:
                    self._depth -= 1
    return wrapper


class Query:
    """Reads of one model: `<model dir>/log.ndjson` and its `index/`. Thread-safe (calls take turns)."""

    def __init__(self, model_dir: str | Path, name: str):
        self.dir, self.name = Path(model_dir), name
        self._lock = threading.RLock()
        self._reader: ix.IndexReader | None = None
        self._stamp: tuple | None = None
        self._heads: OrderedDict[str, _Head] = OrderedDict()
        self._tables = 0
        self._parents: dict[str, str] | None = None   # commit -> its parent, for the open index
        self._ordinals: dict[str, int] = {}           # commit -> its ordinal
        self._messages: dict[int, str] = {}           # ordinal -> message, of the commits a history has asked about
        self._refs: dict[str, str] | None = None      # branch -> head
        self._ids: list[str] | None = None            # the commit ids, sorted, for prefixes
        self._depth = 0
        self.behind = False                           # the log was ahead of the index when it was last opened

    # == the index, and when it has changed ==
    def _stamp_of(self, tails: Iterable[str]) -> tuple | None:
        """What says the index or the log changed: the manifest's file, each tail's size and the log's. None when
        there is no manifest."""
        try:
            m = (self.dir / ix.INDEX_DIR / ix.MANIFEST).stat()
        except FileNotFoundError:
            return None
        parts: list[Any] = [m.st_ino, m.st_mtime_ns, m.st_size]
        for n in tails:
            try:
                parts.append((n, (self.dir / ix.INDEX_DIR / n).stat().st_size))
            except FileNotFoundError:
                parts.append((n, -1))
        try:
            log = (self.dir / "log.ndjson").stat()
            parts += [log.st_size, log.st_mtime_ns]
        except FileNotFoundError:
            parts.append(None)
        return tuple(parts)

    def _open(self, strict: bool = False) -> None:
        """Open the index again if its stamp changed, which also forgets every ancestry. Raises IndexNotBuilt or
        IndexStale when there is nothing sensible to read. An index that is behind the log (a commit's few milliseconds,
        or a crash) is read as the last complete block left it, and `behind` says so; `strict` raises IndexBehind."""
        reader = self._reader
        stamp = self._stamp_of(reader.manifest.tails if reader is not None else ())
        if reader is None or stamp is None or stamp != self._stamp:
            self._drop()
            before = self._stamp_of(ix.read_manifest(self.dir).tails)   # before the open: a later change is seen next time
            self._reader, self._stamp = ix.open_reader(self.dir), before
        report = self._reader.report
        self.behind = report.state is ix.Health.Behind
        if strict or not self.behind:
            report.require_current()

    def _drop(self) -> None:
        self._heads.clear()
        self._parents = self._refs = self._ids = None
        self._ordinals = {}
        self._messages = {}
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def close(self) -> None:
        with self._lock:
            self._drop()

    def _run(self, fn: Callable[[Any], Any]) -> Any:
        """Run `fn(cursor)` on the open index."""
        assert self._reader is not None
        return fn(self._reader.con.cursor())

    # == heads ==
    def _commit_parents(self) -> dict[str, str]:
        if self._parents is None:
            rows = self._run(lambda con: con.execute('SELECT id, parent, ordinal FROM "commit"').fetchall())
            self._parents = {i: p for i, p, _ in rows}
            self._ordinals = {i: o for i, _, o in rows}
        return self._parents

    def _branch_heads(self) -> dict[str, str]:
        """Every branch that has ever moved and where it points now (ROOT: it points at nothing)."""
        if self._refs is None:
            self._refs = dict(self._run(lambda con: con.execute(
                "SELECT name, arg_max(target, ordinal) FROM ref_move GROUP BY name").fetchall()))
        return self._refs

    def _message_of(self, ords: Iterable[int]) -> dict[int, str]:
        """The messages of the commits with these ordinals, asked of the index once each while it stays open."""
        miss = sorted({o for o in ords if o not in self._messages})
        if miss:
            rows = self._run(lambda con: con.execute(
                'SELECT ordinal, message FROM "commit" WHERE ordinal IN (SELECT unnest(?::BIGINT[]))', [miss]).fetchall())
            self._messages.update((o, m or "") for o, m in rows)
        return self._messages

    @_reading
    def branches(self) -> dict[str, str]:
        """Each branch that points at a commit, and its head."""
        return {n: t for n, t in sorted(self._branch_heads().items()) if t and t != ROOT}

    @_reading
    def resolve(self, as_of: str | None) -> str | None:
        """The commit `as_of` means: a branch's head, else a commit id, else a unique prefix of one (the order
        `Repo` uses). None means the head of main, and gives None when main has no commit yet. Answered from the
        commits and ref moves read once for the open index, in Python: nothing from `as_of` reaches SQL."""
        refs = self._branch_heads()
        if as_of is None:
            head = refs.get("main")
            return head if head and head != ROOT else None
        if not isinstance(as_of, str) or not as_of:
            raise UnknownRef(f"{self.name}: {as_of!r} is not a branch, a commit id or a commit prefix")
        if as_of in refs:
            if refs[as_of] == ROOT:
                raise UnknownRef(f"{self.name}: branch {as_of!r} has no commit yet")
            return refs[as_of]
        parents = self._commit_parents()
        if as_of in parents:
            return as_of
        if self._ids is None:
            self._ids = sorted(parents)
        at = bisect.bisect_left(self._ids, as_of)
        hits = list(itertools.islice(itertools.takewhile(lambda c: c.startswith(as_of), self._ids[at:]), 2))
        if len(hits) > 1:
            raise AmbiguousRef(f"{self.name}: more than one commit starts with {as_of!r}: "
                               f"{', '.join(h[:12] for h in hits)}; give more of the id")
        if not hits:
            raise UnknownRef(f"{self.name}: {as_of!r} is not a branch ({', '.join(self.branches()) or 'none'}) "
                             "or a commit id or prefix")
        return hits[0]

    def _head(self, as_of: str | None) -> _Head | None:
        """The ancestry of a head, worked out if it is not kept. None when there is nothing to read (main, no commit)."""
        commit = self.resolve(as_of)
        return None if commit is None else self._head_at(commit)

    def _head_at(self, commit: str) -> _Head:
        """The ancestry of a commit given by its id (not by a name that could be a branch's)."""
        with self._lock:
            got = self._heads.get(commit)
            if got is not None:
                self._heads.move_to_end(commit)
                return got

            def build(con: Any) -> _Head:
                parents = self._commit_parents()
                ords, c = [], commit
                while c and c != ROOT:
                    ords.append(self._ordinals[c])
                    c = parents[c]
                ords.sort()
                runs: list[tuple[int, int]] = []
                for o in ords:
                    if runs and runs[-1][1] + 1 == o:
                        runs[-1] = (runs[-1][0], o)
                    else:
                        runs.append((o, o))
                if len(runs) <= _RUNS:
                    return _Head(commit, runs)
                self._tables += 1
                table = f"anc_{self._tables}"   # named here, never from the caller
                con.execute(f'CREATE TABLE "{table}" AS SELECT unnest(?::BIGINT[]) AS ord', [ords])
                return _Head(commit, runs, table)

            head = self._run(build)
            self._heads[commit] = head
            while len(self._heads) > _ANCESTRIES:
                _, old = self._heads.popitem(last=False)
                if old.table is not None:
                    self._run(lambda con, t=old.table: con.execute(f'DROP TABLE IF EXISTS "{t}"'))
            return head

    # == commits, for a repo ==
    @_reading
    def ref_heads(self) -> dict[str, str]:
        """Every branch that has ever moved and where it points now (ROOT: nothing, as a dropped branch does)."""
        return dict(self._branch_heads())

    @_reading
    def match(self, prefix: str) -> list[str]:
        """The commit with this id, else up to two whose ids start with `prefix` (none for an empty prefix)."""
        parents = self._commit_parents()
        if prefix in parents:
            return [prefix]
        if not prefix:
            return []
        if self._ids is None:
            self._ids = sorted(parents)
        at = bisect.bisect_left(self._ids, prefix)
        return list(itertools.islice(itertools.takewhile(lambda c: c.startswith(prefix), self._ids[at:]), 2))

    @_reading
    def commit_rows(self, ids: Iterable[str]) -> dict[str, CommitRow]:
        """The commits with these ids."""
        want = list(dict.fromkeys(ids))
        if not want:
            return {}
        rows = self._run(lambda con: con.execute(
            f'SELECT {_COMMIT_COLUMNS} FROM "commit" WHERE id IN (SELECT unnest(?::VARCHAR[]))', [want]).fetchall())
        return {r[0]: _commit_row(r) for r in rows}

    @_reading
    def lineage(self, commit: str, after_depth: int = 0) -> list[CommitRow]:
        """The commits of a commit's ancestry (itself first), newest first, deeper than `after_depth`: the commits
        after the one at that depth on the line. A row each, with no ops."""
        head = self._head_at(commit)
        rows = self._run(lambda con: con.execute(
            f'SELECT {_COMMIT_COLUMNS} FROM "commit" WHERE {head.within("ordinal")} AND depth > ? '
            "ORDER BY ordinal DESC", [int(after_depth)]).fetchall())
        return [_commit_row(r) for r in rows]

    @_reading
    def common(self, a: str, b: str) -> str | None:
        """The newest commit both ancestries hold, None when they share none."""
        ha, hb = self._head_at(a), self._head_at(b)
        rows = self._run(lambda con: con.execute(
            f'SELECT id FROM "commit" WHERE {ha.within("ordinal")} AND {hb.within("ordinal")} '
            "ORDER BY ordinal DESC LIMIT 1").fetchall())
        return rows[0][0] if rows else None

    @_reading
    def touching(self, commit: str, kind: str, name: str, key: str | None = None) -> list[str]:
        """The commits of the ancestry that wrote a row for one object, oldest first: a definition (`kind` dimension,
        item or check, and its `name`) or an entered cell (`kind` "cell", `name` the item and `key` its labels)."""
        head = self._head_at(commit)
        if kind == "cell":
            sql, params = 'SELECT DISTINCT "commit", ord FROM "cell" WHERE item = ? AND key = ? AND ', [name, key]
        else:
            sql, params = 'SELECT DISTINCT "commit", ord FROM definition WHERE kind = ? AND name = ? AND ', [kind, name]
        rows = self._run(lambda con: con.execute(f'{sql}{head.within("ord")} ORDER BY ord', params).fetchall())
        return [c for c, _ in rows]

    @_reading
    def changed(self, a: str, b: str) -> tuple[list[tuple[str, tuple[str, ...]]], list[tuple[str, tuple[str, ...]]]]:
        """The cells that may differ between two commits: those a commit in one ancestry and not the other wrote a row
        for. `(entered, calculated)` as `(item, labels)`: an entered cell is also a calculated candidate."""
        ha, hb = self._head_at(a), self._head_at(b)

        def go(con: Any) -> tuple[list, list]:
            only = f"(({ha.within('ord')} AND NOT {hb.within('ord')}) OR ({hb.within('ord')} AND NOT {ha.within('ord')}))"
            entered = con.execute(f'SELECT DISTINCT item, key FROM "cell" WHERE {only}').fetchall()
            calced = con.execute(f'SELECT DISTINCT item, key FROM "calc" WHERE {only}').fetchall()
            return entered, calced

        entered, calced = self._run(go)
        def keys(rows: list) -> list[tuple[str, tuple[str, ...]]]:
            return sorted((i, tuple(json.loads(k))) for i, k in rows)

        return keys(entered), keys([*entered, *calced])

    @_reading
    def cells_at(self, commit: str, keys: Iterable[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
        """What the commit's ancestry holds for each `(item, key)`: its latest entered row (`entered`: `(value, source,
        cleared)` or None) and its latest calculated row (`calc`: `(state, value, error)` or None)."""
        want = list(dict.fromkeys(keys))
        out: dict[tuple[str, str], dict[str, Any]] = {k: {"entered": None, "calc": None} for k in want}
        if not want:
            return out
        head = self._head_at(commit)
        pairs = "(SELECT unnest(?::VARCHAR[]) AS i, unnest(?::VARCHAR[]) AS k)"
        items, ckeys = [k[0] for k in want], [k[1] for k in want]

        def go(con: Any) -> tuple[list, list]:
            def latest(table: str, cols: str) -> list:
                return con.execute(
                    f"SELECT item, key, {cols} FROM (SELECT t.item, t.key, {', '.join('t.' + c for c in cols.split(', '))}, "
                    "row_number() OVER (PARTITION BY t.item, t.key ORDER BY t.ord DESC) AS rn "
                    f'FROM "{table}" t WHERE (t.item, t.key) IN (SELECT i, k FROM {pairs}) AND {head.within("t.ord")}) '
                    "WHERE rn = 1", [items, ckeys]).fetchall()
            return latest("cell", "value, source, cleared"), latest("calc", "state, value, error")

        entered, calced = self._run(go)
        for item, key, value, source, cleared in entered:
            out[(item, key)]["entered"] = (_decode(value), _decode(source), bool(cleared))
        for item, key, state, value, error in calced:
            out[(item, key)]["calc"] = (state, _decode(value), error)
        return out

    @_reading
    def entered_cells(self, commit: str) -> list[tuple[str, tuple[str, ...]]]:
        """Every cell with an entered value as of a commit, as `(item, labels)`."""
        head = self._head_at(commit)
        rows = self._run(lambda con: con.execute(
            "SELECT item, key FROM (SELECT t.item, t.key, t.cleared, row_number() OVER (PARTITION BY t.item, t.key "
            f'ORDER BY t.ord DESC) AS rn FROM "cell" t WHERE {head.within("t.ord")}) WHERE rn = 1 AND NOT cleared '
            "ORDER BY item, key").fetchall())
        return [(i, tuple(json.loads(k))) for i, k in rows]

    @_reading
    def calculated_cells(self, commit: str, item: str) -> list[tuple[str, ...]]:
        """The cells of `item` a formula calculates as of a commit (a calculated row that says value, nil or error, and
        no entered value over it), as their labels, in label order."""
        head = self._head_at(commit)
        flt = "(t.item = ?)"
        sql = (f"WITH {self._resolved(head, flt, flt)} SELECT key FROM r WHERE NOT entered "
               "AND state IN ('value', 'nil', 'error') ORDER BY key")
        return [tuple(json.loads(k)) for (k,) in self._run(lambda con: con.execute(sql, [item, item]).fetchall())]

    @_reading
    def entered_of(self, commit: str, item: str, formulas: bool = False) -> list[tuple[str, ...]]:
        """The labels of the cells of one item with an entered value as of a commit, oldest entry first (the commit that
        entered the cell, as it stands, since it was last cleared; then by label); with `formulas`, only those entered
        with a formula of their own."""
        head = self._head_at(commit)
        extra = " AND json_type(v) = 'OBJECT' AND json_exists(v, '$.formula')" if formulas else ""
        rows = self._run(lambda con: con.execute(
            "SELECT key FROM (SELECT key, arg_max(cleared, ord) AS gone, arg_max(value, ord) AS v, "
            "min(ord) FILTER (WHERE ord > lc) AS made FROM (SELECT t.key, t.value, t.cleared, t.ord, "
            "max(CASE WHEN t.cleared THEN t.ord ELSE -1 END) OVER (PARTITION BY t.key) AS lc "
            f'FROM "cell" t WHERE t.item = ? AND {head.within("t.ord")}) GROUP BY key) '
            f"WHERE NOT gone{extra} ORDER BY made, key", [item]).fetchall())
        return [tuple(json.loads(k)) for (k,) in rows]

    @_reading
    def readers(self, commit: str, keys: Iterable[tuple[str, tuple[str, ...]]]) -> set[tuple[str, tuple[str, ...]]]:
        """The cells the dependency edges of a commit's ancestry say read one of `keys` directly (a superset is safe: an
        edge is never dropped from the answer, only ever added)."""
        want = list(dict.fromkeys((i, ckey(labels)) for i, labels in keys))
        if not want:
            return set()
        head = self._head_at(commit)
        pairs = "(SELECT unnest(?::VARCHAR[]) AS i, unnest(?::VARCHAR[]) AS k)"
        rows = self._run(lambda con: con.execute(
            "SELECT DISTINCT dst_item, dst_key FROM edge WHERE dst_kind = 'cell' AND (src_item, src_key) IN "
            f"(SELECT i, k FROM {pairs}) AND {head.within('ord')}", [[w[0] for w in want], [w[1] for w in want]]).fetchall())
        return {(i, tuple(json.loads(k))) for i, k in rows}

    @_reading
    def reviews(self, branch: str) -> list[ReviewRow]:
        """The reviews of a branch, in the order they were written."""
        rows = self._run(lambda con: con.execute(
            'SELECT id, ordinal, branch, scope, action, actor, "at", head, note FROM review WHERE branch = ? '
            "ORDER BY ordinal", [branch]).fetchall())
        return [ReviewRow(*r[:8], r[8] or "") for r in rows]

    @_reading
    def contained(self, head: str, commits: Iterable[str]) -> set[str]:
        """Which of `commits` are in the ancestry of `head` (itself included)."""
        h = self._head_at(head)
        self._commit_parents()
        want = [c for c in dict.fromkeys(commits) if c in self._ordinals]
        if h.table is None:
            return {c for c in want if any(a <= self._ordinals[c] <= b for a, b in h.runs)}
        got = self._run(lambda con: con.execute(
            f'SELECT ord FROM "{h.table}" WHERE ord IN (SELECT unnest(?::BIGINT[]))',
            [[self._ordinals[c] for c in want]]).fetchall())
        have = {o for (o,) in got}
        return {c for c in want if self._ordinals[c] in have}

    # == the definition ==
    @_reading
    def definition(self, as_of: str | None = None) -> Defn:
        head = self._head(as_of)
        if head is None:
            return Defn({}, {}, {})
        if head.defn is None:
            def go(con: Any) -> Defn:
                # every definition row of the ancestry, in the order written, folded as a model folds its ops: a name
                # keeps its place when it changes, and goes to the end when it is removed and added again
                rows = con.execute(
                    "SELECT d.kind, d.name, d.definition, d.removed FROM definition d "
                    f"WHERE {head.within('d.ord')} ORDER BY d.ord, d.n").fetchall()
                parts: dict[str, dict[str, dict]] = {"dimension": {}, "item": {}, "check": {}}
                for kind, name, data, removed in rows:
                    if removed:
                        parts[kind].pop(name, None)
                    else:
                        parts[kind][name] = json.loads(data)
                return Defn(parts["dimension"], parts["item"], parts["check"])
            head.defn = self._run(go)
        return head.defn

    def _items_definition(self, as_of: str | None, names: Sequence[str]) -> Defn | None:
        """The definition of just `names` (and the names of the dimensions), as of a head. A read of a few items parses
        a few definitions: the whole model's is thousands of rows of JSON, and costs that on every cold open. None when
        there is nothing to read. Raises UnknownItem for a name the head has no item of."""
        head = self._head(as_of)
        if head is None:
            return None
        if head.defn is not None:   # the whole definition is already worked out for this head
            return head.defn
        wanted = list(dict.fromkeys(names))

        def go(con: Any) -> Defn:
            latest = (f"SELECT kind, name, definition, removed, row_number() OVER (PARTITION BY kind, name "
                      f"ORDER BY d.ord DESC, d.n DESC) AS rn FROM definition d WHERE {head.within('d.ord')}")
            items = con.execute(
                f"SELECT name, definition FROM ({latest} AND kind = 'item' AND name IN (SELECT unnest(?::VARCHAR[]))) "
                "WHERE rn = 1 AND NOT removed", [wanted]).fetchall()
            dims = con.execute(f"SELECT name FROM ({latest} AND kind = 'dimension') WHERE rn = 1 AND NOT removed").fetchall()
            return Defn({n: {} for (n,) in dims}, {n: json.loads(d) for n, d in items}, {}, partial=True)
        got = self._run(go)
        for n in wanted:
            if n not in got.items:
                raise errors.UnknownItem(f"no item {n!r}")
        return got

    # == the filter on labels ==
    @staticmethod
    def _filter(defn: Defn, items: Sequence[str], where: Mapping[str, Iterable[str]] | None, alias: str
                ) -> tuple[str, list[Any]]:
        """`(sql, params)`: the rows of `items` whose labels are among those `where` lists for a dimension. An item
        that has no such dimension is not narrowed by it."""
        where = {d: [str(x) for x in labels] for d, labels in (where or {}).items()}
        for d in where:
            if d not in defn.dimensions:
                raise UnknownDimension(f"no dimension {d!r}; declared: {', '.join(defn.dimensions) or 'none'}")
        terms: list[str] = []
        params: list[Any] = []
        groups: dict[tuple, list[str]] = {}   # items narrowed by the same dimensions at the same places share one term
        for item in items:
            dims = defn.item(item)["dims"]
            combos = [list(dict.fromkeys(where[d])) for d in dims] if dims and all(d in where for d in dims) else None
            if combos is not None and math.prod(map(len, combos)) <= _PINNED:
                # every dimension named, a few cells: ask for their keys, which a segment's statistics can skip to
                keys = [ckey(c) for c in itertools.product(*combos)]
                key_term = f"{alias}.key IN ({', '.join('?' * len(keys))})" if keys else "false"
                terms.append(f"({alias}.item = ? AND {key_term})")
                params += [item, *keys]
                continue
            groups.setdefault(tuple((d, dims.index(d)) for d in where if d in dims), []).append(item)
        for narrowed, names in groups.items():
            # one membership test for the whole group: a term per item is an OR of thousands that every row is tried against
            term, p = [f"list_contains(?::VARCHAR[], {alias}.item)"], [names]
            for d, at in narrowed:
                term.append(f"list_contains(?::VARCHAR[], json_extract_string({alias}.key, ?))")
                p += [where[d], f"$[{at}]"]
            terms.append("(" + " AND ".join(term) + ")")
            params += p
        return ("(" + " OR ".join(terms) + ")" if terms else "false"), params

    @staticmethod
    def _resolved(head: _Head, flt_e: str, flt_c: str) -> str:
        """SQL for the CTE `r` of the cells as of a head: one row per cell with `state` (value, nil, error), `v` (JSON
        text), `err` and `entered`. An entered value wins over a calculated one; a cleared or formula cell is calculated."""
        return (
            f'e AS (SELECT item, key, value, source, cleared FROM (SELECT t.item, t.key, t.value, t.source, t.cleared, '
            f'row_number() OVER (PARTITION BY t.item, t.key ORDER BY t.ord DESC) AS rn '
            f'FROM "cell" t WHERE {flt_e} AND {head.within("t.ord")}) WHERE rn = 1), '
            f'c AS (SELECT item, key, state, value, error FROM (SELECT t.item, t.key, t.state, t.value, t.error, '
            f'row_number() OVER (PARTITION BY t.item, t.key ORDER BY t.ord DESC) AS rn '
            f'FROM "calc" t WHERE {flt_c} AND {head.within("t.ord")}) WHERE rn = 1), '
            "j AS (SELECT coalesce(e.item, c.item) AS item, coalesce(e.key, c.key) AS key, "
            "(e.item IS NOT NULL AND NOT e.cleared AND NOT coalesce(json_type(e.value) = 'OBJECT' "
            "AND json_exists(e.value, '$.formula'), false)) AS entered, e.value AS ev, "
            "c.state AS cs, c.value AS cv, c.error AS cerr FROM e FULL JOIN c ON e.item = c.item AND e.key = c.key), "
            "r AS (SELECT item, key, entered, "
            "CASE WHEN entered THEN (CASE WHEN ev IS NULL THEN 'nil' ELSE 'value' END) ELSE cs END AS state, "
            "CASE WHEN entered THEN ev ELSE cv END AS v, CASE WHEN entered THEN NULL ELSE cerr END AS err FROM j)")

    # == cells ==
    @_reading
    def read_cells(self, items: Iterable[str], where: Mapping[str, Iterable[str]] | None = None, as_of: str | None = None,
                   limit: int | None = None, offset: int | None = None) -> list[dict[str, Any]]:
        """The cells of `items` as of a head, entered and calculated, ordered by item (as listed) and labels:
        `{item, coords, v}` plus `nil: True` for a nil cell and `err` for a cell whose formula failed."""
        wanted = list(dict.fromkeys(items))
        head = self._head(as_of)
        if head is None:
            return []
        defn = self._items_definition(as_of, wanted)
        flt, fp = self._filter(defn, wanted, where, "t")
        if not wanted:
            return []
        sql = (f"WITH {self._resolved(head, flt, flt)} SELECT item, key, state, v, err FROM r "
               "WHERE state IN ('value', 'nil', 'error') ORDER BY list_position(?::VARCHAR[], item), key")
        params: list[Any] = [*fp, *fp, wanted]
        if limit is not None or offset:
            sql += " LIMIT ? OFFSET ?"
            params += [limit if limit is not None else 2**62, offset or 0]
        rows = self._run(lambda con: con.execute(sql, params).fetchall())
        out = []
        for item, key, state, v, err in rows:
            dims = defn.items[item]["dims"]
            out.append({"item": item, "coords": dict(zip(dims, json.loads(key), strict=True)), "v": _decode(v),
                        **({"nil": True} if state == "nil" else {}), **({"err": err} if state == "error" else {})})
        return out

    @_reading
    def aggregate(self, item: str, by: Sequence[str] = (), where: Mapping[str, Iterable[str]] | None = None,
                  how: str = "sum", as_of: str | None = None) -> dict[str, Any]:
        """One item's values as of a head, grouped by dimensions: `{item, how, by, groups, errors}`, each group
        `{by: {dimension: label}, v, n, errors}`. `n` counts the cells that have a value; nil and missing cells are
        skipped and cells whose formula failed are counted in `errors`, not in `v`. No cells, no groups."""
        if how not in HOW:
            raise QueryError(f"how must be one of {', '.join(HOW)}, not {how!r}")
        head = self._head(as_of)
        by = list(by)
        out: dict[str, Any] = {"item": item, "how": how, "by": by, "groups": [], "errors": 0}
        if head is None:
            return out | {"behind": self.behind}
        defn = self._items_definition(as_of, [item])
        spec = defn.item(item)
        for d in by:
            if d not in spec["dims"]:
                raise UnknownDimension(f"{item} has no dimension {d!r}; it has ({', '.join(spec['dims'])})")
        if how != "count" and spec["dtype"] not in _NUMERIC:
            raise QueryError(f"{item} holds {spec['dtype']} values: {how} needs numbers (count works on any)")
        flt, fp = self._filter(defn, [item], where, "t")
        groups = "".join(f", json_extract_string(key, ?) AS g{i}" for i, _ in enumerate(by))
        gp = [f"$[{spec['dims'].index(d)}]" for d in by]
        gnames = ", ".join(f"g{i}" for i in range(len(by)))
        agg = {"sum": "sum(x)", "count": "count(*)", "min": "min(x)", "max": "max(x)", "avg": "avg(x)"}[how]
        sql = (f"WITH {self._resolved(head, flt, flt)}, "
               f"s AS (SELECT state, try_cast(v AS DOUBLE) AS x{groups} FROM r WHERE state IN ('value', 'error')) "
               f"SELECT {agg} FILTER (WHERE state = 'value'), count(*) FILTER (WHERE state = 'value'), "
               f"count(*) FILTER (WHERE state = 'error'){''.join(f', g{i}' for i in range(len(by)))} "
               "FROM s" + (f" GROUP BY {gnames} ORDER BY {gnames}" if by else ""))
        rows = self._run(lambda con: con.execute(sql, [*fp, *fp, *gp]).fetchall())
        for row in rows:
            v, n, errs, labels = row[0], row[1], row[2], row[3:]
            if not n and not errs:
                continue   # the one row a total makes of no cells
            out["groups"].append({"by": dict(zip(by, labels, strict=True)), "v": v if n else None, "n": n, "errors": errs})
            out["errors"] += errs
        return out | {"behind": self.behind}

    @_reading
    def cells(self, commit: str | None = None) -> list[dict[str, Any]]:
        """The entered values as `to_jsonl` rows: the latest of each cell as of main, or those written by one commit
        (a branch name, id or prefix). A cleared cell has no row."""
        head = self._head(None if commit is None else commit)
        if head is None:
            return []
        defn = self.definition(None if commit is None else commit)
        if commit is None:
            sql = (f'SELECT item, key, value, source FROM (SELECT t.*, row_number() OVER (PARTITION BY t.item, t.key '
                   f'ORDER BY t.ord DESC) AS rn FROM "cell" t WHERE {head.within("t.ord")}) '
                   "WHERE rn = 1 AND NOT cleared ORDER BY item, key")
            params: list[Any] = []
        else:
            sql = ('SELECT item, key, value, source FROM "cell" WHERE "commit" = ? AND NOT cleared ORDER BY item, key')
            params = [head.id]
        out = []
        for item, key, value, source in self._run(lambda con: con.execute(sql, params).fetchall()):
            if item not in defn.items:
                continue
            v = _decode(value)
            row = {"line_item": item, "coords": dict(zip(defn.items[item]["dims"], json.loads(key), strict=True)),
                   "source": _decode(source)}
            out.append(row | (v if isinstance(v, dict) else {"value": v}))
        return out

    @_reading
    def commits(self, as_of: str | None = None) -> list[tuple[str, str]]:
        """The commits behind a head (default: main), oldest first, as `(id, message)`."""
        head = self._head(as_of)
        if head is None:
            return []
        rows = self._run(lambda con: con.execute(
            f'SELECT id, message FROM "commit" WHERE {head.within("ordinal")} ORDER BY ordinal').fetchall())
        return [(i, m or "") for i, m in rows]

    @_reading
    def counts(self, as_of: str | None = None) -> tuple[Defn, int]:
        """The definition and the number of entered cells as of a head."""
        head = self._head(as_of)
        if head is None:
            return Defn({}, {}, {}), 0
        n = self._run(lambda con: con.execute(
            f'SELECT count(*) FROM (SELECT t.cleared, row_number() OVER (PARTITION BY t.item, t.key ORDER BY t.ord DESC) AS rn '
            f'FROM "cell" t WHERE {head.within("t.ord")}) WHERE rn = 1 AND NOT cleared').fetchone()[0])
        return self.definition(as_of), n

    # == one cell ==
    def _one(self, head: _Head, item: str, key: str) -> dict[str, Any]:
        """The value of one cell as of a head, entered or calculated: `{v}` plus `nil` or `err`."""
        flt = "(t.item = ? AND t.key = ?)"
        sql = (f"WITH {self._resolved(head, flt, flt)} SELECT state, v, err FROM r "
               "WHERE state IN ('value', 'nil', 'error')")
        rows = self._run(lambda con: con.execute(sql, [item, key, item, key]).fetchall())
        if not rows:
            return {"v": None}
        state, v, err = rows[0]
        return {"v": _decode(v), **({"nil": True} if state == "nil" else {}), **({"err": err} if state == "error" else {})}

    @_reading
    def read_cell(self, item: str, coords: Mapping[str, str], as_of: str | None = None) -> dict[str, Any]:
        """One cell with what is behind it. `history` is every version of the cell along the head's ancestry, oldest
        first (`commit`, `message`, `value`, `nil`, `source`, `cleared`). A calculated cell has its `formula`, its value
        and `reads`, the cells it reads with their values; an entered cell has its value and source."""
        head = self._head(as_of)
        if head is None:
            raise UnknownRef(f"{self.name}: no commit yet")
        defn = self.definition(as_of)
        spec = defn.item(item)
        if set(coords) != set(spec["dims"]):
            raise ValueError(f"{item} takes coords for ({', '.join(spec['dims'])}), got ({', '.join(coords)})")
        coords = {d: str(coords[d]) for d in spec["dims"]}
        key = ckey(coords[d] for d in spec["dims"])
        rows = self._run(lambda con: con.execute(
            'SELECT t."commit", t.ord, t.value, t.source, t.cleared FROM "cell" t '
            f'WHERE t.item = ? AND t.key = ? AND {head.within("t.ord")} ORDER BY t.ord',
            [item, key]).fetchall())
        messages = self._message_of(o for _, o, *_ in rows)
        history = [{"commit": c, "message": messages[o], "value": _decode(v), "nil": v is None and not cleared,
                    "source": _decode(src), "cleared": bool(cleared)} for c, o, v, src, cleared in rows]
        last = history[-1] if history and not history[-1]["cleared"] else None
        own = last["value"] if last and isinstance(last["value"], dict) and "formula" in last["value"] else None
        out: dict[str, Any] = {"item": item, "coords": coords, "history": history,
                               "formula": _formula_text(own["formula"]) if own else _formula_text(spec.get("formula"))}
        if own is not None or (last is None and spec.get("formula") is not None):   # by its own formula or the item's
            now = self._one(head, item, key)
            out |= {"kind": "calc", "v": now["v"], "err": now.get("err"), "reads": [],
                    **({"nil": True} if now.get("nil") else {})}
            sources = []
            try:
                model = defn.model()
                with self._lock:
                    model.seed(replace=True)
                    try:
                        if own is not None:
                            model.seed(entered=[(item, coords, tm.model._value_from_data({"formula": own["formula"]}))])
                        reads = model.cell_reads(item, **coords)
                    finally:
                        model.seed(replace=True)
                    sources = [(s, dict(zip(model.items[s].dims, labels, strict=True)), ckey(labels)) for s, labels in reads]
            except errors.DefinitionError:
                pass   # a formula the guard refuses (it came from a log or an index edited by hand): the cell is stored as
                #        an error, which `err` says, and it reads nothing
            for s_item, s_coords, s_key in sources:
                out["reads"].append({"item": s_item, "coords": s_coords, **self._one(head, s_item, s_key)})
            return out | {"behind": self.behind}
        out |= {"kind": "entered", "v": last["value"] if last else None, **({"nil": True} if last and last["nil"] else {}),
                "source": last["source"] if last else None, "behind": self.behind}
        return out

    # == checks ==
    @_reading
    def check_failures(self, as_of: str | None = None) -> list[dict[str, Any]]:
        """The failing runs of the checks as of a head: `{check_id, at, why, cells}`."""
        head = self._head(as_of)
        if head is None:
            return []
        defn = self.definition(as_of)
        rows = self._run(lambda con: con.execute(
            "SELECT check_id, run_key, why, cells FROM (SELECT t.check_id, t.run_key, t.why, t.cells, t.passed, "
            "row_number() OVER (PARTITION BY t.check_id, t.run_key ORDER BY t.ord DESC) AS rn "
            f'FROM check_run t WHERE {head.within("t.ord")}) WHERE rn = 1 AND NOT passed '
            "ORDER BY check_id, run_key").fetchall())
        return [{"check_id": c, "at": dict(json.loads(rk)), "why": why, "cells": _decode(cells)}
                for c, rk, why, cells in rows if c in defn.checks]

    @_reading
    def check_history(self, check_id: str, as_of: str | None = None) -> list[dict[str, Any]]:
        """Every recorded result of one check along a head's ancestry, oldest first:
        `{commit, message, at, passed, why, cells}`."""
        head = self._head(as_of)
        if head is None:
            return []
        rows = self._run(lambda con: con.execute(
            'SELECT t."commit", t.ord, t.run_key, t.passed, t.why, t.cells FROM check_run t '
            f'WHERE t.check_id = ? AND {head.within("t.ord")} ORDER BY t.ord, t.run_key',
            [check_id]).fetchall())
        messages = self._message_of(o for _, o, *_ in rows)
        if not rows and check_id not in self.definition(as_of).checks:
            raise errors.UnknownItem(f"no check {check_id!r}")
        return [{"commit": c, "message": messages[o], "at": dict(json.loads(rk)), "passed": p, "why": why,
                 "cells": _decode(cells)} for c, o, rk, p, why, cells in rows]
