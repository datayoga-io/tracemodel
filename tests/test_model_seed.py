"""The `Model` methods a store's calculation uses: values loaded without being recorded, and what a formula or a check reads."""

import tracemodel as tm


def model():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("sales", ("t",))
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula=lambda sales, cost: sales - cost)
    m.add_check("margin_positive", lambda margin: margin > 0, coords={"t": "Q1"})
    return m


def test_seed_loads_values_without_recording_or_recalculating_them():
    m = model()
    m.seed(entered=[("sales", {"t": "Q1"}, 100), ("cost", {"t": "Q1"}, 60)])
    assert m.get("margin", t="Q1") == 40
    m.seed(entered=[("sales", {"t": "Q1"}, 90)])          # a later seed does not recalculate what was read before
    assert m.get("sales", t="Q1") == 90


def test_seed_takes_a_calculated_value_as_given_and_replace_forgets_everything():
    m = model()
    m.seed(calculated=[("margin", {"t": "Q2"}, 7)])
    assert m.get("margin", t="Q2") == 7                    # not calculated: its inputs are not loaded
    m.seed(replace=True)
    try:
        m.get("margin", t="Q2")
    except tm.MissingValue:
        pass
    else:
        raise AssertionError("replace=True kept a calculated value")
    assert m.items["margin"].formula is not None and "margin_positive" in m.checks   # the definition stays


def test_cell_reads_lists_what_a_formula_reads_in_dimension_order_without_duplicates():
    m = model()
    assert sorted(m.cell_reads("margin", t="Q1")) == [("cost", ("Q1",)), ("sales", ("Q1",))]
    assert m.cell_reads("sales", t="Q1") == []             # an entered cell reads nothing


def test_check_reads_and_run_check_agree_with_running_the_check_in_the_model():
    m = model()
    m.seed(entered=[("sales", {"t": "Q1"}, 100), ("cost", {"t": "Q1"}, 60)])
    assert ("margin", ("Q1",)) in m.check_reads("margin_positive", {"t": "Q1"})
    assert m.run_check("margin_positive", {"t": "Q1"}).passed
    m.seed(entered=[("cost", {"t": "Q1"}, 160)], replace=True)
    m.seed(entered=[("sales", {"t": "Q1"}, 100)])
    assert not m.run_check("margin_positive", {"t": "Q1"}).passed
