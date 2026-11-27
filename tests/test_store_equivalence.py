"""After any sequence of writes, what the store keeps equals what the model itself calculates, and equals a fresh load."""

import itertools
import random

import pytest

duckdb = pytest.importorskip("duckdb")

import tracemodel as tm
from tracemodel.errors import MissingValue
from tracemodel.store import NotCalculated
from tracemodel.store.duck import DuckStore

TS, SS = ["Q1", "Q2", "Q3"], ["A", "B"]


def definition():
    m = tm.Model()
    m.add_dimension("t", TS)
    m.add_dimension("s", SS)
    m.add_item("x", ("t", "s"))
    m.add_item("y", ("t", "s"))
    m.add_item("f", ("t", "s"), formula='lambda x: x["x"] + x["y"]')
    m.add_item("inv", ("t", "s"), formula='lambda x: 1 / x["x"]')                       # missing when x is 0
    m.add_item("g", ("t", "s"), formula='lambda x: x["f"] * 2')
    m.add_item("h", ("t",), formula='lambda x: x["f"].sel(s="A") + x["f"].sel(s="B")')   # reads across a dim
    m.add_item("p", ("t", "s"), formula='lambda x: x["x"].lag("t")')                   # reads the period before
    m.add_item("tot", (), formula='lambda x: x["h"].sel(t="Q1") + x["h"].sel(t="Q2") + x["h"].sel(t="Q3")')
    m.add_check("f_small", 'lambda x: x["f"] < 50', coords={"t": "Q2", "s": "B"})
    m.add_check("h_positive", 'lambda x: x["h"] > 0', coords={"t": "Q1"})
    return m.to_dict()


def everything(store, name="m"):
    """Every cell the store reads, by (item, coords), as (value, nil, error)."""
    items = [i["name"] for i in store.definition(name)["items"]]
    return {(c["item"], tuple(sorted(c["coords"].items()))): (c["v"], c.get("nil", False), c.get("err"))
            for c in store.read_cells(name, items)}


def failures(store, name="m"):
    return sorted((f["check_id"], tuple(sorted(f["at"].items())), f["why"]) for f in store.check_failures(name))


def close(a, b):
    if a.keys() != b.keys():
        return False
    for k in a:
        (va, na, ea), (vb, nb, eb) = a[k], b[k]
        if na != nb or ea != eb or not (va == vb or (isinstance(va, float) and isinstance(vb, (int, float)) and abs(va - vb) < 1e-9)):
            return False
    return True


def from_the_model(store, name="m"):
    """What the model itself calculates from the entered values, by replaying it: the reference."""
    model = store.repo(name).model
    out = {}
    for item in model.items.values():
        for combo in itertools.product(*(model.dimensions[d].coords for d in item.dims)):
            at = dict(zip(item.dims, combo))
            entry = model._entries.get((item.name, tuple(combo)))
            if entry is not None and entry.value is tm.NIL:
                out[(item.name, tuple(sorted(at.items())))] = (None, True, None)   # entered as nil: the store says so
                continue
            try:
                out[(item.name, tuple(sorted(at.items())))] = (model.get(item.name, **at), False, None)
            except MissingValue:
                continue
    return out


def entered_rows(rng):
    rows = []
    for t in TS:
        for s in SS:
            for item in ("x", "y"):
                if rng.random() < 0.8:
                    rows.append({"line_item": item, "coords": {"t": t, "s": s}, "value": rng.choice([0, 1, 2, 5, 9, 20]), "source": {"d": "load"}})
    return rows


def a_write(rng):
    rows = []
    for _ in range(rng.choice([1, 1, 2, 3])):
        t, s = rng.choice(TS), rng.choice(SS)
        kind = rng.random()
        if kind < 0.6:
            rows.append({"line_item": rng.choice(["x", "y"]), "coords": {"t": t, "s": s}, "value": rng.choice([0, 1, 3, 7, 40]), "source": {"d": "w"}})
        elif kind < 0.7:
            rows.append({"line_item": rng.choice(["x", "y"]), "coords": {"t": t, "s": s}, "value": None, "source": {"d": "nil"}})
        elif kind < 0.82:
            rows.append({"line_item": "f", "coords": {"t": t, "s": s}, "value": rng.choice([3, 100]), "source": {"d": "override"}})   # over a formula
        elif kind < 0.93:
            rows.append({"line_item": "g", "coords": {"t": t, "s": s}, "formula": f'lambda x: x["x"] * {rng.choice([3, 10])}', "source": {"d": "cellformula"}})
        else:
            c = {"t": t, "s": s}
            rows += [{"line_item": "x", "coords": c, "value": 4, "source": {}}, {"line_item": "x", "coords": c, "value": 8, "source": {}}]   # twice
    return rows


@pytest.mark.parametrize("seed", range(12))
def test_writes_equal_a_fresh_load_and_the_model(tmp_path, seed):
    rng = random.Random(seed)
    defn = definition()
    with DuckStore(tmp_path / "a.duckdb", write=True) as live, DuckStore(tmp_path / "b.duckdb", write=True) as fresh:
        live.import_model("m", defn, entered_rows(rng))
        for step in range(6):
            live.append("m", a_write(rng), f"step {step}")
            fresh.import_model("m", defn, live.cells("m"))
            got = everything(live)
            assert close(got, everything(fresh)), (seed, step, "differs from a fresh load")
            assert failures(live) == failures(fresh), (seed, step, "checks differ from a fresh load")
            assert close(got, from_the_model(live)), (seed, step, "differs from the model's own calculation")


def test_a_lagging_marker_is_refused_not_read_as_empty(tmp_path):
    with DuckStore(tmp_path / "a.duckdb", write=True) as s:
        s.import_model("m", definition(), entered_rows(random.Random(1)))
        s.con.execute("UPDATE model SET calc_commit = 0 WHERE name = 'm'")
        with pytest.raises(NotCalculated):
            s.read_cells("m", ["f"])
        with pytest.raises(NotCalculated):
            s.check_failures("m")


@pytest.mark.parametrize("seed", range(4))
def test_small_chunks_change_nothing(tmp_path, monkeypatch, seed):
    """A load and a write in many tiny chunks (lag chains and aggregates cross the chunk boundaries) agree with the model."""
    from tracemodel.store import duck
    monkeypatch.setattr(duck, "CHUNK", 5)
    rng = random.Random(100 + seed)
    with DuckStore(tmp_path / "a.duckdb", write=True) as live:
        live.import_model("m", definition(), entered_rows(rng))
        assert close(everything(live), from_the_model(live)), (seed, "load")
        for step in range(4):
            live.append("m", a_write(rng))
            assert close(everything(live), from_the_model(live)), (seed, step)
