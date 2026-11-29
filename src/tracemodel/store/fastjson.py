"""JSON for the store's hot paths: orjson when it is installed (also built into Pyodide), else the standard library writing the same text.

The text is the same either way (compact, UTF-8 as it is, no spaces), because a cell's key is its labels written as JSON and is stored: a
store written with one must read with the other. `dumps` gives text (what SQLite's JSON functions take), not bytes. orjson writes a NaN or
an infinity as null where the standard library writes NaN, and refuses an integer over 64 bits (then the standard library writes it); a
value read from a JSON file has neither a NaN nor an infinity.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterable, Iterator
from typing import Any

try:
    import orjson
except ImportError:   # the standard library does the same, more slowly
    orjson = None

__all__ = ["batches", "dumps", "dumps_or_none", "loads"]


def _dumps_std(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


if orjson is None:
    dumps = _dumps_std
    loads = json.loads
else:
    def dumps(obj: Any) -> str:
        try:
            return orjson.dumps(obj).decode()
        except TypeError:   # an integer over 64 bits, or a key that is not text
            return _dumps_std(obj)

    def loads(text: str | bytes) -> Any:
        try:
            return orjson.loads(text)
        except orjson.JSONDecodeError:
            return json.loads(text)


def dumps_or_none(v: Any) -> str | None:
    """A value as stored: JSON text, or None (SQL NULL) for nil."""
    return None if v is None else dumps(v)


def batches(rows: Iterable[Any], n: int) -> Iterator[list[Any]]:
    """The rows, `n` at a time."""
    it = iter(rows)
    while batch := list(itertools.islice(it, n)):
        yield batch
