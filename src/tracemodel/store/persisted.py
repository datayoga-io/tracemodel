"""The index on disk, as a writer sees it: the state an `IndexBuilder` resumes from, asked for by key.

`PersistedState` answers over one open `IndexReader`, for one lineage at a time (the ancestry of the commit given to
`set_lineage`, kept as the temporary table `anc`). Every answer is the latest row among the commits of that lineage
(the plan's KTD3), in the forms the builder keeps its own state in, so a commit derived over this state is derived
exactly as one built from the whole log. Every value from a caller or the index reaches DuckDB as a bound parameter;
only table names fixed in this module are put in SQL text.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from typing import Any, NamedTuple

import tracemodel as tm

from ..log import ROOT
from . import calc
from . import index as ix

_CLEARED = ix._CLEARED   # a cell entered and then cleared: the builder's own marker
_PAIRS = "(SELECT unnest(?::VARCHAR[]) AS i, unnest(?::VARCHAR[]) AS j) w"


def entry_state(value: Any, source: Any) -> dict[str, Any]:
    """An entered cell as `Op.new` spells it: the value or formula, and its source."""
    if isinstance(value, dict) and "formula" in value:
        return {**value, "source": source}
    return {"value": value, "source": source}


def _text(v: Any) -> Any:
    return None if v is None else json.loads(v)


def _pairs(keys: Collection[Any], split: Any) -> list[list[str]]:
    rows = [split(k) for k in keys]
    return [[r[0] for r in rows], [r[1] for r in rows]]


def _cell_pair(k: calc.Key) -> tuple[str, str]:
    return k[0], calc.ckey(k[1])


class Tips(NamedTuple):
    """Where an index stands: each branch's head, how many commits, ref moves and reviews it holds, and the last id of
    each of the log's three chains (changes, ref moves, reviews), which the next record of each is named from."""

    heads: dict[str, str]
    counts: dict[str, int]
    last: dict[str, str]


def read_tips(con: Any) -> Tips:
    """`Tips` of the index `con` reads, in a few aggregate queries that read no commit's parent or any cell."""
    heads = dict(con.execute("SELECT name, arg_max(target, ordinal) FROM ref_move GROUP BY name").fetchall())
    one = con.execute(
        'SELECT (SELECT count(*) FROM "commit"), (SELECT coalesce(max(ordinal), 0) FROM ref_move), '
        '(SELECT coalesce(max(ordinal), 0) FROM review), (SELECT arg_max("last", ordinal) FROM "commit"), '
        "(SELECT arg_max(id, ordinal) FROM ref_move), (SELECT arg_max(id, ordinal) FROM review)").fetchone()
    return Tips(heads, {"commit": one[0], "ref": one[1], "review": one[2]},
                {"change": one[3] or ROOT, "ref": one[4] or ROOT, "review": one[5] or ROOT})


class PersistedState:
    """The commits, branch heads, counters and rows an open index holds. Not thread-safe: one writer call owns it."""

    def __init__(self, reader: ix.IndexReader):
        self.reader, self.con = reader, reader.con
        rows = self.con.execute('SELECT id, parent, depth FROM "commit"').fetchall()
        self.parents: dict[str, str] = {i: p for i, p, _ in rows}
        self.depths: dict[str, int] = {i: d for i, _, d in rows}
        tips = read_tips(self.con)
        self.heads, self.counts, self.last = tips.heads, tips.counts, tips.last
        self._top: str | None = None
        self.set_lineage(ROOT)

    def close(self) -> None:
        self.reader.close()

    # == the lineage ==
    def chain(self, top: str) -> list[str]:
        """`top` and its ancestors, newest first."""
        out, c = [], top
        while c != ROOT:
            out.append(c)
            c = self.parents[c]
        return out

    def set_lineage(self, top: str) -> None:
        """Answer as of the commit `top` (ROOT: an empty index)."""
        if top == self._top:
            return
        self.con.execute('CREATE OR REPLACE TEMP TABLE anc AS SELECT ordinal AS ord FROM "commit" '
                         "WHERE id IN (SELECT unnest(?::VARCHAR[]))", [self.chain(top)])
        self._top = top

    # == what the builder asks ==
    def definition(self) -> tuple[dict[str, Any], dict[str, str]]:
        """The definition as `Model.to_dict()` writes it, and why the guard refused each item formula it refused (the
        refused formula is left off the item, as the builder leaves it)."""
        rows = self.con.execute(
            "SELECT kind, name, definition, error FROM (SELECT d.kind, d.name, d.definition, d.removed, d.error, "
            "d.ord, d.n, row_number() OVER (PARTITION BY d.kind, d.name ORDER BY d.ord DESC, d.n DESC) AS rn "
            'FROM definition d JOIN anc k ON d.ord = k.ord) WHERE rn = 1 AND NOT removed ORDER BY ord, n').fetchall()
        parts: dict[str, dict[str, Any]] = {"dimension": {}, "item": {}, "check": {}}
        refused: dict[str, str] = {}
        for kind, name, data, error in rows:
            data = json.loads(data)
            if kind == "item" and error is not None:
                refused[name] = error
                data = {k: v for k, v in data.items() if k not in ("formula", "env")}
            parts[kind][name] = data
        return ({"format": tm.model.FORMAT, "dimensions": list(parts["dimension"].values()),
                 "items": list(parts["item"].values()), "checks": list(parts["check"].values())}, refused)

    def _latest(self, table: str, cols: str, part: str, on: str, keys: list[list[str]]) -> list[tuple]:
        return self.con.execute(
            f"SELECT {cols} FROM (SELECT t.*, row_number() OVER (PARTITION BY {part} ORDER BY t.ord DESC) AS rn "
            f'FROM "{table}" t JOIN anc k ON t.ord = k.ord JOIN {_PAIRS} ON {on}) WHERE rn = 1', keys).fetchall()

    def entered(self, keys: list[calc.Key]) -> dict[calc.Key, Any]:
        out: dict[calc.Key, Any] = {}
        if not keys:
            return out
        for item, key, value, cleared in self._latest("cell", "item, key, value, cleared", "t.item, t.key",
                                                      "t.item = w.i AND t.key = w.j", _pairs(keys, _cell_pair)):
            v = _text(value)
            out[(item, tuple(json.loads(key)))] = (_CLEARED if cleared else ("f", v) if isinstance(v, dict) and "formula" in v
                                                   else ("v", v))
        return out

    def entry_states(self, keys: list[calc.Key]) -> dict[calc.Key, dict[str, Any] | None]:
        """Each cell's entered state as `Op.new` spells it (None: cleared or never entered)."""
        out: dict[calc.Key, dict[str, Any] | None] = {}
        if keys:
            for item, key, value, source, cleared in self._latest("cell", "item, key, value, source, cleared", "t.item, t.key",
                                                                  "t.item = w.i AND t.key = w.j", _pairs(keys, _cell_pair)):
                out[(item, tuple(json.loads(key)))] = None if cleared else entry_state(_text(value), _text(source))
        return out

    def definition_states(self, names: Collection[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        """The definition of each `(kind, name)` as `Op.new` spells it; a missing or removed one is absent."""
        if not names:
            return {}
        rows = self.con.execute(
            "SELECT kind, name, definition, removed FROM (SELECT d.kind, d.name, d.definition, d.removed, "
            "row_number() OVER (PARTITION BY d.kind, d.name ORDER BY d.ord DESC, d.n DESC) AS rn "
            'FROM definition d JOIN anc k ON d.ord = k.ord JOIN '
            "(SELECT unnest(?::VARCHAR[]) AS i, unnest(?::VARCHAR[]) AS j) w ON d.kind = w.i AND d.name = w.j) WHERE rn = 1",
            _pairs(list(names), lambda n: n)).fetchall()
        return {(kind, name): json.loads(data) for kind, name, data, removed in rows if not removed}

    def calc(self, keys: list[calc.Key]) -> dict[calc.Key, tuple[str, Any]]:
        out: dict[calc.Key, tuple[str, Any]] = {}
        if not keys:
            return out
        for item, key, state, value, error in self._latest("calc", "item, key, state, value, error", "t.item, t.key",
                                                           "t.item = w.i AND t.key = w.j", _pairs(keys, _cell_pair)):
            out[(item, tuple(json.loads(key)))] = (state, error if state == "error" else _text(value))
        return out

    def runs(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        out: dict[tuple[str, str], tuple[bool, str | None, str | None]] = {}
        if not keys:
            return out
        for cid, rk, passed, why, cells in self._latest("check_run", "check_id, run_key, passed, why, cells",
                                                        "t.check_id, t.run_key", "t.check_id = w.i AND t.run_key = w.j",
                                                        _pairs(keys, lambda k: k)):
            out[(cid, rk)] = (passed, why, None if cells is None else json.dumps(json.loads(cells)))
        return out

    def formula_keys(self) -> list[calc.Key]:
        """Cells that were ever entered with a formula in this lineage (the builder checks each is one still)."""
        rows = self.con.execute(
            'SELECT DISTINCT t.item, t.key FROM "cell" t JOIN anc k ON t.ord = k.ord WHERE t.value IS NOT NULL '
            "AND json_type(t.value) = 'OBJECT' AND json_exists(t.value, '$.formula')").fetchall()
        return [(i, tuple(json.loads(k))) for i, k in rows]

    def calc_candidates(self, items: Collection[str]) -> list[calc.Key]:
        """Cells of `items` that have any calculated row in this lineage."""
        if not items:
            return []
        rows = self.con.execute('SELECT DISTINCT t.item, t.key FROM "calc" t JOIN anc k ON t.ord = k.ord '
                                "WHERE t.item IN (SELECT unnest(?::VARCHAR[]))", [list(items)]).fetchall()
        return [(i, tuple(json.loads(k))) for i, k in rows]

    def failing_runs(self) -> list[tuple[str, str]]:
        """Check runs that failed at some commit of this lineage (the builder checks each still does)."""
        return self.con.execute('SELECT DISTINCT t.check_id, t.run_key FROM check_run t JOIN anc k ON t.ord = k.ord '
                                "WHERE NOT t.passed").fetchall()

    def _edges(self, kind: str, keys: Collection[calc.Key]) -> list[tuple[str, str, str, str]]:
        keys = list(keys)
        out: list[tuple[str, str, str, str]] = []
        for i in range(0, len(keys), calc.CHUNK):
            out += self.con.execute(
                'SELECT DISTINCT e.src_item, e.src_key, e.dst_item, e.dst_key FROM edge e JOIN anc k ON e.ord = k.ord '
                f"JOIN {_PAIRS} ON e.src_item = w.i AND e.src_key = w.j WHERE e.dst_kind = '{kind}'",   # kind: fixed here
                _pairs(keys[i:i + calc.CHUNK], _cell_pair)).fetchall()
        return out

    def readers(self, keys: Collection[calc.Key]) -> set[calc.Key]:
        """The cells any edge in this lineage says read one of `keys`."""
        return {(i, tuple(json.loads(k))) for _, _, i, k in self._edges("cell", keys)}

    def run_readers(self, keys: Collection[calc.Key]) -> set[tuple[str, str]]:
        """The check runs any edge in this lineage says read one of `keys`."""
        return {(i, k) for _, _, i, k in self._edges("check", keys)}

    def readers_by(self, keys: Collection[calc.Key]) -> dict[calc.Key, set[calc.Key]]:
        """`readers`, for each of `keys` on its own (a key nothing reads is not in the answer)."""
        out: dict[calc.Key, set[calc.Key]] = {}
        for si, sk, i, k in self._edges("cell", keys):
            out.setdefault((si, tuple(json.loads(sk))), set()).add((i, tuple(json.loads(k))))
        return out

    def run_readers_by(self, keys: Collection[calc.Key]) -> dict[calc.Key, set[tuple[str, str]]]:
        """`run_readers`, for each of `keys` on its own (a key nothing reads is not in the answer)."""
        out: dict[calc.Key, set[tuple[str, str]]] = {}
        for si, sk, i, k in self._edges("check", keys):
            out.setdefault((si, tuple(json.loads(sk))), set()).add((i, k))
        return out
