"""Labels and coordinates of one model in the SQLite layout: the dictionary of label ids, and the coordinate table.

A `Shape` is what the layout knows of one model (one definition version): the order of its dimensions and items, the ids of the
labels it has seen, and the methods that turn a cell's key `(item, labels)` into the integers it is stored under and back.

Ids are given when a label is first used and never reused, and a coordinate row is made when a set of labels is first used. What a
write makes is held apart (`new_ids`, `new_names`) until the transaction commits (`commit`) and dropped if it does not (`discard`),
so a rolled-back write leaves nothing in memory that a later one could mistake for committed. The committed memos are caches: they
are capped, and an answer is always returned to the caller rather than read back from one.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from . import fastjson
from .calc import Key

BATCH = 5000          # ids or labels to a statement
MAX_MEMO = 1_000_000  # label ids and names kept in memory per model


class Shape:
    def __init__(self, version: int, dims: list[str], items: list[str], item_dims: dict[str, list[str]], sizes: dict[str, int]):
        self.version = version
        self.model: Any = None          # the `Model`, known to a writer (it ranks the labels it gives ids to), never to a read
        self.dims, self.items, self.sizes = dims, items, sizes
        self.dim_pos = {n: i for i, n in enumerate(dims)}
        self.item_id = {n: i + 1 for i, n in enumerate(items)}
        self.item_name = {i: n for n, i in self.item_id.items()}
        self.cols = {it: [self.dim_pos[x] for x in item_dims[it]] for it in items}
        self.ncols = max(len(dims), 1)
        self.table = f"coord_{version}"
        self._select = f"SELECT id FROM {self.table} WHERE " + " AND ".join(f"d{i} = ?" for i in range(self.ncols))
        self._insert = f"INSERT INTO {self.table}(" + ", ".join(f"d{i}" for i in range(self.ncols)) + ") VALUES (" + ", ".join("?" * self.ncols) + ")"
        self.ids: dict[tuple[int, str], int] = {}          # (dimension, label) -> id, as committed
        self.names: dict[tuple[int, int], str] = {}        # (dimension, id) -> label, as committed
        self.new_ids: dict[tuple[int, str], int] = {}      # the same, seen or made by the write in progress (until it commits)
        self.new_names: dict[tuple[int, int], str] = {}
        self.next_id: dict[int, int] = {}
        self._ranks: dict[int, dict[str, int]] = {}
        self._indexed: set[int] | None = None

    # -- the life of a write --
    def begin(self) -> None:
        self.next_id.clear()   # another process may have given out ids since: read the next from the file

    def commit(self) -> None:
        """The write committed: what it saw and made is now known to be committed."""
        if len(self.ids) > MAX_MEMO:
            self.ids.clear()
        if len(self.names) > MAX_MEMO:
            self.names.clear()
        self.ids.update(self.new_ids)
        self.names.update(self.new_names)
        self.discard()

    def discard(self) -> None:
        """The write rolled back (or is done): forget what it made."""
        self.new_ids.clear()
        self.new_names.clear()
        self.next_id.clear()

    def indexes_changed(self) -> None:
        self._indexed = None

    def rank(self, pos: int, label: str) -> int:
        r = self._ranks.get(pos)
        if r is None:
            r = self._ranks[pos] = {str(x): i + 1 for i, x in enumerate(self.model.dimensions[self.dims[pos]].coords)}
        return r.get(label, len(r) + 1)

    # -- labels --
    def label_id(self, tx: Any, pos: int, label: str, create: bool, writer: bool = True) -> int | None:
        k = (pos, label)
        v = self.ids.get(k)
        if v is None:
            v = self.new_ids.get(k)
        if v is not None:
            return v
        row = tx.execute("SELECT id FROM label WHERE mv = ? AND dim = ? AND label = ?", [self.version, pos, label]).fetchone()
        if row is not None:
            if writer:
                self.new_ids[k] = row[0]   # as seen by a write: not known to be committed
            else:
                if len(self.ids) > MAX_MEMO:
                    self.ids.clear()
                self.ids[k] = row[0]
            return row[0]
        if not create:
            return None
        nxt = self.next_id.get(pos)
        if nxt is None:
            nxt = tx.execute("SELECT coalesce(max(id), 0) + 1 FROM label WHERE mv = ? AND dim = ?", [self.version, pos]).fetchone()[0]
        self.next_id[pos] = nxt + 1
        tx.execute("INSERT INTO label VALUES (?, ?, ?, ?, ?)", [self.version, pos, nxt, label, self.rank(pos, label)])
        self.new_ids[k] = nxt
        self.new_names[(pos, nxt)] = label
        return nxt

    def label_ids(self, tx: Any, pos: int, labels: Iterable[str]) -> list[int]:
        """The ids of the labels of a dimension that have been used (an unused label has no cells)."""
        labs = sorted(set(labels))
        found: list[int] = []
        for i in range(0, len(labs), BATCH):
            found += [r[0] for r in tx.execute("SELECT id FROM label WHERE mv = ? AND dim = ? AND label IN (SELECT value FROM json_each(?))",
                                               [self.version, pos, fastjson.dumps(labs[i:i + BATCH])])]
        return found

    def names_of(self, tx: Any, need: dict[int, set[int]], writer: bool) -> dict[tuple[int, int], str]:
        """The labels of these (dimension, id) pairs, from the memo or the file."""
        out: dict[tuple[int, int], str] = {}
        for pos, ids in need.items():
            miss = []
            for i in ids:
                v = self.names.get((pos, i))
                if v is None:
                    v = self.new_names.get((pos, i))
                if v is None:
                    miss.append(i)
                else:
                    out[(pos, i)] = v
            for i in range(0, len(miss), BATCH):
                part = miss[i:i + BATCH]
                got = tx.execute("SELECT id, label FROM label WHERE mv = ? AND dim = ? AND id IN (SELECT value FROM json_each(?))",
                                 [self.version, pos, fastjson.dumps(part)]).fetchall()
                found = {(pos, j): lab for j, lab in got}
                out.update(found)
                if writer:
                    self.new_names.update(found)
                else:
                    if len(self.names) > MAX_MEMO:
                        self.names.clear()
                    self.names.update(found)
        return out

    # -- coordinates --
    def tuple_of(self, tx: Any, key: Key, create: bool, writer: bool = True) -> tuple[int, ...] | None:
        """A key as the label ids of its coordinate row (0 where the item has no such dimension); None if a label was never used."""
        item, labels = key
        cols = self.cols.get(item)
        if cols is None:
            raise ValueError(f"no item {item!r}")
        t = [0] * self.ncols
        for pos, label in zip(cols, labels, strict=True):
            i = self.label_id(tx, pos, label, create, writer)
            if i is None:
                return None
            t[pos] = i
        return tuple(t)

    def coord_id(self, tx: Any, t: tuple[int, ...], create: bool, local: dict[tuple[int, ...], int]) -> int | None:
        """The coordinate row of a set of label ids (made when `create`). `local` remembers the rows of one batch."""
        v = local.get(t)
        if v is not None:
            return v
        row = tx.execute(self._select, t).fetchone()
        if row is not None:
            v = row[0]
        elif create:
            v = tx.execute(self._insert, t).lastrowid
        else:
            return None
        local[t] = v
        return v

    def find(self, tx: Any, key: Key, writer: bool = False) -> int | None:
        """The coordinate row of a key, or None if there is none."""
        t = self.tuple_of(tx, key, create=False, writer=writer) if key[0] in self.cols else None
        return None if t is None else self.coord_id(tx, t, False, {})

    def resolve(self, tx: Any, keys: Iterable[Key], create: bool) -> list[tuple[Key, int, int]]:
        """(key, item id, coordinate id) for each key that has a coordinate row (every one, with `create`). For a writer."""
        local: dict[tuple[int, ...], int] = {}
        out = []
        for k in keys:
            t = self.tuple_of(tx, k, create)
            if t is None:
                continue
            c = self.coord_id(tx, t, create, local)
            if c is not None:
                out.append((k, self.item_id[k[0]], c))
        return out

    def keys_of(self, tx: Any, pairs: list[tuple[int, int]], writer: bool) -> list[Key]:
        """The keys of (item id, coordinate id) pairs, in the same order."""
        rows: dict[int, tuple[int, ...]] = {}
        ids = sorted({c for _, c in pairs})
        cols = ", ".join(f"d{i}" for i in range(self.ncols))
        for i in range(0, len(ids), BATCH):
            for r in tx.execute(f"SELECT id, {cols} FROM {self.table} WHERE id IN (SELECT value FROM json_each(?))", [fastjson.dumps(ids[i:i + BATCH])]):
                rows[r[0]] = r[1:]
        need: dict[int, set[int]] = {}
        for item_id, c in pairs:
            row = rows[c]
            for pos in self.cols[self.item_name[item_id]]:
                need.setdefault(pos, set()).add(row[pos])
        names = self.names_of(tx, need, writer)
        out = []
        for item_id, c in pairs:
            item = self.item_name[item_id]
            row = rows[c]
            out.append((item, tuple(names[(pos, row[pos])] for pos in self.cols[item])))
        return out

    def indexed_dims(self, tx: Any) -> set[int]:
        """The positions of the dimensions that have an index on the coordinate table."""
        if self._indexed is None:
            names = {r[0] for r in tx.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE ?", [f"{self.table}_x%"])}
            self._indexed = {int(n.rsplit("_x", 1)[1]) for n in names}
        return self._indexed
