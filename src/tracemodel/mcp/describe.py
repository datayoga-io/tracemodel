"""`describe`: a model in as few tokens as it takes to know what to ask next.

No scope gives an outline (counts and one line per object, lists cut with a note on how to see
the rest). A ref gives one object as the op that would make it, ready to copy and edit for
`apply`. `ops` gives the shape of every op kind, each from a real recorded op, so it can't drift
from the library.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import cache
from typing import Any

from .. import ops as tm_ops
from ..errors import DefinitionError
from ..model import Model, _check_data, _dimension_data, _item_data, _value_data

CAP = 40  # lines per list
COORDS_SHOWN = 6
SCOPES = "ops, dimensions, items, checks, dimension:NAME, item:NAME, check:ID, value:ITEM[dim=label,...]"
_VALUE = re.compile(r"^value:([^\[\]]+)\[(.*)\]$")


def describe(model: Model, scope: str | None = None, depth: int = 1, offset: int = 0, values: int | None = None) -> str:
    if not isinstance(depth, int) or not 0 <= depth <= 2:
        raise DefinitionError(f"describe: depth is 0, 1 or 2, got {depth!r}")
    if not isinstance(offset, int) or offset < 0:
        raise DefinitionError(f"describe: offset is 0 or more, got {offset!r}")
    if scope is None:
        return _outline(model, depth, values)
    if scope == "ops":
        return op_shapes()
    if scope in ("dimensions", "items", "checks"):
        return "\n".join(_section(model, scope, depth, offset))
    return _object(model, scope)


# -- the outline -------------------------------------------------------------------------------
def _outline(model: Model, depth: int, values: int | None = None) -> str:
    head = (f"model: {len(model.dimensions)} dimensions, {len(model.items)} items, {len(model.checks)} checks, "
            f"{len(model._entries) if values is None else values} values")
    if depth == 0:
        return "\n".join([
            head,
            "dimensions: " + " ".join(f"{d.name}({len(d.coords)})" for d in model.dimensions.values()),
            "items: " + " ".join(model.items),
            "checks: " + " ".join(model.checks),
        ])
    lines = [head]
    for kind in ("dimensions", "items", "checks"):
        lines.append(kind)
        lines += _section(model, kind, depth, 0, indent="  ")
    return "\n".join(lines)


def _section(model: Model, kind: str, depth: int, offset: int, indent: str = "") -> list[str]:
    if kind == "dimensions":
        rows = [_dimension_line(d, depth) for d in model.dimensions.values()]
    elif kind == "items":
        rows = [_item_line(i, depth) for i in model.items.values()]
    else:
        rows = [_check_line(c) for c in model.checks.values()]
    return [indent + r for r in _cut(rows, offset, kind)] or [indent + "(none)"]


def _cut(rows: list[str], offset: int, kind: str) -> list[str]:
    shown = rows[offset:offset + CAP]
    if offset + CAP < len(rows):
        shown.append(f"... {len(rows) - offset - CAP} more: describe(scope='{kind}', offset={offset + CAP})")
    return shown


def _text(s: str | None, n: int = 60) -> str:
    s = " ".join((s or "").split())
    return f'"{s[:n]}{"…" if len(s) > n else ""}"' if s else ""


def _attrs(attrs: dict[str, Any]) -> str:
    return " ".join(f"{k}={str(v)[:30]}" for k, v in attrs.items())


def _join(*parts: str) -> str:
    return " ".join(p for p in parts if p)


def _dimension_line(dim: Any, depth: int) -> str:
    shown = dim.coords if depth == 2 else dim.coords[:COORDS_SHOWN]
    if depth == 2:
        coords = " ".join(f"{c}{_text(dim.descriptions.get(c), 40)}" for c in shown)
    else:
        coords = " ".join(shown)
    if len(shown) < len(dim.coords):
        coords += f" … +{len(dim.coords) - len(shown)}"
    kind = ""
    if dim.hierarchy is not None:
        kind = ", hierarchy"
    elif dim.time is not None:
        kind = ", time"
    return _join(f"{dim.name} ({len(dim.coords)}{kind})", _text(dim.description), _attrs(dim.attrs)) + f": {coords}"


def _item_line(item: Any, depth: int) -> str:
    what = f"ref {item.ref}" if item.ref else item.dtype.__name__
    calc = ""
    if item.formula is not None:
        calc = "= " + str(item.formula.to_data().get("formula", "calc")) if depth == 2 else "= calc"
    return _join(item.name, f"({', '.join(item.dims)})", what, calc, _text(item.description), _attrs(item.attrs))


def _check_line(check: Any) -> str:
    return _join(check.id, "warning" if check.severity != "error" else "", _text(check.description),
                 "over " + ",".join(check.coords) if check.coords else "")


# -- one object, as the op that makes it -------------------------------------------------------
def _object(model: Model, scope: str) -> str:
    kind, _, name = scope.partition(":")
    if kind == "dimension":
        data = need(model.dimensions, name, "dimension")
        return _op("dimension.add", name, _dimension_data(data))
    if kind == "item":
        return _op("item.add", name, _item_data(need(model.items, name, "item"), model))
    if kind == "check":
        return _op("check.set", name, _check_data(need(model.checks, name, "check"), model))
    if match := _VALUE.match(scope):
        item, coords = match[1], dict(p.strip().partition("=")[::2] for p in match[2].split(",") if p.strip())
        entry = model.entry(item, **coords)
        if not hasattr(entry, "source"):
            raise DefinitionError(f"{scope!r} names more than one cell; name every dimension of {item!r}: "
                                  f"{', '.join(model.item(item).dims)}")
        return _op("value.set", {"item": item, "coords": coords}, _value_data(entry))
    raise DefinitionError(f"describe: unknown scope {scope!r}; use {SCOPES}")


def need(table: dict[str, Any], name: str, what: str) -> Any:
    if name not in table:
        raise DefinitionError(f"no {what} {name!r}; the {what}s are: {', '.join(list(table)[:CAP])}")
    return table[name]


def _op(kind: str, key: Any, new: Any) -> str:
    return _json({"kind": kind, "key": key, "new": new})


def _json(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)


# -- the shape of every op ---------------------------------------------------------------------
@cache
def op_shapes() -> str:
    """One real example of each op kind, as `apply` takes it. The server fills in `old`."""
    seen: dict[str, tm_ops.Op] = {}
    recorded = list(_recorded())
    for op in recorded:
        seen.setdefault(op.kind, op)
    missing = set(tm_ops.KINDS) - set(seen)
    if missing:  # a new op kind the examples don't make yet
        raise RuntimeError(f"describe('ops') has no example for {sorted(missing)}")
    lines = ["apply takes a list of ops, each {kind, key, new}. The server fills in the old state. One example each:"]
    for kind in tm_ops.KINDS:
        op = seen[kind]
        lines.append(_json({"kind": op.kind, "key": op.key} | ({"new": op.new} if op.new is not None else {})))
    calculated = next(op for op in recorded if op.kind == "item.add" and "formula" in op.new)
    lines.append("A calculated item has a formula: " + _json({"kind": calculated.kind, "key": calculated.key,
                                                             "new": calculated.new}))
    return "\n".join(lines)


def _recorded() -> Iterable[tm_ops.Op]:
    m = Model()
    with m.recording() as rec:
        m.add_dimension("period", ["P1", "P2"], "Reporting period")
        m.update_dimension("period", description="Period")
        m.add_coords("period", ["P3"])
        m.add_item("revenue", ("period",), float, description="Net revenue")
        m.add_item("cost", ("period",), float, formula=lambda revenue: revenue * 0.6)
        m.update_item("revenue", description="Revenue")
        m.add_check("REV-POSITIVE", coords={"period": ["P1"]}, expect=lambda revenue: revenue > 0)
        m.set_value("revenue", {"period": "P1"}, 100, {"document": "Annual report", "page": 4})
        m.clear_value("revenue", {"period": "P1"})
        m.remove_check("REV-POSITIVE")
        m.remove_coords("period", ["P3"])
        m.remove_item("cost")
        m.remove_item("revenue")
        m.remove_dimension("period")
    return rec
