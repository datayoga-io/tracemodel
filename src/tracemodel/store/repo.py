"""`StoreRepo`: the read half of the `Repo` API, answered from a model's derived index and never by replaying its log.

    repo = LogStore(root).repo("plan", author="oren")
    repo.log()                     # the commits of the checked-out branch, newest first
    repo.diff("main", "high-qty", calculated=True)
    repo.at(commit).get("price", term="T1")

Opening one reads the manifest only. Each read goes to the rows it needs: the commits and ref moves for names, heads,
`log`, `show`, `branch_point`; the entered and calculated rows for `history`, `diff`, `conflicts` and a view's `get`; the
definition rows for the definition. A commit's ops, the one thing the index does not keep whole (a cell row has the new
value and not the old), are read from the log at the commit's `log_off` and only for that commit. `log` therefore returns
commits whose `ops` are read when asked for (`LazyOps`: it has a length, iterates, compares to a tuple), so a long branch
costs its commit rows and not its ops.

`at(commit)` is a `StoreView`, a read-only model of that commit. It implements the library's state reader
(`tracemodel.state`), so `ops.state` and `diff.diff` run on it exactly as on a `Model`: one piece of logic for both.

The writes of `Repo` (`commit`, `new_branch`, `checkout`, `drop_branch`, `rebase`, `review` and what follows it, `model`,
`status`, `discard`) are not here: they are plan unit U9 and raise `NotImplementedError` saying so.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from ..diff import Diff, diff
from ..errors import DefinitionError, MissingValue, TraceModelError
from ..log import ROOT, Change, Commit, LogError, LogFile
from ..model import _NOT_NUMBERS, Model, _fmt, _value_from_data
from ..ops import Op, same, state
from ..repo import MAIN, CommitInfo, Conflict, Version
from ..state import Changed
from ..values import NIL
from .calc import _decode, ckey
from .query import CommitRow, Query

if TYPE_CHECKING:
    from .log_store import LogStore

__all__ = ["LazyOps", "StoreRepo", "StoreView"]

_KEEP = 8   # views kept for reading
_ASKED = 20_000   # cells asked of the index in one query
_CHUNK = 500   # ops whose cells are asked of the index together
_WRITES = ("add_dimension", "update_dimension", "remove_dimension", "add_coords", "remove_coords", "add_item",
           "update_item", "set_formula", "remove_item", "add_check", "remove_check", "set_value", "clear_value")


class LazyOps(Sequence):
    """A commit's ops, read from the log when asked for and never kept: its length is the commit's `count`, so asking
    how many changes a commit made reads nothing. Compares equal to a tuple of the same ops."""

    __slots__ = ("_read", "_row")

    def __init__(self, row: CommitRow, read: Callable[[CommitRow], list[Op]]):
        self._row, self._read = row, read

    def __len__(self) -> int:
        return self._row.count

    def __getitem__(self, i: Any) -> Any:
        ops = self._read(self._row)
        return tuple(ops[i]) if isinstance(i, slice) else ops[i]

    def __iter__(self) -> Iterator[Op]:
        return iter(self._read(self._row))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (tuple, list, LazyOps)):
            return tuple(self) == tuple(other)
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"<LazyOps {self._row.count} changes of {self._row.id[:8]}>"


class StoreView:
    """A model at one commit, read from the store: read-only, and nothing of it is held but what was asked for.

    It reads as a `Model` does where `Repo.at` is read: `get`, `item`, `dimensions`, `items`, `checks`, `to_dict`, and
    `precedents`; and it implements the state reader (`tracemodel.state`). The definition is held as a `Model` with no
    values (the size of the definition, not of the data); every value is one the index is asked for, the cells asked
    together are answered together (`prime`), and a cell's answer is kept for this view."""

    def __init__(self, query: Query, commit: str):
        self._q, self.commit = query, commit
        self._model: Model | None = None
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._seeded: set[tuple[str, tuple[str, ...]]] = set()

    # == the definition ==
    def _definition(self) -> Model:
        if self._model is None:
            model = Model.from_dict(self._q.definition(self.commit).to_dict())
            model._readonly = f"it is the model at commit {self.commit[:8]}"
            self._model = model
        return self._model

    @property
    def dimensions(self) -> dict[str, Any]:
        return self._definition().dimensions

    @property
    def items(self) -> dict[str, Any]:
        return self._definition().items

    @property
    def checks(self) -> dict[str, Any]:
        return self._definition().checks

    def item(self, name: str) -> Any:
        return self._definition().item(name)

    def to_dict(self) -> dict[str, Any]:
        """The definition as `Model.to_dict` writes it."""
        return self._q.definition(self.commit).to_dict()

    def __getattr__(self, name: str) -> Any:
        if name in _WRITES:
            raise DefinitionError(f"this model is read-only: it is the model at commit {self.commit[:8]}; "
                                  "change the branch's model, repo.model")
        raise AttributeError(name)

    # == the cells ==
    def prime(self, keys: Sequence[tuple[str, tuple[str, ...]]]) -> None:
        """Ask the index for these cells, `(item, labels)`, at once: later reads of them cost nothing."""
        want = [(i, ckey(labels)) for i, labels in keys if isinstance(i, str) and (i, ckey(labels)) not in self._rows]
        for at in range(0, len(want), _ASKED):
            self._rows.update(self._q.cells_at(self.commit, want[at:at + _ASKED]))

    def _cell(self, item: str, labels: tuple[str, ...]) -> dict[str, Any] | None:
        if not isinstance(item, str) or not all(isinstance(x, str) for x in labels):
            return None   # a cell is entered under text labels
        self.prime([(item, labels)])
        return self._rows[(item, ckey(labels))]

    def _entered(self, item: str, labels: tuple[str, ...]) -> tuple[Any, Any] | None:
        """(value, source) of the entered row, None when nothing is entered (or it was cleared)."""
        row = self._cell(item, labels)
        e = None if row is None else row["entered"]
        return None if e is None or e[2] else (e[0], e[1])

    def get(self, line_item: str, **coords: str) -> Any:
        """The cell's value, as `Model.get` gives it: entered or calculated; a nil cell gives 0 (a nil date, tm.NIL)."""
        item = self.item(line_item)
        key, full = self._definition()._key(line_item, coords)
        row = self._cell(line_item, key[1])
        entered = self._entered(line_item, key[1])
        if entered is not None and not (isinstance(entered[0], dict) and "formula" in entered[0]):
            raw = entered[0]
            value = NIL if raw is None else _decode(item.dtype, raw, line_item)
        else:
            c = row["calc"] if row else None
            if c is None or c[0] in ("missing", "entered"):
                formula = (entered[0] if entered is not None else None) or item.formula
                raise MissingValue(f"{line_item}{_fmt(full)} has no value" if formula is None else
                                   f"{line_item}{_fmt(full)}: its formula {formula!r} reads a cell with no value")
            if c[0] == "error":
                raise TraceModelError(f"{line_item}{_fmt(full)}: {c[2]}")
            value = NIL if c[0] == "nil" else _decode(item.dtype, c[1], line_item)
        return 0 if value is NIL and item.dtype not in _NOT_NUMBERS else value

    def check_failures(self) -> list[dict[str, Any]]:
        """The failing check runs at this commit: `{check_id, at, why, cells}` (from the stored runs)."""
        return self._q.check_failures(self.commit)

    # == the state reader (tracemodel.state) ==
    def entered_data(self, item: str, labels: tuple[str, ...]) -> dict[str, Any] | None:
        if item not in self.items:
            return None
        e = self._entered(item, labels)
        if e is None:
            return None
        value, source = e
        return {**value, "source": source} if isinstance(value, dict) and "formula" in value else {"value": value, "source": source}

    def entered_keys(self) -> list[tuple[str, tuple[str, ...]]]:
        return [(i, labels) for i, labels in self._q.entered_cells(self.commit) if i in self.items]

    def calculated_labels(self, item: str) -> list[tuple[tuple[str, str], ...]]:
        it = self.items.get(item)
        if it is None:
            return []
        return [tuple(zip(it.dims, labels, strict=True)) for labels in self._q.calculated_cells(self.commit, item)]

    def calculated_value(self, item: str, cell: tuple[tuple[str, str], ...]) -> Any:
        it = self.items.get(item)
        if it is None or tuple(d for d, _ in cell) != it.dims:
            return None
        labels = tuple(label for _, label in cell)
        row = self._cell(item, labels)
        if row is None or any(label not in self.dimensions[d] for d, label in cell):
            return None
        e = row["entered"]
        if e is not None and not e[2] and not (isinstance(e[0], dict) and "formula" in e[0]):
            return None   # an entered value, not a calculated one
        c = row["calc"]
        if c is None or c[0] not in ("value", "nil"):
            return None
        return NIL if c[0] == "nil" else _decode(it.dtype, c[1], item)

    def changed_cells(self, other: Any) -> Changed | None:
        """The cells a commit in only one of the two ancestries wrote a row for; None for a state of another kind."""
        if not isinstance(other, StoreView) or other._q is not self._q:
            return None
        entered, calculated = self._q.changed(self.commit, other.commit)
        self.prime(calculated)
        other.prime(calculated)
        return Changed(entered, calculated)

    def precedents(self, line_item: str, deep: bool = False, **coords: str) -> list[Any]:
        """The cells this cell's formula can read, as `Model.precedents` gives them: from the formula's source, so no
        value is needed, only which cells hold a formula of their own, which are read for the cells reached."""
        model = self._definition()
        key, _ = model._key(line_item, coords)
        frontier, seen = [key], {key}
        while frontier:
            self._seed(model, frontier)
            reached = []
            for k in frontier:
                for r in model._precedent_keys(k):
                    if r not in seen and r[0] != "check":
                        seen.add(r)
                        reached.append(r)
            frontier = reached if deep else []
        return model.precedents(line_item, deep, **coords)

    def _seed(self, model: Model, keys: list[tuple[str, tuple[str, ...]]]) -> None:
        """Put the entered values of these cells in the definition model, so a cell with a formula of its own reads
        what it says, and one entered over a formula reads nothing."""
        fresh = [k for k in keys if k not in self._seeded]
        self.prime(fresh)
        for k in fresh:
            self._seeded.add(k)
            e = self._entered(*k)
            if e is None:
                continue
            try:
                value = _value_from_data(e[0]) if isinstance(e[0], dict) and "formula" in e[0] else (NIL if e[0] is None else e[0])
                model.seed(entered=[(k[0], dict(zip(model.items[k[0]].dims, k[1], strict=True)), value)])
            except TraceModelError:
                continue   # a formula the guard refuses reads nothing

    def __repr__(self) -> str:
        return f"<StoreView at {self.commit[:8]}>"


class StoreRepo:
    """The read half of `Repo`, over one model of a `LogStore`. See the module docstring."""

    def __init__(self, store: LogStore, name: str, author: str, branch: str = MAIN):
        if not isinstance(author, str) or not author.strip():
            raise DefinitionError("a repo needs an author: who makes its commits, e.g. author='oren'")
        self._store, self.name, self.author, self._branch = store, name, author, branch
        self._query = store._q(name)   # the model must exist; nothing is read yet
        self._file = LogFile(store._dir(name) / "log.ndjson")
        self._views: OrderedDict[str, StoreView] = OrderedDict()

    # == branches and heads ==
    @property
    def branch(self) -> str:
        return self._branch

    @property
    def head(self) -> str:
        """The commit the checked-out branch points at; "" before its first commit."""
        return self.head_of(self._branch)

    def head_of(self, branch: str) -> str:
        """The commit a branch points at; "" when it has none."""
        return self._query.ref_heads().get(branch, ROOT)

    def branches(self) -> list[str]:
        """The branches that point at a commit."""
        return sorted(n for n, h in self._query.ref_heads().items() if h != ROOT)

    def branch_point(self, branch: str, onto: str) -> str:
        """The last commit both branches have."""
        here, there = self.head_of(branch), self.head_of(onto)
        if here != ROOT and there != ROOT:
            common = self._query.common(here, there)
            if common is not None:
                return common
        if there == ROOT:
            return ROOT
        raise LogError(f"branches {branch!r} and {onto!r} share no commit")

    # == history ==
    def log(self, branch: str | None = None) -> list[CommitInfo]:
        """The commits on a branch (the checked-out one by default), newest first. Each one's `ops` are read from the
        log when asked for."""
        head = self.head_of(branch or self._branch)
        return [self._info(r, lazy=True) for r in self._query.lineage(head)] if head != ROOT else []

    def show(self, commit: str) -> CommitInfo:
        """One commit, by its id or a unique prefix of it."""
        return self._info(self._row(self._resolve(commit)))

    def history(self, line_item: str, branch: str | None = None, **coords: str) -> list[Version]:
        """Every change to one value on a branch, oldest first, each with its commit. Without coords on an item that
        has dims: the changes to the item's definition."""
        head = self.head
        item = (self.at(head) if head else Model()).item(line_item)
        if coords or not item.dims:
            target = Op("value.set", {"item": line_item, "coords": {d: coords.get(d) for d in item.dims}}).target
            labels = [coords.get(d) for d in item.dims]
            where = ("cell", line_item, ckey(labels)) if None not in labels else None
        else:
            target, where = f"item:{line_item}", ("item", line_item, None)
        tip = self.head_of(branch or self._branch)
        if where is None or tip == ROOT:
            return []
        out = []
        for c in self._query.touching(tip, *where):
            row = self._row(c)
            info = None
            for op in self._ops(row):
                if op.target == target:
                    info = info or self._info(row, lazy=True)
                    out.append(Version(info, op))
        return out

    def approved_by(self, line_item: str, branch: str | None = None, **coords: str) -> str | None:
        """Who let a value on a branch (main by default) in: the reviewer who accepted it, or its author when they
        approve their own commits; None when nobody did."""
        versions = self.history(line_item, branch or MAIN, **coords)
        if not versions:
            return None
        v = versions[-1]
        info = self._row(v.commit.id).info
        if "approves" in info:
            return info.get("by", {}).get(v.op.target)
        return v.commit.author if info.get("approved") else None

    def conflicts(self, branch: str, onto: str = MAIN) -> list[Conflict]:
        """The objects the branch and `onto` both changed, differently, since the branch point: each with its state at
        the branch point, on the branch, and on `onto`. The branch's ops are read one commit at a time."""
        point = self.branch_point(branch, onto)
        here, there = self.head_of(branch), self.head_of(onto)
        if here == point or point == there:
            return []
        base: Any = self.at(point) if point != ROOT else Model()
        mine, other = self.at(here), self.at(there)
        out: list[Conflict] = []
        seen: set[str] = set()
        depth = self._row(point).depth if point != ROOT else 0
        for row in reversed(self._query.lineage(here, depth)):
            ops = [op for op in self._ops(row) if op.target not in seen]
            for part in range(0, len(ops), _CHUNK):
                chunk = ops[part:part + _CHUNK]
                self._prime([base, mine, other], chunk)
                for op in chunk:
                    if op.target in seen:
                        continue
                    seen.add(op.target)
                    b, o, t = state(base, op), state(mine, op), state(other, op)
                    if not same(b, o) and not same(b, t) and not same(o, t):
                        out.append(Conflict(op.target, b, o, t))
        return out

    def diff(self, a: str, b: str | None = None, *, calculated: bool = False) -> Diff:
        """What differs from commit or branch `a` to `b`. With calculated=True, also the calculated cells that moved,
        each naming the differing values and definitions it rests on. `b` is required for now: the working model is U9."""
        if b is None:
            raise NotImplementedError("diff against the working model needs the store-backed working model: plan unit U9")
        return diff(self.at(a), self.at(b), calculated, title=f"{a} -> {b}")

    def at(self, commit: str) -> StoreView:
        """The model at a commit (an id or a unique prefix of one) or at a branch's head: read-only."""
        id = self._commit_of(commit)
        if id == ROOT:
            raise LogError(f"{commit!r} has no commit yet")
        view = self._views.get(id)
        if view is None:
            view = self._views[id] = StoreView(self._query, id)
            if len(self._views) > _KEEP:
                self._views.popitem(last=False)
        else:
            self._views.move_to_end(id)
        return view

    # == what U9 adds ==
    def _u9(self, what: str) -> NotImplementedError:
        return NotImplementedError(f"StoreRepo.{what} is the write side of the store-backed repo: plan unit U9")

    @property
    def model(self) -> Model:
        raise self._u9("model (the working model)")

    def status(self) -> list[Op]:
        raise self._u9("status")

    def commit(self, message: str) -> CommitInfo:
        raise self._u9("commit")

    def discard(self) -> None:
        raise self._u9("discard")

    def new_branch(self, name: str, frm: str | None = None) -> str:
        raise self._u9("new_branch")

    def checkout(self, name: str) -> None:
        raise self._u9("checkout")

    def drop_branch(self, name: str) -> None:
        raise self._u9("drop_branch")

    def rebase(self, branch: str, onto: str = MAIN, **kwargs: Any) -> Any:
        raise self._u9("rebase")

    def review(self, branch: str, onto: str = MAIN) -> Any:
        raise self._u9("review")

    def approve(self, branch: str, onto: str = MAIN, **kwargs: Any) -> Any:
        raise self._u9("approve")

    def accept(self, branch: str, *scopes: str, **kwargs: Any) -> None:
        raise self._u9("accept")

    def reject(self, branch: str, *scopes: str, **kwargs: Any) -> None:
        raise self._u9("reject")

    def comment(self, branch: str, scope: str, note: str, **kwargs: Any) -> None:
        raise self._u9("comment")

    # == internals ==
    def _resolve(self, prefix: str) -> str:
        """A commit's full id from a unique prefix of it, as git takes one (the message and type are `Log.resolve`'s)."""
        hits = self._query.match(prefix) if isinstance(prefix, str) else []
        if len(hits) != 1:
            raise LogError(f"{'no' if not hits else 'more than one'} commit matches {prefix!r}")
        return hits[0]

    def _commit_of(self, name: str) -> str:
        """A branch's head, or a commit from its id or a unique prefix."""
        heads = self._query.ref_heads()
        if name in heads or name == self._branch:
            return heads.get(name, ROOT)
        return self._resolve(name)

    def _row(self, id: str) -> CommitRow:
        try:
            return self._query.commit_rows([id])[id]
        except KeyError:
            raise LogError(f"no commit {id!r}") from None

    def _info(self, row: CommitRow, lazy: bool = False) -> CommitInfo:
        ops: Any = LazyOps(row, self._ops) if lazy else tuple(self._ops(row))
        return CommitInfo(row.id, row.parent, row.author, row.at, row.message, ops)

    def _ops(self, row: CommitRow) -> list[Op]:
        """The ops of one commit, read from the log at its offset: its `count` changes, ending at `last`."""
        if row.log_off is None:
            raise LogError(f"commit {row.id[:8]} has no log offset: rebuild the index")
        changes: list[Change] = []
        offset = row.log_off
        while True:
            records, end = self._file.read_from(offset, 1)   # up to the first commit, ref move or review
            for r in records:
                if isinstance(r, Change):
                    changes.append(r)
                elif isinstance(r, Commit) and r.id == row.id:
                    ids = [c.id for c in changes]
                    if row.last not in ids or ids.index(row.last) + 1 < row.count:
                        raise LogError(f"commit {row.id[:8]} names {row.count} changes ending at {row.last[:8]}, "
                                       "which are not at its offset in the log")
                    stop = ids.index(row.last) + 1
                    return [c.op for c in changes[stop - row.count:stop]]
            if end == offset:
                raise LogError(f"commit {row.id[:8]} is not in the log at offset {offset}")
            offset = end

    @staticmethod
    def _prime(views: list[Any], ops: list[Op]) -> None:
        """Ask for the cells of these ops' values in each view at once."""
        for v in views:
            if not isinstance(v, StoreView):
                continue
            keys = []
            for op in ops:
                if op.kind.startswith("value.") and isinstance(op.key, dict):
                    item = v.items.get(op.key["item"])
                    if item is not None:
                        keys.append((item.name, tuple(op.key["coords"].get(d) for d in item.dims)))
            v.prime([k for k in keys if all(isinstance(x, str) for x in k[1])])

    def __repr__(self) -> str:
        head = self.head
        where = f" at {head[:8]}" if head else " (no commits)"
        return f"<tracemodel.StoreRepo {self.name!r} on {self._branch!r}{where}>"

