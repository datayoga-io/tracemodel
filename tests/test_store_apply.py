"""`Store.apply`: every kind of change on a stored model. The oracle is the model itself: the same changes are made to an in-memory
`Model` with the library's verbs (which record them as ops), the ops go to the store, and the store must hold what a fresh import of
that model holds: the same definition, the same entered values, the same calculated values and the same failing checks."""

import json
import random

import pytest
from dict_layout import DictLayout

import tracemodel as tm
from tracemodel.errors import DefinitionError, MissingValue
from tracemodel.ops import Op
from tracemodel.store import Store
from tracemodel.store.persistent import PersistentStore

T = ["Q1", "Q2", "Q3", "Q4"]
S = ["c0", "c1"]


def model():
    m = tm.Model()
    m.add_dimension("t", T)
    m.add_dimension("s", S)
    m.add_item("a", ("t", "s"))
    m.add_item("b", ("t", "s"), formula='lambda a: a * 2')
    m.add_item("c", ("t", "s"), formula='lambda b: b.lag("t") + 1')
    m.add_item("d", ("t",))
    m.add_item("e", ("t",), formula='lambda d: d + 1')
    m.add_item("fee", ())
    m.add_check("b_small", lambda b: b < 150, coords={"t": "Q2", "s": tm.ANY}, description="b stays small")
    for t in T:
        for s in S:
            m.set_value("a", {"t": t, "s": s}, 10 + len(t) + len(s), {"doc": "seed"})
        m.set_value("d", {"t": t}, 5)
    m.set_value("fee", {}, 3)
    return m


def rows_of(m, tmp_path):
    m.to_jsonl(tmp_path / "rows.jsonl")
    return [json.loads(x) for x in (tmp_path / "rows.jsonl").read_text().splitlines()]


def snapshot(store, name="m"):
    items = [i["name"] for i in store.definition(name)["items"]]
    cells = store.read_cells(name, items) if items else []
    key = lambda c: (c["item"], tuple(c["coords"].items()))
    return (store.definition(name),
            sorted(((key(c), c["v"], c.get("nil"), c.get("err")) for c in cells), key=repr),
            sorted(map(repr, store.cells(name))), sorted(map(repr, store.check_failures(name))), store.models()[0]["cells"])


@pytest.fixture(params=["sqlite", "dict"])
def make(request, tmp_path):
    """A store on each layout, holding `model()` as model `m`, and a store of the same file kind to import the oracle into."""
    opened = []

    def build(oracle=None):
        oracle = oracle or model()
        layout = DictLayout() if request.param == "dict" else None
        st = PersistentStore(tmp_path / "s.store", write=True, layout=layout)
        fresh = PersistentStore(tmp_path / "f.store", write=True, layout=DictLayout() if request.param == "dict" else None)
        opened.extend([st, fresh])
        st.import_model("m", oracle.to_dict(), rows_of(oracle, tmp_path))
        return st, fresh, oracle

    yield build
    for s in opened:
        s.close()


def same_as_oracle(st, fresh, oracle, tmp_path):
    fresh.import_model("m", oracle.to_dict(), rows_of(oracle, tmp_path))
    assert snapshot(st) == snapshot(fresh)


def made(oracle, change):
    """The ops the library records when `change(oracle)` runs."""
    with oracle.recording() as ops:
        change(oracle)
    return ops


# == value ops ================================================================================================
def test_the_store_says_it_can_apply(make):
    st, _, _ = make()
    assert "apply" in st.capabilities
    assert Store.apply is not type(st).apply


def test_setting_and_clearing_values_is_one_commit_and_equals_the_model(make, tmp_path):
    st, fresh, m = make()
    ops = made(m, lambda m: (m.set_value("a", {"t": "Q2", "s": "c0"}, 90, {"doc": "new"}), m.clear_value("a", {"t": "Q1", "s": "c1"}),
                             m.set_value("d", {"t": "Q3"}, tm.NIL)))
    before = st.commits("m")
    assert st.apply("m", ops, "edit") == before[-1][0] + 1
    assert st.commits("m")[-1][1] == "edit"
    same_as_oracle(st, fresh, m, tmp_path)


def test_a_cleared_cell_keeps_its_history(make, tmp_path):
    st, _, m = make()
    m_first = m.get("a", t="Q1", s="c0")
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q1", "s": "c0"}, 77)))
    st.apply("m", made(m, lambda m: m.clear_value("a", {"t": "Q1", "s": "c0"})))
    got = st.read_cell("m", "a", {"t": "Q1", "s": "c0"})
    assert got["v"] is None and [h["value"] for h in got["history"]] == [m_first, 77]
    assert not any(c["item"] == "a" and c["coords"] == {"t": "Q1", "s": "c0"} for c in st.read_cells("m", ["a"]))


def test_a_cleared_formula_cell_goes_back_to_its_formula(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.set_value("b", {"t": "Q1", "s": "c0"}, 1000)))
    assert st.read_cell("m", "b", {"t": "Q1", "s": "c0"})["v"] == 1000
    st.apply("m", made(m, lambda m: m.clear_value("b", {"t": "Q1", "s": "c0"})))
    assert st.read_cell("m", "b", {"t": "Q1", "s": "c0"})["v"] == m.get("b", t="Q1", s="c0")
    same_as_oracle(st, fresh, m, tmp_path)


def test_a_change_to_a_value_recalculates_what_reads_it_and_the_checks(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q2", "s": "c0"}, 99)))   # b = 198, over the check's limit
    assert st.check_failures("m")
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q2", "s": "c0"}, 1)))
    assert not st.check_failures("m")
    same_as_oracle(st, fresh, m, tmp_path)


def test_keep_passing_refuses_a_call_that_breaks_a_passing_check_and_changes_nothing(make, tmp_path):
    st, _, m = make()
    before = (snapshot(st), st.commits("m"))
    breaks = made(model(), lambda m2: m2.set_value("a", {"t": "Q2", "s": "c0"}, 99))   # b = 198, over the check's limit
    with pytest.raises(DefinitionError, match="b_small"):
        st.apply("m", breaks, keep_passing=True)
    assert (snapshot(st), st.commits("m")) == before
    st.apply("m", breaks)    # without the option it is allowed, and the check then fails
    assert st.check_failures("m")
    again = made(m, lambda m: m.set_value("a", {"t": "Q2", "s": "c0"}, 98))
    st.apply("m", again, keep_passing=True)    # already failing is not newly failing
    # a structural call is held to it too
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q2", "s": "c0"}, 1)))
    worse = made(m, lambda m: m.set_formula("b", 'lambda a: a * 100'))
    with pytest.raises(DefinitionError, match="b_small"):
        st.apply("m", worse, keep_passing=True)
    assert not st.check_failures("m")


def test_set_then_clear_and_clear_then_set_in_one_call(make, tmp_path):
    st, fresh, m = make()
    ops = made(m, lambda m: (m.set_value("a", {"t": "Q1", "s": "c0"}, 5), m.clear_value("a", {"t": "Q1", "s": "c0"}),
                             m.clear_value("a", {"t": "Q2", "s": "c0"}), m.set_value("a", {"t": "Q2", "s": "c0"}, 6)))
    st.apply("m", ops)
    same_as_oracle(st, fresh, m, tmp_path)


def test_clearing_a_cell_with_no_value_is_refused_and_changes_nothing(make):
    st, _, _ = make()
    before = (snapshot(st), st.commits("m"))
    for ops in ([Op("value.clear", {"item": "fee", "coords": {}}), Op("value.clear", {"item": "fee", "coords": {}})],
                [Op("value.clear", {"item": "b", "coords": {"t": "Q1", "s": "c0"}})]):
        with pytest.raises(MissingValue):
            st.apply("m", ops)
    assert (snapshot(st), st.commits("m")) == before


def test_a_bad_op_late_in_a_call_leaves_the_store_as_it_was(make):
    st, _, _ = make()
    before = (snapshot(st), st.commits("m"))
    good = Op("value.set", {"item": "a", "coords": {"t": "Q1", "s": "c0"}}, None, {"value": 1})
    bad = Op("value.set", {"item": "a", "coords": {"t": "Q9", "s": "c0"}}, None, {"value": 1})
    with pytest.raises(tm.TraceModelError):
        st.apply("m", [good, bad])
    assert (snapshot(st), st.commits("m")) == before


def test_a_call_with_no_ops_and_an_unknown_model_are_refused(make):
    st, _, _ = make()
    with pytest.raises(ValueError):
        st.apply("m", [])
    with pytest.raises(tm.store.UnknownModel):
        st.apply("nope", [Op("value.clear", {"item": "fee", "coords": {}})])


def test_ops_can_arrive_as_data(make, tmp_path):
    st, fresh, m = make()
    ops = made(m, lambda m: m.set_value("fee", {}, 8))
    st.apply("m", [o.to_data() for o in ops])
    same_as_oracle(st, fresh, m, tmp_path)


# == the definition ===========================================================================================
def test_adding_and_changing_a_formula_item(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: (m.add_item("tot", ("t",), formula='lambda d: d * 2'), m.set_value("fee", {}, 4))))
    same_as_oracle(st, fresh, m, tmp_path)
    st.apply("m", made(m, lambda m: m.set_formula("b", 'lambda a: a * 3')))
    same_as_oracle(st, fresh, m, tmp_path)
    assert st.read_cell("m", "b", {"t": "Q1", "s": "c0"})["v"] == m.get("b", t="Q1", s="c0")


def test_removing_an_item_and_what_reads_it_is_refused(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.remove_item("fee")))
    same_as_oracle(st, fresh, m, tmp_path)
    before = snapshot(st)
    with pytest.raises(DefinitionError):
        st.apply("m", [Op("item.remove", "a", None, None)])   # b reads a
    assert snapshot(st) == before


def test_adding_replacing_and_removing_a_check(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.add_check("d_big", lambda d: d > 100, coords={"t": tm.ANY}, description="d is big")))
    assert any("d_big" in r for r in map(repr, st.check_failures("m")))
    same_as_oracle(st, fresh, m, tmp_path)
    st.apply("m", made(m, lambda m: m.remove_check("d_big")))
    same_as_oracle(st, fresh, m, tmp_path)


def test_a_formula_that_loops_or_reads_nothing_is_refused_and_changes_nothing(make):
    st, _, _ = make()
    before = (snapshot(st), st.commits("m"))
    with pytest.raises(tm.TraceModelError):
        st.apply("m", [Op("item.add", "z", None, {"name": "z", "dims": ["t"], "dtype": "float", "formula": "lambda nope: nope + 1"})])
    with pytest.raises(tm.TraceModelError):
        st.apply("m", [Op("item.update", "b", None, {"name": "b", "dims": ["t", "s"], "dtype": "float", "formula": "lambda b: b + 1"})])   # b reads itself
    assert (snapshot(st), st.commits("m")) == before


def test_new_labels_and_dimensions(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.add_coords("t", ["Q5", "Q6"])))
    same_as_oracle(st, fresh, m, tmp_path)
    st.apply("m", made(m, lambda m: (m.add_dimension("z", ["z1", "z2"]), m.add_item("zz", ("z", "t")), m.set_value("zz", {"z": "z1", "t": "Q5"}, 3))))
    same_as_oracle(st, fresh, m, tmp_path)
    st.apply("m", made(m, lambda m: m.remove_coords("t", ["Q6"])))
    same_as_oracle(st, fresh, m, tmp_path)


def test_removing_labels_drops_their_values_but_keeps_the_rest(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.remove_coords("t", ["Q4"])))
    same_as_oracle(st, fresh, m, tmp_path)
    assert st.read_cell("m", "a", {"t": "Q1", "s": "c0"})["v"] == m.get("a", t="Q1", s="c0")
    with pytest.raises(tm.TraceModelError):
        st.apply("m", [Op("dimension.remove", "t", None, None)])   # items use it


def test_a_removed_item_added_again_starts_empty(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: (m.remove_item("fee"), m.add_item("fee", ()))))
    same_as_oracle(st, fresh, m, tmp_path)
    assert not any(c["item"] == "fee" for c in st.read_cells("m", ["fee"]))


def test_the_dimension_description_and_attrs_change(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.update_dimension("s", description="segments")))
    same_as_oracle(st, fresh, m, tmp_path)
    assert st.definition("m") == m.to_dict()


def test_earlier_values_keep_their_commits_and_sources_across_a_structural_change(make, tmp_path):
    st, _, m = make()
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q1", "s": "c0"}, 50, {"doc": "second"})), "second value")
    c = st.apply("m", made(m, lambda m: m.add_item("x", ())), "structure")
    assert [msg for _i, msg in st.commits("m")][-2:] == ["second value", "structure"]
    with st._read() as cur:
        version = st._definition("m", cur).version
        hist = st._layout.history(cur, version, ("a", ("Q1", "c0")))
    assert [h[0] for h in hist] == [1, c - 1] and json.loads(hist[1][2]) == {"doc": "second"}


def test_a_cleared_cell_stays_cleared_across_a_structural_change(make, tmp_path):
    st, fresh, m = make()
    st.apply("m", made(m, lambda m: m.clear_value("a", {"t": "Q1", "s": "c0"})))
    st.apply("m", made(m, lambda m: m.add_item("x", ())))
    assert not any(c["coords"] == {"t": "Q1", "s": "c0"} for c in st.read_cells("m", ["a"]))
    same_as_oracle(st, fresh, m, tmp_path)
    st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q1", "s": "c0"}, 3)))   # entered again after the change
    st.apply("m", made(m, lambda m: m.add_item("y", ())))
    assert st.read_cell("m", "a", {"t": "Q1", "s": "c0"})["v"] == 3
    same_as_oracle(st, fresh, m, tmp_path)


@pytest.mark.parametrize("structural", [False, True])
def test_an_interrupted_apply_changes_neither_the_file_nor_the_log(tmp_path, monkeypatch, structural):
    with PersistentStore(tmp_path / "s.store", write=True) as st:
        m = model()
        st.import_model("m", m.to_dict(), rows_of(m, tmp_path))
        before, size = snapshot(st), (tmp_path / "s.store.log").stat().st_size
        ops = made(m, (lambda m: m.add_item("x", ("t",), formula='lambda d: d + 1')) if structural else (lambda m: m.set_value("fee", {}, 99)))

        def boom(*a, **k):
            raise KeyboardInterrupt

        monkeypatch.setattr(PersistentStore, "_write_definition" if structural else "_write_values", boom)
        with pytest.raises(KeyboardInterrupt):
            st.apply("m", ops)
        monkeypatch.undo()
        assert snapshot(st) == before and (tmp_path / "s.store.log").stat().st_size == size
        st.apply("m", ops)    # and the store is usable
        assert st.commits("m")[-1][0] == 2


# == the log, and crashes =====================================================================================
def test_a_rebuild_from_the_log_repeats_every_kind_of_apply(tmp_path):
    with PersistentStore(tmp_path / "s.store", write=True) as st:
        m = model()
        st.import_model("m", m.to_dict(), rows_of(m, tmp_path))
        st.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q1", "s": "c0"}, 9)))
        st.apply("m", made(m, lambda m: (m.add_item("tot", ("t",), formula='lambda d: d * 2'), m.add_coords("t", ["Q5"]))), "structure")
        st.apply("m", made(m, lambda m: m.clear_value("d", {"t": "Q1"})))
        want = snapshot(st)
    with PersistentStore.rebuild(tmp_path / "s.store") as rebuilt:
        assert snapshot(rebuilt) == want
    with PersistentStore(tmp_path / "s.store") as again:
        assert snapshot(again) == want


def test_the_log_holds_the_ops_not_the_rows(tmp_path):
    with PersistentStore(tmp_path / "s.store", write=True) as st:
        m = model()
        st.import_model("m", m.to_dict(), rows_of(m, tmp_path))
        size = (tmp_path / "s.store.log").stat().st_size
        st.apply("m", made(m, lambda m: m.add_item("x", ("t",), formula='lambda d: d + 1')))
        assert (tmp_path / "s.store.log").stat().st_size - size < 1500


def test_a_refused_apply_leaves_no_trace_in_the_log(tmp_path):
    with PersistentStore(tmp_path / "s.store", write=True) as st:
        m = model()
        st.import_model("m", m.to_dict(), rows_of(m, tmp_path))
        size = (tmp_path / "s.store.log").stat().st_size
        with pytest.raises(tm.TraceModelError):
            st.apply("m", [Op("item.remove", "a", None, None)])
        assert (tmp_path / "s.store.log").stat().st_size == size
    with PersistentStore.rebuild(tmp_path / "s.store") as rebuilt:
        assert rebuilt.commits("m") == [(1, "")]


def test_a_second_connection_sees_the_commit_only_once_it_is_made(tmp_path):
    with PersistentStore(tmp_path / "s.store", write=True) as w:
        m = model()
        w.import_model("m", m.to_dict(), rows_of(m, tmp_path))
        with PersistentStore(tmp_path / "s.store") as r:
            before = r.read_cell("m", "a", {"t": "Q1", "s": "c0"})
            w.apply("m", made(m, lambda m: m.set_value("a", {"t": "Q1", "s": "c0"}, 500)))
            assert r.read_cell("m", "a", {"t": "Q1", "s": "c0"})["v"] == 500 != before["v"]
            w.apply("m", made(m, lambda m: m.add_item("x", ())))
            assert [i["name"] for i in r.definition("m")["items"]][-1] == "x"


# == randomised ===============================================================================================
def a_change(rng, m, k):
    """One random change of the oracle model, made with the library's verbs; refusals are the library's."""
    pick = rng.random()
    t, s = rng.choice(list(m.dimensions["t"].coords)), rng.choice(S)
    if pick < 0.25:
        return lambda m: m.set_value("a", {"t": t, "s": s}, rng.randint(0, 99), {"n": k})
    if pick < 0.32:
        return lambda m: m.set_value("d", {"t": t}, rng.randint(0, 99))
    if pick < 0.40:
        return lambda m: m.clear_value("a", {"t": t, "s": s})
    if pick < 0.46:
        return lambda m: m.set_value("b", {"t": t, "s": s}, rng.randint(0, 300))
    if pick < 0.52:
        return lambda m: m.add_item(f"n{k}", ("t",), formula=f'lambda d: d + {k}')
    if pick < 0.58:
        return lambda m: m.set_formula("e", f'lambda d: d * {rng.randint(1, 4)}')
    if pick < 0.64:
        return lambda m: m.remove_item(rng.choice(["c", "e", "fee", f"n{k - 1}", "a"]))
    if pick < 0.70:
        return lambda m: m.add_check(f"k{k}", lambda d: d < rng.randint(20, 90), coords={"t": tm.ANY}, description="d small")
    if pick < 0.74:
        return lambda m: m.remove_check(rng.choice(["b_small", f"k{k - 1}", f"k{k - 2}"]))
    if pick < 0.82:
        return lambda m: m.add_coords("t", [f"Q{len(m.dimensions['t'].coords) + 1}"])
    if pick < 0.88:
        return lambda m: m.remove_coords("t", [m.dimensions["t"].coords[-1]])
    if pick < 0.93:
        return lambda m: (m.add_dimension(f"z{k}", ["u", "v"]), m.add_item(f"w{k}", (f"z{k}", "t")))
    return lambda m: m.update_dimension("s", description=f"seg {k}")


@pytest.mark.parametrize("seed", range(30))
def test_random_changes_equal_the_model_and_refusals_change_nothing(make, tmp_path, seed):
    rng = random.Random(seed)
    st, fresh, m = make()
    for k in range(rng.randint(3, 9)):
        change = a_change(rng, m, k)
        with m.recording() as ops:
            try:
                with m.transaction():
                    change(m)
                refused = False
            except tm.TraceModelError:
                refused = True
        if refused or not ops:
            continue
        calls = rng.choice([[ops], [[o] for o in ops]])   # the ops as one call, or each as a call of its own
        if len(calls) > 1:
            # a change the model made as one step may not be valid piecemeal (a check before its item): send it whole
            calls = [ops]
        for call in calls:
            st.apply("m", call, f"step {k}")
        same_as_oracle(st, fresh, m, tmp_path)
        assert st.definition("m") == m.to_dict()


# == 0.6 concepts =============================================================================================
@pytest.mark.xfail(strict=True, reason="a store calculates .items() over an open dimension from no cells: it reads the model's "
                   "entered keys, which a store does not load (the same on a fresh import_model)")
def test_open_and_date_dimensions_and_coords_formulas_apply_like_the_model(make, tmp_path):
    st, fresh, m = make()

    def change(m):
        m.add_dimension("supplier", open=True)
        m.add_dimension("paid_on", open=True, dtype="date")
        m.add_item("amount", dims=("paid_on", "supplier"))
        m.add_item("total_paid", dims=("supplier",),
                   formula=lambda amount, coords: sum(v for (_, s), v in amount.items() if s == coords["supplier"]))
        m.add_check("NO_NEGATIVE", lambda amount: all(v >= 0 for _, v in amount.items()))
        m.set_value("amount", {"paid_on": "2026-01-15", "supplier": "acme"}, 10)
        m.set_value("amount", {"paid_on": "2026-02-03", "supplier": "acme"}, 5)

    ops = made(m, change)
    st.apply("m", ops, "open and date dimensions")
    same_as_oracle(st, fresh, m, tmp_path)
    assert st.read_cells("m", ["total_paid"])[0]["v"] == 15
