"""What a formula or check runs with: the inputs it names in its signature (lambda revenue, cost: revenue - cost),
each an ItemArg, and `coords`, the labels of the cell being calculated (or of the check run).

An input behaves as its item's cell at the reader's labels (a number, or a date for a date item), read on demand and
traced; .sel(), .shift(), .lag() and .lead() read other cells of it, item[label, ...], .get() and .items() read cells
as a dict does, and .attrs(), .period, .children() and .labels() give what the model knows about the reader's labels.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import linecache
import types
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from . import dates
from .errors import DefinitionError
from .expr import Cell
from .formula import CellValue, Formula, allow_attrs, charge, data_pass
from .periods import Period, PeriodLabel

if TYPE_CHECKING:
    from .model import Item, Model


class Missing(Exception):
    """A cell a formula reads has no value: the formula's cell is missing too."""


def _function_source(fn: Callable[..., Any]) -> str | None:
    """The text of a lambda (the lambda expression alone); None when unavailable or not a lambda."""
    code = getattr(fn, "__code__", None)
    if code is None:
        return None
    try:
        filename = inspect.getsourcefile(fn) or code.co_filename
    except TypeError:
        return None
    lines = linecache.getlines(filename)
    if not lines:
        return None
    text = "".join(lines)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    if fn.__name__ != "<lambda>":
        return None  # a def: a formula is one lambda
    found = [n for n in ast.walk(tree) if isinstance(n, ast.Lambda) and n.lineno == code.co_firstlineno]
    if len(found) > 1:  # several lambdas on one line: the one whose code matches
        def same(node: ast.Lambda) -> bool:
            try:
                compiled = compile(ast.Expression(node), filename, "eval")
            except (SyntaxError, ValueError):
                return False
            inner = next((c for c in compiled.co_consts if isinstance(c, types.CodeType)), None)
            return inner is not None and inner.co_code == code.co_code
        found = [n for n in found if same(n)]
    if len(found) != 1:
        return None
    return ast.get_source_segment(text, found[0])


def _periods(model: Model, at: Mapping[str, str]) -> dict[str, Period]:
    return {d: model.dimensions[d].period(label) for d, label in at.items() if model.dimensions[d].is_time}


def _the_period(model: Model, at: Mapping[str, str], name: str) -> Period:
    found = _periods(model, at)
    if len(found) == 1:
        return next(iter(found.values()))
    if not found:
        raise DefinitionError(f"{name}.period: none of this cell's dims ({', '.join(at) or 'none'}) is a time "
                              "dimension; make one with tm.period_range(...)")
    raise DefinitionError(f"{name}.period: this cell has several time dims ({', '.join(found)}); "
                          f"use {name}.periods[{next(iter(found))!r}]")


class StringAccessor:
    """`.str` on a text cell, named as pandas' Series.str. `contains` finds plain text, not a
    regular expression (pandas' regex=False)."""

    __slots__ = ("_v",)

    def __init__(self, value: str):
        self._v = value

    def contains(self, text: str, case: bool = True) -> bool:
        return text in self._v if case else text.lower() in self._v.lower()

    def startswith(self, text: str) -> bool:
        return self._v.startswith(text)

    def endswith(self, text: str) -> bool:
        return self._v.endswith(text)

    def len(self) -> int:
        return len(self._v)

    def lower(self) -> str:
        return self._v.lower()

    def upper(self) -> str:
        return self._v.upper()

    def strip(self) -> str:
        return self._v.strip()

    def replace(self, old: str, new: str) -> str:
        return self._v.replace(old, new)


allow_attrs(StringAccessor, {"contains", "endswith", "len", "lower", "replace", "startswith", "strip", "upper"})


# == formulas that name their inputs: lambda amount, coords: ... ===================

COORDS = "coords"  # the one reserved input name: the labels of the cell being calculated (or of the check run)


def inputs(formula: Formula, model: Model, owner: Item | None) -> tuple[str, ...]:
    """The items a formula's parameters name, in order (COORDS for coords). Each parameter is coords, an alias the
    owner item declares (add_item(..., aliases={"sales": "net_sales"})), or an item name."""
    aliases = owner.aliases if owner is not None else {}
    out = []
    for p in formula.params:
        if p == COORDS:
            out.append(COORDS)
        elif p in aliases and aliases[p] in model.items:
            out.append(aliases[p])
        elif p not in aliases and p in model.items:
            out.append(p)
        else:
            what = (f"its alias {p!r} names {aliases[p]!r}, which is not an item" if p in aliases
                    else f"{p!r} is not an item, an alias or coords")
            raise DefinitionError(f"formula {formula.body!r}: {what}; items: {', '.join(model.items) or 'none'}")
    return tuple(out)


def label_value(model: Model, dim: str, label: str) -> Any:
    """A label as a formula sees it: a datetime.date on a date dimension, else its text."""
    return date.fromisoformat(label) if model.dimensions[dim].dtype == "date" else str(label)


def coords_of(model: Model, at: Mapping[str, str]) -> MappingProxyType:
    """`coords`: the labels of the cell being calculated, read-only, dates as datetime.date, a time dimension's label
    as text that also holds its period (coords["month"].days)."""
    return MappingProxyType({d: PeriodLabel(model.dimensions[d].period(label)) if model.dimensions[d].is_time
                             else label_value(model, d, label) for d, label in at.items()})


def sparse(model: Model, item: Item) -> bool:
    """Along its open dimensions the item has only the cells entered: it has an open dim and no formula."""
    return item.formula is None and any(model.dimensions[d].open for d in item.dims)


def point(model: Model, cell: Cell, key: Any) -> Cell | None:
    """item[key]: the cell at one label per dim the cell leaves free, in the item's dim order; a date for a date
    dimension may be a datetime.date. None when a label is new to an open dimension (no such cell yet)."""
    free = cell.free_dims()
    keys = key if isinstance(key, tuple) else (key,)
    name = cell.item.name
    if len(keys) != len(free):
        raise DefinitionError(f"{name}[{key!r}]: an item is read with one label per dim ({', '.join(free) or 'none'}), "
                              f"in that order, e.g. {name}[{', '.join(repr(d) for d in free) or '()'}]")
    labels = {}
    for d, k in zip(free, keys):
        dim = model.dimensions[d]
        label = dim.label(k) if dim.dtype is not None else k
        if not isinstance(label, str):
            raise DefinitionError(f"{name}[{key!r}]: a label of {d!r} is text, got {k!r}")
        if label not in dim:
            if dim.open:
                return None
            dim.require(label)
        labels[d] = str(label)
    return Cell(model, cell.item, cell.coords | labels, cell.shifts)


def rows(model: Model, cell: Cell, entered: Iterable[tuple[str, tuple[str, ...]]] | None = None) -> list[dict[str, str]]:
    """The cells item.items() goes through, as labels of the dims the cell leaves free, in the dims' order: every
    combination along closed dims, and along open ones only those entered (or every one, for a formula item).
    `entered` narrows the entered cells to look at (by default all of them)."""
    free = cell.free_dims()
    if not sparse(model, cell.item):
        for d in free:
            if model.dimensions[d].unbounded:
                raise DefinitionError(
                    f"{cell.item.name}: {d!r} is unbounded, so there is no list of its {model.dimensions[d].unit} to go "
                    f"through; read the ones you want one at a time, e.g. get({cell.item.name!r}, "
                    f"{d}={model.dimensions[d].example!r}) for each, or total them in a formula with labels({d!r}, first, last)")
    labels = [model.dimensions[d].coords for d in free]
    if not sparse(model, cell.item):
        return [dict(zip(free, combo)) for combo in itertools.product(*labels)]
    dims = cell.item.dims
    entered = [k[1] for k in (model._entered(cell.item.name) if entered is None else entered)]
    entered = [k for k in entered if all(k[dims.index(d)] == v for d, v in cell.coords.items())]
    opened = [d for d in free if model.dimensions[d].open]
    closed = [d for d in free if d not in opened]
    present = dict.fromkeys(tuple(k[dims.index(d)] for d in opened) for k in entered)
    out = [dict(zip(opened, o)) | dict(zip(closed, c))
           for o in present for c in itertools.product(*(model.dimensions[d].coords for d in closed))]
    index = [model.dimensions[d].index for d in free]
    out.sort(key=lambda r: tuple(i[r[d]] for i, d in zip(index, free)))
    return [{d: r[d] for d in free} for r in out]


class ItemArg(CellValue):
    """An item named in a formula's signature, seen from the reader's cell: as a value it is the item's cell at the
    reader's labels (a number, or a date for a date item), read on demand; .sel(), .shift(), .lag() and .lead() read
    other cells of it, and it reads cells as a dict does: item[label, ...], item.get(key, default) and item.items().
    .attrs(), .period, .children() and .labels() give what the model knows about the reader's labels. Every cell whose
    value is used is traced."""

    __slots__ = ("_at", "_cell", "_model", "_reads", "_slices")

    def __init__(self, model: Model, cell: Cell, at: Mapping[str, str], reads: list, slices: tuple | None = None):
        # `at` is shared by every input reached from this one; nothing changes it
        self._model, self._cell, self._at, self._reads = model, cell, at, reads
        self._slices = slices  # the formula's slices of this item, when they say which rows it can use

    def _wrap(self, cell: Cell) -> ItemArg:
        return ItemArg(self._model, cell, self._at, self._reads, self._slices)

    @property
    def _name(self) -> str:
        return self._cell.item.name

    def _get(self) -> Any:
        """The cell's value, read (and traced) now."""
        cell, at = self._cell, self._at
        if any(d not in at and d not in cell.coords for d in cell.item.dims):
            open_dims = [d for d in cell.free_dims() if d not in at]
            raise DefinitionError(
                f"{cell!r} leaves {', '.join(open_dims)} open, which this cell doesn't have; "
                f"pick a label, e.g. {self._name}.sel({open_dims[0]}=...)"
            )
        self._reads.append((cell, at))
        return self._model._lookup(cell, at)

    def __float__(self) -> float:
        value = self._get()
        if dates.kind(value) != "number":
            raise TypeError(f"{self._cell!r} is a {dates.kind(value)}, not a number")
        return float(value)

    def __int__(self) -> int:
        value = self._get()
        if dates.kind(value) != "number":
            raise TypeError(f"{self._cell!r} is a {dates.kind(value)}, not a number")
        return int(value)

    @property
    def dt(self) -> dates.DatetimeAccessor:
        """Fields of a date cell, as pandas' Series.dt: start.dt.month, .dt.to_period("M")."""
        value = self._get()
        if not isinstance(value, date):
            raise DefinitionError(f"{self._cell!r}.dt: .dt is for date and datetime items; it is a {dates.kind(value)}")
        return dates.DatetimeAccessor(value)

    @property
    def str(self) -> StringAccessor:
        """Text methods of a str cell, as pandas' Series.str: vendor.str.lower(), .str.contains("Ltd")."""
        value = self._get()
        if not isinstance(value, str):
            raise DefinitionError(f"{self._cell!r}.str: .str is for str items; it is a {dates.kind(value)}")
        return StringAccessor(value)

    # reading other cells
    def _cell_at(self, key: Any) -> Cell | None:
        return point(self._model, self._cell, key)

    def __getitem__(self, key: Any) -> ItemArg:
        """The cell at one label per dim: amount[d, s]; a one-dim item takes the label or a 1-tuple."""
        cell, model = self._cell_at(key), self._model
        if cell is not None and (not sparse(model, cell.item)
                                 or (cell.item.name, tuple(cell.resolve({}).values())) in model._entries):
            return self._wrap(cell)
        own = self._cell
        labels = cell.coords if cell is not None else own.coords | dict(
            zip(own.free_dims(), key if isinstance(key, tuple) else (key,)))
        item = own.item
        raise KeyError(f"{item.name}{_fmt_labels({d: labels[d] for d in item.dims})} has no value: "
                       "use .get(key, default) for a cell that may not be entered")

    def get(self, key: Any, default: Any = None) -> Any:
        """The value at one label per dim, or `default` when that cell has none."""
        cell = self._cell_at(key)
        if cell is None:
            return default
        model, at = self._model, self._at
        if model._read_optional(cell, at) is None:
            return default
        self._reads.append((cell, at))
        return model._lookup(cell, at)

    def items(self) -> list[tuple[tuple[Any, ...], ItemArg]]:
        """((label, ...), value) for each cell, as dict.items() gives them: along an open dim only the cells entered.
        A label of a date dim is a datetime.date. A value is read (and traced) only when the formula uses it."""
        cell, model = self._cell, self._model
        found = None
        if self._slices is not None and not cell.shifts and sparse(model, cell.item) and not _checked(model, cell):
            found = model._rows_reached(cell, self._slices, self._at)
        out = []
        for r in rows(model, cell) if found is None else found:
            key = tuple(label_value(model, d, label) for d, label in r.items())
            out.append((key, self._wrap(Cell(model, cell.item, cell.coords | r, cell.shifts))))
        data_pass(cell.item.name, len(out), len(cell.free_dims()))
        return out

    def sel(self, **coords: Any) -> ItemArg:
        """Fix coords by label; a date dimension's label may be a datetime.date. A label may be a cell holding one:
        milestone_date.sel(project=project), for an item whose value is a label (see Item.ref); the cell is read,
        and traced."""
        labels = {}
        for dim, label in coords.items():
            if isinstance(label, ItemArg):
                what = label._cell
                label = label._get()
                if not isinstance(label, str):
                    raise DefinitionError(f".sel({dim}=...): {what!r} is {dates.kind(label)}, not a label of {dim!r}; "
                                          "read an item of type tm.Ref or str")
            elif dim in self._model.dimensions and self._model.dimensions[dim].dtype:
                label = self._model.dimensions[dim].label(label)
            labels[dim] = label
        return self._wrap(self._cell.sel(**labels))

    def shift(self, **steps: int) -> ItemArg:
        return self._wrap(self._cell.shift(**steps))

    def lag(self, dim: str, n: int = 1) -> ItemArg:
        return self._wrap(self._cell.lag(dim, n))

    def lead(self, dim: str, n: int = 1) -> ItemArg:
        return self._wrap(self._cell.lead(dim, n))

    # what the model knows about the reader's labels
    @property
    def coords(self) -> dict[str, str]:
        """The reader's labels, e.g. {"period": "FY2027"}."""
        return dict(self._at)

    def _label(self, dim: str) -> str:
        if dim not in self._at:
            raise DefinitionError(f"this cell has no {dim!r} label; its dims are {', '.join(self._at) or 'none'}")
        return self._at[dim]

    def attrs(self, dim: str) -> dict:
        """The attrs of the reader's label along `dim`, e.g. revenue.attrs("period") -> {"kind": "forecast"}."""
        label = self._label(dim)
        return dict(self._model.dimensions[dim][label].attrs)

    def _hierarchy(self, dim: str, method: str):
        label = self._label(dim)
        hierarchy = self._model.dimensions[dim].hierarchy
        if hierarchy is None:
            raise DefinitionError(f"{self._name}.{method}({dim!r}): {dim!r} is not a hierarchy; "
                                  f"{self._name}.labels({dim!r}) gives all its labels")
        return hierarchy, label

    def children(self, dim: str) -> list[str]:
        """The labels under the reader's label in a hierarchy, e.g. ["/products/iphone", ...]; [] on a leaf.
        A rollup check: abs(sales - sum(sales.sel(segment=c) for c in sales.children("segment"))) <= 0.5"""
        hierarchy, label = self._hierarchy(dim, "children")
        return hierarchy.children(label)

    def parent(self, dim: str) -> str | None:
        """The label above the reader's label in a hierarchy; None at the top."""
        hierarchy, label = self._hierarchy(dim, "parent")
        return hierarchy.parent(label)

    def labels(self, dim: str, *span: Any, **attrs: Any) -> list[Any]:
        """The labels of a dimension, in order (dates on a date dimension). With attrs, only those whose attrs equal
        every value given: sum(spend.sel(line=c) for c in spend.labels("line", type="fixed")). An attr that no label
        of the dimension has is an error, so a misspelt name cannot quietly select nothing.

        An unbounded dimension has no list: give the dates it runs between, both included, as dates, text or date
        cells: sum(payment.sel(day=d) for d in payment.labels("day", start, end)). Without them an entered item lists
        the dates it was entered at, and a calculated item is refused."""
        if dim not in self._model.dimensions:
            raise DefinitionError(f"{self._name}.labels({dim!r}): no dimension {dim!r}")
        dimension = self._model.dimensions[dim]
        if span:
            if len(span) != 2 or attrs:
                raise DefinitionError(f"{self._name}.labels({dim!r}, first, last) takes two dates and no attrs, "
                                      f"e.g. {self._name}.labels({dim!r}, start, end)")
            if not dimension.unbounded:
                raise DefinitionError(f"{self._name}.labels({dim!r}, first, last): a range of dates is for an unbounded "
                                      f"dimension; {dim!r} lists its own labels with {self._name}.labels({dim!r})")
            if dimension.is_period:
                start, stop = (self._period(dimension, end) for end in span)
                n = max(start.steps_to(stop) + 1, 0)
                charge(n)  # a long range is work, counted before it is built
                return [PeriodLabel(start.shift(i)) for i in range(n)]
            first, last = (self._date(dimension, end) for end in span)
            n = max((last - first).days + 1, 0)
            charge(n)
            return [first + timedelta(days=i) for i in range(n)]
        if dimension.unbounded:
            item = self._cell.item
            if item.formula is not None:
                raise DefinitionError(f"{self._name} is calculated over {dim!r}, which is unbounded, so it has no list "
                                      f"of {dimension.unit}; give the range, e.g. {self._name}.labels({dim!r}, start, end)")
            at = item.dims.index(dim)
            entered = {k[1][at] for k in self._model._entered(item.name)}
            if dimension.is_period:
                return sorted((PeriodLabel(Period(label, dimension.freq)) for label in entered),
                              key=lambda p: p.period.start_time)
            return sorted(date.fromisoformat(label) for label in entered)
        if attrs:
            in_use = {name for label in dimension.coords for name in dimension[label].attrs}
            for name in attrs:
                if name not in in_use:
                    raise DefinitionError(f"{self._name}.labels({dim!r}, {name}=...): no label of {dim!r} has the "
                                          f"attr {name!r}; attrs in use: {', '.join(sorted(in_use)) or 'none'}")
        found = [label for label in dimension.coords
                 if all(name in dimension[label].attrs and dimension[label].attrs[name] == value
                        for name, value in attrs.items())]
        return [label_value(self._model, dim, label) for label in found]

    def _date(self, dimension: Any, value: Any) -> date:
        """An end of a range of days as a date: a date, text "YYYY-MM-DD", or a cell holding one (read, and traced)."""
        get = getattr(value, "_get", None)
        if get is not None:
            value = get()
        if value is None or not isinstance(value, (date, str)):
            raise DefinitionError(f"{self._name}.labels({dimension.name!r}, first, last): {value!r} is not a date; give a "
                                  "date, text such as '2026-03-14', or a date item")
        return date.fromisoformat(dimension.label(value))

    def _period(self, dimension: Any, value: Any) -> Period:
        """An end of a range of periods: a date (the period that holds it), text as the dimension writes a label or
        as a date, a Period of its freq, or a cell holding one of them (read, and traced)."""
        get = getattr(value, "_get", None)
        if get is not None:
            value = get()
        if isinstance(value, Period):
            if value.freq != dimension.freq:
                raise DefinitionError(f"{self._name}.labels({dimension.name!r}, first, last): {value.label!r} is a period "
                                      f"of {value.freq!r}; {dimension.name!r} has {dimension.freq!r} periods, "
                                      f"e.g. {dimension.example!r}")
            return value
        if isinstance(value, str) and not isinstance(value, PeriodLabel) and len(value) == 10:
            try:
                value = date.fromisoformat(value)
            except ValueError:
                pass
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date):
            return Period(value, dimension.freq)
        if not isinstance(value, str):
            raise DefinitionError(f"{self._name}.labels({dimension.name!r}, first, last): {value!r} is not a period; give "
                                  f"a label such as {dimension.example!r}, a date, or a date item")
        dimension.require(value)
        return Period(value, dimension.freq)

    @property
    def period(self) -> Period:
        """The reader's period, with its dates: revenue.period.start_time, start in revenue.period."""
        return _the_period(self._model, self._at, self._name)

    @property
    def periods(self) -> dict[str, Period]:
        """The reader's period on each of its time dims, e.g. revenue.periods["month"]."""
        return _periods(self._model, self._at)

    def is_nil(self) -> bool:
        """The cell was entered as tm.NIL ("—"), not as a number such as 0; a cell with no value
        is missing, not nil."""
        cell = self._cell
        self._reads.append((cell, self._at))
        value = self._model._value(cell, self._at)
        if value is None:
            raise Missing
        from .values import NIL

        return value is NIL

    # behaving as its value: a number, or a date (date - date is a timedelta, as in pandas)
    def __add__(self, o): return self._get() + _num(o)
    def __radd__(self, o): return _num(o) + self._get()
    def __sub__(self, o): return self._get() - _num(o)
    def __rsub__(self, o): return _num(o) - self._get()
    def __mul__(self, o): return self._get() * _num(o)
    def __rmul__(self, o): return _num(o) * self._get()
    def __truediv__(self, o): return self._get() / _num(o)
    def __rtruediv__(self, o): return _num(o) / self._get()
    def __pow__(self, o): return self._get() ** _num(o)
    def __rpow__(self, o): return _num(o) ** self._get()
    def __neg__(self): return -self._get()
    def __pos__(self): return +self._get()
    def __abs__(self): return abs(self._get())
    def __round__(self, n=None): return round(self._get(), n)
    def __lt__(self, o): v = self._get(); return v < _other(v, o)
    def __le__(self, o): v = self._get(); return v <= _other(v, o)
    def __gt__(self, o): v = self._get(); return v > _other(v, o)
    def __ge__(self, o): v = self._get(); return v >= _other(v, o)
    def __eq__(self, o): v = self._get(); return v == _other(v, o)  # type: ignore[override]
    def __ne__(self, o): v = self._get(); return v != _other(v, o)  # type: ignore[override]
    def __bool__(self): return bool(self._get())
    def __format__(self, spec): return format(self._get(), spec)
    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"<{self._cell!r} at {self._at}>"


def _num(x: Any) -> Any:
    return x._get() if isinstance(x, ItemArg) else x


def _other(value: Any, o: Any) -> Any:
    """The right side of a comparison; a date compares with an ISO string, as in pandas."""
    o = _num(o)
    if isinstance(value, date) and isinstance(o, str):
        return dates.coerce(datetime if isinstance(value, datetime) else date, o, "comparison")
    return o


CHECKED_ROWS = 2_000  # with lineage.CHECK_SUBSET on, items() over this many entered cells or fewer goes through all


def _checked(model: Model, cell: Cell) -> bool:
    """The test-only subset check is on and the item is small: items() goes through every row rather than the rows
    the formula's slices reach, so a slice too narrow shows as a read outside it rather than as a wrong value."""
    from . import lineage

    return lineage.CHECK_SUBSET and len(model._entered(cell.item.name)) <= CHECKED_ROWS


def _fmt_labels(coords: Mapping[str, Any]) -> str:
    return "[" + ", ".join(f"{d}={v}" for d, v in coords.items()) + "]"


allow_attrs(ItemArg, {"attrs", "children", "coords", "dt", "get", "is_nil", "items", "labels", "lag", "lead", "parent",
                     "period", "periods", "sel", "shift", "str"})


def _arguments(names: tuple[str, ...], model: Model, at: Mapping[str, str], reads: list, found: Any) -> list[Any]:
    """The formula's arguments at `at`; `found` its lineage, whose slices say which rows of an item it can use."""
    return [coords_of(model, at) if n == COORDS else ItemArg(model, model[n], at, reads, _slices(found, n))
            for n in names]


def _slices(found: Any, name: str) -> tuple | None:
    """The slices of `name` a formula reads, when every use of it is a slice or a point read; else None."""
    from .lineage import Opaque, Slice  # lineage reads cells through this module

    if found is None:
        return None
    mine = [r for r in found.reads if r.item == name]
    if any(isinstance(r, Opaque) for r in mine):
        return None
    return tuple(r for r in mine if isinstance(r, Slice)) or None


def run(formula: Formula, model: Model, item: Item, full: Mapping[str, str], reads: list) -> Any:
    """A formula's value for one cell: a number, text, True or False, a date, tm.NIL or None (missing)."""
    names = inputs(formula, model, item)
    result = formula.call(*_arguments(names, model, full, reads, model._patterns(formula, item, item.dims)))
    if isinstance(result, ItemArg):
        return result._get()
    if result is None or isinstance(result, (int, float, str, bool, date, timedelta)):
        return result  # the model checks it against the item's dtype
    from .values import NIL

    if result is NIL:
        return result
    raise DefinitionError(f"formula {formula!r} returned {result!r} for {item.name} {dict(full)}; "
                          "it must return a number, text for a str item, True or False for a bool item, or a date for a date item")


def run_check(formula: Formula, model: Model, at: Mapping[str, str], reads: list) -> Any:
    """A check's result for one run (or a formula evaluated at `at`): True, False, or something else (an error)."""
    names = inputs(formula, model, None)
    return formula.call(*_arguments(names, model, dict(at), reads, model._patterns(formula, None, tuple(at))))


__all__ = ["COORDS", "ItemArg", "Missing", "inputs", "run", "run_check"]
