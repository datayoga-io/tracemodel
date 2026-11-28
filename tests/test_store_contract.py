"""What any storage engine must do. A new engine is added to `ENGINES` and runs the same tests."""

import json

import pytest

import tracemodel as tm
from tracemodel.store import NotCalculated, Store, UnknownModel, open_store

# name -> a function that makes a writable store in a folder
ENGINES = {
    "persistent": lambda tmp: open_store(tmp / "models.store", write=True),
}


def build():
    m = tm.Model()
    m.add_dimension("t", ["Q1", "Q2", "Q3"])
    m.add_item("sales", ("t",))
    m.add_item("cost", ("t",))
    m.add_item("margin", ("t",), formula=lambda x: x["sales"] - x["cost"])
    for t, sales, cost in (("Q1", 100, 60), ("Q2", 120, 70), ("Q3", 90, 95)):
        m.set_value("sales", {"t": t}, sales)
        m.set_value("cost", {"t": t}, cost)
    return m


def parts(model, tmp_path):
    model.to_jsonl(tmp_path / "v.jsonl")
    return model.to_dict(), [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]


@pytest.fixture(params=sorted(ENGINES))
def store(request, tmp_path):
    with ENGINES[request.param](tmp_path) as s:
        s.import_model("m", *parts(build(), tmp_path))
        yield s


def test_it_is_a_store(store):
    assert isinstance(store, Store)


def test_the_model_is_listed_and_comes_back(store, tmp_path):
    assert [m["name"] for m in store.models()] == ["m"]
    assert store.definition("m") == build().to_dict()
    assert store.repo("m").model.to_dict() == build().to_dict()


def test_an_unknown_model_is_unknown(store):
    with pytest.raises(UnknownModel):
        store.definition("nope")


def test_commits_are_a_numbered_line(store):
    commits = store.commits("m")
    assert commits and [c[0] for c in commits] == sorted(c[0] for c in commits)


def test_the_latest_value_of_each_entered_cell(store):
    got = {(r["line_item"], r["coords"]["t"]): r["value"] for r in store.cells("m")}
    assert got[("sales", "Q2")] == 120 and got[("cost", "Q3")] == 95


def test_capabilities_name_only_what_is_filled_in(store):
    assert store.capabilities <= {"append", "read_cells", "read_cell", "check_failures"}


def test_reading_cells_by_query_agrees_with_the_model(store):
    if "read_cells" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    cells = {(c["item"], c["coords"]["t"]): c["v"] for c in store.read_cells("m", ["margin", "sales"])}
    assert cells[("margin", "Q1")] == 40 and cells[("margin", "Q3")] == -5 and cells[("sales", "Q1")] == 100
    only = store.read_cells("m", ["sales"], where={"t": ["Q2"]})
    assert [c["v"] for c in only] == [120]


def test_paging_covers_every_cell_once(store):
    if "read_cells" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    seen, after = [], None
    while True:
        page = store.read_cells("m", ["sales"], limit=2, after=after)
        if not page:
            break
        seen += [c["coords"]["t"] for c in page]
        after = store.cursor(page[-1])
    assert seen == ["Q1", "Q2", "Q3"]


def test_one_cell_says_where_it_came_from(store):
    if "read_cell" not in store.capabilities:
        pytest.skip("this engine does not answer queries")
    assert store.read_cell("m", "margin", {"t": "Q1"})["kind"] == "calc"
    assert store.read_cell("m", "sales", {"t": "Q1"})["v"] == 100


def test_a_commit_is_calculated_when_written(store):
    if "append" not in store.capabilities:
        pytest.skip("this engine is not written to after the import")
    n = store.append("m", [{"line_item": "sales", "coords": {"t": "Q3"}, "value": 150}], "raise Q3")
    assert n == store.commits("m")[-1][0]
    got = {c["coords"]["t"]: c["v"] for c in store.read_cells("m", ["margin"])}
    assert got["Q3"] == 55


def test_not_calculated_is_an_error_class():
    assert issubclass(NotCalculated, RuntimeError)
