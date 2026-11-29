# Layouts

A layout is where a persistent store keeps a model's cells: their values, history, calculated values, dependency edges and check
results. The engine (`../persistent.py`) keeps everything else (the file's catalog, the log, the commits, the definitions, the
transactions) and talks to a layout only through the interface in `base.py`.

```
layouts/
  base.py        the interface: Layout, LayoutState, Entry, and what each side promises the other
  registry.py    finding layouts by name (the ones that ship, and installed plugins)
  sqlite/        the layout that ships: cells as small integers in the store's own SQLite file. No dependencies.
    __init__.py    its manifest (NAME, SUMMARY, REQUIRES, IMPORTS, layout_class) and what its tables hold
    layout.py      SqliteLayout and the writer's state
    coords.py      the label dictionary and coordinate tables
    schema.py      the tables
```

## The boundary

One folder is one layout, and a layout stays inside it:

- It imports the engine's side only through `tracemodel.store.layouts` (the interface), plus `tracemodel.store.calc`,
  `tracemodel.store.fastjson` and `tracemodel.values`. Nothing else of tracemodel, and no other layout.
- It imports nothing outside the standard library except what its manifest lists in `IMPORTS`, and `REQUIRES` names the pip
  requirements for them. Its dependencies are installed only when it is used: `layout_class()` makes the imports, so listing layouts
  never needs them.
- The engine imports no layout directly, only `tracemodel.store.layouts` (the registry).

`tests/test_layouts.py` checks all three for every layout in this folder, so ten layouts means ten folders each with its own
dependency list, and a stray import fails a test.

## Adding a layout

1. Make a folder (or, for a plugin, a package) with a manifest in its `__init__.py`: `NAME`, `SUMMARY`, `REQUIRES`, `IMPORTS`,
   `layout_class()`.
2. Implement `Layout` and `LayoutState` (`base.py` has the contract, including `LayoutState.clear` (a cell loses its current value and keeps its
   history) and the reads `entered_commit` and `cleared` that tell a cleared cell from one never entered: one writer at a time; `begin`/`release`/`abort`/`recover` for a
   layout that keeps data outside the store file; reads named by the definition's version; a layout's own stable order).
3. Register it: a layout that ships goes in `BUILTIN` in `registry.py`; a plugin package declares an entry point
   `[project.entry-points."tracemodel.layouts"] name = "its_module"`.
4. Run the contract suite against it: `tests/test_store_contract.py` runs every registered layout, and
   `tests/dict_layout.py` is the shortest working implementation to read first.

A store file records the name of the layout that made it and is opened by that layout (`PersistentStore(path)` or
`open_store(path)`), and `LayoutNotInstalled` says what to install when a plugin is missing.
