"""The same random writes to a store on the SQLite layout and to one on the dictionary layout must read back the same, and both must
agree with the model itself. A bug in either layout (or an assumption the engine makes about one) shows up as a difference."""

import random

import pytest
from dict_layout import DictLayout

import tracemodel as tm
from tracemodel.store.persistent import PersistentStore

T = ["Q1", "Q2", "Q3", "Q4", "Q5"]
S = ["c0", "c1", "c2"]


def model():
    m = tm.Model()
    m.add_dimension("t", T)
    m.add_dimension("s", S)
    m.add_item("a", ("t", "s"))
    m.add_item("b", ("t", "s"), formula='lambda x: x["a"] * 2')
    m.add_item("c", ("t", "s"), formula='lambda x: x["b"].lag("t") + 1')
    m.add_item("d", ("t",))
    m.add_item("e", ("t",), formula='lambda x: x["d"] + 1')
    m.add_item("fee", ())
    m.add_check("b_small", lambda x: x["b"] < 150, coords={"t": "Q2", "s": tm.ANY}, description="b stays small")
    return m


def a_row(rng):
    kind = rng.random()
    t, s = rng.choice(T), rng.choice(S)
    if kind < 0.55:
        return {"line_item": "a", "coords": {"t": t, "s": s}, "value": rng.randint(0, 99), "source": {"n": rng.randint(0, 3)}}
    if kind < 0.65:
        return {"line_item": "a", "coords": {"t": t, "s": s}, "value": None, "source": {}}
    if kind < 0.68:
        return {"line_item": "a", "coords": {"t": t, "s": s}, "formula": f"lambda x: {rng.randint(0, 9)} + 1", "source": {}}
    if kind < 0.76:   # a cell formula that reads another cell, so its edges are written, replaced by the next formula or a value
        return {"line_item": "a", "coords": {"t": t, "s": s}, "formula": 'lambda x: x["d"] + 1', "source": {}}
    if kind < 0.9:
        return {"line_item": "d", "coords": {"t": t}, "value": rng.randint(0, 99), "source": {}}
    return {"line_item": "fee", "coords": {}, "value": rng.randint(0, 9), "source": {}}


def snapshot(store):
    cells = store.read_cells("m", ["a", "b", "c", "d", "e", "fee"])
    key = lambda c: (c["item"], tuple(c["coords"].items()))
    return (sorted(((key(c), c["v"], c.get("nil"), c.get("err")) for c in cells), key=repr),
            sorted(map(repr, store.cells("m"))), sorted(map(repr, store.check_failures("m"))), store.commits("m"), store.models()[0]["cells"])


@pytest.mark.parametrize("seed", range(12))
def test_both_layouts_read_back_the_same_and_agree_with_the_model(tmp_path, seed):
    rng = random.Random(seed)
    first = [a_row(rng) for _ in range(rng.randint(0, 25))]
    with PersistentStore(tmp_path / "s.store", write=True) as sq, PersistentStore(tmp_path / "d.store", write=True, layout=DictLayout()) as dc:
        for st in (sq, dc):
            st.import_model("m", model().to_dict(), first)
        for step in range(rng.randint(2, 6)):
            rows = [a_row(rng) for _ in range(rng.randint(1, 12))]
            for st in (sq, dc):
                st.append("m", rows, f"step {step}")
            assert snapshot(sq) == snapshot(dc)
            # and the stored values are what the model works out from the same rows
            m = sq.repo("m").model
            for c in sq.read_cells("m", ["a", "b", "c", "d", "e", "fee"]):
                if "err" not in c and not c.get("nil"):
                    assert m.get(c["item"], **c["coords"]) == c["v"], (c, step)
        # reading through filters and pages gives the same cells on both
        every = {repr(c) for c in sq.read_cells("m", ["a", "b"])}
        for st in (sq, dc):
            pages, after = [], None
            while page := st.read_cells("m", ["a", "b"], where={"s": ["c0", "c2"]}, after=after, limit=4):
                pages += page
                after = st.cursor(page[-1])
            assert len(pages) == len({repr(c) for c in pages})
            assert {repr(c) for c in pages} == {x for x in every if "'s': 'c1'" not in x}
            whole = st.read_cells("m", ["a", "b"], where={"s": ["c0", "c2"]})
            assert pages == whole                                      # paged in order is the same cells as unpaged
