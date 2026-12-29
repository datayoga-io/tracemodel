"""Static lineage: what a formula reads, from its source, before any cell exists.

`read_patterns` reads the lambda once and says, for each item it reads, which cells: a point read (one label per
dimension: `cost`, `revenue.shift(month=1)`, `price[coords["product"]]`, `sales.sel(region="/EU")`), a slice (a loop
over `amount.items()`, `sales.children("region")` or `sales.labels("product", category=...)`, narrowed by its `if`),
or, when the analysis can't follow how the formula uses an item, the whole item (`Opaque`). None of it needs a label.

A slice holds, per dimension of the item it reads, one constraint: `ANY`, `EqualsCoord(dim, fn)` (a pure function
of the row's label equals the reader's `coords[dim]`) or `EqualsConst(fn, value)`. The `if` of a loop is split on
`and`; a conjunct `fn(label) == coords["dim"]` (or the mirror image) or `fn(label) == constant` narrows its dimension,
any other conjunct is dropped, which leaves the dimension wider, and an `or` is dropped whole. A condition on a value
(`if v > 100`) never narrows: the lineage is always a superset of what a run reads. Pure functions are comparisons,
arithmetic, and a date's `year`, `month`, `day` and `replace`.

A read inside a branch on the reader's labels carries a `Guard`: the arm of `a if cond else b` (`cond` for the true
arm, `not cond` for the other), what follows `cond and` (`cond`) or `cond or` (`not cond`), and what follows a
comprehension's `if cond`, nested branches joined with `and`. `cond` must use only `coords`, constants and pure
functions of them (the ones above, `in` a literal tuple, list or set, `not`, `and`, `or`); one that reads a value or
uses anything else guards nothing, and both arms count. `holds` weighs a guard at a reader cell, and `cells`,
`matches` and `readers` leave out the reader cells where it is false.

`readers` goes the other way: from a new or changed cell of the read item to the reader cells that read it, by
evaluating each function on the new cell's labels, without scanning the reader's cells.

`analyse` also refuses, with `DefinitionError`, what no value can make work, as a run would refuse it at every cell:
`.period` with no time dim or with two, `.periods[...]` with a dim the cell doesn't have, a name that a list of labels,
a dict of attrs, a period or a `.dt`/`.str` accessor doesn't have, `%` on a period's label, and loops over constants
that surely run in full past the step budget (not when the formula also goes through an item's cells, which adds to
the budget).

With `CHECK_SUBSET` on (the test suite turns it on in tests/conftest.py), every calculation of a formula
checks that each cell it read matches one of its patterns.
"""

from __future__ import annotations

import ast
import contextlib
import itertools
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from . import dates
from .cellfn import COORDS, StringAccessor, inputs, label_value, rows
from .errors import DefinitionError, UnknownCoord
from .expr import Cell, OutOfRange, _open_shift_message
from .formula import (
    _ACTIVE,
    BINARY,
    BUILTINS,
    MAX_STEPS,
    OP_TEXT,
    WALK_STEPS,
    Formula,
    _Budget,
    _getattr,
    _getitem,
    compare,
)

if TYPE_CHECKING:
    from .model import Item, Model


class LineageWarning(UserWarning):
    """A formula uses an item in a way the static lineage can't follow: any change to that item recalculates every
    cell of the formula's item (or reruns every run of the check)."""


class LineageMismatch(AssertionError):
    """With CHECK_SUBSET on: a calculation read a cell its formula's patterns don't predict (a lineage bug)."""


CHECK_SUBSET = False  # test-only: check every calculation's reads against its patterns (see tests/conftest.py)
mismatches: list[str] = []  # what CHECK_SUBSET found, also where a caller swallowed the exception


# == functions of a label =====================================================

class _Nowhere:
    """A shifted label past the first or last label: equal to nothing."""

    def __repr__(self) -> str:
        return "<nowhere>"


NOWHERE = _Nowhere()


class LabelFn:
    """A pure function of one label of `dim`, giving what a formula compares: fn(model, dim, label)."""

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        raise NotImplementedError

    def show(self, var: str) -> str:
        raise NotImplementedError


@dataclass(frozen=True)
class Identity(LabelFn):
    """The label, as the formula sees it (a datetime.date on a date dimension)."""

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        return label_value(model, dim, label)

    def show(self, var: str) -> str:
        return var


IDENTITY = Identity()

_DATE_FIELDS = frozenset({"year", "month", "day"})
_PURE_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)


@dataclass(frozen=True)
class Expr(LabelFn):
    """Steps applied to the label in turn: ("attr", "year"), ("replace", (("day", 1),)), ("op", "+", 1, True) (the
    label on the left), ("neg",). `text` shows it with the label as `label`."""

    steps: tuple
    text: str = field(compare=False, default="label")

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        return self.apply(label_value(model, dim, label))

    def apply(self, value: Any) -> Any:
        for step in self.steps:
            if step[0] == "attr":
                value = _getattr(value, step[1])
            elif step[0] == "replace":
                value = _getattr(value, "replace")(**dict(step[1]))
            elif step[0] == "op":
                _, op, const, left = step
                value = BINARY[op](value, const) if left else BINARY[op](const, value)
            elif step[0] == "neg":
                value = -value
        return value

    def show(self, var: str) -> str:
        return self.text.replace("label", var)

    def then(self, step: tuple, text: str) -> Expr:
        return Expr((*self.steps, step), text)


@dataclass(frozen=True)
class Shift(LabelFn):
    """The label `steps` places later along the dimension: a read moved by `.shift(dim=steps)` lands on the reader's
    label when shift(read label) equals it."""

    steps: int

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        moved = shifted(model, dim, label, -self.steps)
        return NOWHERE if moved is None else label_value(model, dim, moved)

    def show(self, var: str) -> str:
        return f"{var} moved {self.steps:+d}"


@dataclass(frozen=True)
class Parent(LabelFn):
    """The label above it in `dim`'s hierarchy (a loop over children(dim))."""

    dim: str

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        hierarchy = model.dimensions[self.dim].hierarchy
        return hierarchy.parent(label) if hierarchy is not None and label in model.dimensions[self.dim] else NOWHERE

    def show(self, var: str) -> str:
        return f"parent({var})"


@dataclass(frozen=True)
class Attr(LabelFn):
    """One attr of the label (a loop over labels(dim, name=...))."""

    dim: str
    name: str

    def __call__(self, model: Model, dim: str, label: str) -> Any:
        dimension = model.dimensions[self.dim]
        if label not in dimension:
            return NOWHERE
        return dimension[label].attrs.get(self.name, NOWHERE)

    def show(self, var: str) -> str:
        return f"{var}.{self.name}"


def shifted(model: Model, dim: str, label: str, steps: int) -> str | None:
    """The label `steps` places earlier along `dim` (as Cell.shift counts: 1 is the previous); None past an end."""
    dimension = model.dimensions[dim]
    if dimension.unbounded:
        return dimension.shifted(label, steps)
    i = dimension.index.get(label)
    if i is None:
        return None
    i -= steps
    return dimension.coords[i] if 0 <= i < len(dimension.coords) else None


# == constraints and positions ================================================

@dataclass(frozen=True)
class AnyLabel:
    """A dimension a slice doesn't narrow: every label."""

    def __repr__(self) -> str:
        return "ANY"


ANY = AnyLabel()


@dataclass(frozen=True)
class EqualsCoord:
    """fn(the read cell's label) == coords[reader_dim]."""

    reader_dim: str
    fn: LabelFn = IDENTITY


@dataclass(frozen=True)
class EqualsConst:
    """fn(the read cell's label) == value."""

    fn: LabelFn
    value: Any


Constraint = AnyLabel | EqualsCoord | EqualsConst


@dataclass(frozen=True)
class Coord:
    """The reader's coords[dim], moved `steps` labels back along the read dimension (1 is the previous, as lag)."""

    dim: str
    steps: int = 0


@dataclass(frozen=True)
class Const:
    """A fixed label, moved `steps` labels back."""

    label: str
    steps: int = 0


@dataclass(frozen=True)
class CoordFn:
    """A pure function of the reader's coords[dim]: price[coords["month"].replace(day=1)]."""

    dim: str
    fn: Expr


Position = Coord | Const | CoordFn


@dataclass(frozen=True)
class Guard:
    """A condition on the reader's labels that must hold at a reader cell for a read to happen: the read is in the
    arm of `a if cond else b`, after an `and` or `or`, or past a comprehension's `if`, whose condition uses only
    `coords`, constants and pure functions of them. `cond` is the condition as nested tuples (see `holds`); `text`
    shows it."""

    cond: tuple
    text: str = field(compare=False, default="")

    def __repr__(self) -> str:
        return f"Guard({self.text})"


@dataclass
class Point:
    """One cell of `item`: a position per dimension."""

    item: str
    positions: dict[str, Position]
    guard: Guard | None = None


@dataclass
class Slice:
    """The cells of `item` whose labels meet a constraint per dimension."""

    item: str
    constraints: dict[str, Constraint]
    guard: Guard | None = None


@dataclass
class Opaque:
    """Any cell of `item`: the analysis can't follow how the formula uses it."""

    item: str
    guard: Guard | None = None


Read = Point | Slice | Opaque


@dataclass
class Lineage:
    reads: list[Read]
    branched: bool = False  # a branch on a value: some reads may not happen in a run
    labels: bool = False  # it uses the reader's labels itself (coords, children, attrs ...)
    dims: frozenset[str] = frozenset()  # the reader's dims its reads take a label from
    listed: frozenset[str] = frozenset()  # dims whose labels it goes through (labels(dim), children(dim)): a new one reaches it

    @property
    def opaque(self) -> list[str]:
        return list(dict.fromkeys(r.item for r in self.reads if isinstance(r, Opaque)))


# == reading the lambda =======================================================

class _Value:
    """What a node evaluates to in the analysis, when it is not a plain constant."""


@dataclass(eq=False)
class _Ref(_Value):
    """An input item, moved: fixed dims (sel or a point read) and shifts (None: a shift not known)."""

    item: Item
    fixed: dict[str, Any] = field(default_factory=dict)  # dim -> Position or Constraint
    shifts: dict[str, int | None] = field(default_factory=dict)
    guard: Guard | None = None  # it comes out of an arm of a branch on coords: read only where the arm is taken


@dataclass(eq=False)
class _LabelVar:
    """A label a loop goes through, and what the loop's conditions say about it so far."""

    constraint: Constraint = ANY


@dataclass(eq=False)
class _LabelExpr(_Value):
    """A pure function of a label: of a loop's label (source a _LabelVar) or of the reader's (source a dim name)."""

    source: Any
    fn: Expr = field(default_factory=lambda: Expr(()))


@dataclass(eq=False)
class _Rows(_Value):
    ref: _Ref


@dataclass(eq=False)
class _SliceBuilder:
    ref: _Ref
    free: list[str]
    vars: dict[str, _LabelVar]
    frozen: dict[str, Constraint] | None = None
    guard: Guard | None = None

    def freeze(self) -> None:
        """A value of the loop is read: the conditions seen so far are the ones that narrow it."""
        if self.frozen is None:
            self.frozen = {d: v.constraint for d, v in self.vars.items()}


@dataclass(eq=False)
class _RowValue(_Value):
    sb: _SliceBuilder


@dataclass(eq=False)
class _RowKey(_Value):
    sb: _SliceBuilder


@dataclass(eq=False)
class _RowPair(_Value):
    sb: _SliceBuilder


@dataclass(eq=False)
class _LoopLabels(_Value):
    """children(dim) or labels(dim, ...): labels to loop over."""

    dim: str
    constraint: Constraint


@dataclass(eq=False)
class _Test(_Value):
    """A comparison that narrows a loop's label."""

    var: _LabelVar
    constraint: Constraint


@dataclass(eq=False)
class _Unknown(_Value):
    """A value not known here. `refs` are the inputs it may hold or be (max(a, b) is a or b); `bare` when it may be
    one of them itself rather than a container of them."""

    refs: tuple = ()
    bare: bool = False


@dataclass(eq=False)
class _Tuple(_Unknown):
    """A tuple or list written out, some of it not known: (d, s) as a key."""

    parts: tuple = ()


class _Coords(_Value):
    pass


@dataclass(eq=False)
class _Typed(_Value):
    """A value whose type is known from a sample of it (a list of labels, a dict of attrs, a period, `.dt` of a date
    cell): a name it doesn't have is refused here, as a run would refuse it. `keys` when the sample also has the
    keys a run's has (`periods`: the cell's time dims)."""

    sample: Any
    keys: bool = False


@dataclass(eq=False)
class _Method(_Value):
    target: Any
    name: str


_COORDS = _Coords()
_UNKNOWN = _Unknown()
_HELPERS = frozenset({"sel", "lag", "lead", "shift", "is_nil", "children", "parent", "labels", "attrs", "get", "items"})
_LABEL_ATTRS = frozenset({"coords", "period", "periods"})
_TOTALLING = frozenset({"sum", "values", "mean", "total"})
_RETURNS_ARGS = frozenset({"max", "min", "sorted", "list", "tuple", "reversed", "zip", "enumerate", "dict"})
_CONSUMES = frozenset({"sum", "max", "min", "sorted", "list", "tuple", "set", "frozenset", "dict"})  # go through it all
_PYTHON_ERRORS = (TypeError, ValueError, KeyError, IndexError, ArithmeticError, AttributeError)
_BUILTIN_NAMES = {id(v): k for k, v in BUILTINS.items()}


def read_patterns(formula: Formula, model: Model, item: Item | None = None,
                  dims: Iterable[str] | None = None) -> list[Read]:
    """The reads of a formula, for any cell of `item` (or a check run over `dims`)."""
    return analyse(formula, model, item, dims).reads


def analyse(formula: Formula, model: Model, item: Item | None = None, dims: Iterable[str] | None = None,
            check: str | None = None) -> Lineage:
    """The formula's lineage. `dims` are the reader's dims (the item's by default; a check run's coords).
    DefinitionError for a read the formula can't make (an unknown input, a dim left open, an unknown label ...)."""
    names = inputs(formula, model, item)
    reader_dims = tuple(dims) if dims is not None else (item.dims if item is not None else ())
    return _Analysis(formula, model, item, reader_dims, check).run(names)


class _Analysis:
    def __init__(self, formula: Formula, model: Model, item: Item | None, dims: tuple[str, ...], check: str | None):
        self.formula, self.model, self.item, self.dims, self.check = formula, model, item, dims, check
        self.points: list[Read] = []
        self.slices: list[_SliceBuilder] = []
        self.opaque: list[tuple[str, Guard | None]] = []
        self.branched = False
        self.labels = False
        self.used: set[str] = set()
        self.listed: set[str] = set()
        self.guard: Guard | None = None  # the branches on coords the node being read is inside
        self.sure = True  # the node being read runs whenever the formula does: not in a branch, an `if`, ...
        self.loops = 1  # how many times it runs, in the loops over constants around it (when sure)
        self.consumed: set[int] = set()  # generator expressions a builtin goes through to the end
        self.spent = 0  # steps the loops over constants surely take, a step per value
        self.passes = False  # it goes through an item's cells (item.items()), which adds to the budget
        self.budget = _Budget(WALK_STEPS, f"formula {formula.body!r} takes more than {WALK_STEPS:,} steps to check")

    def run(self, names: tuple[str, ...]) -> Lineage:
        _ACTIVE.append(self.budget)
        try:
            scope = {p: _COORDS if n == COORDS else _Ref(self.model.items[n])
                     for p, n in zip(self.formula.params, names)}
            args = self.formula.node.args
            for a, d in zip(reversed([*args.posonlyargs, *args.args]), reversed(args.defaults)):
                scope[a.arg] = self.walk(d, {})
            for a, d in zip(args.kwonlyargs, args.kw_defaults):
                if d is not None:
                    scope[a.arg] = self.walk(d, {})
            self.use(self.walk(self.formula.node.body, scope))
        except _PYTHON_ERRORS as e:
            raise DefinitionError(f"formula {self.formula.body!r}: {type(e).__name__}: {e}") from None
        except RecursionError:
            raise DefinitionError(f"formula {self.formula.body!r} is nested too deeply to check") from None
        finally:
            _ACTIVE.pop()
        if self.spent > MAX_STEPS and not self.passes:  # a pass over an item's cells would add to the budget
            raise DefinitionError(f"formula {self.formula.body!r}: its loops take at least {self.spent:,} steps; a "
                                  f"formula may do at most {MAX_STEPS:,} steps of work (loops, sums, sorts)")
        reads: list[Read] = []
        for r in self.points:
            if r not in reads:
                reads.append(r)
        for sb in self.slices:
            sb.freeze()
            r = self.slice_of(sb)
            if r not in reads:
                reads.append(r)
        for name, guard in dict.fromkeys(self.opaque):
            reads.append(Opaque(name, guard))
        return Lineage(reads, self.branched, self.labels, frozenset(self.used), frozenset(self.listed))

    def fail(self, node: ast.AST, why: str) -> DefinitionError:
        return DefinitionError(f"formula {self.formula.body!r}: {ast.unparse(node)}: {why}")

    # == reads ==
    def use(self, v: Any) -> None:
        """`v`'s value is used: what it reads is read."""
        if isinstance(v, _Ref):
            self.points.append(self.read_of(v))
        elif isinstance(v, _Coords):
            self.labels = True
        elif isinstance(v, (_RowValue, _RowKey, _RowPair)):
            v.sb.freeze()
        elif isinstance(v, _Rows):
            self.rows_read(v)
        elif isinstance(v, _Unknown):
            for r in v.refs:
                self.use(r)
        elif isinstance(v, (list, tuple)):
            for e in v:
                self.use(e)

    def rows_read(self, rows: _Rows) -> _RowValue:
        """item.items() used other than as a loop: every row it goes through."""
        sb = self.new_slice(rows.ref)
        sb.freeze()
        return _RowValue(sb)

    def new_slice(self, ref: _Ref) -> _SliceBuilder:
        free = [d for d in ref.item.dims if d not in ref.fixed]
        sb = _SliceBuilder(ref, free, {d: _LabelVar() for d in free}, guard=both(self.guard, ref.guard))
        self.slices.append(sb)
        return sb

    def lose(self, v: Any) -> None:
        """`v` may hold inputs whose helpers are called in a way not followed: they are read opaquely."""
        for r in v.refs if isinstance(v, _Unknown) else (v,):
            if isinstance(r, _Ref):
                self.opaque.append((r.item.name, both(self.guard, r.guard)))
            elif isinstance(r, (_RowValue, _RowKey, _RowPair)):
                self.opaque.append((r.sb.ref.item.name, both(self.guard, r.sb.guard)))
            elif isinstance(r, _Rows):
                self.opaque.append((r.ref.item.name, both(self.guard, r.ref.guard)))
            elif isinstance(r, _Unknown):
                self.lose(r)

    def position(self, ref: _Ref, d: str) -> Any:
        """Where the read lands along `d`: a Position, or a Constraint."""
        pos = ref.fixed.get(d)
        if pos is None:
            if d not in self.dims:
                missing = [x for x in ref.item.dims if x not in ref.fixed and x not in self.dims]
                if self.check is not None:
                    raise DefinitionError(
                        f"check {self.check!r}: {ref.item.name} leaves {', '.join(missing)} unresolved; fix it in the "
                        f"formula or add it to coords, e.g. coords={{{missing[0]!r}: tm.ANY}}")
                raise DefinitionError(
                    f"formula {self.formula.body!r}: {ref.item.name} is open in {', '.join(missing)}, which the item "
                    f"doesn't have; add the dim to the item or fix it in the formula, e.g. "
                    f"{ref.item.name}.sel({missing[0]}=...)")
            pos = Coord(d)
        steps = ref.shifts.get(d, 0)
        if steps is None:
            return ANY
        if steps:
            if isinstance(pos, Coord):
                pos = Coord(pos.dim, pos.steps + steps)
            elif isinstance(pos, Const):
                pos = Const(pos.label, pos.steps + steps)
            else:
                return ANY
        if isinstance(pos, Coord | CoordFn):
            self.used.add(pos.dim)
        elif isinstance(pos, EqualsCoord):
            self.used.add(pos.reader_dim)
        return pos

    def read_of(self, ref: _Ref) -> Read:
        found = {d: self.position(ref, d) for d in ref.item.dims}
        guard = both(self.guard, ref.guard)
        if all(isinstance(p, Coord | Const | CoordFn) for p in found.values()):
            return Point(ref.item.name, found, guard)
        return Slice(ref.item.name, {d: _constraint(self.model, d, p) for d, p in found.items()}, guard)

    def slice_of(self, sb: _SliceBuilder) -> Slice:
        out: dict[str, Constraint] = {}
        for d in sb.ref.item.dims:
            if d in sb.free:
                c = sb.frozen[d] if sb.ref.shifts.get(d, 0) == 0 else ANY  # type: ignore[index]
                if isinstance(c, EqualsCoord):
                    self.used.add(c.reader_dim)
            else:
                c = _constraint(self.model, d, self.position(sb.ref, d))
            out[d] = c
        return Slice(sb.ref.item.name, out, sb.guard)

    # == nodes ==
    def walk(self, node: ast.AST, scope: dict[str, Any]) -> Any:
        self.budget.charge(1)
        match node:
            case ast.Constant(value=v):
                return v
            case ast.Name(id=name):
                if name in scope:
                    return scope[name]
                if name in self.formula.env:
                    return self.formula.env[name]
                return BUILTINS[name]
            case ast.Subscript(value=value, slice=key):
                return self.subscript(node, self.walk(value, scope), key, scope)
            case ast.Attribute(value=value, attr=attr):
                return self.attribute(node, self.walk(value, scope), attr)
            case ast.Call(func=func, args=args, keywords=keywords):
                fn = self.walk(func, scope)
                if _BUILTIN_NAMES.get(id(fn), "") in _CONSUMES:
                    self.consumed.update(id(a) for a in args if isinstance(a, ast.GeneratorExp))
                return self.call(node, fn, [self.walk(a, scope) for a in args],
                                 {k.arg: self.walk(k.value, scope) for k in keywords})
            case ast.BinOp(left=left, op=op, right=right):
                a = self.walk(left, scope)
                self.use(a)  # read before what the right side reads, as a run does (a label is used by nothing)
                b = self.walk(right, scope)
                if isinstance(op, ast.Mod) and isinstance(a, _Typed) and isinstance(a.sample, str):
                    raise self.fail(node, "% formatting of text isn't allowed in a formula")  # as a run says
                if not _abstract(a) and not _abstract(b):
                    return BINARY[type(op)](a, b)
                for side, other, on_left in ((a, b, True), (b, a, False)):
                    if isinstance(side, _LabelExpr) and not _abstract(other) and isinstance(op, _PURE_OPS) \
                            and _hashable(other):
                        sym = _OP_SYMBOL[type(op)]
                        text = f"({side.fn.text} {sym} {other!r})" if on_left else f"({other!r} {sym} {side.fn.text})"
                        return _LabelExpr(side.source, side.fn.then(("op", type(op), other, on_left), text))
                self.use(a)
                self.use(b)
                return _UNKNOWN
            case ast.UnaryOp(op=op, operand=operand):
                a = self.walk(operand, scope)
                if not _abstract(a):
                    return {ast.USub: lambda v: -v, ast.UAdd: lambda v: +v, ast.Not: lambda v: not v}[type(op)](a)
                if isinstance(a, _LabelExpr) and isinstance(op, ast.USub):
                    return _LabelExpr(a.source, a.fn.then(("neg",), f"-{a.fn.text}"))
                self.use(a)
                return _UNKNOWN
            case ast.Compare(left=left, ops=ops, comparators=comparators):
                values = []
                for n in [left, *comparators]:
                    values.append(self.walk(n, scope))
                    self.use(values[-1])
                if len(ops) == 1 and isinstance(ops[0], ast.Eq):
                    test = self.test(*values)
                    if test is not None:
                        return test
                return _UNKNOWN
            case ast.BoolOp(op=op, values=values):
                self.branched = True
                found = []
                passed: Guard | None = None  # what the operands before this one say, when they are on coords only
                for i, n in enumerate(values):
                    with self.within(passed, sure=i == 0):
                        v = self.walk(n, scope)
                        self.use(v)
                    found.append(_guarded(v, passed))
                    g = self.condition(n, scope)
                    if g is not None:
                        passed = both(passed, g if isinstance(op, ast.And) else negate(g))
                return _Unknown(tuple(v for v in found if _abstract(v)), bare=True)
            case ast.IfExp(test=test, body=body, orelse=orelse):
                t = self.walk(test, scope)
                self.use(t)
                if not _abstract(t):
                    return self.walk(body if t else orelse, scope)
                self.branched = True
                g = self.condition(test, scope)  # a branch on coords: each arm is read only where it is taken
                arms = []
                for arm, when in ((body, g), (orelse, negate(g) if g is not None else None)):
                    with self.within(when, sure=False):
                        arms.append(_guarded(self.walk(arm, scope), when))
                return _Unknown(tuple(v for v in arms if _abstract(v)), bare=True)
            case ast.List(elts=elts) | ast.Tuple(elts=elts) | ast.Set(elts=elts):
                found = [self.walk(e, scope) for e in elts]
                if not any(_abstract(v) for v in found):
                    return set(found) if isinstance(node, ast.Set) else list(found) if isinstance(node, ast.List) \
                        else tuple(found)
                return _Tuple(tuple(v for v in found if _abstract(v)), parts=tuple(found))
            case ast.Dict(keys=keys, values=values):
                found = [self.walk(n, scope) for n in [*keys, *values] if n is not None]
                if not any(_abstract(v) for v in found):
                    return {self.walk(k, scope): self.walk(v, scope) for k, v in zip(keys, values)}
                return _Unknown(tuple(v for v in found if _abstract(v)))
            case ast.Slice(lower=lo, upper=hi, step=st):
                parts = [self.walk(p, scope) if p is not None else None for p in (lo, hi, st)]
                if any(_abstract(p) for p in parts):
                    for p in parts:
                        self.use(p)
                    return _UNKNOWN
                return slice(*parts)
            case ast.ListComp(elt=elt, generators=gens) | ast.SetComp(elt=elt, generators=gens) | \
                    ast.GeneratorExp(elt=elt, generators=gens):
                self.branched = True
                outer = self.guard, self.sure, self.loops
                try:
                    inner, passed = self.comprehend(node, gens, scope)
                    return _Unknown((_guarded(self.walk(elt, inner), passed),))
                finally:
                    self.guard, self.sure, self.loops = outer
            case ast.DictComp(key=key, value=value, generators=gens):
                self.branched = True
                outer = self.guard, self.sure, self.loops
                try:
                    inner, passed = self.comprehend(node, gens, scope)
                    pair = (self.walk(key, inner), self.walk(value, inner))
                    return _Unknown(tuple(_guarded(v, passed) for v in pair))
                finally:
                    self.guard, self.sure, self.loops = outer
        raise self.fail(node, f"{type(node).__name__} isn't allowed in a formula")

    @contextlib.contextmanager
    def within(self, guard: Guard | None, sure: bool = True) -> Iterator[None]:
        """Read what comes inside a branch taken only where `guard` holds (not `sure`: a branch that may not be
        taken at all)."""
        outer = self.guard, self.sure
        self.guard = both(outer[0], guard)
        self.sure = self.sure and sure
        try:
            yield
        finally:
            self.guard, self.sure = outer

    def condition(self, node: ast.AST, scope: dict[str, Any]) -> Guard | None:
        """A condition as a guard, when it uses only coords, constants and pure functions of them; else None."""
        cond = self.cond(node, scope)
        return None if cond is None else Guard(cond, ast.unparse(node))

    def cond(self, node: ast.AST, scope: dict[str, Any]) -> tuple | None:
        match node:
            case ast.BoolOp(op=op, values=values):
                parts = [self.cond(v, scope) for v in values]
                if any(p is None for p in parts):
                    return None
                return ("and" if isinstance(op, ast.And) else "or", tuple(parts))
            case ast.UnaryOp(op=ast.Not(), operand=operand):
                part = self.cond(operand, scope)
                return None if part is None else ("not", part)
            case ast.Compare(left=left, ops=ops, comparators=comparators):
                terms = [self.term(n, scope) for n in [left, *comparators]]
                if any(t is None for t in terms):
                    return None
                for op, right in zip(ops, terms[1:]):
                    if isinstance(op, ast.In | ast.NotIn):
                        if right[0] != "const" or not isinstance(right[1], tuple | frozenset):
                            return None  # in a literal tuple, list or set only
                    elif not isinstance(op, _ORDER_OPS):
                        return None
                return ("cmp", tuple(OP_TEXT[type(op)] for op in ops), tuple(terms))
        term = self.term(node, scope)
        return None if term is None else ("truth", term)

    def term(self, node: ast.AST, scope: dict[str, Any]) -> tuple | None:
        """A value of a guard: ("coord", dim), ("const", value) or a pure function of them; None for anything else."""
        match node:
            case ast.Constant(value=v):
                return ("const", v) if _hashable(v) else None
            case ast.Name(id=name):
                v = scope[name] if name in scope else self.formula.env.get(name, _UNKNOWN)
                return _const(v)
            case ast.Tuple(elts=elts) | ast.List(elts=elts) | ast.Set(elts=elts):
                parts = [self.term(e, scope) for e in elts]
                if any(p is None or p[0] != "const" for p in parts):
                    return None
                values = [p[1] for p in parts]  # type: ignore[index]
                return ("const", frozenset(values) if isinstance(node, ast.Set) else tuple(values))
            case ast.Subscript(value=value, slice=ast.Constant(value=str() as dim)) if self.is_coords(value, scope):
                return ("coord", dim) if dim in self.dims else None
            case ast.Call(func=ast.Attribute(value=value, attr="get"), args=[ast.Constant(value=str() as dim)],
                          keywords=[]) if self.is_coords(value, scope):
                return ("coord", dim) if dim in self.dims else None
            case ast.Call(func=ast.Attribute(value=value, attr="replace"), args=[], keywords=keywords):
                target = self.term(value, scope)
                kw = [(k.arg, self.term(k.value, scope)) for k in keywords]
                if target is None or any(k is None or t is None or t[0] != "const" for k, t in kw):
                    return None
                return ("replace", target, tuple(sorted((k, t[1]) for k, t in kw)))  # type: ignore[index]
            case ast.Attribute(value=value, attr=attr) if attr in _DATE_FIELDS:
                target = self.term(value, scope)
                return None if target is None else ("attr", target, attr)
            case ast.BinOp(left=left, op=op, right=right) if isinstance(op, _PURE_OPS):
                a, b = self.term(left, scope), self.term(right, scope)
                return None if a is None or b is None else ("op", type(op), a, b)
            case ast.UnaryOp(op=ast.USub(), operand=operand):
                target = self.term(operand, scope)
                return None if target is None else ("neg", target)
        return None

    def is_coords(self, node: ast.AST, scope: dict[str, Any]) -> bool:
        return isinstance(node, ast.Name) and scope.get(node.id) is _COORDS

    def test(self, a: Any, b: Any) -> _Test | None:
        """a == b, when it narrows a loop's label: fn(label) == coords[dim], or == a constant."""
        for side, other in ((a, b), (b, a)):
            if not (isinstance(side, _LabelExpr) and isinstance(side.source, _LabelVar)):
                continue
            fn = side.fn if side.fn.steps else IDENTITY
            if isinstance(other, _LabelExpr) and isinstance(other.source, str) and other.source != "?" \
                    and not other.fn.steps:
                return _Test(side.source, EqualsCoord(other.source, fn))
            if not _abstract(other) and _hashable(other):
                return _Test(side.source, EqualsConst(fn, other))
        return None

    def comprehend(self, node: ast.AST, gens: list[ast.comprehension],
                   scope: dict[str, Any]) -> tuple[dict[str, Any], Guard | None]:
        """Bind the loops' names, and read their conditions. An `if` on coords only guards what comes after it: the
        later conditions and loops, the element, and the values of a loop's rows not read before it. Leaves
        self.guard with those guards on, and self.sure and self.loops as they are for the element (the caller puts
        them back), and gives the guards.

        Loops over constants (`range(100_000)`) that surely run all the way, one inside the other, take a step per
        value each: past the step budget, the formula can't run, which is known here."""
        scope = dict(scope)
        start = len(self.slices)
        passed: Guard | None = None
        counting = self.sure and (not isinstance(node, ast.GeneratorExp) or id(node) in self.consumed)
        for gen in gens:
            it = self.walk(gen.iter, scope)
            if isinstance(it, _Ref):  # a run can't loop over a cell either
                raise self.fail(gen.iter, f"a formula can't loop over a cell; go through its cells with "
                                          f"{it.item.name}.items()")
            if counting and not _abstract(it) and isinstance(it, range | str | list | tuple | dict | set | frozenset):
                self.loops *= len(it)
                self.spent += self.loops  # a step per value, each time the loops around it come round
                counting = len(it) > 0 and not gen.ifs  # an if lets some through: the loops inside run fewer times
            else:
                counting = False
            self.sure = counting
            self.bind_loop(gen.target, it, scope)
            for cond in gen.ifs:
                for part in _conjuncts(cond):
                    v = self.walk(part, scope)
                    self.use(v)
                    if isinstance(v, _Test) and v.var.constraint == ANY:
                        v.var.constraint = v.constraint
                        continue
                    g = self.condition(part, scope)
                    if g is None:
                        continue
                    passed = both(passed, g)
                    self.guard = both(self.guard, g)
                    for sb in self.slices[start:]:
                        if sb.frozen is None:  # no value of its rows read yet: the ones read come after this if
                            sb.guard = both(sb.guard, g)
        return scope, passed

    def bind_loop(self, target: ast.AST, it: Any, scope: dict[str, Any]) -> None:
        if isinstance(it, _Rows):
            sb = self.new_slice(it.ref)
            if isinstance(target, ast.Tuple) and len(target.elts) == 2:
                key, value = target.elts
                if isinstance(key, ast.Tuple):
                    if len(key.elts) != len(sb.free):
                        raise self.fail(target, f"{it.ref.item.name}.items() gives one label per dim "
                                                f"({', '.join(sb.free) or 'none'}), in that order")
                    for t, d in zip(key.elts, sb.free):
                        self.bind(t, _LabelExpr(sb.vars[d]), scope)
                else:
                    self.bind(key, _RowKey(sb), scope)
                self.bind(value, _RowValue(sb), scope)
            else:
                self.bind(target, _RowPair(sb), scope)
        elif isinstance(it, _LoopLabels):
            self.bind(target, _LabelExpr(_LabelVar(it.constraint)), scope)
        else:
            if isinstance(it, _Coords):
                self.labels = True
            refs = it.refs if isinstance(it, _Unknown) else ()
            self.bind(target, _Unknown(refs, bare=True), scope)

    def bind(self, target: ast.AST, v: Any, scope: dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            scope[target.id] = v
        elif isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:  # unpacking something not followed: each part may be any of it
                self.bind(t, v if isinstance(v, _Unknown) else _Unknown((v,) if _abstract(v) else (), bare=True),
                          scope)

    # == subscripts, attributes, calls ==
    def subscript(self, node: ast.Subscript, target: Any, key_node: ast.AST, scope: dict[str, Any]) -> Any:
        if isinstance(target, _Coords):
            dim = self.walk(key_node, scope)
            return self.coord(node, dim)
        if isinstance(target, _Ref):
            if isinstance(key_node, ast.Tuple):
                keys = [self.walk(e, scope) for e in key_node.elts]
            else:
                key = self.walk(key_node, scope)
                keys = _labels_of_key(key)
            return self.point(node, target, keys)
        key = self.walk(key_node, scope)
        self.use(key)
        if isinstance(target, _RowKey) and isinstance(key, int) and not isinstance(key, bool) \
                and -len(target.sb.free) <= key < len(target.sb.free):
            return _LabelExpr(target.sb.vars[target.sb.free[key]])
        if isinstance(target, _RowPair) and key in (0, 1) and not isinstance(key, bool):
            return _RowKey(target.sb) if key == 0 else _RowValue(target.sb)
        if isinstance(target, _Tuple) and isinstance(key, int) and not isinstance(key, bool) \
                and -len(target.parts) <= key < len(target.parts):
            return target.parts[key]
        if isinstance(target, _Typed):
            if not target.keys or _abstract(key):
                return _UNKNOWN
            if not _hashable(key) or key not in target.sample:
                raise self.fail(node, f"no {key!r}: this cell's time dims are {', '.join(target.sample) or 'none'}")
            return target.sample[key]
        if isinstance(target, _Unknown) and not target.bare:
            return _Unknown(target.refs, bare=True)  # an element of a list: one of what it holds
        if _abstract(target):
            self.lose(target)
            return _UNKNOWN
        if _abstract(key):
            return _UNKNOWN
        return _getitem(target, key)

    def coord(self, node: ast.AST, dim: Any) -> _LabelExpr:
        if _abstract(dim) or not isinstance(dim, str):
            self.labels = True
            return _LabelExpr("?")  # a label of the reader's, which one not known: compares with nothing
        if dim not in self.dims:
            raise self.fail(node, f"coords has no {dim!r}; this cell's dims are {', '.join(self.dims) or 'none'}")
        self.labels = True
        self.used.add(dim)
        return _LabelExpr(dim)

    def point(self, node: ast.AST, ref: _Ref, keys: list[Any]) -> _Ref:
        """item[label, ...]: one label per dim the ref leaves free, in the item's order."""
        free = [d for d in ref.item.dims if d not in ref.fixed]
        name = ref.item.name
        if keys is None:  # a key not known: any label of each
            return _Ref(ref.item, ref.fixed | {d: ANY for d in free}, ref.shifts, ref.guard)
        if len(keys) != len(free):
            raise self.fail(node, f"an item is read with one label per dim ({', '.join(free) or 'none'}), in that "
                                  f"order, e.g. {name}[{', '.join(repr(d) for d in free) or '()'}]")
        fixed = dict(ref.fixed)
        for d, k in zip(free, keys):
            fixed[d] = self.label_position(node, ref.item, d, k)
        return _Ref(ref.item, fixed, ref.shifts, ref.guard)

    def label_position(self, node: ast.AST, item: Item, d: str, k: Any) -> Any:
        """Where a label given for dim `d` (in [...] or .sel()) puts the read: a Position, or a Constraint."""
        if isinstance(k, _LabelExpr):
            if isinstance(k.source, str) and k.source != "?":
                return CoordFn(k.source, k.fn) if k.fn.steps else Coord(k.source)
            if isinstance(k.source, _LabelVar) and not k.fn.steps:
                return k.source.constraint
            return ANY
        if isinstance(k, _Ref) and k.item.dtype is not str:  # a run refuses it too
            raise self.fail(node, f"{k.item.name!r} is {k.item.dtype.__name__}, not a label of {d!r}; read a str "
                                  f"item, or one of type tm.Ref({d!r})")
        if _abstract(k):
            self.use(k)  # a label read from a cell (a pointer): that cell is read, and the label is any
            return ANY
        dimension = self.model.dimensions[d]
        try:
            label = dimension.label(k) if dimension.dtype is not None else k
        except Exception as e:  # noqa: BLE001 - not a date: the message says why
            raise self.fail(node, str(e)) from None
        if not isinstance(label, str):
            raise self.fail(node, f"a label of {d!r} is text, got {k!r}")
        if label not in dimension and not dimension.open:
            dimension.require(label)
        return Const(str(label))

    def attribute(self, node: ast.Attribute, target: Any, attr: str) -> Any:
        if isinstance(target, _Coords):
            _getattr(MappingProxyType({}), attr)  # refuses what coords doesn't have, as a run would
            return _Method(target, attr)
        if isinstance(target, _Ref):
            if attr in _HELPERS:
                return _Method(target, attr)
            if attr in _LABEL_ATTRS:
                self.labels = True
                return self.periods(node, target.item.name, attr) if attr != "coords" else _UNKNOWN
            if attr in ("dt", "str"):
                self.use(target)
                return self.accessor(target.item, attr)
            name, dim = target.item.name, (target.item.dims or ("dim",))[0]
            hint = (f'; to total across a dimension, sum over its labels: sum({name}.sel({dim}=c) for c in '
                    f'{name}.labels("{dim}"))' if attr in _TOTALLING else "")
            raise self.fail(node, f"a formula can't use .{attr} on a cell{hint}")
        if isinstance(target, _LabelExpr):
            if attr in _DATE_FIELDS:
                return _LabelExpr(target.source, target.fn.then(("attr", attr), f"{target.fn.text}.{attr}"))
            if attr == "replace":
                return _Method(target, attr)
            return _UNKNOWN
        if isinstance(target, (_RowValue, _RowKey, _RowPair, _Rows)):
            if isinstance(target, _RowValue) and attr == "is_nil":
                return _Method(target, attr)
            if isinstance(target, _RowValue) and attr in ("dt", "str"):
                self.use(target)
                return self.accessor(target.sb.ref.item, attr)
            self.lose(target)
            return _UNKNOWN
        if isinstance(target, _LoopLabels | _Typed):  # labels(...) and children(...) give a list
            try:
                found = _getattr(target.sample if isinstance(target, _Typed) else [], attr)
            except DefinitionError as e:
                raise self.fail(node, str(e)) from None
            return _Typed(found) if isinstance(found, str) else _UNKNOWN  # a period's label is text whatever it is
        if isinstance(target, _Unknown) and not target.bare:
            return _Unknown(target.refs, bare=True)  # a list's or dict's method: what it gives is one of its parts
        if _abstract(target):
            if isinstance(target, _Unknown) and target.refs:
                self.lose(target)
            return _UNKNOWN
        return _getattr(target, attr)

    def periods(self, node: ast.AST, name: str, attr: str) -> Any:
        """`.period` or `.periods` on an input: the reader's period on its time dim, or on each. A `.period` with no
        time dim, or with two, is refused, as a run refuses it at every cell."""
        time = [d for d in self.dims if self.model.dimensions[d].is_time]
        if attr == "periods":
            return _Typed({d: self.sample_period(d) for d in time}, keys=True)
        if not time:
            raise self.fail(node, f"{name}.period: none of this cell's dims ({', '.join(self.dims) or 'none'}) is a "
                                  "time dimension; make one with tm.period_range(...)")
        if len(time) > 1:
            raise self.fail(node, f"{name}.period: this cell has several time dims ({', '.join(time)}); "
                                  f"use {name}.periods[{time[0]!r}]")
        return self.sample_period(time[0])

    def sample_period(self, dim: str) -> Any:
        coords = self.model.dimensions[dim].coords
        return _Typed(self.model.dimensions[dim].period(coords[0])) if coords else _UNKNOWN

    def accessor(self, item: Item, attr: str) -> Any:
        """`.dt` on a cell of a date item, `.str` on one of a str item: what they have is known. On another item a
        run refuses it when the cell has a value (a missing one stays missing), so that is left to the run."""
        if attr == "dt" and item.dtype in (date, datetime):
            return _Typed(dates.DatetimeAccessor(date(2000, 1, 1)))
        if attr == "str" and item.dtype is str:
            return _Typed(StringAccessor(""))
        return _UNKNOWN

    def call(self, node: ast.Call, fn: Any, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if isinstance(fn, _Method):
            return self.method(node, fn, args, kwargs)
        if _abstract(fn):
            for v in [*args, *kwargs.values()]:
                self.use(v)
            return _Unknown(fn.refs, bare=True) if isinstance(fn, _Unknown) else _UNKNOWN
        values = [*args, *kwargs.values()]
        name = _BUILTIN_NAMES.get(id(fn), "")
        if not any(_abstract(v) for v in values):
            return fn(*args, **kwargs)  # constants: what a run computes too (a bad one fails here as there)
        for v in values:
            if isinstance(v, _Rows):
                rv = self.rows_read(v)  # sorted(amount.items()), len(...): every row
                if name in _RETURNS_ARGS:
                    return _Unknown((rv,))
                continue
            self.use(v)
        if name in _RETURNS_ARGS:
            return _Unknown(tuple(v for v in values if _abstract(v)), bare=name in ("max", "min"))
        return _UNKNOWN

    def method(self, node: ast.Call, fn: _Method, args: list[Any], kwargs: dict[str, Any]) -> Any:
        target, name = fn.target, fn.name
        if isinstance(target, _Coords):
            self.labels = True
            if name == "get" and args and not _abstract(args[0]) and not kwargs:
                return self.coord(node, args[0])
            return _UNKNOWN
        if isinstance(target, _LabelExpr):  # .replace(day=1) on a date label
            if args or any(_abstract(v) or not _hashable(v) for v in kwargs.values()):
                return _UNKNOWN
            kw = tuple(sorted(kwargs.items()))
            text = f"{target.fn.text}.replace({', '.join(f'{k}={v!r}' for k, v in kw)})"
            return _LabelExpr(target.source, target.fn.then(("replace", kw), text))
        if isinstance(target, _RowValue):
            self.use(target)
            return _UNKNOWN
        ref: _Ref = target
        item = ref.item
        if name == "is_nil":
            self.use(ref)
            return _UNKNOWN
        if name == "items":
            if args or kwargs:
                raise self.fail(node, ".items() takes no arguments")
            self.passes = True
            return _Rows(ref)
        if name == "get":
            if not args or len(args) > 2 or kwargs:
                raise self.fail(node, ".get() takes a key and a default, e.g. amount.get((d, s), 0)")
            keys = _labels_of_key(args[0])
            self.branched = True
            self.use(self.point(node, ref, keys))
            default = args[1] if len(args) == 2 else None
            self.use(default)
            return _Unknown((default,) if _abstract(default) else (), bare=True)
        if name == "sel":
            fixed = dict(ref.fixed)
            for d, v in kwargs.items():
                if d not in item.dims:
                    raise UnknownCoord(f"{item.name!r} has no dim {d!r}")
                fixed[d] = self.label_position(node, item, d, v)
            return _Ref(item, fixed, ref.shifts, ref.guard)
        if name in ("shift", "lag", "lead"):
            if name == "shift":
                steps = dict(kwargs)
                if args:
                    raise self.fail(node, ".shift() takes dim=steps, e.g. .shift(month=1)")
            else:
                if not args or len(args) > 2 or set(kwargs) - {"n"}:
                    raise self.fail(node, f".{name}() takes a dim and a number of steps, e.g. .{name}('month')")
                n = args[1] if len(args) == 2 else kwargs.get("n", 1)
                dim = args[0]
                if _abstract(dim):
                    raise self.fail(node, f"the dim of .{name}() depends on a value")
                steps = {dim: n if _abstract(n) else (n if name == "lag" else -n)}
            shifts = dict(ref.shifts)
            for d, n in steps.items():
                if d not in item.dims:
                    raise UnknownCoord(f"{item.name!r} has no dim {d!r}")
                if self.model.dimensions[d].hierarchy:
                    raise self.fail(node, f"can't shift along {d!r}: a hierarchy has no previous or next label")
                if self.model.dimensions[d].open and not self.model.dimensions[d].unbounded:
                    raise self.fail(node, _open_shift_message(d))
                if isinstance(n, _Ref):  # a run refuses a cell as a number of steps too
                    raise self.fail(node, f"the number of steps of .{name}() depends on a value: {n.item.name} is a cell, not a "
                                          f"whole number; int({n.item.name}) reads it as one")
                if _abstract(n):
                    self.use(n)
                    shifts[d] = None
                    continue
                if isinstance(n, bool) or not isinstance(n, int):
                    raise self.fail(node, f"shift({d}=...) takes a whole number of steps, got {n!r}")
                shifts[d] = None if shifts.get(d, 0) is None else shifts.get(d, 0) + n
            return _Ref(item, ref.fixed, shifts, ref.guard)
        # the reader's labels: children, labels, parent, attrs
        span = name == "labels" and len(args) > 1  # labels(dim, first, last): the dates of an unbounded dimension
        if any(_abstract(a) for a in (args[:1] if span else args)):
            raise self.fail(node, f"the dim of .{name}() depends on a value")
        dim = args[0] if args else None
        if not isinstance(dim, str) or dim not in self.model.dimensions:
            raise self.fail(node, f".{name}({dim!r}): no dimension {dim!r}")
        dimension = self.model.dimensions[dim]
        if name == "labels" and span:
            if len(args) != 3 or kwargs:
                raise self.fail(node, f".labels({dim!r}, first, last) takes two dates and no attrs, "
                                      f"e.g. .labels({dim!r}, start, end)")
            if not dimension.unbounded:
                raise self.fail(node, f".labels({dim!r}, first, last): a range of dates is for an unbounded dimension; "
                                      f"{dim!r} lists its own labels with .labels({dim!r})")
            for end in args[1:]:
                self.use(end)  # the dates it runs between are read, so a change to them reaches it
            return _LoopLabels(dim, ANY)
        if name == "labels" and dimension.unbounded and item.formula is not None:
            raise self.fail(node, f"{item.name!r} is calculated over {dim!r}, which is unbounded, so it has no list of "
                                  f"{dimension.unit}; give the range, e.g. {item.name}.labels({dim!r}, start, end), with two date inputs")
        if name in ("labels", "children"):
            self.listed.add(dim)
        if name == "labels":
            constraint: Constraint = ANY
            in_use = {a for label in dimension.coords for a in dimension[label].attrs}
            for attr, v in kwargs.items():
                if dimension.coords and attr not in in_use:
                    raise self.fail(node, f"no label of {dim!r} has the attr {attr!r}; attrs in use: "
                                          f"{', '.join(sorted(in_use)) or 'none'}")
                if constraint != ANY:
                    continue  # one constraint per dim; the others leave it wider
                if isinstance(v, _LabelExpr) and isinstance(v.source, str) and v.source != "?" and not v.fn.steps:
                    constraint = EqualsCoord(v.source, Attr(dim, attr))
                elif not _abstract(v) and _hashable(v):
                    constraint = EqualsConst(Attr(dim, attr), v)
                else:
                    self.use(v)
            return _LoopLabels(dim, constraint)
        if dim not in self.dims:
            raise self.fail(node, f"this cell has no {dim!r} label; its dims are {', '.join(self.dims) or 'none'}")
        self.labels = True
        self.used.add(dim)
        if name in ("children", "parent") and dimension.hierarchy is None:
            raise self.fail(node, f"{dim!r} is not a hierarchy; .labels({dim!r}) gives all its labels")
        if name == "children":
            return _LoopLabels(dim, EqualsCoord(dim, Parent(dim)))
        return _Typed({}) if name == "attrs" else _UNKNOWN


_ORDER_OPS = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _const(v: Any) -> tuple | None:
    """A name's value as a guard's constant: plain data only (a list as a tuple, a set as a frozenset)."""
    if _abstract(v):
        return None
    if isinstance(v, list | tuple):
        parts = [_const(p) for p in v]
        return None if any(p is None for p in parts) else ("const", tuple(p[1] for p in parts))  # type: ignore[index]
    if isinstance(v, set | frozenset):
        return ("const", frozenset(v)) if all(_const(p) is not None for p in v) else None
    if v is None or isinstance(v, bool | int | float | str | date | timedelta):
        return ("const", v)
    return None


def both(a: Guard | None, b: Guard | None) -> Guard | None:
    """Both guards: a read inside two branches on coords happens where both are taken."""
    if a is None or b is None or a == b:
        return a if b is None else b
    parts = tuple(dict.fromkeys(p for g in (a, b) for p in (g.cond[1] if g.cond[0] == "and" else (g.cond,))))
    return Guard(("and", parts), f"{a.text} and {b.text}")


def negate(g: Guard) -> Guard:
    return Guard(("not", g.cond), f"not ({g.text})")


def _guarded(v: Any, guard: Guard | None) -> Any:
    """`v`, out of a branch taken only where `guard` holds: the inputs it holds are read only there."""
    if guard is None:
        return v
    if isinstance(v, _Ref):
        return _Ref(v.item, v.fixed, v.shifts, both(v.guard, guard))
    if isinstance(v, _Tuple):
        return _Tuple(tuple(_guarded(r, guard) for r in v.refs), v.bare, tuple(_guarded(p, guard) for p in v.parts))
    if isinstance(v, _Unknown) and v.refs:
        return _Unknown(tuple(_guarded(r, guard) for r in v.refs), v.bare)
    return v


def _conjuncts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return [p for v in node.values for p in _conjuncts(v)]
    return [node]


def _abstract(v: Any) -> bool:
    return isinstance(v, (_Value, _Ref))


def _hashable(v: Any) -> bool:
    try:
        hash(v)
    except TypeError:
        return False
    return True


def _labels_of_key(key: Any) -> list[Any] | None:
    """The labels a key gives: a tuple's parts, a loop's row key's labels, or the one label; None when not known."""
    if isinstance(key, _RowKey):
        return [_LabelExpr(key.sb.vars[d]) for d in key.sb.free]
    if isinstance(key, _Tuple):
        return list(key.parts)
    if isinstance(key, (tuple, list)):
        return list(key)
    if isinstance(key, _Unknown) and not key.bare:
        return None
    return [key]


_OP_SYMBOL = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.FloorDiv: "//", ast.Mod: "%", ast.Pow: "**"}


def _constraint(model: Model, d: str, pos: Any) -> Constraint:
    """A position as a constraint on the read label."""
    if isinstance(pos, Coord):
        return EqualsCoord(pos.dim, Shift(pos.steps) if pos.steps else IDENTITY)
    if isinstance(pos, Const):
        return EqualsConst(Shift(pos.steps) if pos.steps else IDENTITY, label_value(model, d, pos.label))
    if isinstance(pos, CoordFn):
        return ANY
    return pos


# == evaluating patterns ======================================================

def _equal(a: Any, b: Any) -> bool:
    if a is NOWHERE or b is NOWHERE:
        return False
    try:
        return compare("==", a, b)
    except Exception:  # noqa: BLE001 - not comparable: a run would fail on it; count it as read
        return True


def _apply(fn: LabelFn, model: Model, dim: str, label: str) -> Any:
    try:
        return fn(model, dim, label)
    except Exception:  # noqa: BLE001 - a function a run would fail on: nothing known, so it may match
        return _MAYBE


class _Maybe:
    pass


_MAYBE = _Maybe()


def holds(read: Read, model: Model, at: Mapping[str, str]) -> bool:
    """Whether `read` happens for the reader at `at`: it has no guard, or its guard holds there (or can't be told:
    a function a run would fail on, or a label `at` doesn't give)."""
    return read.guard is None or _truth(read.guard.cond, model, at) is not False


def _truth(cond: tuple, model: Model, at: Mapping[str, str]) -> Any:
    """A guard's condition at `at`, as a run would find it: True, False or _MAYBE."""
    kind = cond[0]
    if kind == "not":
        found = _truth(cond[1], model, at)
        return found if found is _MAYBE else not found
    if kind in ("and", "or"):
        found = [_truth(p, model, at) for p in cond[1]]
        decides = kind == "or"  # the value that settles it: one True settles an or, one False an and
        if any(f is decides for f in found):
            return decides
        return _MAYBE if any(f is _MAYBE for f in found) else not decides
    try:
        if kind == "cmp":
            values = [_term(t, model, at) for t in cond[2]]
            return all(lhs in rhs if op == "in" else lhs not in rhs if op == "not in" else compare(op, lhs, rhs)
                       for op, lhs, rhs in zip(cond[1], values, values[1:]))
        return bool(_term(cond[1], model, at))
    except Exception:  # noqa: BLE001 - a run fails on it too, or a label not given: nothing known
        return _MAYBE


def _term(term: tuple, model: Model, at: Mapping[str, str]) -> Any:
    kind = term[0]
    if kind == "const":
        return term[1]
    if kind == "coord":
        return label_value(model, term[1], at[term[1]])  # KeyError when `at` doesn't give it: not known
    if kind == "attr":
        return _getattr(_term(term[1], model, at), term[2])
    if kind == "replace":
        return _getattr(_term(term[1], model, at), "replace")(**dict(term[2]))
    if kind == "op":
        return BINARY[term[1]](_term(term[2], model, at), _term(term[3], model, at))
    return -_term(term[1], model, at)  # "neg"


def position_label(model: Model, pos: Position, d: str, at: Mapping[str, str]) -> str | None:
    """The label a position gives along the read dim `d` at the reader's labels `at`; None when there is none."""
    if isinstance(pos, Coord):
        if pos.dim not in at:
            return None
        return shifted(model, d, at[pos.dim], pos.steps)
    if isinstance(pos, Const):
        return shifted(model, d, pos.label, pos.steps) if pos.steps else pos.label
    value = pos.fn.apply(label_value(model, pos.dim, at[pos.dim]))
    dimension = model.dimensions[d]
    return str(dimension.label(value)) if dimension.dtype is not None else value if isinstance(value, str) else None


def _position_label_or_maybe(model: Model, pos: Position, d: str, at: Mapping[str, str]) -> Any:
    try:
        return position_label(model, pos, d, at)
    except Exception:  # noqa: BLE001 - a function a run would fail on: nothing known, so it may match
        return _MAYBE


def matches(read: Read, model: Model, at: Mapping[str, str], key: tuple[str, tuple[str, ...]]) -> bool:
    """Whether the cell `key` is among what `read` reads for the reader at `at`."""
    name, labels = key
    if read.item != name or not holds(read, model, at):
        return False
    if isinstance(read, Opaque):
        return True
    cell = dict(zip(model.items[name].dims, labels))
    if isinstance(read, Point):
        for d, pos in read.positions.items():
            label = _position_label_or_maybe(model, pos, d, at)
            if label is not _MAYBE and label != cell[d]:
                return False
        return True
    for d, c in read.constraints.items():
        if not meets(model, d, cell[d], c, at):
            return False
    return True


def meets(model: Model, d: str, label: str, c: Constraint, at: Mapping[str, str]) -> bool:
    """Whether a label of the read dim `d` meets the constraint for the reader at `at` (a label a function fails on
    may: it counts as met)."""
    if isinstance(c, AnyLabel):
        return True
    value = _apply(c.fn, model, d, label)
    if value is _MAYBE:
        return True
    if isinstance(c, EqualsCoord):
        if c.reader_dim not in at:
            return True
        return _equal(value, label_value(model, c.reader_dim, at[c.reader_dim]))
    return _equal(value, c.value)


def cells(read: Read, model: Model, at: Mapping[str, str]) -> list[tuple[str, tuple[str, ...]]]:
    """The cells `read` reads for the reader at `at`, as keys: a point's one cell, or the slice's cells that exist
    (along an open dim of an entered item, the entered ones)."""
    item = model.items[read.item]
    if not holds(read, model, at):
        return []
    if isinstance(read, Point):
        out = []
        for d in item.dims:
            try:
                label = position_label(model, read.positions[d], d, at)
            except Exception:  # noqa: BLE001 - a run fails on it too
                return []
            if label is None or label not in model.dimensions[d]:
                return []
            out.append(label)
        return [(item.name, tuple(out))]
    keys = [(item.name, tuple(r.values())) for r in rows(model, Cell(model, item))]
    if isinstance(read, Opaque):
        return keys
    return [k for k in keys if matches(read, model, at, k)]


def pinned(read: Slice, model: Model, at: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """A slice as a trace shows it at the reader's labels: the dims it pins to one label, and the others described."""
    labels, where = {}, {}
    for d, c in read.constraints.items():
        if isinstance(c, EqualsCoord) and isinstance(c.fn, Identity) and c.reader_dim in at:
            labels[d] = at[c.reader_dim]
        elif isinstance(c, EqualsConst) and isinstance(c.fn, Identity):
            labels[d] = c.value.isoformat() if isinstance(c.value, date) else str(c.value)
        elif isinstance(c, AnyLabel):
            where[d] = "any"
        else:
            value = at.get(c.reader_dim) if isinstance(c, EqualsCoord) else c.value
            shown = value.isoformat() if isinstance(value, date) else str(value)
            where[d] = f"{c.fn.show(d)} == {shown}"
    return labels, where


def readers(read: Read, reader: Item | Mapping[str, Iterable[str]], new_key: tuple[str, tuple[str, ...]],
            model: Model) -> list[dict[str, str]]:
    """The reader cells (as coords) whose `read` reaches the cell `new_key` of the read item, found by evaluating
    the read's label functions on that cell's labels. Reader dims the read doesn't constrain take every label.
    `reader` is the reading item, or a check's runs: {dim: labels}. A reader cell where the read's guard doesn't hold
    is left out."""
    if isinstance(reader, Mapping):
        dims = list(reader)
        all_labels = {d: list(reader[d]) for d in dims}
    else:
        dims = list(reader.dims)
        all_labels = {d: list(model.dimensions[d].coords) for d in dims}
    name, labels = new_key
    if read.item != name:
        return []
    cell = dict(zip(model.items[name].dims, labels))
    allowed: dict[str, set[str]] = {}

    def narrow(rd: str, found: set[str] | None) -> None:
        if rd not in all_labels or found is None:
            return
        found = found & set(all_labels[rd])
        allowed[rd] = allowed[rd] & found if rd in allowed else found

    if isinstance(read, Point):
        for d, pos in read.positions.items():
            if isinstance(pos, Coord):
                back = shifted(model, d, cell[d], -pos.steps) if pos.steps else cell[d]
                narrow(pos.dim, {back} if back is not None else set())
            elif isinstance(pos, Const):
                if position_label(model, pos, d, {}) != cell[d]:
                    return []
            else:
                narrow(pos.dim, {c for c in all_labels.get(pos.dim, ()) if _lands(model, pos, d, c, cell[d])})
    elif isinstance(read, Slice):
        for d, c in read.constraints.items():
            if isinstance(c, AnyLabel):
                continue
            value = _apply(c.fn, model, d, cell[d])
            if value is _MAYBE:
                continue
            if isinstance(c, EqualsConst):
                if not _equal(value, c.value):
                    return []
                continue
            narrow(c.reader_dim, _labels_equal(model, c.reader_dim, value, all_labels.get(c.reader_dim, ())))
    choices = [sorted(allowed[d], key=all_labels[d].index) if d in allowed else all_labels[d] for d in dims]
    found = (dict(zip(dims, combo)) for combo in itertools.product(*choices))
    return [at for at in found if holds(read, model, at)]


def _lands(model: Model, pos: CoordFn, d: str, reader_label: str, label: str) -> bool:
    try:
        return position_label(model, pos, d, {pos.dim: reader_label}) == label
    except Exception:  # noqa: BLE001 - a run fails on it too
        return True


def _labels_equal(model: Model, rd: str, value: Any, labels: Iterable[str]) -> set[str]:
    """The reader's labels along `rd` whose value (as coords gives it) equals `value`."""
    if value is NOWHERE:
        return set()
    labels = list(labels)
    dimension = model.dimensions[rd]
    if isinstance(value, (str, date)) and not isinstance(value, datetime):
        try:
            label = dimension.label(value) if dimension.dtype is not None else value
        except Exception:  # noqa: BLE001 - not a label of a date dimension: compare one by one
            label = None
        if isinstance(label, str) and (dimension.dtype is None or isinstance(value, date)):
            return {label} if label in set(labels) else set()
    return {c for c in labels if _equal(value, label_value(model, rd, c))}


# == the runtime-subset check =================================================

def check_reads(lineage: Lineage, model: Model, at: Mapping[str, str], reads: list, what: str) -> None:
    """With CHECK_SUBSET on: every cell a run read is among the cells the patterns predict (R11b)."""
    for cell, cell_at in reads:
        try:
            full = cell.resolve(cell_at)
        except OutOfRange:  # a lag past the first label reads nothing
            continue
        key = (cell.item.name, tuple(full[d] for d in cell.item.dims))
        if not any(matches(r, model, at, key) for r in lineage.reads):
            message = (f"{what} at {dict(at)} read {key[0]}{list(key[1])}, which none of its read patterns "
                       f"predicts: {lineage.reads}")
            mismatches.append(message)
            raise LineageMismatch(message)


def opaque_warning(where: str, reader: str, opaque: list[str]) -> str:
    items = ", ".join(opaque)
    return (f"{where}: lineage can't follow how it uses {items}, so a change to any cell of {items} reaches every "
            f"{reader}; read it with {opaque[0]}[...], {opaque[0]}.get(...) or a loop over {opaque[0]}.items()")


__all__ = ["ANY", "CHECK_SUBSET", "IDENTITY", "AnyLabel", "Attr", "Const", "Coord", "CoordFn", "EqualsConst",
           "EqualsCoord", "Expr", "Guard", "Identity", "LabelFn", "Lineage", "LineageMismatch", "LineageWarning",
           "Opaque", "Parent", "Point", "Shift", "Slice", "analyse", "cells", "holds", "matches", "meets",
           "read_patterns", "readers"]
