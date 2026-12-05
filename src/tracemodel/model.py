"""The model: dimensions, items scaffold, data quality checks, and the values.

Build in order: add_dimension -> add_item -> add_check -> set_value.
"""

from __future__ import annotations

import contextlib
import functools
import itertools
import json
import keyword
import re
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, NoReturn, Self

from . import dates, lineage
from .cellfn import Bound, Missing, inputs, rows, run, run_check, sparse
from .convert import from_by_label, from_expr, from_text
from .deps import NeedsLabels, precedents
from .dimensions import Dimension, Hierarchy, _parse_entry
from .errors import (
    DefinitionError,
    DimMismatch,
    InvalidValue,
    MissingValue,
    TraceModelError,
    UnknownCoord,
    UnknownItem,
)
from .expr import Cell, OutOfRange, diff
from .formula import BUILTINS, Formula, FormulaBase, Uncompiled, compare, env_from_data
from .ops import Op
from .periods import PeriodRange
from .table import Table
from .values import (
    NIL,
    CellRead,
    CheckResult,
    Entry,
    Ref,
    Report,
    Trace,
    _Nil,
    plain_source,
)

DTYPES = {"int": int, "float": float, "str": str, "string": str, "bool": bool, **dates.DTYPE_NAMES}
_NOT_NUMBERS = (*dates.TEMPORAL, str, bool)  # nil is not 0 for these: no date 0, empty text or "no"
SEVERITIES = ("error", "warning")


class _Any:
    """Sentinel for check coords: run once for every declared coord of the dim."""

    def __repr__(self) -> str:
        return "tm.ANY"


ANY = _Any()


class AttrFilter:
    """Check coords: the labels of a dim whose attrs match, e.g. filter_by_attrs(kind="forecast")."""

    def __init__(self, attrs: Mapping[str, Any]):
        self.attrs = dict(attrs)

    def labels(self, dim: Dimension) -> tuple[str, ...]:
        return tuple(c for c in dim.coords
                     if all(k in dim[c].attrs and dim[c].attrs[k] == v for k, v in self.attrs.items()))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, AttrFilter) and other.attrs == self.attrs

    def __repr__(self) -> str:
        return f"tm.filter_by_attrs({', '.join(f'{k}={v!r}' for k, v in self.attrs.items())})"


def filter_by_attrs(**attrs: Any) -> AttrFilter:
    """The labels whose attrs match all of `attrs` (named after xarray's Dataset.filter_by_attrs).

    In check coords and report.filter it is resolved against the dim's labels at that time, so
    labels added later with add_coords are included when they match.
    """
    if not attrs:
        raise DefinitionError("filter_by_attrs needs at least one attr, e.g. filter_by_attrs(kind='forecast')")
    return AttrFilter(attrs)


def _labels(dim: Dimension, spec: Any) -> tuple[str, ...]:
    """Check or filter coords: tm.ANY, filter_by_attrs(...), a label or a list of labels."""
    if spec is ANY:
        return dim.coords
    if isinstance(spec, AttrFilter):
        return spec.labels(dim)
    labels = (spec,) if isinstance(spec, str) else tuple(spec)
    for label in labels:
        dim.require(label)
    return labels


@dataclass(frozen=True)
class Item:
    name: str
    dims: tuple[str, ...]
    dtype: type
    attrs: dict[str, Any] = field(default_factory=dict)
    formula: Formula | None = field(default=None, compare=False)  # calculates cells with no entered value
    description: str | None = None  # what the item is, as the source titles it: "Lease-related assets and liabilities"
    ref: str | None = None  # a pointer: the dimension whose labels are this item's values (dtype is str)
    aliases: dict[str, str] = field(default_factory=dict)  # names its formulas give items: {"sales": "net_sales"}

    @property
    def unit_label(self) -> str:
        return " ".join(str(self.attrs[k]) for k in ("units", "scale") if k in self.attrs)


@dataclass(frozen=True)
class Check:
    id: str
    coords: dict[str, tuple[str, ...]]  # dim -> labels the check runs over
    expect: Formula  # lambda x: ..., True when the run passes
    description: str | None = None
    severity: str = "error"  # "error" or "warning"
    dynamic: dict[str, Any] = field(default_factory=dict)  # dim -> tm.ANY or filter_by_attrs, re-resolved on add_coords

    def runs(self) -> list[dict[str, str]]:
        """One coords mapping per run: the cross product of the check's coords."""
        dims = list(self.coords)
        return [dict(zip(dims, combo)) for combo in itertools.product(*self.coords.values())]


_NO_VALUE = object()  # a side of a check that read a missing cell (None is a value a side may have)
_EVERYTHING = "*"  # a transaction's pending check: every formula and check, at commit


def _writes(verb: Callable[..., Any]) -> Callable[..., Any]:
    """A verb that changes the model: refused on a read-only one (a repo's model at a commit)."""
    @functools.wraps(verb)
    def checked(self: Model, *args: Any, **kwargs: Any) -> Any:
        if self._readonly:
            raise DefinitionError(f"this model is read-only: {self._readonly}")
        return verb(self, *args, **kwargs)
    return checked


class _Unset:
    """An argument not given (None is a value: no description)."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _Unset()


class _Defer(BaseException):  # BaseException: a formula's own `except Exception` must not swallow it
    """A calculation got deep: calculate `key` first, then retry."""

    def __init__(self, key: tuple[str, tuple[str, ...]]):
        self.key = key


_MAX_DEPTH = 40  # calculated cells nested in one calculation before it defers
_GONE = object()  # not in the cache


@dataclass
class _Readers:
    """The formulas that read each item, from their read patterns: a reader is ("item", name), ("cell", key) for
    a cell's own formula, or ("check", id)."""

    reads: dict[str, list[tuple[tuple, lineage.Read]]]  # read item -> (reader, read pattern)
    unknown: list[tuple]  # readers whose reads aren't known from patterns: any new cell may reach them
    listed: dict[str, list[tuple]]  # dim -> readers that go through its labels


class Model:
    def __init__(self) -> None:
        self.dimensions: dict[str, Dimension] = {}
        self.items: dict[str, Item] = {}
        self.checks: dict[str, Check] = {}
        self._entries: dict[tuple[str, tuple[str, ...]], Entry] = {}
        self._cache: dict[tuple[str, tuple[str, ...]], Any] = {}  # calculated cells, until an input changes
        self._evaluating: set[tuple[str, tuple[str, ...]]] = set()  # cells being calculated, to catch loops
        self._calculating: list[tuple[str, tuple[str, ...]]] = []  # the same, innermost last: who is reading
        self._deps: dict[tuple[str, tuple[str, ...]], list] = {}  # what a formula read, per cell
        # what a formula can read, from its source: per formula when it doesn't use the cell's
        # labels (a template, resolved per cell), else per cell
        self._templates: dict[tuple[int, str | None], tuple[Formula, Any]] = {}
        # per formula and item: {dims whose labels the walk used: {those labels: cells}}
        self._precedents: dict[tuple[int, str | None], tuple[Formula, dict[frozenset, dict[tuple, list[Cell]]]]] = {}
        self._root_cells: dict[str, Cell] = {}  # model["item"], reused by formulas
        self._dependents_index: dict[tuple, list[tuple]] | None = None  # cell -> what can read it, for dependents()
        self._acyclic: set[tuple[str, tuple[str, ...]]] = set()  # cells whose reads, all the way down, loop nowhere
        self._orders: dict[int, tuple] = {}  # a check's reads in source order, per formula
        # cell -> its dependents: the cached cells and check runs that read it, so a new value
        # recalculates only those (Excel's dependency tree)
        self._dependents: dict[tuple[str, tuple[str, ...]], set[tuple[str, tuple[str, ...]]]] = {}
        self._runs: dict[tuple[str, tuple[tuple[str, str], ...]], CheckResult] = {}  # check runs, until a read changes
        self._run_dependents: dict[tuple[str, tuple[str, ...]], set[tuple[str, tuple[tuple[str, str], ...]]]] = {}
        self._tx: Transaction | None = None
        self._journal: list[Op] | None = None  # the ops recorded, while recording (model.recording())
        self._quiet = 0  # > 0 while a verb runs another verb as its own detail (a check re-expanded)
        self._readonly: str | None = None  # why it can't change, e.g. "it is the model at commit 3fa2c1d0"
        self._checking: list[tuple[str, tuple[tuple[str, str], ...]]] = []  # the check run in progress, innermost last
        self._entered_keys: dict[str, list[tuple[str, tuple[str, ...]]]] = {}  # per item, its entered cells (item.items())
        # per formula that names its inputs, and its reader (an item, or a check's dims): its read patterns
        self._lineages: dict[tuple, tuple[Formula, lineage.Lineage | None]] = {}
        # read item -> the formulas whose read patterns read it, so a new cell reaches only its readers (None: build)
        self._readers_index: _Readers | None = None
        self._by_label: dict[str, dict[str, dict[str, list[tuple[str, tuple[str, ...]]]]]] = {}  # item, dim, label: entered cells

    # == transactions =======================================================
    @_writes
    def transaction(self) -> Transaction:
        """Group changes: checks that need the whole picture (circular formulas) run once, at
        commit, and any failure undoes every change made in the transaction.

            with model.transaction():
                for fy in FORECAST:
                    model.set_value(...)
            # committed here; an exception inside the block rolls everything back

        Reads (get, table, check) inside the transaction see the changes made so far.
        """
        if self._tx is not None:
            raise DefinitionError("a transaction is already open; commit or roll it back first")
        self._tx = Transaction(self)
        return self._tx

    @contextlib.contextmanager
    def recording(self) -> Iterator[list[Op]]:
        """Record every change as an Op, into the list this yields:

            with model.recording() as ops:
                model.set_value(...)
            tm.ops.replay(other_model, ops)   # the same changes, checked the same way

        A transaction that rolls back takes its ops back with it.
        """
        if self._journal is not None:
            raise DefinitionError("this model is already recording")
        self._journal = ops = []
        try:
            yield ops
        finally:
            self._journal = None

    def _emit(self, kind: str, key: Any, old: Any, new: Any) -> None:
        if self._journal is not None and not self._quiet:
            self._journal.append(Op(kind, key, old, new))

    @contextlib.contextmanager
    def _detail(self) -> Iterator[None]:
        """Verbs run as a detail of another verb record nothing of their own."""
        self._quiet += 1
        try:
            yield
        finally:
            self._quiet -= 1

    def _changed(self, reads_changed: bool = True) -> None:
        """The definition changed: forget everything calculated. `reads_changed` False when no
        existing cell reads anything new (an item was added), so loop checks done still hold."""
        if reads_changed:
            self._acyclic.clear()
        self._orders.clear()
        self._cache.clear()
        self._deps.clear()
        self._templates.clear()
        self._precedents.clear()
        self._root_cells.clear()
        self._dependents_index = None
        self._dependents.clear()
        self._runs.clear()
        self._run_dependents.clear()
        self._entered_keys.clear()
        self._lineages.clear()
        self._readers_index = None
        self._by_label.clear()
        if self._tx is not None:  # nothing calculated is left to recalculate at commit
            self._tx._dirty.clear()

    def _value_changed(self, key: tuple[str, tuple[str, ...]]) -> None:
        """A cell's entry changed: forget the cells and check runs that read it, and theirs."""
        stack, seen = [key], {key}
        while stack:
            k = stack.pop()
            if self._cache.pop(k, _GONE) is not _GONE and self._tx is not None:
                self._tx._dirty[k] = None  # calculated before: the transaction recalculates it at commit
            self._deps.pop(k, None)
            for run_key in self._run_dependents.pop(k, ()):
                self._runs.pop(run_key, None)
            for d in self._dependents.pop(k, ()):
                if d not in seen:
                    seen.add(d)
                    stack.append(d)

    def _check_cycles_now_or_at_commit(self, name: str, starts: list[tuple[str, ...]] | None) -> None:
        """Check the formula cells' reads (items, open dims) and loops; inside a transaction at
        commit, so formulas can read items added later in it. `starts` None: every cell."""
        if self._tx is not None:
            self._tx._pending.append((name, starts))
            return
        if starts is None:
            starts = list(itertools.product(*(self.dimensions[d].coords for d in self.items[name].dims)))
        self._check_reads(name, starts)
        self._check_cycles(name, starts)

    def _check_reads(self, name: str, starts: Iterable[tuple[str, ...]]) -> None:
        """Each formula cell reads declared items, with every dim fixed by the cell or the formula."""
        item = self.items[name]
        seen: set[int] = set()
        for labels in starts:
            formula = self._formula_of(item, tuple(labels))
            if not isinstance(formula, Formula):
                continue
            def where(formula=formula, labels=labels) -> str:
                return (f"item {name!r}: formula" if formula is item.formula
                        else f"{name}{_fmt(dict(zip(item.dims, labels)))}: formula")

            if id(formula) in seen:
                continue
            if self._named(formula, item):  # its read patterns: every read is checked, for any cell, without labels
                seen.add(id(formula))
                try:
                    self._lineage(formula, item)
                except DefinitionError as e:
                    _reraise_with(e, where())
                continue
            cells = self._precedent_cells(formula, item, dict(zip(item.dims, labels)), where)
            if id(cells) in seen:  # the same reads as a cell already checked
                continue
            seen.add(id(cells))
            for c in cells:
                extra = [d for d in c.free_dims() if d not in item.dims]
                if extra:
                    raise DefinitionError(
                        f"{where()} {formula!r}: {c!r} is open in {', '.join(extra)}, which the item doesn't "
                        f"have; add the dim to the item or fix it in the formula, e.g. .sel({extra[0]}=...)"
                    )

    def _template(self, formula: Formula, item: Item | None) -> Any:
        """The formula's reads for any cell (Precedents), or None when it uses the cell's labels."""
        key = (id(formula), item.name if item is not None else None)
        hit = self._templates.get(key)
        if hit is None and self._named(formula, item):
            return None  # its reads come from its read patterns (see _precedent_cells)
        if hit is None or hit[0] is not formula:
            try:
                found = precedents(formula, self, item, None)
            except NeedsLabels:
                found = None
            hit = self._templates[key] = (formula, found)
        return hit[1]

    def _precedent_cells(self, formula: FormulaBase, item: Item | None, at: Mapping[str, str],
                         where: str | Callable[[], str] = "formula") -> list[Cell]:
        """The cells a formula can read at `at`, unresolved (resolve each with `at`). A formula
        that uses the cell's labels is walked once per distinct value of the labels it uses."""
        if not isinstance(formula, Formula):
            return []
        if self._named(formula, item):
            try:
                found = self._lineage(formula, item, None if item is not None else tuple(at))
            except DefinitionError as e:
                _reraise_with(e, where() if callable(where) else where)
            keys = dict.fromkeys(k for r in found.reads for k in lineage.cells(r, self, at))  # type: ignore[union-attr]
            return [Cell(self, self.items[k[0]], dict(zip(self.items[k[0]].dims, k[1]))) for k in keys]
        try:
            template = self._template(formula, item)
            if template is not None:
                return template.cells
            key = (id(formula), item.name if item is not None else None)
            hit = self._precedents.get(key)
            if hit is None or hit[0] is not formula:
                hit = self._precedents[key] = (formula, {})
            by_labels = hit[1]
            for dims, found in by_labels.items():
                cells = found.get(tuple(at.get(d) for d in sorted(dims)))
                if cells is not None:
                    return cells
            walked = precedents(formula, self, item, at)
            dims = walked.labels
            by_labels.setdefault(dims, {})[tuple(at.get(d) for d in sorted(dims))] = walked.cells
            return walked.cells
        except DefinitionError as e:
            _reraise_with(e, where() if callable(where) else where)

    def _named(self, formula: FormulaBase | None, item: Item | None) -> bool:
        """The formula names its inputs (lambda amount, coords: ...): its reads come from its read patterns."""
        if not isinstance(formula, Formula):
            return False
        try:
            return inputs(formula, self, item) is not None
        except DefinitionError:
            return False

    def _lineage(self, formula: FormulaBase | None, item: Item | None, dims: Iterable[str] | None = None,
                 check: str | None = None) -> lineage.Lineage | None:
        """The read patterns of a formula that names its inputs (None for a lambda of x), read from its source once,
        for a cell of `item` or a check run over `dims`."""
        if not isinstance(formula, Formula):
            return None
        dims = tuple(dims) if dims is not None else (item.dims if item is not None else ())
        key = (id(formula), item.name if item is not None else None, dims)
        hit = self._lineages.get(key)
        if hit is None or hit[0] is not formula:
            hit = self._lineages[key] = (formula, lineage.analyse(formula, self, item, dims, check))
        return hit[1]

    def _warn_opaque(self, formula: FormulaBase | None, item: Item | None, where: str, reader: str,
                     dims: Iterable[str] | None = None, stacklevel: int = 4) -> None:
        """Warn once, at definition, when the lineage can't follow how the formula uses an item."""
        try:
            found = self._lineage(formula, item, dims)
        except DefinitionError:  # in a transaction, an item it reads may come later: checked at commit
            return
        if found is not None and found.opaque:
            warnings.warn(lineage.LineageWarning(lineage.opaque_warning(where, reader, found.opaque)),
                          stacklevel=stacklevel)

    def _item_reads(self, name: str, own: Mapping[str, list]) -> set[str] | None:
        """The items the formulas of `name` (its own, and its cells' in `own`) can read, from their read patterns;
        None when one is a lambda of x."""
        item = self.items[name]
        formulas = [item.formula, *(f for _, f in own.get(name, ()))]
        out: set[str] = set()
        for f in formulas:
            if not isinstance(f, Formula):
                continue
            if not self._named(f, item):
                return None
            out |= {r.item for r in self._lineage(f, item).reads}  # type: ignore[union-attr]
        return out

    def _cell_formulas(self) -> dict[str, list[tuple[tuple[str, tuple[str, ...]], FormulaBase]]]:
        """Per item, its cells with a formula of their own (set_value with a lambda)."""
        out: dict[str, list] = {}
        for k, e in self._entries.items():
            if _is_formula(e.value):
                out.setdefault(k[0], []).append((k, e.value))
        return out

    def _no_loop_through(self, name: str) -> bool:
        """No chain of reads, item by item, leads from `name` back to it: none of its cells can depend on itself.
        False when it can't be told from read patterns alone."""
        own = self._cell_formulas()
        first = self._item_reads(name, own)
        if first is None:
            return False
        stack, seen = list(first), set(first)
        while stack:
            n = stack.pop()
            if n == name:
                return False
            reads = self._item_reads(n, own)
            if reads is None:
                return False
            for r in reads - seen:
                seen.add(r)
                stack.append(r)
        return True

    # == 1. dimensions ======================================================
    @_writes
    def add_dimension(self, name: str, coords: Iterable[Any] | Hierarchy | PeriodRange = (), description: str | None = None,
                      attrs: Mapping[str, Any] | None = None, *, open: bool = False, dtype: str | None = None) -> Dimension:
        """Add a dimension. Re-adding the same definition (e.g. a re-run cell) is a no-op. `description` is
        what people call it; the name stays what formulas use. `attrs` holds free-form facts about the
        dimension: {"note": "Unit types follow the sales brief"}.

        `open=True` lets it start empty and take labels from set_value: a value entered at a label it
        doesn't have adds the label. `dtype="date"` makes its labels dates: a datetime.date, a datetime
        (its date) or "YYYY-MM-DD", kept as "YYYY-MM-DD"."""
        dim = Dimension(name, coords, description, attrs, open, dtype)
        if name in self.dimensions:
            old = self.dimensions[name]
            if _definition(old) == _definition(dim):
                return old
            raise DefinitionError(f"dimension {name!r} already exists with different coords, descriptions, attrs, "
                                  "open or dtype")
        self.dimensions[name] = dim
        self._emit("dimension.add", name, None, _dimension_data(dim))
        return dim

    @_writes
    def update_dimension(self, name: str, *, description: str | None | _Unset = UNSET,
                         attrs: Mapping[str, Any] | None | _Unset = UNSET) -> Dimension:
        """Change a dimension's description or attrs (None clears it). Its labels don't change."""
        if name not in self.dimensions:
            raise UnknownCoord(f"no dimension {name!r}; declared: {', '.join(self.dimensions)}")
        old = self.dimensions[name]
        if not isinstance(description, _Unset) and description is not None and not isinstance(description, str):
            raise DefinitionError(f"dimension {name!r}: description must be a string")
        if not isinstance(attrs, _Unset) and attrs is not None and not isinstance(attrs, Mapping):
            raise DefinitionError(f"dimension {name!r}: attrs must be a dict")
        new_description = old.description if isinstance(description, _Unset) else description
        new_attrs = dict(old.attrs) if isinstance(attrs, _Unset) else dict(attrs or {})
        if new_description == old.description and new_attrs == old.attrs:
            return old
        before = _dimension_data(old)
        old.description, old.attrs = new_description, new_attrs
        self._emit("dimension.update", name, before, _dimension_data(old))
        return old

    @_writes
    def add_coords(self, name: str, entries: Iterable[Any] | PeriodRange) -> Dimension:
        """Append labels to a dimension, e.g. forecast periods. A time dimension takes the
        periods that continue it: add_coords("month", tm.period_range("2027-01", periods=12)).

        Items get the new cells (not entered). Checks over the dimension with tm.ANY or
        filter_by_attrs are re-expanded to cover the new labels. Re-adding labels that are
        already there with the same entries is a no-op.
        """
        if name not in self.dimensions:
            raise UnknownCoord(f"no dimension {name!r}; declared: {', '.join(self.dimensions)}")
        old = self.dimensions[name]
        if old.time is not None:
            if not isinstance(entries, PeriodRange):
                raise DefinitionError(f"{name!r} is a time dimension: add periods with tm.period_range(...), "
                                      f"e.g. tm.period_range({old.time.periods[-1].shift(1).label!r}, periods=12, "
                                      f"freq={old.time.freq!r})")
            entries = old.time.extended(entries)
            if len(entries) == len(old.coords):
                return old
        new = [_parse_entry(old.entry(e)) for e in entries]
        repeated = [e for e in new if e[0] in old]
        changed = [e[0] for e in repeated if e != _entry_tuple(old, e[0])]
        if changed:
            raise DefinitionError(f"dimension {name!r} already has {', '.join(map(repr, changed))} with a different description or attrs")
        added = [e for e in new if e[0] not in old]
        if not added:
            return old
        checks, size = dict(self.checks), len(old.index)
        if old.open:  # appended in place, and recorded as the labels appended: no work for the labels already there
            dim = old
            dim._append(added)
            self._labels_added(name, [e[0] for e in added])
        else:
            all_entries = [_entry_tuple(old, c) for c in old.coords] + added
            dim = Dimension(name, entries if old.time is not None else Hierarchy(all_entries) if old.hierarchy
                            else all_entries, old.description, old.attrs, old.open, old.dtype)
            self.dimensions[name] = dim
            self._changed()
        try:
            with self._detail():
                for check in checks.values():
                    if name in check.dynamic:
                        self._reexpand(check, name)
        except BaseException:
            self.dimensions[name], self.checks = old, checks
            old._truncate(size)
            self._changed()
            raise
        if old.open:
            appended = [_entry_data(dim, e[0]) for e in added]
            self._emit("coords.add", name, {"name": name}, {"name": name, "append": appended})
        else:
            self._emit("coords.add", name, _dimension_data(old), _dimension_data(dim))
        return dim

    def _reexpand(self, check: Check, dim: str) -> None:
        """Re-add a check whose tm.ANY coords now cover more labels."""
        coords = {d: check.dynamic.get(d, labels) for d, labels in check.coords.items()}
        self.add_check(check.id, check.expect, coords, check.description, check.severity)

    @_writes
    def remove_dimension(self, name: str) -> None:
        """Remove a dimension that no item uses (so it has no cells, values or checks)."""
        if name not in self.dimensions:
            raise UnknownCoord(f"no dimension {name!r}; declared: {', '.join(self.dimensions)}")
        users = [i.name for i in self.items.values() if name in i.dims or i.ref == name]
        if users:
            raise DefinitionError(
                f"can't remove dimension {name!r}: items {', '.join(users)} use it"
            )
        old = self.dimensions.pop(name)
        self._changed()
        self._emit("dimension.remove", name, _dimension_data(old), None)

    @_writes
    def remove_coords(self, name: str, labels: Iterable[str]) -> Dimension:
        """Remove labels from a dimension, with the values entered at them. A time dimension
        loses periods from its end; a hierarchy path goes with its children or not at all.

        Refused, with nothing removed, while a formula or a check still reads a removed label
        by name; a check over tm.ANY or filter_by_attrs shrinks with the dimension.
        """
        if name not in self.dimensions:
            raise UnknownCoord(f"no dimension {name!r}; declared: {', '.join(self.dimensions)}")
        old = self.dimensions[name]
        gone = list(dict.fromkeys([labels] if isinstance(labels, str) else labels))
        for label in gone:
            old.require(label)
        if not gone:
            return old
        keep = [c for c in old.coords if c not in gone]
        if not keep and not old.open:
            raise DefinitionError(f"can't remove every label of {name!r}; remove the dimension instead")
        if old.time is not None and list(old.coords[:len(keep)]) != keep:
            raise DefinitionError(f"{name!r} is a time dimension: remove periods from its end, "
                                  f"e.g. {list(old.coords[len(keep):])!r}")
        if old.hierarchy is not None:
            orphans = [c for c in keep if any(c.startswith(g + "/") for g in gone)]
            if orphans:
                raise DefinitionError(f"can't remove {', '.join(gone)} from {name!r}: "
                                      f"{', '.join(orphans)} would lose a parent; remove them too")
        pointed = sorted({f"{k[0]}{_fmt(e.coords)} = {e.value!r}" for k, e in self._entries.items()
                          if self.items[k[0]].ref == name and e.value in gone})
        if pointed:
            raise DefinitionError(f"can't remove {', '.join(gone)} from {name!r}: still pointed at by "
                                  f"{'; '.join(pointed[:3])}{' ...' if len(pointed) > 3 else ''}; "
                                  "point those at another label first")
        listed = [c.id for c in self.checks.values()
                  if name in c.coords and name not in c.dynamic and set(c.coords[name]) & set(gone)]
        if listed:
            raise DefinitionError(f"can't remove {', '.join(gone)} from {name!r}: checks {', '.join(listed)} "
                                  "list them in coords; change or remove those checks first")
        if old.time is not None:
            dim = Dimension(name, PeriodRange(old.time.periods[0], len(keep)), old.description, old.attrs)
        else:
            entries = [_entry_tuple(old, c) for c in keep]
            dim = Dimension(name, Hierarchy(entries) if old.hierarchy is not None else entries, old.description, old.attrs,
                            old.open, old.dtype)
        with self._atomic():
            for key in [k for k, e in self._entries.items()
                        if name in self.items[k[0]].dims and e.coords[name] in gone]:
                self.clear_value(key[0], self._entries[key].coords)
            self.dimensions[name] = dim
            self._changed()
            with self._detail():
                for check in list(self.checks.values()):
                    if name in check.dynamic:
                        self._reexpand(check, name)
            self._recheck_all(f"can't remove {', '.join(gone)} from {name!r}")
            self._emit("coords.remove", name, _dimension_data(old), _dimension_data(dim))
        return dim

    # == 2. items scaffold ==================================================
    @_writes
    def add_item(
        self,
        name: str,
        dims: Iterable[str],
        dtype: type | str | Ref = float,
        attrs: Mapping[str, Any] | None = None,
        formula: Formula | Callable[..., Any] | str | None = None,
        description: str | None = None,
        aliases: Mapping[str, str] | None = None,
    ) -> Item:
        """Declare a line item: its dims, data type (int, float, str, bool, date or datetime), attrs
        (units, scale, ...) and a description, the item's title as people read it
        ("Lease-related assets and liabilities"), as a dimension's labels have.

        With `formula`, the item's cells are calculated; a value entered with set_value
        overrides the formula for its cell. `formula` is a lambda of `x`, the cell being
        calculated, or its source text: lambda x: max(0, 25_000 - x["cash"]); x["item"] reads
        another item at the same coords, x.lag("period") this item's previous period.

        Or the lambda names its inputs: lambda revenue, cost: revenue - cost reads both items at
        this cell, and `coords` gives the cell's labels. `aliases` gives an item another name in
        this item's formulas, as SQL's AS does: aliases={"sales": "net_sales"} for lambda sales: ...
        """
        if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name) or name == "abs":
            raise DefinitionError(f"item name {name!r} must be a Python identifier, e.g. {_identifier(name)!r}")
        dims = tuple(dims)
        if len(set(dims)) != len(dims):
            raise DefinitionError(f"item {name!r} repeats a dim")
        for d in dims:
            if d not in self.dimensions:
                raise DefinitionError(
                    f"item {name!r} uses dim {d!r}, which is not declared; call add_dimension first"
                )
        ref = None
        if isinstance(dtype, str) and dtype.startswith("ref:"):
            dtype = Ref(dtype[4:])
        if isinstance(dtype, Ref):  # a pointer: text, checked against the labels of dtype.dim
            ref, dtype = dtype.dim, str
            if ref not in self.dimensions:
                raise DefinitionError(f"item {name!r}: tm.Ref({ref!r}): no dimension {ref!r}; call add_dimension first")
        if isinstance(dtype, str):
            dtype = DTYPES.get(dtype) or dates.dtype_from_name(dtype)  # type: ignore[assignment]
        if not any(dtype is t for t in (int, float, str, bool, date, datetime)):
            raise DefinitionError(f"item {name!r}: dtype must be int, float, str, bool, date or datetime "
                                  f"(or tm.Ref(dim) for a pointer), got {dtype!r}")
        if attrs is not None and not isinstance(attrs, Mapping):
            raise DefinitionError(f"item {name!r}: attrs must be a dict")
        if description is not None and not isinstance(description, str):
            raise DefinitionError(f"item {name!r}: description must be a string")
        aliases = _aliases(name, aliases)
        item = Item(name, dims, dtype, dict(attrs or {}), description=description, ref=ref, aliases=aliases)
        old = self.items.get(name)
        if old is not None and old != item:
            raise DefinitionError(f"item {name!r} already exists with a different definition; change its attrs or "
                                  f"description with update_item, or remove_item and add it again")
        self.items[name] = old or item  # declared first, so a formula can read its own cells
        try:
            if formula is not None:
                formula = self._as_formula(formula, f"item {name!r}: formula")
            if old is not None:
                if old.formula == formula:
                    return old
                raise DefinitionError(f"item {name!r} already exists with a different formula; "
                                      f"change it with set_formula({name!r}, ...)")
            self.items[name] = item = Item(name, dims, dtype, dict(attrs or {}), formula, description, ref, aliases)
            # a new item changes no other cell's reads, unless its name is also a label (x["/a"])
            self._changed(reads_changed=any(name in d for d in self.dimensions.values()))
            if formula is not None:
                self._check_cycles_now_or_at_commit(name, None)
        except BaseException:
            if old is None:
                del self.items[name]
            self._changed()
            raise
        self._warn_opaque(formula, item, f"item {name!r}", f"{name} cell")
        self._emit("item.add", name, None, _item_data(item, self))
        return item

    @_writes
    def set_formula(self, name: str, formula: Formula | Callable[..., Any] | str | None) -> Item:
        """Change an item's formula, or remove it with None (its cells are then entered only).
        Values entered over the formula stay. Refused, with nothing changed, when the new
        formula reads an unknown item or label, leaves a dim open, or makes a cell depend on
        itself."""
        old = self.item(name)
        if formula is not None:
            formula = self._as_formula(formula, f"item {name!r}: formula")
        if formula == old.formula:
            return old
        item = Item(old.name, old.dims, old.dtype, dict(old.attrs), formula, old.description, old.ref,  # type: ignore[arg-type]
                    dict(old.aliases))
        self.items[name] = item
        self._changed()
        if formula is not None:
            try:
                self._check_cycles_now_or_at_commit(name, None)
            except BaseException:
                self.items[name] = old
                self._changed()
                raise
            self._warn_opaque(formula, item, f"item {name!r}", f"{name} cell")
        self._emit("item.update", name, _item_data(old, self), _item_data(item, self))
        return item

    @_writes
    def update_item(self, name: str, *, attrs: Mapping[str, Any] | None | _Unset = UNSET,
                    description: str | None | _Unset = UNSET) -> Item:
        """Change an item's attrs or description. Its dims and dtype don't change: remove_item
        and add it again."""
        old = self.item(name)
        if not isinstance(attrs, _Unset) and attrs is not None and not isinstance(attrs, Mapping):
            raise DefinitionError(f"item {name!r}: attrs must be a dict")
        if not isinstance(description, _Unset) and description is not None and not isinstance(description, str):
            raise DefinitionError(f"item {name!r}: description must be a string")
        item = Item(old.name, old.dims, old.dtype,
                    dict(old.attrs) if isinstance(attrs, _Unset) else dict(attrs or {}), old.formula,
                    old.description if isinstance(description, _Unset) else description, old.ref, dict(old.aliases))
        if item == old:
            return old
        self.items[name] = item
        self._root_cells.pop(name, None)  # a cell shows the item's units
        self._emit("item.update", name, _item_data(old, self), _item_data(item, self))
        return item

    @_writes
    def remove_item(self, name: str) -> None:
        """Remove an item, with its values. Refused, with nothing removed, while a formula or
        a check reads it."""
        self.item(name)
        with self._atomic():
            for key in [k for k in self._entries if k[0] == name]:
                self.clear_value(name, self._entries[key].coords)
            old = self.items.pop(name)
            self._changed()
            self._recheck_all(f"can't remove item {name!r}")
            self._emit("item.remove", name, _item_data(old, self), None)

    def _atomic(self) -> Any:
        """A change made of several: in the open transaction, else in one of its own."""
        return contextlib.nullcontext() if self._tx is not None else self.transaction()

    def _recheck_all(self, why: str) -> None:
        """Check every formula and check again, after something they may read was removed;
        inside a transaction, at commit."""
        if self._tx is not None:
            self._tx._pending.append((_EVERYTHING, why))
            return
        try:
            for name, item in self.items.items():
                if item.formula is not None:
                    starts: list[tuple[str, ...]] = list(
                        itertools.product(*(self.dimensions[d].coords for d in item.dims)))
                else:
                    starts = [k[1] for k, e in self._entries.items() if k[0] == name and _is_formula(e.value)]
                if starts:
                    self._check_reads(name, starts)
                    self._check_cycles(name, starts)
            for check in list(self.checks.values()):
                self._install_check(check)
        except TraceModelError as e:
            raise DefinitionError(f"{why}: {e}") from None

    def _as_formula(self, value: Any, what: str) -> FormulaBase:
        """A lambda, its source text or a Formula as a Formula; an expression built from
        model["a"] becomes the lambda it stands for."""
        if isinstance(value, FormulaBase):
            return value
        if isinstance(value, Cell):  # formula=model["revenue"]: lambda x: x['revenue']
            if value.model is not self:
                raise DefinitionError(f"{what} reads items of another model")
            return Formula(from_expr(value), None, what)
        return Formula.of(value, what)

    def _formula_of(self, item: Item, labels: tuple[str, ...]) -> FormulaBase | None:
        """The formula that calculates a cell: its own (set_value), else the item's if not entered."""
        e = self._entries.get((item.name, labels))
        if e is not None:
            return e.value if _is_formula(e.value) else None
        return self.items[item.name].formula  # by name: a self-reference holds the item as first declared

    def _check_cycles(self, name: str, starts: Iterable[tuple[str, ...]]) -> None:
        """Raise if a formula cell depends on itself, e.g. revenue = revenue.lag + revenue.lead."""
        if self._no_loop_through(name):  # read patterns say no item it reads leads back to it: no cell to visit
            return
        done = self._acyclic  # kept between checks until a cell's reads change
        for labels in starts:
            root = (name, tuple(labels))
            if root in done:
                continue
            path, on_path = [root], {root}
            stack = [iter(self._cell_reads(root))]  # depth first, without recursion
            while stack:
                key = next(stack[-1], None)
                if key is None:
                    stack.pop()
                    finished = path.pop()
                    on_path.discard(finished)
                    done.add(finished)
                    continue
                if key in done:
                    continue
                reads = self._cell_reads(key) if key not in on_path else None
                if reads == []:  # an entered cell, or one whose formula reads nothing
                    done.add(key)
                    continue
                if key in on_path:
                    loop = path[path.index(key):] + [key]
                    raise DefinitionError("circular formula: " + " -> ".join(
                        f"{n}{_fmt(dict(zip(self.items[n].dims, l)))}" for n, l in loop))
                path.append(key)
                on_path.add(key)
                stack.append(iter(reads))

    def _cell_reads(self, key: tuple[str, tuple[str, ...]]) -> list[tuple[str, tuple[str, ...]]]:
        """The formula cells and entered cells a cell's formula can read, as keys."""
        item = self.items[key[0]]
        formula = self._formula_of(item, key[1])
        if formula is None:
            return []
        at = dict(zip(item.dims, key[1]))
        out = []
        for c in self._precedent_cells(formula, item, at, lambda: f"{key[0]}{_fmt(at)}: formula"):
            out.extend(_read_keys(c, at))
        return out

    def item(self, name: str) -> Item:
        if name not in self.items:
            raise UnknownItem(f"{name!r} is not a declared item; declared: {', '.join(self.items)}")
        return self.items[name]

    def __getitem__(self, name: str) -> Cell:
        """A line item's cells, to display as a table: index it (["/"]) or .sel(...) to fix coords."""
        cell = self._root_cells.get(name)
        if cell is None:
            cell = self._root_cells[name] = Cell(self, self.item(name))
        return cell

    # == 3. data quality ====================================================
    @_writes
    def add_check(
        self,
        id: str,
        expect: Formula | Callable[..., Any] | str,
        coords: Mapping[str, Any] | None = None,
        description: str | None = None,
        severity: str = "error",
    ) -> Check:
        """Add a check, or replace the check with the same id.

        `expect` is a lambda of `x`, or its source text, run once per combination of the
        labels in `coords` and returning True or False: lambda x: 0 <= x["margin"] <= 1. `x` is
        the run: x["item"] reads an item at the run's labels, x.coords gives them, and
        x.children(dim) a hierarchy label's children, for rollups:
        lambda x: abs(x["sales"] - sum(x["sales"].sel(segment=c) for c in x.children("segment"))) <= 0.5.
        `severity` is "error" (the default) or "warning": a failing warning doesn't make the
        report fail.
        """
        if severity not in SEVERITIES:
            raise DefinitionError(f"check {id!r}: severity must be 'error' or 'warning', got {severity!r}")
        run_over: dict[str, tuple[str, ...]] = {}
        dynamic = {d: spec for d, spec in (coords or {}).items() if spec is ANY or isinstance(spec, AttrFilter)}
        for dim, spec in (coords or {}).items():
            if dim not in self.dimensions:
                raise UnknownCoord(f"check {id!r}: no dimension {dim!r}")
            run_over[dim] = _labels(self.dimensions[dim], spec)
        if isinstance(expect, Cell):
            raise DefinitionError(f"check {id!r}: `expect` must be a lambda of x returning True or False, "
                                  f"e.g. lambda x: x[{expect.item.name!r}] >= 0; got {expect!r}")
        if expect is None or not (callable(expect) or isinstance(expect, (str, FormulaBase))):
            raise DefinitionError(
                f"check {id!r}: `expect` must be a lambda of x, e.g. lambda x: x['revenue'] >= 0, got {expect!r}")
        formula = self._as_formula(expect, f"check {id!r}: expect")
        if (isinstance(formula, Formula) and formula.param in run_over and formula.param != "x"
                and inputs(formula, self, None) is None):
            raise DefinitionError(
                f"check {id!r}: `expect` takes {formula.param!r}, a dim in coords; a check is a lambda of the "
                f"run, x: read the label as x.coords[{formula.param!r}] and items as x['item'], e.g. "
                f"lambda x: x['revenue'].sel({formula.param}=...) or a rollup with x.children({formula.param!r})"
            )
        old = self.checks.get(id)
        before = _check_data(old, self) if old is not None else None
        check = self._install_check(Check(id, run_over, formula, description, severity, dynamic))
        self._warn_opaque(formula, None, f"check {id!r}", f"run of {id}", tuple(run_over))
        self._emit("check.set", id, before, _check_data(check, self))
        return check

    def _install_check(self, check: Check) -> Check:
        """Validate a check against the model's dims and labels, then add it."""
        id, run_over = check.id, check.coords
        where = f"check {id!r}: expect"
        if self._named(check.expect, None):
            self._check_named_check(check, where)
        elif isinstance(check.expect, Formula):
            template = self._template_or_raise(check.expect, where)
            used: set[str] = set()
            for at in check.runs():
                cells = self._precedent_cells(check.expect, None, at, where)
                for cell in cells:
                    open_dims = [d for d in cell.free_dims() if d not in run_over]
                    if open_dims:
                        raise DefinitionError(
                            f"check {id!r}: {cell!r} leaves {', '.join(open_dims)} unresolved; "
                            f"fix it in the cell or add it to coords, e.g. coords={{{open_dims[0]!r}: tm.ANY}}"
                        )
                    used |= set(cell.free_dims())
                    try:  # a lag or lead must land on a declared label in every run
                        list(cell.expand(at))
                    except OutOfRange as e:
                        keep = f"[{e.steps}:]" if e.steps > 0 else f"[:{e.steps}]"
                        run = ", ".join(f"{d}={v}" for d, v in at.items())
                        raise DefinitionError(
                            f"check {id!r}: {e} (run {run}); leave that label out of coords, e.g. "
                            f"coords={{{e.dim!r}: model.dimensions[{e.dim!r}].coords{keep}}}"
                        ) from None
            unused = [d for d in run_over if d not in used]
            if unused and template is not None:  # a check that reads x.coords may use any of them
                raise DefinitionError(
                    f"check {id!r}: coords give {', '.join(unused)}, but every cell already fixes it; "
                    "remove it from coords"
                )
        self.checks[id] = check
        self._forget_runs(id)
        self._dependents_index = self._readers_index = None
        return check

    def _check_named_check(self, check: Check, where: str) -> None:
        """A check that names its inputs, checked from its read patterns: a lag or lead lands on a label in every
        run, and every dim in coords is one a read takes its label from."""
        id, run_over = check.id, check.coords
        try:
            found = self._lineage(check.expect, None, tuple(run_over), check=id)
        except DefinitionError as e:
            _reraise_with(e, where)
        moved = []
        for r in found.reads:  # type: ignore[union-attr]
            if isinstance(r, lineage.Point) and any(isinstance(p, lineage.Coord | lineage.Const) and p.steps
                                                    for p in r.positions.values()):
                moved.append(r)
        for r in moved:
            item = self.items[r.item]
            for at in check.runs():
                fixed = {d: (p.label if isinstance(p, lineage.Const) else at[p.dim])
                         for d, p in r.positions.items() if isinstance(p, lineage.Const)
                         or isinstance(p, lineage.Coord) and p.dim != d}
                shifts = {d: p.steps for d, p in r.positions.items() if isinstance(p, lineage.Coord | lineage.Const)}
                try:
                    Cell(self, item, fixed, shifts).resolve(at)
                except OutOfRange as e:
                    keep = f"[{e.steps}:]" if e.steps > 0 else f"[:{e.steps}]"
                    run = ", ".join(f"{d}={v}" for d, v in at.items())
                    raise DefinitionError(
                        f"check {id!r}: {e} (run {run}); leave that label out of coords, e.g. "
                        f"coords={{{e.dim!r}: model.dimensions[{e.dim!r}].coords{keep}}}"
                    ) from None
        unused = [d for d in run_over if d not in found.dims]  # type: ignore[union-attr]
        if unused and not found.labels:  # type: ignore[union-attr]
            raise DefinitionError(f"check {id!r}: coords give {', '.join(unused)}, but every cell already fixes it; "
                                  "remove it from coords")

    @_writes
    def remove_check(self, id: str) -> None:
        """Remove a check."""
        if id not in self.checks:
            raise DefinitionError(f"no check {id!r}; checks: {', '.join(self.checks) or 'none'}")
        old = self.checks.pop(id)
        self._forget_runs(id)
        self._dependents_index = self._readers_index = None
        self._emit("check.remove", id, _check_data(old, self), None)

    def _template_or_raise(self, formula: Formula, where: str) -> Any:
        try:
            return self._template(formula, None)
        except DefinitionError as e:
            _reraise_with(e, where)

    def _forget_runs(self, id: str) -> None:
        for run_key in [r for r in self._runs if r[0] == id]:
            del self._runs[run_key]

    # == tracing: what a cell reads, and what reads it =========================
    def precedents(self, line_item: str, deep: bool = False, **coords: str) -> list[Trace]:
        """The cells this cell's formula can read (Excel's Trace Precedents), from the formula's
        source: both arms of a branch count. An entered cell has none. With deep=True each one
        carries its own precedents, down to the entered cells."""
        key, _ = self._key(line_item, coords)
        return self._trace(key, deep, {key}, self._precedent_keys)

    def dependents(self, line_item: str, deep: bool = False, **coords: str) -> list[Trace]:
        """The formula cells and check runs that can read this cell (Excel's Trace Dependents).
        With deep=True each one carries its own dependents."""
        key, _ = self._key(line_item, coords)
        return self._trace(key, deep, {key}, self._dependent_keys)

    def _trace(self, key: tuple, deep: bool, seen: set, step: Callable[[tuple], list[tuple]]) -> list[Trace]:
        out = []
        for k in step(key):
            if k[0] == "check":
                t = Trace(k[1], dict(k[2]), "check")
            elif k[0] == "slice":
                t = Trace(k[1], dict(k[2]), "slice", where=dict(k[3]))
            else:
                t = Trace(k[0], dict(zip(self.items[k[0]].dims, k[1])))
            if k in seen:
                t.repeated = deep and k[0] != "check"
            elif deep:
                seen.add(k)
                t.children = self._trace(k, deep, seen, step)
            out.append(t)
        return out

    def _precedent_keys(self, key: tuple) -> list[tuple]:
        if key[0] == "check":
            return []
        if key[0] == "slice":  # the cells of a slice that exist
            _, _, _, _, (name, labels), i = key
            item = self.items[name]
            at = dict(zip(item.dims, labels))
            read = self._lineage(self._formula_of(item, labels), item).reads[i]  # type: ignore[union-attr]
            return lineage.cells(read, self, at)
        item = self.items[key[0]]
        formula = self._formula_of(item, key[1])
        if self._named(formula, item):  # point reads as cells, a slice as a whole
            at = dict(zip(item.dims, key[1]))
            out: list[tuple] = []
            for i, read in enumerate(self._lineage(formula, item).reads):  # type: ignore[union-attr]
                if isinstance(read, lineage.Point):
                    out += lineage.cells(read, self, at)
                    continue
                pinned, where = (lineage.pinned(read, self, at) if isinstance(read, lineage.Slice)
                                 else ({}, {d: "any" for d in self.items[read.item].dims}))
                out.append(("slice", read.item, tuple(pinned.items()), tuple(where.items()), key, i))
            return list(dict.fromkeys(out))
        return list(dict.fromkeys(self._cell_reads(key)))

    def _dependent_keys(self, key: tuple) -> list[tuple]:
        if key[0] in ("check", "slice"):
            return []
        if self._dependents_index is None:  # formulas of x; those that name their inputs answer from read patterns
            index: dict[tuple, list[tuple]] = {}
            own = self._cell_formulas()
            for name, item in self.items.items():
                if self._named(item.formula, item) and name not in own:
                    continue
                cells = itertools.product(*(self.dimensions[d].coords for d in item.dims))
                for labels in cells:
                    if self._named(self._formula_of(item, labels), item):
                        continue
                    for read in dict.fromkeys(self._cell_reads((name, labels))):
                        index.setdefault(read, []).append((name, labels))
            for check in self.checks.values():
                if self._named(check.expect, None):
                    continue
                for at in check.runs():
                    run = ("check", check.id, tuple(at.items()))
                    for c in self._precedent_cells(check.expect, None, at):
                        for k in _read_keys(c, at):
                            if run not in index.get(k, ()):
                                index.setdefault(k, []).append(run)
            self._dependents_index = index
        return list(dict.fromkeys([*self._dependents_index.get(key, []), *self._named_dependents(key)]))

    def _named_dependents(self, key: tuple) -> list[tuple]:
        """The cells and check runs whose formula names its inputs and whose read patterns reach `key`: an item's
        formula through the inverse (readers), without going through its cells."""
        name = key[0]
        out: list[tuple] = []
        own = self._cell_formulas()
        for r_name, r_item in self.items.items():
            if self._named(r_item.formula, r_item):
                for read in self._lineage(r_item.formula, r_item).reads:  # type: ignore[union-attr]
                    if read.item != name:
                        continue
                    for coords in lineage.readers(read, r_item, key, self):
                        labels = tuple(coords[d] for d in r_item.dims)
                        if self._formula_of(r_item, labels) is r_item.formula:
                            out.append((r_name, labels))
            for k, f in own.get(r_name, ()):  # a cell's own formula
                if self._named(f, r_item):
                    at = dict(zip(r_item.dims, k[1]))
                    reads = self._lineage(f, r_item).reads  # type: ignore[union-attr]
                    if any(lineage.matches(read, self, at, key) for read in reads):
                        out.append(k)
        for check in self.checks.values():
            if self._named(check.expect, None):
                found = self._lineage(check.expect, None, tuple(check.coords))
                reads = [r for r in found.reads if r.item == name]  # type: ignore[union-attr]
                for at in check.runs() if reads else ():
                    if any(lineage.matches(r, self, at, key) for r in reads):
                        out.append(("check", check.id, tuple(at.items())))
        return out

    def check(self) -> Report:
        """Run every check against the current values."""
        return Report([self._cached_run(check, at) for check in self.checks.values() for at in check.runs()], self)

    def _cached_run(self, check: Check, at: dict[str, str]) -> CheckResult:
        """A run's result, kept until a cell it read changes."""
        run_key = (check.id, tuple(at.items()))
        result = self._runs.get(run_key)
        if result is None:
            self._checking.append(run_key)
            try:
                result = self._run(check, at)
            finally:
                self._checking.pop()
            if result.error is None:  # a run that raised may not have read everything it needs
                self._runs[run_key] = result
                for r in result.cells:
                    self._run_dependents.setdefault((r.item, tuple(r.coords.values())), set()).add(run_key)
        return result

    def _run(self, check: Check, at: dict[str, str]) -> CheckResult:
        """Run the check with this run's x; a missing cell, an error or a result that isn't
        True or False fails it."""
        formula = check.expect
        raw: list = []
        result: Any = None
        error = lhs = rhs = None
        if not formula.runnable:
            error = "not run: the model was loaded with formulas='off'"
        else:
            try:
                if formula.sides is not None:  # one comparison: its two sides, then the comparison
                    lhs, rhs = (self._side(side, at, raw) for side in formula.sides)
                    result = None if lhs is _NO_VALUE or rhs is _NO_VALUE else compare(formula.op, lhs, rhs)
                    lhs, rhs = (None if v is _NO_VALUE else v for v in (lhs, rhs))
                else:
                    result = run_check(formula, self, at, raw)
                    if isinstance(result, Bound) and result._cell is not None and result._cell.item.dtype is bool:
                        result = result._get()  # a yes/no item is a condition: lambda x: x["firm"]
            except Missing:  # missing never counts as 0
                pass
            except lineage.LineageMismatch:
                raise
            except Exception as e:  # noqa: BLE001 - an error in the check, or a cell it reads can't be calculated
                error = f"{type(e).__name__}: {e}"
                lhs = rhs = None
            if lineage.CHECK_SUBSET:  # test-only: every cell read is one the read patterns predict
                found = self._lineage(formula, None, tuple(check.coords))
                if found is not None:
                    lineage.check_reads(found, self, at, raw, f"check {check.id!r}")
        if isinstance(check.expect, Formula):
            raw = self._in_source_order(check.expect, at, raw, missing=result is None and error is None)
        reads: list[CellRead] = []
        try:
            for cell, cell_at in raw:
                self._reads([cell], cell_at, reads)
        except Exception as e:  # noqa: BLE001 - a cell it read can't be calculated: fail the run
            error = error or f"{type(e).__name__}: {e}"
        if error is None and result is not None and not isinstance(result, bool):
            error = f"returned {result!r}; a check must return True or False"
        passed = result is True and error is None and not any(r.value is None for r in reads)
        return CheckResult(check, at, lhs, rhs, passed, reads, formula, error)

    def _side(self, side: Formula, at: Mapping[str, str], raw: list) -> Any:
        """One side of a check's comparison, as a value; _NO_VALUE when it reads a missing cell."""
        try:
            value = run_check(side, self, at, raw)
            return value._get() if isinstance(value, Bound) else value
        except Missing:
            return _NO_VALUE

    def _in_source_order(self, formula: Formula, at: dict[str, str], raw: list, missing: bool) -> list:
        """A run's reads in the order the formula names them. A run that stopped at a missing
        cell lists every cell the formula reads, so the report shows what else it needs."""
        hit = self._orders.get(id(formula))
        if hit is not None and hit[0] is formula:
            cells, keys, order = hit[1], hit[2], hit[3]  # type: ignore[misc]
        else:
            try:
                cells = self._precedent_cells(formula, None, at)
            except DefinitionError:
                return raw
            keys = [_shape(c) for c in cells]  # every read here is at the run's labels: the cell's shape names it
            order = {k: i for i, k in reversed(list(enumerate(keys)))}
            if self._template(formula, None) is not None:  # the same for every run
                self._orders[id(formula)] = (formula, cells, keys, order)  # type: ignore[assignment]
        if missing:
            seen = {_shape(c) for c, _ in raw}
            raw = raw + [(c, at) for c, k in zip(cells, keys) if k not in seen and not c.wild]
        if len(raw) < 2:
            return raw
        shapes = [_shape(c) for c, _ in raw]
        positions = [order.get(k, len(order)) for k in shapes]
        if positions == sorted(positions):
            return raw
        return [r for _, r in sorted(zip(positions, raw), key=lambda p: p[0])]

    def _reads(self, cells: list[Cell], at: Mapping[str, str], reads: list[CellRead]) -> None:
        """The cells read, each followed by the inputs of a formula that calculated it."""
        for c in cells:
            try:
                full = c.resolve(at)
            except OutOfRange:  # e.g. the first period's lag: nothing there to read
                continue
            read = CellRead(c.item.name, full, self._value(c, at))
            if read in reads:  # a check may read the same cell twice
                continue
            reads.append(read)
            labels = tuple(full[d] for d in c.item.dims)
            if self._formula_of(c.item, labels) is not None:
                for dep, dep_at in self._deps.get((c.item.name, labels), []):
                    self._reads([dep], dep_at, reads)

    # == 4. values ==========================================================
    @_writes
    def set_value(
        self, line_item: str, coords: Mapping[str, str], value: float, source: Mapping[str, Any] | None = None
    ) -> None:
        """Enter a value, optionally with its source: a dict of plain data saying where it came
        from, with whatever keys the model's users agree on (document, page, bbox, ...). The last
        write wins; the value it replaces, and that value's source, are kept in the entry's
        history. On a formula item it overrides the formula for this cell.

        `value` may be a lambda of x, or its source text ("lambda x: ..."): a formula for this
        one cell, e.g. a contract's escalator, sourced like any value.

        On an open dimension a label it doesn't have is added first (and taken back if the value is refused).
        """
        sizes, mark = _open_sizes(self.dimensions), None if self._journal is None else len(self._journal)
        try:
            self._add_open_labels(line_item, coords)
            self._set_value(line_item, coords, value, source)
        except BaseException:
            if _open_sizes(self.dimensions) != sizes:
                _truncate(self.dimensions, sizes)
                if mark is not None and self._journal is not None:
                    del self._journal[mark:]
                self._changed()
            raise

    def _add_open_labels(self, line_item: str, coords: Mapping[str, Any]) -> None:
        """Add the labels `coords` gives that the item's open dimensions don't have."""
        for d in self.item(line_item).dims:
            dim = self.dimensions[d]
            if dim.open and d in coords:
                label = dim.label(coords[d])
                if label not in dim:
                    self.add_coords(d, [label])

    def _set_value(self, line_item: str, coords: Mapping[str, Any], value: Any, source: Mapping[str, Any] | None) -> None:
        key, full = self._key(line_item, coords)
        item = self.items[line_item]
        if (callable(value) or isinstance(value, (FormulaBase, Cell))
                or isinstance(value, str) and item.dtype is not str and value.lstrip().startswith("lambda")):
            value = self._as_formula(value, f"{line_item}{_fmt(full)}: formula")
        if item.dtype in dates.TEMPORAL and value is not NIL and not _is_formula(value):
            value = dates.coerce(item.dtype, value, f"{line_item}{_fmt(full)}")
        self._validate(item, value)
        source = plain_source(source)
        previous = self._entries.get(key)
        if previous is not None:
            self._entries[key] = Entry(line_item, full, value, source,
                                       [*previous.history, (previous.value, previous.source)],
                                       previous.overrides_formula)
        else:
            self._entries[key] = Entry(line_item, full, value, source,
                                       overrides_formula=item.formula is not None)
        self._value_changed(key)
        if item.formula is not None or _is_formula(value) or (previous is not None and _is_formula(previous.value)):
            self._dependents_index = self._readers_index = None  # which cells have formulas changed
        if previous is None:
            self._cell_added(key, True)
        if _is_formula(value):
            self._acyclic.clear()  # this cell reads something new
        if _is_formula(value):
            try:
                self._check_cycles_now_or_at_commit(line_item, [key[1]])
            except BaseException:
                if previous is None:
                    del self._entries[key]
                    self._cell_added(key, False)
                else:
                    self._entries[key] = previous
                self._value_changed(key)
                raise
            self._warn_opaque(value, item, f"{line_item}{_fmt(full)}", "recalculation of it", stacklevel=5)
        self._emit("value.set", {"item": line_item, "coords": full},
                   None if previous is None else _value_data(previous), _value_data(self._entries[key]))

    @_writes
    def clear_value(self, line_item: str, coords: Mapping[str, str]) -> None:
        """Remove a cell's entered value, so it is not entered again (unlike tm.NIL, which says
        the source shows nothing). On a formula item the item's formula calculates it again."""
        key, full = self._key(line_item, coords)
        previous = self._entries.get(key)
        if previous is None:
            raise MissingValue(f"{line_item}{_fmt(full)} has no value to clear")
        del self._entries[key]
        self._value_changed(key)
        if _is_formula(previous.value) or self.items[line_item].formula is not None:
            self._dependents_index = self._readers_index = None
            self._acyclic.clear()  # this cell now reads what the item's formula reads
        self._cell_added(key, False)
        if self.items[line_item].formula is not None:
            try:
                self._check_cycles_now_or_at_commit(line_item, [key[1]])
            except BaseException:
                self._entries[key] = previous
                self._value_changed(key)
                self._cell_added(key, True)
                raise
        self._emit("value.clear", {"item": line_item, "coords": full}, _value_data(previous), None)

    def seed(self, entered: Iterable[tuple[str, Mapping[str, str], Any]] = (),
             calculated: Iterable[tuple[str, Mapping[str, str], Any]] = (), replace: bool = False) -> None:
        """Load values into this model without recording them, checking them as a change, or recalculating:
        plumbing for `tracemodel.store`, which holds a model's values and calculates only some cells from the ones they read
        (not a stable interface for other uses: it skips every check a change gets).

        `entered` are `(item, coords, value)` for cells with an entered value (a `Formula` for a cell that has a
        formula of its own, `tm.NIL` for nil); they have no source or history. `calculated` are `(item, coords,
        value)` for cells whose calculated value is already known, `None` for one that is missing: they are trusted
        as given and not calculated here, which is what lets a cell be calculated when the cells it reads are not
        loaded. The labels must exist; a value is not otherwise validated. `replace` first forgets every value and
        calculation the model holds (its definition stays, and what it worked out about formulas). Without `replace`, calculated
        values the model already holds for cells that read the seeded ones are not cleared: seed a model that holds none, or use
        `replace`."""
        if replace:
            self._entries.clear()
            self._cache.clear()
            self._deps.clear()
            self._dependents.clear()
            self._runs.clear()
            self._run_dependents.clear()
        self._entered_keys.clear()
        self._by_label.clear()
        for item, coords, value in entered:
            key, full = self._key(item, coords)
            self._entries[key] = Entry(item, full, value, {})
        for item, coords, value in calculated:
            key, _ = self._key(item, coords)
            self._cache[key] = value

    def cell_reads(self, line_item: str, **coords: str) -> list[tuple[str, tuple[str, ...]]]:
        """The cells a cell's formula can read, as `(item, labels)` with the labels in the item's dim order: what
        `precedents` shows, without building a trace. From the formula's source, so it needs no values and is the
        same whatever they are; an entered cell reads nothing."""
        key, _ = self._key(line_item, coords)
        return list(dict.fromkeys(self._cell_reads(key)))

    def check_reads(self, check_id: str, at: Mapping[str, str]) -> list[tuple[str, tuple[str, ...]]]:
        """The cells one run of a check can read, as `(item, labels)` (plumbing for `tracemodel.store`). `DefinitionError` for a check
        the model does not have."""
        if check_id not in self.checks:
            raise DefinitionError(f"no check {check_id!r}; checks: {', '.join(self.checks) or 'none'}")
        out: list[tuple[str, tuple[str, ...]]] = []
        for c in self._precedent_cells(self.checks[check_id].expect, None, at):
            out.extend(_read_keys(c, at))
        return list(dict.fromkeys(out))

    def run_check(self, check_id: str, at: Mapping[str, str]) -> CheckResult:
        """One run of a check, against the values the model holds."""
        return self._cached_run(self.checks[check_id], dict(at))

    def get(self, line_item: str, **coords: str) -> float:
        """The cell's value; a nil cell gives 0 (its entry keeps tm.NIL), a nil date tm.NIL."""
        item = self.item(line_item)
        key, full = self._key(line_item, coords)
        formula = self._formula_of(item, key[1])
        if formula is None:
            value = self._entry(line_item, coords).value
        else:
            value = self._value(Cell(self, item, full), {})
            if value is None:
                raise MissingValue(f"{line_item}{_fmt(full)}: its formula {formula!r} reads a cell with no value")
        return 0 if value is NIL and item.dtype not in _NOT_NUMBERS else value

    def entry(self, line_item: str, **coords: str) -> Entry | Table:
        """One entry when coords are complete; otherwise a table of the matching entries."""
        item = self.item(line_item)
        if set(coords) == set(item.dims):
            return self._entry(line_item, coords)
        for d, label in coords.items():
            if d not in item.dims:
                raise DimMismatch(f"{line_item} has no dim {d!r}")
            self.dimensions[d].require(label)
        rows = [
            [*(e.coords[d] for d in item.dims), f"= {e.value!r}" if _is_formula(e.value) else e.value,
             _source_text(e.source),
             len(e.history)]
            for e in self._entries.values()
            if e.item == line_item and all(e.coords[d] == v for d, v in coords.items())
        ]
        return Table([*item.dims, "value", "source", "replaced"], rows, title=f"{line_item} entries")

    def cells(self, items: Iterable[str] | None = None, /, **coords: str) -> Table:
        """Many cells at once, one row each: columns item, coords, value, kind ("entered", "calculated" or "missing")
        and source. `items` names the items to read (default: every item that has all the dims in `coords`);
        `coords` fixes some dims, and an item's other dims run over all their labels, so
        model.cells(use="offices") reads every item at that label, and model.cells(["fee", "rate"]) reads two items
        in full. A cell with no value, or a formula that reads one, is "missing" (value None) and does not raise."""
        for d, label in coords.items():
            if d not in self.dimensions:
                raise DimMismatch(f"no dimension {d!r}; declared: {', '.join(self.dimensions)}")
            self.dimensions[d].require(label)
        if items is None:
            names = [n for n, i in self.items.items() if all(d in i.dims for d in coords)]
        else:
            names = list(dict.fromkeys(self.item(n).name for n in items))
            for n in names:
                for d in coords:
                    if d not in self.items[n].dims:
                        raise DimMismatch(f"{n} has no dim {d!r}")
        rows: list[list[Any]] = []
        for name in names:
            item = self.items[name]
            free = [d for d in item.dims if d not in coords]
            for combo in itertools.product(*(self.dimensions[d].coords for d in free)):
                picked = dict(zip(free, map(str, combo)))
                at = {d: picked[d] if d in picked else str(coords[d]) for d in item.dims}
                e = self._entries.get((name, tuple(at.values())))
                entered = e if e is not None and not _is_formula(e.value) else None
                try:
                    value, kind = self.get(name, **at), "entered" if entered is not None else "calculated"
                except MissingValue:
                    value, kind = None, "missing"
                rows.append([name, _fmt(at) if at else "", value, kind,
                             _source_text(entered.source) if entered is not None and entered.source else ""])
        return Table(["item", "coords", "value", "kind", "source"], rows, title="cells")

    def table(self, line_item: str) -> Table:
        """The item as a grid: periods across, other dims down."""
        item = self.item(line_item)
        result = self.evaluate(self[line_item])
        if isinstance(result, Table):
            result.title = f"{line_item} ({item.unit_label})" if item.unit_label else line_item
        return result  # type: ignore[return-value]

    def evaluate(self, formula: Formula | Callable[..., Any] | str | Cell) -> Table | float:
        """Evaluate a lambda of x for every combination of the dims its cells leave open, e.g.
        model.evaluate(lambda x: x["revenue"] - x["cost"]); a comparison shows each side."""
        title = repr(formula) if isinstance(formula, Cell) else None
        formula = self._as_formula(formula, "evaluate")
        if not isinstance(formula, Formula):
            raise DefinitionError("can't evaluate a formula loaded with formulas='off'")
        title = title or formula.body
        free: list[str] = []
        if self._named(formula, None):  # the dims its reads take from the cell, from its read patterns
            try:
                found = self._lineage(formula, None, tuple(self.dimensions))
            except DefinitionError as e:
                _reraise_with(e, "evaluate")
            if found.labels:  # type: ignore[union-attr]
                raise DefinitionError(f"evaluate {formula.body!r}: it uses its cell's labels (coords, ...), so it has "
                                      "no dims of its own to run over; add it as an item or a check")
            for r in found.reads:  # type: ignore[union-attr]
                for p in (r.positions if isinstance(r, lineage.Point) else
                          r.constraints if isinstance(r, lineage.Slice) else {}).values():
                    d = getattr(p, "dim", None) or getattr(p, "reader_dim", None)
                    if d is not None and d not in free:
                        free.append(d)
        else:
            template = self._template_or_raise(formula, "evaluate")
            if template is None:
                raise DefinitionError(f"evaluate {formula.body!r}: it uses x's labels (x.coords, x.period, ...), "
                                      "so it has no dims of its own to run over; add it as an item or a check")
            for c in template.cells:
                free += [d for d in c.free_dims() if d not in free]
        combos = [dict(zip(free, c)) for c in itertools.product(*(self.dimensions[d].coords for d in free))] or [{}]

        def result(f: Formula, at: dict[str, str]) -> bool | str:
            ok = self._try(f, at)
            return "missing" if ok is None else ok

        if formula.sides is not None:
            rows = []
            for at in combos:
                lhs, rhs = (self._try(side, at) for side in formula.sides)
                rows.append([*at.values(), lhs, rhs, diff(lhs, rhs), result(formula, at)])
            return Table([*free, "left", "right", "diff", "result"], rows, title=title)
        if formula.parts is not None:  # and / or: each part, then the whole
            rows = [[*at.values(), *(result(p, at) for p in formula.parts), result(formula, at)] for at in combos]
            return Table([*free, *(p.body for p in formula.parts), "result"], rows, title=title)

        if not free:
            value = self._try(formula, {})
            if value is None:
                raise MissingValue(f"{title} reads a cell with no value")
            return value
        if "period" in free:
            others = [d for d in free if d != "period"]
            periods = self.dimensions["period"].coords
            row_keys = list(itertools.product(*(self.dimensions[d].coords for d in others))) or [()]
            rows = [
                [" / ".join(key) or title,
                 *(self._try(formula, dict(zip(others, key)) | {"period": p}, show_nil=True) for p in periods)]
                for key in row_keys
            ]
            return Table([" / ".join(others) or "", *periods], rows, title=title)
        rows = [[*at.values(), self._try(formula, at, show_nil=True)] for at in combos]
        return Table([*free, "value"], rows, title=title)

    def __iter__(self):
        return iter(self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    # == persistence ========================================================
    def to_dict(self) -> dict[str, Any]:
        """The definition (dimensions, items, checks) as plain data; values are saved apart."""
        return {
            "format": FORMAT,
            "dimensions": [_dimension_data(d) for d in self.dimensions.values()],
            "items": [_item_data(i, self) for i in self.items.values()],
            "checks": [_check_data(c, self) for c in self.checks.values()],
        }

    def save(self, path: str | Path) -> None:
        """Write the definition to a JSON file; `tm.load(path)` reads it back.

        Expressions are saved as the text repr() shows. Values go in a separate file
        (`to_jsonl`), so the definition and the values can be owned by different people.
        """
        try:
            text = _dumps(self.to_dict())
        except TypeError as e:
            raise DefinitionError(f"can't save: attrs must hold JSON values (str, number, bool, list, dict): {e}") from None
        Path(path).write_text(text + "\n")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], allow_code: bool | None = None, formulas: str = "on") -> Model:
        """A model from `to_dict()` data. Formulas are checked against the formula allow-list
        and compiled with RestrictedPython; nothing else in the file is run. Older files'
        expression text and per-label checks are converted to lambdas.

        formulas="off" loads the dimensions, items and checks with their formulas kept as
        text, not compiled or run: formula cells have no value and checks don't run. For files
        from untrusted sources, prefer running tracemodel in a sandbox (gVisor) as well.
        `allow_code` is ignored: formulas never need it now.
        """
        _no_allow_code(allow_code)
        if formulas not in ("on", "off"):
            raise DefinitionError(f"formulas must be 'on' or 'off', got {formulas!r}")
        if data.get("format") not in READS:
            raise DefinitionError(f"not a tracemodel definition (format {data.get('format')!r}, expected {FORMAT!r})")
        model = cls()
        for d in data["dimensions"]:
            model.add_dimension(d["name"], _dimension_from_data(d), d.get("description"), d.get("attrs"), **_dimension_kind(d))
        with model.transaction():  # a formula may read an item saved after it
            for i in data["items"]:
                formula = None
                if i.get("formula") is not None:
                    formula = _formula_from_data(i, "formula", f"item {i['name']!r}: formula", formulas)
                model.add_item(i["name"], i["dims"], Ref(i["ref"]) if i.get("ref") else i["dtype"], i.get("attrs"),
                               formula=formula, description=i.get("description"), aliases=i.get("aliases"))
        for c in data["checks"]:
            specs = {dim: _spec_from_data(spec) for dim, spec in c.get("coords", {}).items()}
            for dim in specs:
                if dim not in model.dimensions:
                    raise UnknownCoord(f"check {c['id']!r}: no dimension {dim!r}")
            run_over = {dim: _labels(model.dimensions[dim], spec) for dim, spec in specs.items()}
            dynamic = {d: spec for d, spec in specs.items() if spec is ANY or isinstance(spec, AttrFilter)}
            where = f"check {c['id']!r}: expect"
            if "expect_by_label" in c:
                if formulas == "off":
                    expect: Any = Uncompiled({"expect_by_label": c["expect_by_label"], "params": c.get("params", [])})
                else:
                    expect = Formula(from_by_label(c.get("params", ()), c["expect_by_label"], where), None, where)
            else:
                expect = _formula_from_data(c, "expect", where, formulas)
            model._install_check(Check(c["id"], run_over, expect, c.get("description"),
                                       c.get("severity", "error"), dynamic))
        return model

    def to_excel(
        self,
        path: str | Path,
        *,
        title: str = "Model",
        sections: Mapping[str, Sequence[str]] | None = None,
        layout: str = "sheet",
        columns: str | None = None,
        split_after: tuple[str, str] | None = None,
        page_breaks: bool = True,
    ) -> None:
        """Write the model to an Excel workbook, for people who read models in Excel.

        Items are blocks one under the other, sharing the columns (`columns`, default: period,
        else each item's last dim that isn't a hierarchy); their other dims read down. `sections`
        groups items, e.g. {"Income statement": ["net_sales", ...], ...}; other items group
        by their dims. layout="sheet" puts the sections that share the columns on one sheet,
        each under a banner and, with `page_breaks`, on its own printed page; layout="sheets"
        gives each its own sheet. `split_after` = (dim, label) draws a line after a column,
        e.g. ("month", "2026-03") between actuals and forecast. Then the model as tables:
        dimensions, items, checks, check results, and every value with its source.
        Needs openpyxl: pip install pytracemodel[excel].
        """
        from .excel import to_excel

        to_excel(self, path, title=title, sections=sections, layout=layout, columns=columns,
                 split_after=split_after, page_breaks=page_breaks)

    def to_jsonl(self, path: str | Path) -> None:
        """Write one JSON object per value."""
        lines = []
        for e in self._entries.values():
            row = {"line_item": e.item, "coords": e.coords} | _value_data(e)
            if e.overrides_formula:
                row["overrides_formula"] = True
            lines.append(json.dumps(row) + "\n")
        Path(path).write_text("".join(lines))  # written only once every row could be saved

    def load_jsonl(self, path: str | Path, allow_code: bool | None = None, formulas: str = "on") -> None:
        """Add the values in a JSON lines file, each validated like set_value.

        The file loads in one transaction (unless one is already open): all of it, or nothing.
        Cell formulas are checked and compiled as in tm.load; formulas="off" keeps them as text.
        """
        _no_allow_code(allow_code)
        if self._tx is None:
            with self.transaction():
                self.load_jsonl(path, None, formulas)
            return
        with open(path) as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    value = _value_from_data(row, formulas, f"{row['line_item']}{_fmt(row['coords'])}: formula")
                    self.set_value(row["line_item"], row["coords"], value, row.get("source"))

    # == display ============================================================
    def __repr__(self) -> str:
        lines = ["<tracemodel.Model>", "Dimensions:"]
        for d in self.dimensions.values():
            shown = f"  {d.description}" if d.description else ""
            lines.append(f"  {d.name}{' (hierarchy)' if d.hierarchy else ''}{shown}  {_kv(d.attrs)}".rstrip())
            width = max((len(c) for c in d.coords), default=0)
            for c in d.coords:
                extra = "   ".join(x for x in (d.descriptions.get(c, ""), _kv(d[c].attrs)) if x)
                lines.append(f"    {c:<{width}}   {extra}".rstrip())
        lines.append("Items:")
        width = max((len(i.name) for i in self.items.values()), default=0)
        for i in self.items.values():
            formula = f"  = {i.formula!r}" if i.formula is not None else ""
            described = f"  {i.description}" if i.description else ""
            lines.append(f"  {i.name:<{width}}   ({', '.join(i.dims)})  {'ref ' + i.ref if i.ref else i.dtype.__name__}{described}  {_kv(i.attrs)}".rstrip()
                         + formula)
        lines.append("Checks:")
        for c in self.checks.values():
            shown = repr(c.expect)
            warning = "  (warning)" if c.severity == "warning" else ""
            per = ", ".join(
                f"{d} ({', '.join(f'{k}={v}' for k, v in c.dynamic[d].attrs.items())})"
                if isinstance(c.dynamic.get(d), AttrFilter) else d for d in c.coords)
            lines.append(f"  {c.id:<6} {shown}  per {per or '-'}{warning}")
        lines.append(f"Values: {len(self)}")
        return "\n".join(lines)

    def _repr_pretty_(self, p, cycle) -> None:
        p.text(repr(self))

    # == helpers ============================================================
    def _key(self, line_item: str, coords: Mapping[str, str]) -> tuple[tuple[str, tuple[str, ...]], dict[str, str]]:
        item = self.item(line_item)
        given, expected = set(coords), set(item.dims)
        if given != expected:
            parts = []
            if expected - given:
                parts.append(f"missing {', '.join(sorted(expected - given))}")
            if given - expected:
                parts.append(f"extra {', '.join(sorted(given - expected))}")
            raise DimMismatch(f"{line_item} takes coords for ({', '.join(item.dims)}): {'; '.join(parts)}")
        full = {}
        for d in item.dims:
            dim = self.dimensions[d]
            label = coords[d] if dim.dtype is None else dim.label(coords[d])
            dim.require(label)
            full[d] = str(label)  # a Label is stored as its plain text
        return (line_item, tuple(full.values())), full

    def _entry(self, line_item: str, coords: Mapping[str, str]) -> Entry:
        key, full = self._key(line_item, coords)
        if key not in self._entries:
            raise MissingValue(f"{line_item}{_fmt(full)} has no value")
        return self._entries[key]

    def _value(self, cell: Cell, at: Mapping[str, str]) -> float | _Nil | None:
        try:
            full = cell.resolve(at)
        except OutOfRange:  # e.g. the first period's lag, when displaying
            return None
        labels = tuple(full[d] for d in cell.item.dims)
        if self._calculating:  # a formula reads this cell: a change to it recalculates that formula's cell
            self._dependents.setdefault((cell.item.name, labels), set()).add(self._calculating[-1])
        e = self._entries.get((cell.item.name, labels))
        if e is not None and not _is_formula(e.value):
            return e.value
        formula = self._formula_of(cell.item, labels)
        if formula is None:
            return None
        key = (cell.item.name, labels)
        if key in self._cache:
            return self._cache[key]
        if self._evaluating:
            return self._calculate(key, formula, full)
        self._warm(key)  # calculate what it reads first, so long lag chains don't recurse deeply
        # A formula's exact reads are known only as it runs: when a calculation gets deep,
        # it stops at the cell it needs (_Defer); that cell is calculated first, then it resumes.
        pending = [key]
        while pending:
            k = pending[-1]
            item = self.items[k[0]]
            try:
                self._calculate(k, self._formula_of(item, k[1]), dict(zip(item.dims, k[1])))
            except _Defer as d:
                if d.key in pending:
                    raise DefinitionError(f"circular formula at {d.key[0]}{_fmt(dict(zip(self.items[d.key[0]].dims, d.key[1])))}") from None
                pending.append(d.key)
                continue
            pending.pop()
        return self._cache[key]

    def _calculate(self, key: tuple[str, tuple[str, ...]], formula: FormulaBase,
                   full: Mapping[str, str]) -> Any:
        if key in self._cache:
            return self._cache[key]
        if key in self._evaluating:  # only possible inside a transaction, before commit checks loops
            raise DefinitionError(f"circular formula at {key[0]}{_fmt(full)}")
        if len(self._evaluating) >= _MAX_DEPTH:
            raise _Defer(key)
        self._evaluating.add(key)
        self._calculating.append(key)
        try:
            reads: list = []
            try:
                value = run(formula, self, self.items[key[0]], full, reads) if isinstance(formula, Formula) else None
            except (Missing, ZeroDivisionError):
                value = None
            finally:
                if lineage.CHECK_SUBSET:  # test-only: every cell read is one the read patterns predict
                    found = self._lineage(formula, self.items[key[0]])
                    if found is not None:
                        lineage.check_reads(found, self, full, reads, f"{key[0]}: formula {formula!r}")
            self._deps[key] = reads
        finally:
            self._evaluating.discard(key)
            self._calculating.pop()
        value = _typed(value, self.items[key[0]], formula, full)
        self._cache[key] = value
        return value

    def _warm(self, root: tuple[str, tuple[str, ...]]) -> None:
        """Calculate the cells `root` depends on, deepest first, without recursion."""
        stack, seen = [(root, False)], set()
        while stack:
            key, ready = stack.pop()
            if key in self._cache:
                continue
            item = self.items[key[0]]
            formula = self._formula_of(item, key[1])
            if formula is None:
                continue
            full = dict(zip(item.dims, key[1]))
            template = self._template(formula, item) if isinstance(formula, Formula) else None
            if (template is None or template.branched or ready) and key != root:
                try:
                    self._calculate(key, formula, full)
                except _Defer:  # deep: _value's loop calculates what it needs first, then this cell
                    return
                continue
            if template is None or template.branched or ready:  # its reads are known only by running it
                continue
            if key in seen:  # a loop: _calculate reports it when it gets there
                continue
            seen.add(key)
            stack.append((key, True))
            for c in template.cells:
                for dep_key in _read_keys(c, full):
                    if dep_key not in self._cache and dep_key not in seen:
                        stack.append((dep_key, False))

    def _cell_added(self, key: tuple[str, tuple[str, ...]], added: bool) -> None:
        """The cell `key` was entered (`added`) or cleared. Along an open dim item.items() goes through the entered
        cells only, so a formula that went through them may now see one more or one fewer: forget the cells and
        check runs whose read patterns reach it (a value that changed reaches the rest through what they read)."""
        name = key[0]
        keys = self._entered_keys.get(name)
        if keys is not None:
            if added:
                keys.append(key)
            else:
                keys.remove(key)
        dims = self.items[name].dims
        for d, by in self._by_label.get(name, {}).items():
            label = key[1][dims.index(d)]
            if added:
                by.setdefault(label, []).append(key)
            else:
                by[label].remove(key)
        if sparse(self, self.items[name]):
            self._reach([key])

    def _readers(self) -> _Readers:
        """Who reads what, from read patterns: built once per definition, kept while values come and go."""
        if self._readers_index is None:
            index = _Readers({}, [], {})
            own = self._cell_formulas()

            def add(reader: tuple, found: lineage.Lineage | None) -> None:
                if found is None:  # a lambda of x, or patterns not known yet (an item a transaction adds later)
                    index.unknown.append(reader)
                    return
                for read in found.reads:
                    index.reads.setdefault(read.item, []).append((reader, read))
                for d in found.listed:
                    index.listed.setdefault(d, []).append(reader)

            for name, item in self.items.items():
                formulas = [(("item", name), item.formula), *((("cell", k), f) for k, f in own.get(name, ()))]
                for reader, f in formulas:
                    if isinstance(f, Formula):
                        add(reader, self._patterns(f, item, item.dims))
            for check in self.checks.values():
                if isinstance(check.expect, Formula):
                    add(("check", check.id), self._patterns(check.expect, None, tuple(check.coords)))
            self._readers_index = index
        return self._readers_index

    def _patterns(self, formula: Formula, item: Item | None, dims: tuple[str, ...]) -> lineage.Lineage | None:
        try:
            return self._lineage(formula, item, dims)
        except DefinitionError:
            return None

    def _reach(self, keys: Iterable[tuple[str, tuple[str, ...]]]) -> None:
        """New cells (or cells gone) of items that items() goes through: forget what can read them, by read
        pattern; a reader whose reads aren't known from patterns is forgotten whole."""
        index = self._readers()
        self._templates.clear()  # what formulas of x read, worked out from the cells there were
        self._precedents.clear()
        self._orders.clear()
        self._dependents_index = None
        for reader in index.unknown:
            self._forget_reader(reader)
        for key in keys:
            for reader, read in index.reads.get(key[0], ()):
                kind, what = reader
                if kind == "item":
                    item = self.items[what]
                    for at in lineage.readers(read, item, key, self):
                        self._value_changed((what, tuple(at[d] for d in item.dims)))
                elif kind == "cell":
                    if lineage.matches(read, self, dict(zip(self.items[what[0]].dims, what[1])), key):
                        self._value_changed(what)
                else:
                    check = self.checks[what]
                    for at in lineage.readers(read, check.coords, key, self):
                        self._runs.pop((what, tuple(at.items())), None)

    def _forget_reader(self, reader: tuple) -> None:
        """Forget every calculation of a formula: an item's cells, a cell's own, or a check's runs."""
        kind, what = reader
        if kind == "item":
            for k in [k for k in self._cache if k[0] == what]:
                self._value_changed(k)
        elif kind == "cell":
            self._value_changed(what)
        else:
            self._forget_runs(what)

    def _labels_added(self, name: str, labels: list[str]) -> None:
        """New labels on the open dimension `name`. The formula items over it have new cells: forget what their
        read patterns say reads them, and the formulas that go through the dimension's labels. When a formula's
        reads aren't known from patterns (a lambda of x), forget everything calculated, as for any other change."""
        index = self._readers()
        if index.unknown:
            self._changed()
            return
        self._acyclic.clear()  # new cells: a loop may now run through one
        for reader in index.listed.get(name, ()):
            self._forget_reader(reader)
        for item in self.items.values():
            if name not in item.dims or sparse(self, item):  # an item that is entered gets its cells as they are
                continue
            spots = [labels if d == name else self.dimensions[d].coords for d in item.dims]
            self._reach((item.name, combo) for combo in itertools.product(*spots))

    def _recalculate(self, key: tuple[str, tuple[str, ...]]) -> None:
        """Calculate a cell again, if it still has a formula and isn't calculated yet. A formula that fails is left
        to fail when the cell is read, as it would have without the transaction."""
        item = self.items.get(key[0])
        if item is None or key in self._cache or len(key[1]) != len(item.dims):
            return
        if any(label not in self.dimensions[d] for d, label in zip(item.dims, key[1])):
            return
        if self._formula_of(item, key[1]) is None:
            return
        with contextlib.suppress(Exception):  # reading the cell raises it again
            self._value(self[key[0]], dict(zip(item.dims, key[1])))

    def _entered(self, name: str) -> list[tuple[str, tuple[str, ...]]]:
        """The keys of the item's entered cells (a value, nil or a formula of its own)."""
        found = self._entered_keys.get(name)
        if found is None:
            found = self._entered_keys[name] = [k for k in self._entries if k[0] == name]
        return found

    def _by_labels(self, name: str, dim: str) -> dict[str, list[tuple[str, tuple[str, ...]]]]:
        """The item's entered cells by their label along `dim`."""
        by_dim = self._by_label.setdefault(name, {})
        found = by_dim.get(dim)
        if found is None:
            i = self.items[name].dims.index(dim)
            found = by_dim[dim] = {}
            for k in self._entered(name):
                found.setdefault(k[1][i], []).append(k)
        return found

    def _rows_reached(self, cell: Cell, slices: Sequence[lineage.Slice], at: Mapping[str, str]) -> list[dict[str, str]] | None:
        """The rows item.items() goes through that one of the formula's slices can reach from `at`: the entered
        cells found by the label each slice pins along an open dim, rather than all of them. A row no slice reaches
        can't change what the formula gives (its lineage would be wrong otherwise), so leaving it out changes
        nothing but the work. None when some slice pins no open dim: every row."""
        item, out = cell.item, {}
        for read in slices:
            best = None
            for d in cell.free_dims():
                c = read.constraints.get(d, lineage.ANY)
                if isinstance(c, lineage.AnyLabel) or not self.dimensions[d].open:
                    continue
                by = self._by_labels(item.name, d)
                keys = [k for label in by if lineage.meets(self, d, label, c, at) for k in by[label]]
                if best is None or len(keys) < len(best[1]):
                    best = (d, keys)
            if best is None:
                return None
            rest = [(d, c) for d, c in read.constraints.items()
                    if d != best[0] and d in cell.free_dims() and not isinstance(c, lineage.AnyLabel)]
            for r in rows(self, cell, best[1]):
                if all(lineage.meets(self, d, r[d], c, at) for d, c in rest):
                    out[tuple(r.values())] = r
        found = list(out.values())
        if len(slices) > 1:
            index = [self.dimensions[d].index for d in cell.free_dims()]
            found.sort(key=lambda r: tuple(i[label] for i, label in zip(index, r.values())))
        return found

    def _read_optional(self, cell: Cell, at: Mapping[str, str]) -> Any:
        """A cell's value, or None, for item.get(key, default): a missing one is not among the reads a report lists,
        but entering it later still recalculates the formula cell or reruns the check run that asked."""
        value = self._value(cell, at)
        if value is None and not self._calculating and self._checking:
            try:
                full = cell.resolve(at)
            except OutOfRange:
                return None
            labels = tuple(full[d] for d in cell.item.dims)
            self._run_dependents.setdefault((cell.item.name, labels), set()).add(self._checking[-1])
        return value

    def _is_nil(self, cell: Cell, at: Mapping[str, str]) -> bool:
        return self._value(cell, at) is NIL

    def _lookup(self, cell: Cell, at: Mapping[str, str]) -> float:
        value = self._value(cell, at)
        if value is None:
            raise Missing
        if value is NIL:
            if cell.item.dtype in _NOT_NUMBERS:  # nil counts as 0, but there is no date 0 or empty text
                what = {str: "text", bool: "yes or no"}.get(cell.item.dtype, "date")
                raise DefinitionError(
                    f"{cell!r}{_fmt(cell.resolve(at))} is nil: it has no {what} to compute with; "
                    f"test {cell!r}.is_nil() first"
                )
            return 0
        return value

    def _try(self, formula: Formula, at: Mapping[str, str], show_nil: bool = False) -> Any:
        """A lambda of x run at `at` (no cell of its own); None when a value is missing or a
        division by zero."""
        try:
            value = run_check(formula, self, at, [])
            if isinstance(value, Bound):
                if show_nil and self._value(value._cell, value._at) is NIL:
                    return NIL  # an item's own cell shows "—"; in arithmetic it counts as 0
                value = value._get()
            return value
        except (Missing, ZeroDivisionError):
            return None

    def _validate(self, item: Item, value: object) -> None:
        if value is NIL or _is_formula(value) or item.dtype in dates.TEMPORAL:  # dates: set_value coerced it
            pass
        elif item.dtype is str:
            if not isinstance(value, str):
                raise InvalidValue(f"{item.name} is str: value must be text, got {value!r}")
            if not value.strip():
                raise InvalidValue(f"{item.name}: empty text; when the source shows nothing, enter tm.NIL")
            if item.ref is not None and value not in self.dimensions[item.ref]:
                raise InvalidValue(f"{item.name} points at {item.ref}: {value!r} is not one of its labels"
                                   f"{_labels_hint(self.dimensions[item.ref].coords)}")
        elif item.dtype is bool:
            if not isinstance(value, bool):
                raise InvalidValue(f"{item.name} is bool: value must be True or False, got {value!r}; "
                                   f"when the source does not say, enter tm.NIL")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidValue(f"{item.name}: value must be a number, got {value!r}")
        elif item.dtype is int and not isinstance(value, int):
            raise InvalidValue(f"{item.name} is int; got {value!r}")


def _definition(dim: Dimension) -> tuple:
    time = dim.time.to_data() if dim.time is not None else None
    return (dim.coords, dim.hierarchy is not None, dim.descriptions, dim.label_attrs, time, dim.description, dim.attrs,
            dim.open, dim.dtype)


FORMAT = "tracemodel/2"  # formulas saved as lambdas; "tracemodel/1" (0.1, expression text) still loads
READS = ("tracemodel/1", FORMAT)


def _whole(value: float, item: Item, formula: object, full: Mapping[str, str]) -> int:
    """An int item's calculated value: a whole number, allowing for float rounding."""
    nearest = round(value)
    if abs(value - nearest) <= 1e-9 * max(1.0, abs(value)):
        return int(nearest)
    raise DefinitionError(
        f"{item.name}{_fmt(dict(full))} is int, but its formula {formula!r} gave {value!r}; "
        f"round it in the formula, e.g. formula=lambda x: round(...)"
    )


def _typed(value: Any, item: Item, formula: object, full: Mapping[str, str]) -> Any:
    """A calculated value as the item's dtype; a value of another kind is an error in the formula."""
    if value is None or value is NIL:
        return value
    kind = dates.kind(value)
    if item.dtype is int and isinstance(value, float):
        return _whole(value, item, formula, full)
    if (item.dtype in (int, float) and kind == "number") or (item.dtype is date and kind == "date") \
            or (item.dtype is datetime and kind == "datetime") or (item.dtype is str and kind == "str") or (item.dtype is bool and kind == "bool"):
        return value
    if item.dtype is datetime and kind == "date":
        return datetime(value.year, value.month, value.day)
    hint = ""
    if kind == "timedelta":
        hint = "; a date minus a date is a timedelta: take its days, e.g. lambda x: (x['end'] - x['start']).days"
    elif item.dtype is date and kind == "datetime":
        hint = "; take its date, e.g. lambda x: x['at'].dt.date"
    raise DefinitionError(
        f"{item.name}{_fmt(dict(full))} is {item.dtype.__name__}, but its formula {formula!r} "
        f"gave a {kind}, {value!r}{hint}"
    )


def _reraise_with(e: DefinitionError, prefix: str) -> NoReturn:
    """Raise `e` again with `prefix` (where it happened) in front, unless it already names it."""
    if type(e) is not DefinitionError or str(e).startswith(prefix):
        raise e
    raise DefinitionError(f"{prefix}: {e}") from None


def _labels_hint(labels: Iterable[str]) -> str:
    labels = list(labels)
    return f" (labels: {', '.join(labels[:8])}{', ...' if len(labels) > 8 else ''})"


def _read_keys(cell: Cell, at: Mapping[str, str]) -> list[tuple]:
    """The cells a read can mean at `at`: one, or every label of a dim taken from a pointer's value."""
    try:
        return [(cell.item.name, tuple(full[d] for d in cell.item.dims)) for full in cell.expand(at)]
    except OutOfRange:
        return []


def _read_key(cell: Cell, at: Mapping[str, str]) -> tuple | None:
    try:
        full = cell.resolve(at)
    except OutOfRange:
        return None
    return cell.item.name, tuple(full[d] for d in cell.item.dims)


def _shape(cell: Cell) -> tuple:
    """A cell relative to the labels it is read at: its item, fixed coords and shifts."""
    return cell.item.name, tuple(cell.coords.items()), tuple(cell.shifts.items())


def _is_formula(value: object) -> bool:
    return isinstance(value, FormulaBase)


class Transaction:
    """Changes to a model that commit together; see Model.transaction()."""

    def __init__(self, model: Model):
        self._model = model
        self._saved = (dict(model.dimensions), dict(model.items), dict(model.checks), dict(model._entries))
        self._sizes = _open_sizes(model.dimensions)  # an open dimension grows in place
        self._mark = None if model._journal is None else len(model._journal)  # ops recorded before it
        self._pending: list[tuple[str, list[tuple[str, ...]] | None]] = []
        self._dirty: dict[tuple[str, tuple[str, ...]], None] = {}  # calculated cells a change reached, in order
        self.open = True

    def commit(self) -> None:
        """Run the deferred checks; on a failure, roll back and raise. Then recalculate the cells the changes
        reached that had been calculated, each once (what they read first); the others wait to be read."""
        self._require_open()
        model, pending, self._pending = self._model, self._pending, []
        model._tx = None  # checks below run as they would outside a transaction
        try:
            for name, starts in pending:
                if name == _EVERYTHING:
                    model._recheck_all(starts)  # type: ignore[arg-type]  # starts: why
                elif name in model.items:
                    model._check_cycles_now_or_at_commit(name, starts)
        except BaseException:
            self._restore()
            raise
        self.open = False
        dirty, self._dirty = list(self._dirty), {}
        for key in dirty:
            model._recalculate(key)

    def rollback(self) -> None:
        """Undo every change made since the transaction began."""
        self._require_open()
        self._restore()

    def _restore(self) -> None:
        m = self._model
        m.dimensions, m.items, m.checks, m._entries = (dict(x) for x in self._saved)
        _truncate(m.dimensions, self._sizes)
        if self._mark is not None and m._journal is not None:
            del m._journal[self._mark:]  # its ops never happened
        m._tx = None
        m._changed()
        self.open = False

    def _require_open(self) -> None:
        if not self.open:
            raise DefinitionError("this transaction is already committed or rolled back")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.open:
            return
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()


def _open_sizes(dimensions: Mapping[str, Dimension]) -> dict[str, tuple[Dimension, int]]:
    """Each open dimension with how many labels it has: what `_truncate` puts back, as it grows in place."""
    return {name: (dim, len(dim.index)) for name, dim in dimensions.items() if dim.open}


def _truncate(dimensions: dict[str, Dimension], sizes: Mapping[str, tuple[Dimension, int]]) -> None:
    """Put the open dimensions back as `_open_sizes` found them, without the labels added since."""
    for name, (dim, size) in sizes.items():
        dimensions[name] = dim
        dim._truncate(size)


def _dumps(data: Any, indent: str = "") -> str:
    """JSON with each short value on one line, so a definition file reads like a listing."""
    flat = json.dumps(data, ensure_ascii=False)
    if len(flat) + len(indent) <= 100 or not isinstance(data, (dict, list)) or not data:
        return flat
    inner = indent + "  "
    if isinstance(data, dict):
        rows = [f"{inner}{json.dumps(k, ensure_ascii=False)}: {_dumps(v, inner)}" for k, v in data.items()]
        return "{\n" + ",\n".join(rows) + f"\n{indent}}}"
    return "[\n" + ",\n".join(f"{inner}{_dumps(v, inner)}" for v in data) + f"\n{indent}]"


def _entry_tuple(dim: Dimension, label: str) -> tuple[Any, ...]:
    """A label as a coord entry: (code, description, attrs), as add_dimension takes it."""
    return (label, dim.descriptions.get(label), dict(dim.label_attrs.get(label, {})))


def _entry_data(dim: Dimension, label: str) -> str | list[Any]:
    description, attrs = dim.descriptions.get(label), dim.label_attrs.get(label)
    if attrs:
        return [label, description, attrs]
    return [label, description] if description is not None else label


def _dimension_from_data(d: Mapping[str, Any]) -> Any:
    """A saved dimension's coords: a time spine, a Hierarchy or a list of entries."""
    entries = [e if isinstance(e, str) else tuple(e) for e in d["coords"]]
    if "time" in d:
        spine = PeriodRange.from_data(d["time"], len(entries))
        if list(spine.labels) != entries:
            raise DefinitionError(f"dimension {d['name']!r}: its coords don't match its time spine {d['time']}")
        return spine
    return Hierarchy(entries) if d.get("hierarchy") else entries


def _dimension_kind(d: Mapping[str, Any]) -> dict[str, Any]:
    """A saved dimension's `open` and `dtype`, as add_dimension takes them."""
    return {"open": d.get("open", False), "dtype": d.get("dtype")}


def _value_data(e: Entry) -> dict[str, Any]:
    """An entered value as plain data: the value (or a cell formula's lambda), and source."""
    data: dict[str, Any] = (e.value.to_data() if _is_formula(e.value)
                            else {"value": None if e.value is NIL else dates.to_json(e.value)})
    data["source"] = e.source
    return data


def _value_from_data(data: Mapping[str, Any], formulas: str = "on", where: str = "formula") -> Any:
    if "formula" in data:
        return _formula_from_data(data, "formula", where, formulas)
    return NIL if data["value"] is None else data["value"]


def _dimension_data(dim: Dimension) -> dict[str, Any]:
    data: dict[str, Any] = {"name": dim.name}
    if dim.description is not None:
        data["description"] = dim.description
    if dim.attrs:
        data["attrs"] = dim.attrs
    if dim.hierarchy is not None:
        data["hierarchy"] = True
    if dim.time is not None:
        data["time"] = dim.time.to_data()
    if dim.open:
        data["open"] = True
    if dim.dtype is not None:
        data["dtype"] = dim.dtype
    data["coords"] = [_entry_data(dim, c) for c in dim.coords]
    return data


def _item_data(item: Item, model: Model) -> dict[str, Any]:
    data: dict[str, Any] = {"name": item.name, "dims": list(item.dims), "dtype": item.dtype.__name__}
    if item.ref is not None:
        data["ref"] = item.ref
    if item.description is not None:
        data["description"] = item.description
    if item.attrs:
        data["attrs"] = item.attrs
    if item.aliases:
        data["aliases"] = dict(item.aliases)
    if item.formula is not None:
        data |= item.formula.to_data()
    return data


def _formula_from_data(data: Mapping[str, Any], key: str, where: str, formulas: str = "on") -> FormulaBase:
    """A saved formula: "lambda x: ..." with its "env", or an older file's expression text or
    {"python": source, "env": {...}}."""
    saved = data[key]
    if formulas == "off":
        return Uncompiled({key: saved} | ({"env": data["env"]} if "env" in data else {}))
    if isinstance(saved, dict):
        if not isinstance(saved.get("python"), str):
            raise DefinitionError(f"{where}: can't read saved formula {saved!r}")
        return Formula(saved["python"], env_from_data(saved.get("env", {}), where), where)
    return Formula(from_text(saved, where), env_from_data(data.get("env", {}), where), where)


def _no_allow_code(allow_code: bool | None) -> None:
    if allow_code is not None:
        warnings.warn("allow_code is ignored: formulas are checked and compiled safely, and never need it",
                      DeprecationWarning, stacklevel=3)


def _spec_data(spec: Any) -> Any:
    return "ANY" if spec is ANY else {"filter_by_attrs": spec.attrs}


def _spec_from_data(spec: Any) -> Any:
    if spec == "ANY":
        return ANY
    if isinstance(spec, dict) and set(spec) == {"filter_by_attrs"}:
        return AttrFilter(spec["filter_by_attrs"])
    return tuple(spec)


def _check_data(check: Check, model: Model) -> dict[str, Any]:
    data: dict[str, Any] = {"id": check.id}
    if check.description:
        data["description"] = check.description
    if check.severity != "error":
        data["severity"] = check.severity
    data["coords"] = {d: _spec_data(check.dynamic[d]) if d in check.dynamic else list(labels)
                      for d, labels in check.coords.items()}
    saved = check.expect.to_data()
    if "formula" in saved:
        saved["expect"] = saved.pop("formula")
    return data | saved


def _aliases(name: str, aliases: Any) -> dict[str, str]:
    """add_item's aliases checked: {signature name: item name}."""
    if aliases is None:
        return {}
    if not isinstance(aliases, Mapping):
        raise DefinitionError(f"item {name!r}: aliases must be a dict of a name its formulas use to an item name, "
                              f"e.g. {{'sales': 'net_sales'}}; got {aliases!r}")
    for alias, target in aliases.items():
        if not isinstance(alias, str) or not alias.isidentifier() or keyword.iskeyword(alias) or alias.startswith("_"):
            raise DefinitionError(f"item {name!r}: alias {alias!r} must be a Python identifier, e.g. {_identifier(alias)!r}")
        if alias in ("coords", "x") or alias in BUILTINS:
            raise DefinitionError(f"item {name!r}: alias {alias!r} is a name formulas already use; pick another")
        if not isinstance(target, str):
            raise DefinitionError(f"item {name!r}: alias {alias!r} must name an item, got {target!r}")
    return dict(aliases)


def _identifier(name: object) -> str:
    text = re.sub(r"\W+", "_", str(name)).strip("_") or "item"
    if not text.isidentifier():  # starts with a digit
        text = f"item_{text}"
    return f"{text}_" if keyword.iskeyword(text) or text == "abs" else text


def _kv(attrs: Mapping[str, Any]) -> str:
    return " ".join(f"{k}={v}" for k, v in attrs.items())


def _source_text(source: Mapping[str, Any]) -> str:
    """A source as one line: its document and section, and page, else whatever keys it has."""
    parts = [str(source[k]) for k in ("document", "section") if source.get(k)]
    if source.get("page"):
        parts.append(f"p. {source['page']}")
    return ", ".join(parts) or _kv(source)


def _fmt(coords: Mapping[str, str]) -> str:
    return "[" + ", ".join(f"{d}={v}" for d, v in coords.items()) + "]"
