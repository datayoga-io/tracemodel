"""The layouts folder: every layout stays inside its boundary, the registry finds them, and a store is opened by the layout that made it.

One folder under `tracemodel/store/layouts/` is one layout. What a layout may import is its whole dependency story, so it is checked here for
every folder: the interface and the few shared modules of tracemodel, its own files, the standard library, and what its manifest lists.
"""

import ast
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from tracemodel.store import layouts, open_store
from tracemodel.store.persistent import PersistentStore

LAYOUTS_DIR = Path(layouts.__file__).parent
STORE_DIR = LAYOUTS_DIR.parent
SHARED = {"tracemodel.store.layouts", "tracemodel.store.calc", "tracemodel.store.fastjson", "tracemodel.values"}
SHARED_FROM_STORE = {"calc", "fastjson"}      # from tracemodel.store import calc, fastjson


def plugin_dirs():
    return sorted(p for p in LAYOUTS_DIR.iterdir() if p.is_dir() and (p / "__init__.py").exists() and p.name != "__pycache__")


def imports(path):
    """(level, module, names) of every import in a file."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield 0, a.name, []
        elif isinstance(node, ast.ImportFrom):
            yield node.level, node.module or "", [a.name for a in node.names]


@pytest.mark.parametrize("folder", plugin_dirs(), ids=lambda p: p.name)
def test_a_layout_has_a_manifest_and_is_registered(folder):
    import importlib
    m = importlib.import_module(f"tracemodel.store.layouts.{folder.name}")
    assert m.NAME == folder.name and m.SUMMARY and isinstance(m.REQUIRES, tuple) and isinstance(m.IMPORTS, tuple) and callable(m.layout_class)
    assert layouts.BUILTIN[m.NAME] == m.__name__
    cls = m.layout_class()
    assert issubclass(cls, layouts.Layout) and cls.name == m.NAME


@pytest.mark.parametrize("folder", plugin_dirs(), ids=lambda p: p.name)
def test_a_layout_imports_only_its_own_files_the_interface_the_standard_library_and_what_it_declares(folder):
    import importlib
    declared = set(importlib.import_module(f"tracemodel.store.layouts.{folder.name}").IMPORTS)
    bad = []
    for file in sorted(folder.rglob("*.py")):
        for level, module, names in imports(file):
            if level:                                   # relative: must stay inside the folder
                target = file.parent
                for _ in range(level - 1):
                    target = target.parent
                if folder not in (target, *target.parents):
                    bad.append(f"{file.name}: relative import leaves the folder ({'.' * level}{module})")
            elif module.split(".")[0] == "tracemodel":
                own = module == f"tracemodel.store.layouts.{folder.name}" or module.startswith(f"tracemodel.store.layouts.{folder.name}.")
                from_store = module == "tracemodel.store" and set(names) <= SHARED_FROM_STORE
                if not (own or from_store or module in SHARED):
                    bad.append(f"{file.name}: imports {module} {names}")
                if module in SHARED and module.startswith("tracemodel.store.layouts") and set(names) & {p.name for p in plugin_dirs()}:
                    bad.append(f"{file.name}: imports another layout {names}")
            elif module.split(".")[0] not in sys.stdlib_module_names and module.split(".")[0] not in declared:
                bad.append(f"{file.name}: imports {module}, which is neither the standard library nor in IMPORTS")
    assert not bad, bad


def test_the_engine_and_the_rest_of_the_store_import_no_layout_but_through_the_registry():
    bad = []
    names = {p.name for p in plugin_dirs()}
    for file in sorted(STORE_DIR.glob("*.py")):
        for level, module, imported in imports(file):
            full = module if not level else f"tracemodel.store.{module}" if level == 1 else module
            if full.startswith("tracemodel.store.layouts."):
                bad.append(f"{file.name}: imports {full}")
            if full == "tracemodel.store.layouts" and set(imported) & names:
                bad.append(f"{file.name}: imports the layout folder(s) {set(imported) & names}")
    assert not bad, bad


def test_the_registry_lists_what_ships():
    assert "sqlite" in layouts.names()
    one = {d["name"]: d for d in layouts.describe()}["sqlite"]
    assert one["requires"] == [] and one["available"] is True and one["summary"]


def test_a_name_that_is_not_a_layout_says_which_there_are():
    with pytest.raises(layouts.LayoutNotInstalled, match="no layout named 'nope'.*sqlite"):
        layouts.load("nope")
    with pytest.raises(layouts.LayoutNotInstalled, match="nope"):
        PersistentStore.__new__(PersistentStore)._resolve_layout("nope")


def _plugin(tmp_path, monkeypatch, name="fake", module="fake_layout_plugin"):
    (tmp_path / f"{module}.py").write_text(
        'NAME = "fake"\nSUMMARY = "a layout whose dependency is missing"\nREQUIRES = ("fakepkg>=1",)\nIMPORTS = ("fakepkg",)\n'
        'def layout_class():\n    import fakepkg\n    return fakepkg.Layout\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(layouts.registry.metadata, "entry_points", lambda group: [types.SimpleNamespace(name=name, value=module)])


def test_an_installed_plugin_is_found_and_a_missing_dependency_says_what_to_install(tmp_path, monkeypatch):
    _plugin(tmp_path, monkeypatch)
    assert {"sqlite", "fake"} <= set(layouts.names())
    one = {d["name"]: d for d in layouts.describe()}["fake"]
    assert one["requires"] == ["fakepkg>=1"] and one["available"] is False
    with pytest.raises(layouts.LayoutNotInstalled, match=r"fakepkg>=1.*pip install"):
        layouts.load("fake")


def test_a_plugin_cannot_take_the_name_of_a_layout_that_ships(tmp_path, monkeypatch):
    _plugin(tmp_path, monkeypatch, name="sqlite")
    assert layouts.load("sqlite").__name__ == "SqliteLayout"


def test_a_store_is_opened_by_the_layout_that_made_it(tmp_path):
    path = tmp_path / "s.store"
    with open_store(path, write=True, layout="sqlite") as s:
        assert type(s._layout).__name__ == "SqliteLayout"
    assert PersistentStore.stored_layout(path) == "sqlite" and PersistentStore.stored_layout(tmp_path / "none.store") is None
    with open_store(path) as s:
        assert type(s._layout).__name__ == "SqliteLayout"
    with PersistentStore.rebuild(path) as s:
        assert type(s._layout).__name__ == "SqliteLayout"
    with pytest.raises(layouts.LayoutNotInstalled, match="nope"):
        open_store(tmp_path / "other.store", write=True, layout="nope")


def test_a_store_made_by_a_layout_that_is_not_installed_says_so(tmp_path):
    path = tmp_path / "g.store"
    with open_store(path, write=True):
        pass
    con = sqlite3.connect(path)
    con.execute("UPDATE meta SET value = 'ghost' WHERE key = 'layout'")
    con.commit()
    con.close()
    with pytest.raises(layouts.LayoutNotInstalled, match="ghost"):
        open_store(path)
