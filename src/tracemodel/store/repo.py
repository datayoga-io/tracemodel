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

The writes of `Repo` (`commit`, `new_branch`, `checkout`, `drop_branch`, `rebase`, `review`, `accept`, `reject`, `comment`,
`approve`, `model`, `status`, `discard`) go through `commit.Writer`, the commit protocol of the store: a commit by
`Writer.commit` (a rebase moves the branch it lands as well, `also`), a branch made, dropped or fast-forwarded and a
review by `Writer.write`. All of it takes the writer lock of the model's directory, the file `Repo` locks too.

`model` is the working model: the definition at the head of the checked-out branch, no values, and a `WorkingProvider`
that asks the index for the entered value of a cell, and for its stored calculated value while nothing it reads has been
changed here, the first time the model needs one (`Model.provider`). Its pending ops are journaled as `Repo.model`'s
are, `commit` sends them through the writer with `base` the head the model was built from, and a branch that moved is a
`StaleRef`, as in `Repo`. What the working model leaves out, and what `Repo`'s has: `table`, `cells`, `to_dict` of the
values, `entry` tables and the like see only the cells the model has been asked for (read the head with `at` for those).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from .. import review as rv
from ..diff import Diff, diff
from ..errors import DefinitionError, MissingValue, TraceModelError
from ..log import ROOT, Change, Commit, LogError, LogFile, StaleRef, make_ref, make_review
from ..model import _NOT_NUMBERS, Model, _fmt, _value_from_data
from ..ops import Op, apply, same, state
from ..repo import (
    MAIN,
    Approved,
    CommitInfo,
    Conflict,
    Conflicted,
    Rebased,
    Version,
    _net,
    _refuse_new_failures,
)
from ..state import Changed
from ..values import NIL
from . import commit as cm
from .calc import _decode, ckey
from .query import CommitRow, Query

if TYPE_CHECKING:
    from .log_store import LogStore

__all__ = ["LazyOps", "StoreRepo", "StoreView", "WorkingProvider"]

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


class WorkingProvider:
    """The values of a working model (`Model.provider`), read from the index as of one commit.

    An entered value is asked of the index the first time the model needs the cell (the cells asked together are
    answered together: `prime`). A stored calculated value is trusted only while nothing it reads has changed in the
    model: the cells the model changed (`touched`) are the pending set, and every cell the stored dependency edges say
    reads one of them, directly or down the chain, is not trusted, so the model calculates it from its inputs, which it
    asks this provider for in turn. A change to the definition (`redefined`) ends the trust in every stored value."""

    def __init__(self, query: Query, commit: str):
        self._q, self.commit = query, commit
        self._view = StoreView(query, commit)
        self._pending: set[tuple[str, tuple[str, ...]]] = set()   # cells the model changed
        self._invalid: set[tuple[str, tuple[str, ...]]] = set()   # those and every cell that reads one, down the chain
        self._redefined = False

    def entered_data(self, item: str, labels: tuple[str, ...]) -> dict[str, Any] | None:
        return self._view.entered_data(item, labels)

    def entered_labels(self, item: str, formulas: bool = False) -> list[tuple[str, ...]]:
        if item not in self._view.items:
            return []
        return self._q.entered_of(self.commit, item, formulas)

    def calculated(self, item: str, labels: tuple[str, ...]) -> Any:
        if self._redefined:
            return None
        key = (item, tuple(labels))
        if self._pending:
            self._close()
            if key in self._invalid:
                return None
        it = self._view.items.get(item)
        if it is None:
            return None
        return self._view.calculated_value(item, tuple(zip(it.dims, labels, strict=True)))

    def touched(self, item: str, labels: tuple[str, ...]) -> None:
        self._pending.add((item, tuple(labels)))

    def redefined(self) -> None:
        self._redefined = True

    def prime(self, keys: Sequence[tuple[str, tuple[str, ...]]]) -> None:
        self._view.prime([k for k in keys if k[0] in self._view.items])

    def _close(self) -> None:
        """Extend the cells not to be trusted to those that read what was touched since, from the stored edges."""
        frontier = [k for k in self._pending if k not in self._invalid]
        self._invalid.update(frontier)
        while frontier:
            reached = self._q.readers(self.commit, frontier)
            frontier = [k for k in reached if k not in self._invalid]
            self._invalid.update(frontier)


class StoreRepo:
    """`Repo` over one model of a `LogStore`: reads from the index, writes through the commit protocol. See the module
    docstring."""

    def __init__(self, store: LogStore, name: str, author: str, branch: str = MAIN, self_approve: bool = True):
        if not isinstance(author, str) or not author.strip():
            raise DefinitionError("a repo needs an author: who makes its commits, e.g. author='oren'")
        self._store, self.name, self.author, self._branch = store, name, author, branch
        self.self_approve = self_approve   # this author's commits are accepted by them (a person); False for an agent
        self._query = store._q(name)   # the model must exist; nothing is read yet
        self._file = LogFile(store._dir(name) / "log.ndjson")
        self._views: OrderedDict[str, StoreView] = OrderedDict()
        self._model: Model | None = None   # the checked-out branch's working model, with its pending ops
        self._model_head = ROOT   # the commit it was built from

    def as_author(self, author: str, *, self_approve: bool = True) -> StoreRepo:
        """The same model, worked on by another author: e.g. a reviewer reading an agent's work. Both write to the same log."""
        return type(self)(self._store, self.name, author, self._branch, self_approve)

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
        each naming the differing values and definitions it rests on. Without `b`: to the head of the checked-out branch,
        and only while nothing is pending (a diff against pending changes would read the whole working model)."""
        if b is None:
            if self.status():
                raise NotImplementedError("diff against the working model's pending changes is not supported by the "
                                          "store-backed repo: commit or discard them, or name `b`")
            return diff(self.at(a), self.at(self.head), calculated, title=f"{a} -> working model")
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

    # == the working model ==
    @property
    def model(self) -> Model:
        """The checked-out branch's working model: its head, plus the changes not yet committed. It holds the
        definition and what it has been asked for; every other value is read from the index when needed."""
        if self._model is not None and self._model_head != self.head and not self._model._journal:
            self._model = None   # the branch moved (another author committed to it): build it again
        if self._model is None:
            self._model, self._model_head = self._build(self.head), self.head
            self._model._journal = []
        return self._model

    def status(self) -> list[Op]:
        """The changes made to `model` and not yet committed."""
        return list(self._model._journal) if self._model is not None and self._model._journal else []

    def discard(self) -> None:
        """Drop the changes not yet committed: the model is the branch's head again."""
        self._model = None

    def commit(self, message: str) -> CommitInfo:
        """Write the pending changes to the log as one commit on the checked-out branch."""
        if not isinstance(message, str) or not message.strip():
            raise DefinitionError("a commit needs a message: what changed and why")
        model = self._model
        if model is not None and model._tx is not None:
            raise DefinitionError("the model has an open transaction; commit or roll it back first")
        ops = self.status()
        if not ops:
            raise LogError("nothing to commit")
        if self._model_head != self.head:
            raise StaleRef(self._branch, self._model_head, self.head)
        try:
            info = self._writer().commit(ops, message, author=self.author, branch=self._branch, base=self._model_head,
                                         info={"approved": True} if self.self_approve else None)
        except cm.CommitConflicted:   # the branch moved after the check above: a stale head, as `Repo.commit` says
            raise StaleRef(self._branch, self._model_head, self.head) from None
        model._journal.clear()   # type: ignore[union-attr]
        self._model_head = info.id
        if isinstance(model.provider, WorkingProvider):   # what it holds is now the head: read the new head from here on
            model.provider = WorkingProvider(self._query, info.id)
            model._cleared.clear()
        return info

    def _build(self, commit: str) -> Model:
        """A model of the definition at `commit` that reads its values from the index (an empty model before any commit)."""
        if commit == ROOT:
            return Model()
        model = Model.from_dict(self._query.definition(commit).to_dict())
        model.provider = WorkingProvider(self._query, commit)
        return model

    def _writer(self) -> cm.Writer:
        return cm.Writer(self._store._dir(self.name), self._store.timeout, self._store.retries, self._store._clock)

    # == branches ==
    def new_branch(self, name: str, frm: str | None = None) -> str:
        """Make a branch at the head of `frm` (a branch, default the checked-out one, or a commit). Returns the commit
        it points at."""
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise DefinitionError(f"a branch needs a name without surrounding spaces, got {name!r}")
        if self.head_of(name) != ROOT:
            raise LogError(f"branch {name!r} already exists")
        target = self._commit_of(frm or self._branch)
        if target == ROOT:
            raise LogError(f"{frm or self._branch!r} has no commit to branch from; commit first")
        at = self._store._clock()
        self._writer().write(lambda tips: [make_ref(tips.last["ref"], name, ROOT, target, self.author, at, "branch")])
        return target

    def checkout(self, name: str) -> None:
        """Make `name` the branch `model` and `commit` work on. Refused while changes are pending."""
        if self.head_of(name) == ROOT and name not in (self._branch, MAIN):
            raise LogError(f"no branch {name!r}; branches: {', '.join(self.branches()) or 'none'}")
        if self.status():
            raise LogError("commit or discard the pending changes before checking out another branch")
        self._branch, self._model = name, None

    def drop_branch(self, name: str) -> None:
        """Delete a branch. Its commits stay in the log, reachable from no branch."""
        if name == self._branch:
            raise LogError(f"{name!r} is checked out; check out another branch first")
        head = self.head_of(name)
        if head == ROOT:
            raise LogError(f"no branch {name!r}")
        at = self._store._clock()
        self._writer().write(lambda tips: [make_ref(tips.last["ref"], name, head, ROOT, self.author, at, "drop")])

    def rebase(self, branch: str, onto: str = MAIN, *, message: str | None = None, check: bool = False) -> Rebased:
        """Land a branch's changes on `onto`, as one commit at the head of `onto`: see `Repo.rebase`. The branch's ops
        since the branch point are applied, through the model's verbs, to the working model at the head of `onto`, so
        they are checked against it as it stands; only those ops and the cells they touch are read."""
        if self.status():
            raise LogError("commit or discard the pending changes before rebasing")
        if branch == onto:
            raise LogError(f"can't rebase {branch!r} onto itself")
        here, there = self.head_of(branch), self.head_of(onto)
        if here == ROOT:
            raise LogError(f"no branch {branch!r}")
        point = self.branch_point(branch, onto)
        ours = self._ops_after(here, point)
        if point == there:   # onto hasn't moved since the branch was made: move it along
            self._move(onto, there, here, f"fast-forward to {branch}")
            self._model = None
            return Rebased(branch, onto, point, here, None, tuple(ours))
        conflicts = self.conflicts(branch, onto)
        if conflicts:
            raise Conflicted(branch, onto, conflicts)
        trial = self._build(there)
        before = trial.check() if check else None
        carried = self._carry(trial, _net(ours), f"rebasing {branch!r} onto {onto!r}")
        if check:
            _refuse_new_failures(before, trial.check(), branch, onto)
        if not carried:   # everything was already so: just point the branch at the target
            self._move(branch, here, there, f"rebased onto {onto}, nothing to carry")
            return Rebased(branch, onto, point, there, None, ())
        info = self._writer().commit(carried, message or f"rebase {branch} onto {onto}", author=self.author, branch=onto,
                                     base=there, also=[(branch, here)])
        self._model = None
        return Rebased(branch, onto, point, info.id, info, tuple(carried))

    def _move(self, name: str, expected: str, target: str, note: str) -> None:
        at = self._store._clock()
        self._writer().write(lambda tips: [make_ref(tips.last["ref"], name, expected, target, self.author, at, note)])

    def _carry(self, trial: Model, ops: list[Op], what: str) -> list[Op]:
        """Apply `ops` to `trial` (through the model's verbs, in one transaction) as far as they are not already so, and
        return the ops it recorded."""
        keys = []
        for op in ops:
            item = trial.items.get(op.key["item"]) if op.kind.startswith("value.") else None
            if item is not None and all(isinstance(op.key["coords"].get(d), str) for d in item.dims):
                keys.append((item.name, tuple(op.key["coords"][d] for d in item.dims)))
        if trial.provider is not None:
            trial.provider.prime(keys)
        with trial.recording() as carried:
            try:
                with trial.transaction():
                    for op in ops:
                        if not same(state(trial, op), op.new):   # already so on the target
                            apply(trial, op)
            except TraceModelError as e:
                raise LogError(f"{what}: {e}") from None
        return list(carried)

    # == review ==
    def review(self, branch: str, onto: str = MAIN) -> rv.Report:
        """What `branch` changes since it left `onto`, object by object, with each decision; and the calculated cells it
        moves, each naming the undecided changes it rests on."""
        proposed = self._proposed(branch, onto)
        point = self.branch_point(branch, onto)
        base: Any = self.at(point) if point != ROOT else Model()
        mine = self.at(branch)
        decide = self._decider(branch, proposed)
        items = []
        entries = list(proposed.items())
        for part in range(0, len(entries), _CHUNK):
            chunk = entries[part:part + _CHUNK]
            self._prime([base, mine], [op for _, (op, _, _) in chunk])
            for target, (op, commit, author) in chunk:
                before, after = state(base, op), state(mine, op)
                if same(before, after):
                    continue
                decision, by, level, note, comments = decide(target, op.key, commit, author)
                items.append(rv.Item(target, "added" if before is None else "removed" if after is None else "changed",
                                     before, after, author, commit, decision, by, level, note, comments))
        open_ = {i.target for i in items if i.decision is None}
        calculated = [c for c in diff(base, mine, calculated=True).of("calc")]
        calculated = [type(c)(c.target, c.change, c.before, c.after, tuple(t for t in c.because if t in open_))
                      for c in calculated]
        return rv.Report(branch, onto, items, calculated)

    def unreviewed(self, branch: str, onto: str = MAIN) -> list[str]:
        """The objects `branch` changes that nobody has accepted or rejected."""
        return [i.target for i in self.review(branch, onto).undecided()]

    def accept(self, branch: str, *scopes: str, note: str = "", by: str | None = None, onto: str = MAIN) -> None:
        """Accept what `branch` changes in each scope (see tracemodel.review: cell, slice, item, commit, ALL). Refused
        when a scope covers nothing the branch changed, or only changes the reviewer made themselves."""
        self._rule(branch, scopes, "accept", note, by, onto)

    def reject(self, branch: str, *scopes: str, note: str = "", by: str | None = None, onto: str = MAIN) -> None:
        """Reject what `branch` changes in each scope; it stays on the branch and never lands."""
        self._rule(branch, scopes, "reject", note, by, onto)

    def comment(self, branch: str, scope: str, note: str, *, by: str | None = None, onto: str = MAIN) -> None:
        """Say something about a change without deciding it."""
        if not note.strip():
            raise DefinitionError("a comment needs a note")
        self._rule(branch, (scope,), "comment", note, by, onto)

    def approve(self, branch: str, onto: str = MAIN, *, message: str | None = None, check: bool = True) -> Approved:
        """Land what was accepted on `branch` onto `onto` as one commit; rejected and undecided changes stay on the
        branch. Refused, with nothing written, when nothing is accepted, an accepted change needs a definition that isn't
        (naming it), the two sides conflict on an accepted object, or (with check=True, the default) a check newly fails
        on the result."""
        if self.status():
            raise LogError("commit or discard the pending changes before approving")
        report = self.review(branch, onto)
        accepted = {i.target for i in report.accepted()}
        if not accepted:
            raise LogError(f"nothing on {branch!r} is accepted yet; accept changes with repo.accept")
        changed = {i.target for i in report.items}
        proposed = self._proposed(branch, onto)
        for i in report.accepted():
            if i.kind == "value":
                key = proposed[i.target][0].key
                needs = [f"item:{key['item']}", *(f"dimension:{d}" for d in key["coords"])]
                missing = [n for n in needs if n in changed and n not in accepted]
                if missing:
                    raise LogError(f"approving {branch!r}: {i.target} needs {', '.join(missing)}, which isn't "
                                   f"accepted; accept it too, or reject {i.target}")
        conflicts = [c for c in self.conflicts(branch, onto) if c.target in accepted]
        if conflicts:
            raise Conflicted(branch, onto, conflicts)
        point, there = self.branch_point(branch, onto), self.head_of(onto)
        ops = [op for op in self._ops_after(self.head_of(branch), point) if op.target in accepted]
        trial = self._build(there)
        before = trial.check() if check else None
        carried = self._carry(trial, _net(ops), f"approving {branch!r}")
        if check:
            _refuse_new_failures(before, trial.check(), branch, onto)
        left = tuple(i.target for i in report.items if i.target not in accepted)
        if not carried:
            return Approved(branch, onto, None, (), left)
        by = {i.target: i.by for i in report.accepted()}
        info = self._writer().commit(carried, message or f"approve {branch}: {len(accepted)} accepted",
                                     author=self.author, branch=onto, base=there, info={"approves": branch, "by": by})
        if self._branch == onto:
            self._model = None
        return Approved(branch, onto, info, tuple(sorted(accepted)), left)

    def _ops_after(self, head: str, point: str) -> list[Op]:
        """The ops of the commits after `point` up to `head`, in order: read one commit at a time from the log."""
        depth = self._row(point).depth if point != ROOT else 0
        out: list[Op] = []
        for row in reversed(self._query.lineage(head, depth)):
            out += self._ops(row)
        return out

    def _proposed(self, branch: str, onto: str) -> dict[str, tuple[Op, str, str]]:
        """Each object the branch changed since the branch point: its last op, the commit it is in, and that commit's
        author, in the order last changed."""
        point = self.branch_point(branch, onto)
        head = self.head_of(branch)
        depth = self._row(point).depth if point != ROOT else 0
        out: dict[str, tuple[Op, str, str]] = {}
        for row in reversed(self._query.lineage(head, depth) if head != ROOT else []):
            for op in self._ops(row):
                out.pop(op.target, None)   # in the order last changed
                out[op.target] = (op, row.id, row.author)
        return out

    def _decider(self, branch: str, proposed: dict[str, tuple[Op, str, str]]) -> Callable[..., Any]:
        """`Repo._decide`: the narrowest ruling covering a change, the later at the same level; nobody's own."""
        reviews = self._query.reviews(branch)
        commits = {c for _, c, _ in proposed.values()}
        contained = {h: self._query.contained(h, commits) for h in {r.head for r in reviews}} if commits else {}
        rows = self._query.commit_rows(commits)

        def decide(target: str, key: Any, commit: str, author: str) -> tuple[Any, ...]:
            candidates: list[tuple[int, int, str, str, str]] = []   # level, position, action, actor, note
            comments = []
            if rows[commit].info.get("approved"):   # its author approves their own commits (before every review of it)
                candidates.append((rv.LEVELS.index("commit"), 0, "accept", author, ""))
            for r in reviews:
                lv = rv.level(r.scope, target, key, commit)
                if lv is None or commit not in contained[r.head]:   # not it, or made before this change: didn't see it
                    continue
                if r.action == "comment":
                    comments.append(f"{r.actor}: {r.note}")
                elif r.actor != author:   # nobody rules on their own change
                    candidates.append((lv, r.ordinal, r.action, r.actor, r.note))
            if not candidates:
                return None, None, None, "", tuple(comments)
            lv, _, action, by, note = min(candidates, key=lambda c: (c[0], -c[1]))   # narrowest, then latest
            return ("accepted" if action == "accept" else "rejected"), by, rv.LEVELS[lv], note, tuple(comments)

        return decide

    def _rule(self, branch: str, scopes: tuple[str, ...], action: str, note: str, by: str | None, onto: str) -> None:
        if not scopes:
            raise DefinitionError(f"say what to {action}: a scope such as tm.review.cell(...) or tm.review.ALL")
        by = by or self.author
        head = self.head_of(branch)
        if head == ROOT:
            raise LogError(f"no branch {branch!r}")
        proposed = self._proposed(branch, onto)
        for scope in scopes:
            covered = [(t, a) for t, (op, _, a) in proposed.items() if rv.level(scope, t, op.key, proposed[t][1]) is not None]
            if not covered:
                raise LogError(f"{scope!r} covers nothing {branch!r} changed")
            if action != "comment" and all(a == by for _, a in covered):
                raise LogError(f"{by!r} can't {action} {scope!r}: they made those changes; someone else reviews them")

        def build(tips: Any) -> list[Any]:
            records: list[Any] = []
            previous = tips.last["review"]
            for scope in scopes:
                records.append(make_review(previous, branch, scope, action, by, self._store._clock(), head, note))
                previous = records[-1].id
            return records

        self._writer().write(build)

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
        pending = f", {len(self.status())} changes pending" if self.status() else ""
        return f"<tracemodel.StoreRepo {self.name!r} on {self._branch!r}{where}{pending}>"

