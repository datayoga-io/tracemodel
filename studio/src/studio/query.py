"""The Query tab's engine: a pivot of some measures (items) over some dimensions, with filters, and the saved ones.

A query is plain data, the same shape the page builds by dragging:

    {"measures": ["sales", "cost"],        items to show, one column (per column-dimension member) for each
     "rows": ["company"],                  dimensions down the left
     "columns": ["period"],                dimensions across the top, over the measures
     "where": {"ccy": ["ILS", "USD"]},     keep the cells whose dimension has one of these labels
     "how": "sum"}                         what to do when several cells land in one place: sum, count, min, max or avg

A dimension that is not one of an item's own is blank for that item's cells (its cells all land in one place), and a filter on a
dimension an item lacks does not apply to that item. Nothing here is text sent to a database: the dimensions and items are
checked against the model's definition, and the store is asked through its own calls.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import tracemodel as tm

HOWS = ("sum", "count", "min", "max", "avg")
MAX_SCAN = 200_000   # cells read for one query, over all its measures
MAX_ROWS = 5_000
MAX_COLUMNS = 200
MAX_NAME = 120


class Spec:
    """A query, checked against a model's definition."""

    def __init__(self, data: Any, items: dict[str, Any], dimensions: dict[str, Any]):
        if not isinstance(data, dict):
            raise tm.TraceModelError("a query is an object")
        self.measures = _names(data.get("measures"), "measures", items, "item")
        self.rows = _names(data.get("rows"), "rows", dimensions, "dimension")
        self.columns = _names(data.get("columns"), "columns", dimensions, "dimension")
        both = set(self.rows) & set(self.columns)
        if both:
            raise tm.TraceModelError(f"{', '.join(sorted(both))} is in both rows and columns")
        where = data.get("where") or {}
        if not isinstance(where, dict):
            raise tm.TraceModelError("where is an object: dimension to labels")
        self.where: dict[str, list[str]] = {}
        for dim, labels in where.items():
            if dim not in dimensions:
                raise tm.TraceModelError(f"no dimension {dim!r} to filter")
            if not isinstance(labels, list):
                raise tm.TraceModelError(f"the filter on {dim} is a list of labels")
            self.where[dim] = [str(x) for x in labels]
        self.how = data.get("how") or "sum"
        if self.how not in HOWS:
            raise tm.TraceModelError(f"how is one of {', '.join(HOWS)}, not {self.how!r}")

    def to_data(self) -> dict[str, Any]:
        return {"measures": self.measures, "rows": self.rows, "columns": self.columns, "where": self.where, "how": self.how}


def _names(value: Any, what: str, known: dict[str, Any], kind: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise tm.TraceModelError(f"{what} is a list of names")
    seen: list[str] = []
    for x in value:
        if x not in known:
            raise tm.TraceModelError(f"no {kind} {x!r}")
        if x not in seen:
            seen.append(x)
    return seen


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def run(studio: Any, data: Any) -> dict[str, Any]:
    """Answer a query. `studio.scan(item, where, limit)` yields an item's (coords, value) cells."""
    started = time.perf_counter()
    with studio.lock:
        model = studio.repo.model
        spec = Spec(data, model.items, model.dimensions)
        dims_of = {m: list(model.items[m].dims) for m in spec.measures}
        order = {d: {str(c): i for i, c in enumerate(model.dimensions[d].coords)} for d in spec.rows + spec.columns}
    acc: dict[tuple, list[float]] = {}   # (row key, column key, measure) -> [sum, count, min, max]
    notes: list[str] = []
    scanned, truncated = 0, False
    for m in spec.measures:
        mine = {d: labels for d, labels in spec.where.items() if d in dims_of[m]}   # a filter on a dimension the item lacks does not apply
        text = False
        for coords, v in studio.scan(m, mine, MAX_SCAN - scanned + 1):
            if scanned >= MAX_SCAN:   # one more cell than the cap was asked for, to know there is more
                truncated = True
                break
            scanned += 1
            if not _number(v):
                if spec.how != "count":
                    text = True
                    continue
                v = 0
            rk = tuple(str(coords.get(d, "")) for d in spec.rows)
            ck = tuple(str(coords.get(d, "")) for d in spec.columns)
            a = acc.setdefault((rk, ck, m), [0.0, 0, v, v])
            a[0] += v
            a[1] += 1
            a[2] = min(a[2], v)
            a[3] = max(a[3], v)
        if text:
            notes.append(f"{m}: text values are left out of a {spec.how} (use count)")
        if truncated:
            notes.append(f"stopped after {MAX_SCAN:,} cells: narrow the filters")
            break
    for d in spec.rows + spec.columns:
        absent = [m for m in spec.measures if d not in dims_of[m]]
        if absent and len(absent) == len(spec.measures):
            notes.append(f"{d} is not a dimension of any of the measures, so it is blank")

    def sort_key(dims: list[str], key: tuple[str, ...]) -> tuple:
        return tuple((label == "", order[d].get(label, len(order[d])), label) for d, label in zip(dims, key, strict=True))

    col_keys = sorted({ck for _, ck, _ in acc}, key=lambda k: sort_key(spec.columns, k))
    seen = {(ck, m) for _, ck, m in acc}
    columns = [(ck, m) for ck in col_keys for m in spec.measures if (ck, m) in seen]
    if len(columns) > MAX_COLUMNS:
        columns, truncated = columns[:MAX_COLUMNS], True
        notes.append(f"showing the first {MAX_COLUMNS} columns")
    row_keys = sorted({rk for rk, _, _ in acc}, key=lambda k: sort_key(spec.rows, k))
    if len(row_keys) > MAX_ROWS:
        row_keys, truncated = row_keys[:MAX_ROWS], True
        notes.append(f"showing the first {MAX_ROWS:,} rows")

    def value(a: list[float]) -> float:
        return {"sum": a[0], "count": a[1], "min": a[2], "max": a[3], "avg": a[0] / a[1] if a[1] else 0}[spec.how]

    data_rows = [{"key": list(rk), "values": [value(acc[(rk, ck, m)]) if (rk, ck, m) in acc else None for ck, m in columns]} for rk in row_keys]
    return {"query": spec.to_data(), "rows": spec.rows, "columns": [{"header": [*ck, m]} for ck, m in columns], "data": data_rows,
            "scanned": scanned, "truncated": truncated, "notes": notes, "ms": round((time.perf_counter() - started) * 1000, 1)}


# == saved queries: the studio's own file, never the model's ==
class Settings:
    """A JSON file that keeps a studio's saved queries (its views of this kind). `model` names the model's part of a file that serves
    several (a store); without it the queries are the file's own (a repo's `studio.json`). Other keys of the file are left alone."""

    def __init__(self, path: str | Path, model: str | None = None):
        self.path, self.model = Path(path), model

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text()) if self.path.exists() else {}
        except json.JSONDecodeError as e:
            raise ValueError(f"{self.path} is not valid JSON: {e}") from None
        if not isinstance(data, dict):
            raise ValueError(f"{self.path} should hold a JSON object")  # noqa: TRY004
        return data

    def _node(self, data: dict[str, Any]) -> dict[str, Any]:
        if self.model is None:
            return data
        models = data.setdefault("models", {})
        return models.setdefault(self.model, {})

    def load(self) -> list[dict[str, Any]]:
        queries = self._node(self._read()).get("queries", [])
        return [q for q in queries if isinstance(q, dict) and {"id", "title", "query"} <= q.keys()]

    def save(self, queries: list[dict[str, Any]]) -> None:
        data = self._read()
        self._node(data)["queries"] = queries
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1, ensure_ascii=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def new_id() -> str:
    return secrets.token_hex(4)


def clean_title(title: Any) -> str:
    t = " ".join(str(title or "").split())
    if not t:
        raise tm.TraceModelError("a saved view needs a name")
    if len(t) > MAX_NAME:
        raise tm.TraceModelError(f"a view's name is at most {MAX_NAME} characters")
    return t


def cells_of(rows: Iterable[tuple[dict[str, str], Any]]) -> Iterator[tuple[dict[str, str], Any]]:
    """Cells with a value: a blank, a nil or an error has none."""
    for coords, v in rows:
        if v is not None:
            yield coords, v
