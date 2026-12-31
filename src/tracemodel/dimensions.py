"""Dimensions: a named, ordered set of coord labels, flat or a path hierarchy."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from types import MappingProxyType
from typing import Any, Self

from .errors import DefinitionError, InvalidValue, UnknownCoord
from .periods import Period, PeriodRange

ROOT = "/"
DTYPES = ("date",)  # what a dimension's labels can be typed as; None is plain text
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

# A coord entry: "code", ("code", "description") or ("code", "description", {attrs}).
Entry = str | tuple[str, str] | tuple[str, str | None, Mapping[str, Any]]


class Label(str):
    """A label of a dimension: a str that also knows its description and attrs.

    It is its code as far as anything else can tell: it compares, hashes, sorts, prints and
    formats as that text, so it goes wherever a label string is taken, and a plain string
    finds it in a dict. `dim["PA"]` returns it; `dim.labels` lists them.

        >>> unit = model.dimensions["unit_type"]["Studio"]
        >>> unit.description, unit.attrs["beds"], unit.dimension
        ("Studio apartment", 0, "unit_type")
    """

    def __new__(cls, code: str, dimension: str | None = None, description: str | None = None,
                attrs: Mapping[str, Any] | None = None) -> Self:
        self = super().__new__(cls, code)
        self.dimension = dimension  # the name of the dimension it belongs to
        self._description = description
        self._attrs = dict(attrs or {})
        return self

    @property
    def description(self) -> str:
        """Its description; the code itself when it has none (a hierarchy: the last path segment)."""
        return self._description if self._description is not None else str(self)

    @property
    def attrs(self) -> Mapping[str, Any]:
        """Its attrs, e.g. {"end": "2025-09-27"}; empty when it has none. Read-only: change them with
        add_coords."""
        return MappingProxyType(self._attrs)


class _Labels:
    """Ordered labels with an optional description and attrs each."""

    def __init__(self, entries: Iterable[Entry]):
        labels: list[str] = []
        self.descriptions: dict[str, str] = {}
        self.label_attrs: dict[str, dict[str, Any]] = {}
        for entry in entries:
            label, description, attrs = _parse_entry(entry)
            labels.append(label)
            if description is not None:
                self.descriptions[label] = description
            if attrs:
                self.label_attrs[label] = attrs
        self.labels: tuple[str, ...] = tuple(labels)


def _parse_entry(entry: Entry) -> tuple[str, str | None, dict[str, Any]]:
    if isinstance(entry, str):
        return entry, None, {}
    if isinstance(entry, tuple) and len(entry) in (2, 3):
        code, description, attrs = (*entry, {}) if len(entry) == 2 else entry
        if (isinstance(code, str) and isinstance(description, (str, type(None)))
                and isinstance(attrs, Mapping)):
            return code, description, dict(attrs)
    raise DefinitionError(
        f"coord entry {entry!r} must be a string \"code\", a tuple (code, description) "
        "or a tuple (code, description, {attrs})"
    )


class Hierarchy:
    """Coord labels written as paths: "/", "/products", "/products/iphone".

    Each entry is a path, a tuple (path, description) or a tuple
    (path, description, {attrs}).

    A path's parent is the path with its last segment removed. Every parent must
    be declared too, except the implicit root "/" (so "/rnd" and "/gna" can stand
    alone without declaring "/").
    """

    def __init__(self, entries: Iterable[Entry]):
        parsed = _Labels(entries)
        self.paths: tuple[str, ...] = parsed.labels
        self.descriptions, self.label_attrs = parsed.descriptions, parsed.label_attrs
        seen: set[str] = set()
        for path in self.paths:
            _validate_path(path)
            if path in seen:
                raise DefinitionError(f"duplicate path {path!r}")
            seen.add(path)
        # Built once, as a Hierarchy is never changed: a rollup asks for the children of every parent cell it calculates.
        self._known = frozenset(seen)
        self._kids: dict[str, list[str]] = {}
        for path in self.paths:
            parent = parent_path(path)
            if parent is not None and parent != ROOT and parent not in seen:
                raise DefinitionError(
                    f"path {path!r} needs its parent {parent!r} to be declared"
                )
            if parent is not None:
                self._kids.setdefault(parent, []).append(path)

    def parent(self, path: str) -> str | None:
        """The declared parent of `path`, or None for a top-level path."""
        self._require(path)
        parent = parent_path(path)
        return parent if parent in self._known else None

    def children(self, path: str) -> list[str]:
        """Declared paths whose parent is `path`, in declaration order."""
        if path != ROOT:
            self._require(path)
        return list(self._kids.get(path, ()))

    def description(self, path: str) -> str:
        """The entry's description, or its last path segment when it has none."""
        self._require(path)
        if path in self.descriptions:
            return self.descriptions[path]
        return path if path == ROOT else path.rsplit("/", 1)[-1]

    def _require(self, path: str) -> None:
        if path not in self._known:
            raise UnknownCoord(f"{path!r} is not a declared path")

    def __repr__(self) -> str:
        return f"Hierarchy({list(self.paths)!r})"


def parent_path(path: str) -> str | None:
    if path == ROOT:
        return None
    head = path.rsplit("/", 1)[0]
    return head or ROOT


def _validate_path(path: str) -> None:
    if not isinstance(path, str) or not path.startswith("/"):
        raise DefinitionError(f"path {path!r} must be a string starting with '/'")
    if path != ROOT and (path.endswith("/") or "//" in path):
        raise DefinitionError(f"path {path!r} has an empty segment")


_UNIT = {"M": "month", "Q": "quarter", "Y": "year"}


def _is_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def date_label(value: Any, where: str) -> str:
    """A date dimension's label for `value`: "YYYY-MM-DD", from a date, a datetime (its date) or that text."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise InvalidValue(f"{where}: {value!r} is not a date; enter a datetime.date or 'YYYY-MM-DD', e.g. '2026-03-14'")


class Dimension:
    """A named dimension with ordered coord labels and an optional hierarchy.

    `coords` is a Hierarchy, a time spine (tm.period_range: its labels know their dates), or a
    list of entries: "code", ("code", "description") or ("code", "description", {attrs}).

    An `open` dimension is a list that may start empty: `set_value` adds a label it has not seen.
    `dtype="date"` makes the labels dates, kept as "YYYY-MM-DD" text.

    An `unbounded` dimension (freq="D": days) has no list: every date is a label, so a schedule never runs off the end of one.
    The labels it lists (`coords`) are the dates a value was entered at, as an open dimension's are.
    """

    def __init__(self, name: str, coords: Iterable[Entry] | Hierarchy | PeriodRange = (), description: str | None = None,
                 attrs: Mapping[str, Any] | None = None, open: bool = False, dtype: str | None = None,
                 unbounded: bool = False, freq: str | None = None):
        if dtype is date:
            dtype = "date"
        if dtype is not None and dtype not in DTYPES:
            raise DefinitionError(f"dimension {name!r}: dtype must be one of {', '.join(map(repr, DTYPES))} or None, got {dtype!r}")
        if not isinstance(open, bool):
            raise DefinitionError(f"dimension {name!r}: open must be True or False")
        if not isinstance(unbounded, bool):
            raise DefinitionError(f"dimension {name!r}: unbounded must be True or False")
        if freq is not None and not unbounded:
            raise DefinitionError(f"dimension {name!r}: freq names the resolution of an unbounded dimension, "
                                  f"add_dimension({name!r}, freq={freq!r}, unbounded=True); a closed time spine is "
                                  "tm.period_range(...)")
        if unbounded:
            if not isinstance(freq, str):
                raise DefinitionError(f"dimension {name!r}: an unbounded dimension needs its resolution: "
                                      f"add_dimension({name!r}, freq=\"D\", unbounded=True)")
            if freq.upper() == "D":
                freq, dtype = "D", "date"
            else:
                try:
                    period = Period("2026-03-14", freq)
                except DefinitionError:
                    raise DefinitionError(f"dimension {name!r}: freq {freq!r}: an unbounded dimension takes \"D\" (days), "
                                          "\"M\", \"Q\" or \"Y\" (months, quarters, years), a fiscal \"Q-SEP\" or \"Y-SEP\", "
                                          "and a 52/53-week \"Q-SEP-SAT-LAST\" or \"Y-SEP-SAT-LAST\"") from None
                if dtype is not None:
                    raise DefinitionError(f"dimension {name!r}: freq={freq!r} gives period labels such as "
                                          f"{period.label!r}, not dtype={dtype!r}")
                freq = period.freq  # as the period writes it: "Q-SEP", "Y", "Y-SEP-SAT-LAST"
            if not isinstance(coords, (list, tuple)) or coords:
                raise DefinitionError(f"dimension {name!r}: an unbounded dimension has no list of labels, every "
                                      f"{'date' if freq == 'D' else 'period'} is one; "
                                      f"add_dimension({name!r}, freq={freq!r}, unbounded=True)")
            open = True  # the dates a value is entered at are kept, as an open dimension keeps its labels
        if (open or dtype) and isinstance(coords, (Hierarchy, PeriodRange)):
            kind = "a hierarchy" if isinstance(coords, Hierarchy) else "a time spine"
            raise DefinitionError(f"dimension {name!r}: {kind} can't be open or typed as date; "
                                  "only a list of labels can")
        if description is not None and not isinstance(description, str):
            raise DefinitionError(f"dimension {name!r}: description must be a string")
        if attrs is not None and not isinstance(attrs, Mapping):
            raise DefinitionError(f"dimension {name!r}: attrs must be a dict")
        self.name = name
        self.open = open  # set_value adds a label it has not seen
        self.unbounded = unbounded  # any date is a label; `coords` are only those entered
        self.freq = freq  # an unbounded dimension's resolution: "D" (a label a day), "M", "Q-SEP", "Y" ...
        self.dtype = dtype  # "date": labels are dates, written "YYYY-MM-DD"; None: plain text
        if dtype == "date" and not isinstance(coords, str):
            coords = [self.entry(e) for e in coords]
        self.description = description  # what people call it ("Unit type" for unit_type); the name stays what formulas use
        # free-form facts about the dimension itself: "note" for prose, anything else for values a reader or
        # an agent can use. (A label's own are `dim[label].attrs`.)
        self.attrs: dict[str, Any] = dict(attrs or {})
        self.time: PeriodRange | None = coords if isinstance(coords, PeriodRange) else None
        if isinstance(coords, Hierarchy):
            self.hierarchy: Hierarchy | None = coords
            codes = coords.paths
            self.descriptions, self.label_attrs = coords.descriptions, coords.label_attrs
        else:
            if isinstance(coords, str):
                raise DefinitionError(f"dimension {name!r}: coords must be a list, got the string {coords!r}")
            self.hierarchy = None
            parsed = _Labels(coords)
            codes = parsed.labels
            self.descriptions, self.label_attrs = parsed.descriptions, parsed.label_attrs
            if len(set(codes)) != len(codes):
                raise DefinitionError(f"dimension {name!r} has duplicate coords")
        if not codes and not open:
            raise DefinitionError(f"dimension {name!r} has no coords; declare it open=True to take labels from set_value")
        for c in codes:
            if not isinstance(c, str):
                raise DefinitionError(f"dimension {name!r}: coord {c!r} must be a string")
        self.index: dict[str, int] = {c: i for i, c in enumerate(codes)}  # label -> position
        # Lists an open dimension appends to in place (`_append`); `coords` and `labels` read them as tuples.
        self._codes: list[str] = list(codes)
        self._labels: list[Label] = [Label(c, name, self._described(c), self.label_attrs.get(c)) for c in codes]
        self._coords_tuple: tuple[str, ...] | None = tuple(codes)
        self._labels_tuple: tuple[Label, ...] | None = None

    @property
    def coords(self) -> tuple[str, ...]:
        """The labels, in order, as plain text."""
        if self._coords_tuple is None:
            self._coords_tuple = tuple(self._codes)
        return self._coords_tuple

    @property
    def labels(self) -> tuple[Label, ...]:
        """The same labels as objects, with their description and attrs; `coords` stays plain text."""
        if self._labels_tuple is None:
            self._labels_tuple = tuple(self._labels)
        return self._labels_tuple

    def _append(self, entries: list[tuple[str, str | None, dict[str, Any]]]) -> None:
        """Add new labels at the end, in place, in time that doesn't grow with the labels already there: how an
        open dimension takes the labels set_value brings. `entries` are parsed (code, description, attrs). The
        model takes them back with `_truncate`."""
        codes = [e[0] for e in entries]
        if len(set(codes)) != len(codes) or any(c in self.index for c in codes):
            raise DefinitionError(f"dimension {self.name!r} has duplicate coords")
        for code, description, attrs in entries:
            self.index[code] = len(self._codes)
            self._codes.append(code)
            if description is not None:
                self.descriptions[code] = description
            if attrs:
                self.label_attrs[code] = attrs
            self._labels.append(Label(code, self.name, self._described(code), attrs))
        self._coords_tuple = self._labels_tuple = None

    def _truncate(self, size: int) -> None:
        """Keep only the first `size` labels: undo `_append`."""
        if len(self._codes) <= size:
            return
        for code in self._codes[size:]:
            del self.index[code]
            self.descriptions.pop(code, None)
            self.label_attrs.pop(code, None)
        del self._codes[size:], self._labels[size:]
        self._coords_tuple = self._labels_tuple = None

    def label(self, value: Any) -> str:
        """`value` as this dimension writes a label: a date dimension's as "YYYY-MM-DD"."""
        if self.dtype == "date":
            return date_label(value, f"dimension {self.name!r}")
        return value

    def entry(self, entry: Any) -> Any:
        """A coord entry with its code written as `label` writes it."""
        try:
            if isinstance(entry, tuple) and entry:
                return (self.label(entry[0]), *entry[1:])
            return self.label(entry)
        except InvalidValue as e:
            raise DefinitionError(str(e)) from None

    def _described(self, label: str) -> str:
        if self.hierarchy:
            return self.hierarchy.description(label)
        return self.descriptions.get(label, label)

    def __getitem__(self, label: str) -> Label:
        """The label as an object: `dim["PA"].description`, `dim["PA"].attrs`."""
        self.require(label)
        return self._labels[self.index[label]]

    @property
    def is_time(self) -> bool:
        """Its labels are periods: a time spine, or unbounded months, quarters or years."""
        return self.time is not None or self.is_period

    @property
    def is_period(self) -> bool:
        """Unbounded months, quarters or years (days are dates, not periods)."""
        return self.unbounded and self.freq != "D"

    @property
    def unit(self) -> str:
        """What its labels are called: "dates" for days, "periods" for months, quarters and years."""
        return "dates" if self.freq == "D" else "periods"

    @property
    def example(self) -> str:
        """A valid label of an unbounded dimension, for an error to show."""
        return "2026-03-01" if self.freq == "D" else Period("2026-03-14", self.freq).label

    def shifted(self, label: str, steps: int) -> str:
        """An unbounded dimension's label `steps` places earlier (1 is the previous day, month ...)."""
        if self.freq == "D":
            return (date.fromisoformat(label) - timedelta(days=steps)).isoformat()
        return Period(label, self.freq).shift(-steps).label

    def _valid(self, label: Any) -> bool:
        """A label of an unbounded dimension: a real date for days, else a period written as the period writes it."""
        if not isinstance(label, str):
            return False
        if self.freq == "D":
            return bool(_ISO_DATE.fullmatch(label)) and _is_date(label)
        try:
            return Period(label, self.freq).label == label
        except (DefinitionError, ValueError, TypeError):
            return False

    def period(self, label: str) -> Period:
        """A time dimension's label as a Period, with its dates: start_time, end_time, days."""
        self.require(label)
        if self.is_period:
            return Period(label, self.freq)
        if self.time is None:
            raise DefinitionError(f"dimension {self.name!r} is not a time dimension; make it with tm.period_range(...)")
        return self.time.period(label)

    def require(self, label: str) -> None:
        if self.unbounded:
            if self.freq == "D":
                date_label(label, f"dimension {self.name!r}")
            elif not self._valid(label):
                raise UnknownCoord(f"{label!r} is not a {_UNIT[self.freq[0]]} of {self.name!r}; "
                                   f"e.g. {self.example!r}")
            return
        if label not in self.index:
            raise UnknownCoord(
                f"{label!r} is not a coord of {self.name!r}; "
                f"declared: {', '.join(self.coords)}"
            )

    def __contains__(self, label: object) -> bool:
        if self.unbounded:
            return self._valid(label)
        return label in self.index

    def __repr__(self) -> str:
        kind = "hierarchy" if self.hierarchy else f"time, {self.time.freq}" if self.time else "flat"
        kind += ", date" if self.dtype else ""
        kind += f", unbounded {self.freq}" if self.unbounded else ""
        kind += ", open" if self.open else ""
        return f"<Dimension {self.name} ({kind}): {', '.join(self.coords)}>"
