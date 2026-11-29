"""The SQLite layout: a model's cells as small integers, in the store's own file.

A cell's labels are stored once. Each dimension has a dictionary of its labels (`label`: an id, the label, and its `rank`, its
position in the dimension's own order), each distinct set of labels is one row of the model's coordinate table, and a cell is
just a number beside a reference to it:

    lmodel(mv, dims, items, item_dims, sizes)   the shape of each model (its dimensions, items and label counts), so a read never
                                          builds the Model
    label(mv, dim, id, label, rank)       the labels of each dimension. An id is given when a label is first used and never reused,
                                          so ids say nothing about order: a range over an ordered dimension is a join on `rank`.
    coord_<mv>(id, d0, d1, ...)           one row per distinct coordinate set of a model: the label id for each dimension of the
                                          model (0 where an item has no such dimension). A row is made when a set is first used, so
                                          the cells of one fact sit together. One index per filtered dimension.
    cell(mv, item, coord_id, value, commit_id)       the current entered value of each cell
    version(mv, item, coord_id, commit_id, value, source)   every value ever entered, append-only
    calc(mv, item, coord_id, state, value, err, commit_id)  the current calculated value of each formula cell
    edge(mv, src_item, src_coord, dst_item, dst_coord)      which cell reads which
    check_edge(mv, src_item, src_coord, check_id, run_key)  which check run reads which cell
    check_run(mv, check_id, run_key, passed, why, cells, commit_id)

`mv` is the model's definition version, which is unique and never reused, and an item is its position in the definition. The
coordinate tables hold a measure's cells once per set however many items share it: seven measures of one fact are seven small rows
and one coordinate row. Cells are read in the order their coordinates were first stored (a page of an item is a key range of
the cell table), and a filter on a dimension is a seek on that dimension's index of the coordinate table.

Values are JSON text; a value that is a JSON object is a cell formula.

Where this layout stops (the rules every layout in `tracemodel/store/layouts/` follows, checked by `tests/test_layouts.py`)
    * It speaks to the engine only through `tracemodel.store.layouts` (the `Layout` interface) and uses `tracemodel.store.calc`,
      `tracemodel.store.fastjson` and `tracemodel.values`: nothing else of tracemodel, and no other layout.
    * Its dependencies are the standard library's `sqlite3` and nothing to install (`REQUIRES` and `IMPORTS` below say so).
    * It keeps its data in the store's own SQLite file, inside the engine's transaction, so its writes commit or roll back with the
      engine's and it needs no staging of its own.
    * `layout.py` is the layout, `coords.py` the label dictionary and coordinate tables, `schema.py` the tables.
"""

from __future__ import annotations

NAME = "sqlite"
SUMMARY = "cells as small integers in the store's own SQLite file (the default; no dependencies)"
REQUIRES: tuple[str, ...] = ()   # pip requirements beyond tracemodel
IMPORTS: tuple[str, ...] = ()    # top-level modules imported beyond the standard library


def layout_class() -> type:
    """The layout class. The imports are made here, so that listing layouts never needs a layout's dependencies."""
    from .layout import SqliteLayout
    return SqliteLayout
