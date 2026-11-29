"""Finding layouts by name: the ones that ship and the ones installed as plugins.

A layout is a module with a small manifest (see `README.md` beside this file):

    NAME, SUMMARY         what to call it and what it is, in a line
    REQUIRES              pip requirements beyond tracemodel (`("duckdb>=1.1",)`), so a missing one can say what to install
    IMPORTS               the top-level modules it imports beyond the standard library
    layout_class()        returns the `Layout` subclass; its heavy imports are made here, not at module level

The ones that ship are in `BUILTIN`. An installed package adds one with an entry point in the group `tracemodel.layouts` whose name is the
layout's and whose value is the module (`duckdb = "tracemodel_duckdb"`); a plugin cannot replace one that ships. A store file records
the name of the layout that made it, and is opened by that layout.
"""

from __future__ import annotations

import importlib
import importlib.util
from importlib import metadata
from types import ModuleType
from typing import Any

from .base import Layout

GROUP = "tracemodel.layouts"
BUILTIN = {"sqlite": "tracemodel.store.layouts.sqlite"}


class LayoutNotInstalled(RuntimeError):
    """No layout of that name, or one whose dependencies are not installed."""


def _modules() -> dict[str, str]:
    found = dict(BUILTIN)
    for ep in metadata.entry_points(group=GROUP):
        found.setdefault(ep.name, ep.value)   # `setdefault`: a plugin cannot take the name of one that ships
    return found


def names() -> list[str]:
    """The layouts that can be asked for, by name."""
    return sorted(_modules())


def _manifest(name: str) -> ModuleType:
    modules = _modules()
    if name not in modules:
        raise LayoutNotInstalled(f"no layout named {name!r}; there are {', '.join(sorted(modules))}")
    return importlib.import_module(modules[name])


def describe() -> list[dict[str, Any]]:
    """Each layout's name, summary and requirements, and whether its dependencies are importable here."""
    out = []
    for name in names():
        m = _manifest(name)
        out.append({"name": name, "summary": m.SUMMARY, "requires": list(m.REQUIRES),
                    "available": all(importlib.util.find_spec(i) is not None for i in m.IMPORTS)})
    return out


def load(name: str) -> type[Layout]:
    """The layout class of that name. `LayoutNotInstalled` says what to install when its dependencies are missing."""
    m = _manifest(name)
    try:
        return m.layout_class()
    except ImportError as e:
        need = ", ".join(m.REQUIRES) or "its dependencies"
        raise LayoutNotInstalled(f"the {name!r} layout needs {need}: pip install {' '.join(repr(r) for r in m.REQUIRES) or need} ({e})") from e


def create(name: str, **options: Any) -> Layout:
    """A new layout of that name."""
    return load(name)(**options)
