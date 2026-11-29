"""A second `Layout`, in plain dictionaries, to prove the seam: the engine and the contract suite must pass on it as on the SQLite one.

It keeps nothing on disk (the engine's file holds only the definitions and commits) and it is not meant to be fast; it is the
shortest thing that satisfies `tracemodel.store.layouts.Layout`, written against the interface and nothing else.
"""

from __future__ import annotations

import copy
from collections.abc import Collection, Iterable, Iterator, Mapping
from typing import Any

from tracemodel.store import fastjson
from tracemodel.store.calc import CellWrites, Definition, Dirty, Key, Marks, Run, RunWrites
from tracemodel.store.layouts import Entry, Layout, LayoutState
from tracemodel.values import NIL


def _is_formula(text: str | None) -> bool:
    return text is not None and text[:1] == "{"


class _Model:
    def __init__(self) -> None:
        self.order: dict[Key, int] = {}                       # the order cells were first stored: the layout's stable order
        self.cell: dict[Key, tuple[str | None, int]] = {}      # current entered value (JSON text) and its commit
        self.history: dict[Key, dict[int, tuple[str | None, str | None]]] = {}
        self.calc: dict[Key, tuple[str, str | None, str | None, int]] = {}
        self.edges: dict[Key, set[Key]] = {}                   # a cell read -> the cells that read it
        self.reads: dict[Key, set[Key]] = {}                   # a cell -> the cells it reads
        self.check_edges: dict[Key, set[tuple[str, str]]] = {}
        self.runs: dict[tuple[str, str], tuple[bool, str | None, str | None, int]] = {}

    def seen(self, key: Key) -> None:
        self.order.setdefault(key, len(self.order))


class DictLayout(Layout):
    name = "dict"

    def __init__(self) -> None:
        self.models: dict[int, _Model] = {}          # what readers see: only ever replaced whole, by `release`
        self.defs: dict[int, Definition] = {}
        self._work: dict[int, _Model] | None = None   # what the write in progress is making: staged until it commits

    def _w(self) -> dict[int, _Model]:
        return self._work if self._work is not None else self.models

    def create(self, tx: Any) -> None:
        pass

    def begin(self) -> None:
        self._work = copy.deepcopy(self.models)

    def release(self) -> None:
        if self._work is not None:
            self.models, self._work = self._work, None

    def abort(self) -> None:
        self._work = None

    def create_model(self, tx: Any, d: Definition) -> None:
        self._w()[d.version] = _Model()
        self.defs[d.version] = d

    def finish_model(self, tx: Any, d: Definition, index_dimensions: Collection[str] | None) -> None:
        pass

    def drop_model(self, tx: Any, version: int) -> None:
        self._w().pop(version, None)

    def state(self, tx: Any, d: Definition) -> LayoutState:
        return _State(self._w()[d.version], d)

    def cell_count(self, tx: Any, version: int) -> int:
        return len(self._w()[version].cell)

    def read_cells(self, tx: Any, version: int, items: Collection[str], where: Mapping[str, list[str]], after: Key | None,
                   limit: int | None) -> list[dict[str, Any]]:
        m = self.models[version]
        d = self.defs[version]
        if after is not None and after not in m.order:
            raise ValueError(f"{after!r} is not a cursor from this store")
        out: list[dict[str, Any]] = []
        for item in sorted(set(items)):
            if item not in d.dims or (after is not None and item < after[0]):
                continue
            dims = d.dims[item]
            if any(dim not in dims for dim in where):
                continue
            rows = []
            for key in sorted((k for k in m.order if k[0] == item), key=m.order.__getitem__):
                if after is not None and item == after[0] and m.order[key] <= m.order[after]:
                    continue
                if any(key[1][dims.index(dim)] not in labels for dim, labels in where.items()):
                    continue
                cell = m.cell.get(key)
                if cell is not None and not _is_formula(cell[0]):
                    rows.append((key, cell[0], cell[0] is None, None))
                elif key in m.calc and m.calc[key][0] not in ("missing", "entered"):
                    state, value, err, _c = m.calc[key]
                    rows.append((key, value, state == "nil", err if state == "error" else None))
            for key, value, nil, err in rows[: None if limit is None else max(limit - len(out), 0)]:
                out.append({"item": item, "coords": dict(zip(dims, key[1], strict=True)), "v": None if value is None else fastjson.loads(value),
                            **({"nil": True} if nil else {}), **({"err": err} if err is not None else {})})
        return out

    def history(self, tx: Any, version: int, key: Key) -> list[tuple[int, str | None, str | None]]:
        return [(c, v, s) for c, (v, s) in sorted(self.models[version].history.get(key, {}).items())]

    def cleared(self, tx: Any, version: int) -> list[Key]:
        m = self.models[version]
        return sorted(k for k in m.history if k not in m.cell)

    def entered_commit(self, tx: Any, version: int, key: Key) -> int | None:
        cell = self.models[version].cell.get(key)
        return None if cell is None else cell[1]

    def current(self, tx: Any, version: int, key: Key) -> dict[str, Any]:
        m = self.models[version]
        cell = m.cell.get(key)
        if cell is not None and not _is_formula(cell[0]):
            return {"v": None if cell[0] is None else fastjson.loads(cell[0]), **({"nil": True} if cell[0] is None else {})}
        got = m.calc.get(key)
        if got and got[0] not in ("missing", "entered"):
            return {"v": fastjson.loads(got[1]) if got[1] else None, **({"err": got[2]} if got[0] == "error" else {}), **({"nil": True} if got[0] == "nil" else {})}
        return {"v": None}

    def calc_state(self, tx: Any, version: int, key: Key) -> tuple[str, str | None, str | None] | None:
        got = self.models[version].calc.get(key)
        return None if got is None else got[:3]

    def entries(self, tx: Any, version: int, commit: int | None) -> list[tuple[Key, str | None, str | None]]:
        m = self.models[version]
        out = []
        for key in sorted(m.history, key=m.order.__getitem__):
            if commit is None:
                if key not in m.cell:   # cleared: it has history, and no value now
                    continue
                c = m.cell[key][1]
                out.append((key, m.cell[key][0], m.history[key][c][1]))
            elif commit in m.history[key]:
                out.append((key, *m.history[key][commit]))
        return out

    def check_failures(self, tx: Any, version: int) -> list[tuple[str, str, str | None, str | None]]:
        return [(cid, rk, why, cells) for (cid, rk), (passed, why, cells, _c) in self.models[version].runs.items() if not passed]


class _State(LayoutState):
    def __init__(self, m: _Model, d: Definition):
        self.m, self.d = m, d
        self.changed: set[Key] = set()
        self.own: set[Key] = set()

    def definition(self) -> Definition:
        return self.d

    def begin_write(self) -> None:
        self.changed, self.own = set(), set()

    def put(self, entries: Iterable[Entry], track: bool) -> int:
        m, new = self.m, 0
        for e in entries:
            m.seen(e.key)
            had = m.cell.get(e.key)
            if track:
                new += had is None
                self.changed.add(e.key)
                if (had is not None and _is_formula(had[0])) or _is_formula(e.value):
                    self.own.add(e.key)
            m.history.setdefault(e.key, {})[e.commit] = (e.value, e.source)
            if had is None or e.commit >= had[1]:
                m.cell[e.key] = (e.value, e.commit)
        return new

    def clear(self, keys: Iterable[Key], track: bool) -> int:
        removed = 0
        for k in keys:
            had = self.m.cell.pop(k, None)
            if had is None:
                continue
            removed += 1
            if track:
                self.changed.add(k)
                if _is_formula(had[0]):
                    self.own.add(k)
        return removed

    def apply(self, w: CellWrites | RunWrites) -> None:
        m = self.m
        if isinstance(w, CellWrites):
            for r in sorted(w.rows, key=lambda r: r["key"]):   # in an order of its own: the rows come from sets
                m.seen(r["key"])
                m.calc[r["key"]] = (r["state"], None if r["value"] is None else fastjson.dumps(r["value"]), r["err"], r["commit_id"])
            for dst in w.drop_edges_to:
                for src in m.reads.pop(dst, set()):
                    m.edges[src].discard(dst)
            for src, dst in w.edges:
                m.edges.setdefault(src, set()).add(dst)
                m.reads.setdefault(dst, set()).add(src)
        else:
            for r in w.rows:
                m.runs[(r["check_id"], r["run_key"])] = (bool(r["passed"]), r["why"], r["cells"], r["commit_id"])
            for src, cid, rk in w.edges:
                m.check_edges.setdefault(src, set()).add((cid, rk))

    def entered(self, keys: Collection[Key]) -> dict[Key, Any]:
        return {k: (NIL if self.m.cell[k][0] is None else fastjson.loads(self.m.cell[k][0])) for k in keys if k in self.m.cell}

    def calculated(self, keys: Collection[Key]) -> dict[Key, tuple[str, Any]]:
        out = {}
        for k in keys:
            if k in self.m.calc:
                state, value, err, _c = self.m.calc[k]
                out[k] = (state, err if state == "error" else (fastjson.loads(value) if value else None))
        return out

    def dirty(self) -> Dirty:
        m, reached, todo = self.m, set(), list(self.changed)
        while todo:
            k = todo.pop()
            if k not in reached:
                reached.add(k)
                todo += m.edges.get(k, ())
        runs = sorted({r for k in reached for r in m.check_edges.get(k, ())})
        return _Dirty(sorted(reached, key=lambda k: m.order.get(k, -1)), runs, self.own)

    def check_runs(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], tuple[bool, str | None, str | None]]:
        return {k: self.m.runs[k][:3] for k in keys if k in self.m.runs}

    def begin_load(self) -> Marks:
        return _Marks()

    def formula_cells(self, item: str) -> Iterator[Key]:
        yield from sorted((k for k, v in self.m.cell.items() if k[0] == item and _is_formula(v[0])), key=self.m.order.__getitem__)


class _Marks(Marks):
    def __init__(self) -> None:
        self.marked: set[Key] = set()

    def has(self, key: Key) -> bool:
        return key in self.marked

    def among(self, keys: Collection[Key]) -> set[Key]:
        return {k for k in keys if k in self.marked}

    def add(self, keys: Iterable[Key]) -> None:
        self.marked.update(keys)

    def clear(self, item: str) -> None:
        self.marked = {k for k in self.marked if k[0] != item}


class _Dirty(Dirty):
    def __init__(self, cells: list[Key], runs: list[tuple[str, str]], own: set[Key]):
        self.todo, self.done, self._runs, self._own = cells, set(), runs, own
        self.all = set(cells)

    def next(self, n: int) -> set[Key]:
        return set([k for k in self.todo if k not in self.done][:n])

    def unsettled(self, key: Key) -> bool:
        return key in self.all and key not in self.done

    def settle(self, keys: Iterable[Key]) -> None:
        self.done.update(keys)

    def own(self, keys: Collection[Key]) -> set[Key]:
        return {k for k in keys if k in self._own}

    def runs(self, n: int) -> Iterator[list[Run]]:
        for i in range(0, len(self._runs), n):
            yield [(cid, dict(fastjson.loads(rk))) for cid, rk in self._runs[i:i + n]]
