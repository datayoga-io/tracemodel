"""JSON for the store's hot paths: orjson when it can be imported (a dependency, except in Pyodide, where it is optional and built in), else the standard library writing the same text.

Both write compact JSON (UTF-8 as it is, no spaces), and what they read back is equal. Text of a float is not always the same (they
may print a very small or large one differently), so nothing compares stored value text: only labels, which are always strings, are
looked up by their text. `dumps` gives text (what SQLite's JSON functions take), not bytes. orjson writes a NaN or an infinity as null
where the standard library writes NaN, and refuses an integer over 64 bits (then the standard library writes it); the store refuses a
NaN or an infinity before it gets here.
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
