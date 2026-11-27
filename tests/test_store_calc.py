"""The calculation core over an in-memory state reader: no database, only what the reader is asked and what comes back."""

import json

import pytest

import tracemodel as tm
from tracemodel import errors
from tracemodel.store import calc

Key = tuple[str, tuple[str, ...]]


def k(item: str, label: str = "Q1") -> Key:
    return item, (label,)


class FakeState:
    """Entered values, calculated values and edges kept in dicts, answering the way `calc.StateReader` says."""

    def __init__(self, model: tm.Model):
        self.d = calc.Definition(model, {n: list(i.dims) for n, i in model.items.items()})
        self.values: dict[Key, object] = {}                       # tm.NIL, a value, or {"formula": ...}
        self.calc: dict[Key, tuple[str, object]] = {}
        self.edges: dict[Key, set[Key]] = {}                      # source cell -> cells that read it

    def definition(self):
        return self.d

    def entered(self, keys):
        return {key: self.values[key] for key in keys if key in self.values}

    def calculated(self, keys):
        return {key: self.calc[key] for key in keys if key in self.calc}

    def dependents(self, changed):
        seen, todo = set(changed), list(changed)
        while todo:
            for dst in self.edges.get(todo.pop(), ()):
                if dst not in seen:
                    seen.add(dst)
                    todo.append(dst)
        return seen, []

    def check_runs(self, keys):
        return {}

    def store(self, w: calc.CellWrites) -> None:
        """What a backend does with the rows it is given."""
        for src, dsts in list(self.edges.items()):
            self.edges[src] = {dst for dst in dsts if dst not in w.drop_edges_to}
        for r in w.rows:
            self.calc[(r["item"], tuple(json.loads(r["ckey"])))] = (r["state"], r["err"] if r["state"] == "error" else r["value"])
        for e in w.edges:
            self.edges.setdefault((e["src_item"], tuple(json.loads(e["src_key"]))), set()).add(
                (e["dst_item"], tuple(json.loads(e["dst_key"]))))

    def load(self) -> None:
        """Calculate every formula cell, as loading a model does."""
        m = self.d.model
        cells = {(n, (label,)) for n, i in m.items.items() if i.formula is not None for label in m.dimensions["t"].coords}
        results, _, reads, _ = calc.compute(self, self.d, cells, [], lambda key: key not in self.calc)
        self.store(calc.cell_writes(self, 1, results, reads, fresh=True, formula_changed=()))

    def write(self, changed: list[Key], own_formula: set[Key] = frozenset(), commit: int = 2) -> list[calc.CellWrites]:
        """Recalculate after the values were changed, storing each chunk as the caller must."""
        out = []
        for w in calc.recalculate(self, commit, changed, set(own_formula)):
            self.store(w)
            out.append(w)
        return out


def model() -> tm.Model:
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2"])
    m.add_item("price", ("t",))
    m.add_item("units", ("t",))
    m.add_item("sales", ("t",), formula='lambda x: x["price"] * x["units"]')
    m.add_item("bonus", ("t",), formula='lambda x: x["sales"] / 10')
    m.add_item("other", ("t",), formula='lambda x: x["units"] + 1')
    m.add_item("loose", ("t",))
    return m


@pytest.fixture
def state():
    s = FakeState(model())
    s.values.update({k("price"): 4, k("units"): 5, k("price", "Q2"): 3, k("units", "Q2"): 2})
    s.load()
    return s


def test_a_change_recalculates_exactly_its_dependents(state):
    assert state.calc[k("bonus")] == ("value", 2.0)
    state.values[k("price")] = 10
    writes = state.write([k("price")])

    stored = {(r["item"], r["ckey"]): r["value"] for w in writes for r in w.rows}
    assert stored == {("sales", '["Q1"]'): 50, ("bonus", '["Q1"]'): 5.0}   # not Q2, and not `other`, which does not read price
    assert state.calc[k("bonus")] == ("value", 5.0)
    assert state.calc[k("bonus", "Q2")] == ("value", 0.6)
    assert all(not w.edges and not w.drop_edges_to for w in writes)   # a plain value changes no edges


def test_a_cell_that_becomes_missing_is_tombstoned(state):
    del state.values[k("units")]
    state.write([k("units")])
    assert state.calc[k("sales")][0] == "missing"
    assert state.calc[k("bonus")][0] == "missing"
    assert state.calc[k("other")][0] == "missing"
    assert state.calc[k("sales", "Q2")] == ("value", 6)   # the other quarter is left alone


def test_a_formula_that_errors_stores_its_error_as_that_cells_error(state):
    state.values[k("units")] = "ten"   # a text where the formula multiplies a number: it fails when run
    state.write([k("units")])
    status, message = state.calc[k("sales")]
    assert status == "error" and message
    assert state.calc[k("bonus")][0] == "error"


def test_a_formula_the_guard_refuses_is_stored_as_that_cells_error(state):
    state.values[k("loose")] = {"formula": {"python": "lambda x: __import__('os').getcwd()"}}
    state.write([k("loose")], own_formula={k("loose")})
    status, message = state.calc[k("loose")]
    assert status == "error" and message.startswith("DefinitionError")


def test_a_cell_that_reads_a_refused_formula_is_an_error_too(state):
    state.values[k("loose")] = {"formula": {"python": "lambda x: type(x)"}}
    state.values[k("units")] = {"formula": {"python": "lambda x: x['loose'] + 1"}}
    state.edges[k("loose")] = {k("units")}
    state.write([k("loose")], own_formula={k("loose")})
    assert state.calc[k("loose")][0] == "error"
    assert state.calc[k("units")][0] == "error" and "refused" in state.calc[k("units")][1]
    assert state.calc[k("sales")][0] == "error"


def test_a_cycle_across_cell_formulas_is_refused():
    m = tm.Model()
    m.add_dimension("t", ["Q1"])
    m.add_item("p", ("t",))
    m.add_item("q", ("t",))
    s = FakeState(m)
    s.values[k("q")] = {"formula": {"python": "lambda x: x['p'] + 1"}}
    s.edges[k("p")] = {k("q")}   # q reads p, from an earlier write
    s.values[k("p")] = {"formula": {"python": "lambda x: x['q'] + 1"}}   # and now p reads q
    with pytest.raises(errors.DefinitionError, match="circular formula"):
        s.write([k("p")], own_formula={k("p")})
