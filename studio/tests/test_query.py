"""The Query tab's engine: a pivot of measures over dimensions with filters, and the saved ones (a studio's own file, never the model)."""

import json

import pytest
from fastapi.testclient import TestClient
from studio.app import create_app, open_store_studio, open_studio
from studio.service import Studio

import tracemodel as tm
from studio import query as qry
from tracemodel.store.persistent import PersistentStore


def model():
    """sales and cost by company and period, a rate by currency alone, and a text item: made up for these tests."""
    repo = tm.Repo.memory("tester")
    m = repo.model
    m.add_dimension("company", ["acme", "bolt", "core"])
    m.add_dimension("period", ["P1", "P2", "P3"])
    m.add_dimension("ccy", ["X", "Y"])
    m.add_item("sales", ("company", "period"))
    m.add_item("cost", ("company", "period"))
    m.add_item("rate", ("ccy",))
    m.add_item("note", ("company",), dtype=str)
    src = {"document": "Doc"}
    for company, vals in {"acme": (10, 20, 30), "bolt": (1, 2, None), "core": (5, None, 7)}.items():
        for p, v in zip(("P1", "P2", "P3"), vals, strict=True):
            if v is not None:
                m.set_value("sales", {"company": company, "period": p}, v, src)
                m.set_value("cost", {"company": company, "period": p}, v / 2, src)
    m.set_value("rate", {"ccy": "X"}, 1.5, src)
    m.set_value("rate", {"ccy": "Y"}, 2.5, src)
    m.set_value("note", {"company": "acme"}, "first", src)
    repo.commit("load")
    return repo


def studio():
    return Studio(model(), "Test", [])


def post(c, **body):
    return c.post("/api/query", json=body)


@pytest.fixture
def client():
    return TestClient(create_app(studio()))


def grid(r):
    """The answer as {(row key..., column header...): value}."""
    d = r.json()
    return {(*row["key"], *col["header"]): v for row in d["data"] for col, v in zip(d["columns"], row["values"], strict=True) if v is not None}


# == a pivot ==
def test_measures_summed_by_a_row_dimension(client):
    r = post(client, measures=["sales"], rows=["company"])
    assert r.status_code == 200
    d = r.json()
    assert d["rows"] == ["company"] and [c["header"] for c in d["columns"]] == [["sales"]]
    assert [(x["key"], x["values"]) for x in d["data"]] == [(["acme"], [60.0]), (["bolt"], [3.0]), (["core"], [12.0])]   # in the dimension's own order
    assert d["scanned"] == 7 and d["truncated"] is False and d["notes"] == []


def test_columns_go_over_the_measures(client):
    got = grid(post(client, measures=["sales", "cost"], rows=["company"], columns=["period"]))
    assert got[("acme", "P1", "sales")] == 10 and got[("acme", "P1", "cost")] == 5 and got[("acme", "P3", "sales")] == 30
    assert ("bolt", "P3", "sales") not in got            # no cell, no value
    d = post(client, measures=["sales", "cost"], rows=["company"], columns=["period"]).json()
    assert [c["header"] for c in d["columns"]][:4] == [["P1", "sales"], ["P1", "cost"], ["P2", "sales"], ["P2", "cost"]]


def test_a_dimension_the_item_lacks_is_blank_and_filters_on_it_do_not_apply(client):
    d = post(client, measures=["sales", "rate"], rows=["ccy"]).json()
    by = {tuple(x["key"]): x["values"] for x in d["data"]}   # sales has no ccy: its total lands on the blank row
    assert by[("",)] == [75.0, None] and by[("X",)] == [None, 1.5] and by[("Y",)] == [None, 2.5]
    narrowed = grid(post(client, measures=["sales"], rows=["company"], where={"ccy": ["X"]}))   # sales has no ccy: the filter leaves it alone
    assert narrowed[("acme", "sales")] == 60


def test_a_filter_keeps_only_the_labels_asked_for(client):
    got = grid(post(client, measures=["sales"], rows=["company"], columns=["period"], where={"company": ["acme", "core"], "period": ["P1", "P3"]}))
    assert got == {("acme", "P1", "sales"): 10, ("acme", "P3", "sales"): 30, ("core", "P1", "sales"): 5, ("core", "P3", "sales"): 7}


@pytest.mark.parametrize("how, want", [("sum", 60), ("count", 3), ("min", 10), ("max", 30), ("avg", 20)])
def test_how_to_combine_cells(client, how, want):
    assert grid(post(client, measures=["sales"], rows=["company"], where={"company": ["acme"]}, how=how))[("acme", "sales")] == want


def test_text_is_counted_but_not_summed(client):
    r = post(client, measures=["note", "sales"], rows=["company"], where={"company": ["acme"]})
    assert r.json()["notes"] == ["note: text values are left out of a sum (use count)"]
    assert grid(post(client, measures=["note"], rows=["company"], how="count"))[("acme", "note")] == 1


def test_nothing_asked_is_an_empty_answer(client):
    d = post(client).json()
    assert d["data"] == [] and d["columns"] == [] and d["scanned"] == 0


def test_a_query_that_is_not_one_is_refused_with_a_reason(client):
    for body, why in [({"measures": ["nope"]}, "no item 'nope'"), ({"rows": ["nope"]}, "no dimension 'nope'"),
                      ({"rows": ["company"], "columns": ["company"]}, "both rows and columns"), ({"how": "median"}, "how is one of"),
                      ({"measures": ["sales"], "where": {"nope": ["a"]}}, "no dimension 'nope' to filter")]:
        r = post(client, **body)
        assert r.status_code == 422 and why in r.json()["detail"], (body, r.json())


def test_a_big_query_stops_and_says_so(client, monkeypatch):
    monkeypatch.setattr(qry, "MAX_SCAN", 3)
    d = post(client, measures=["sales"], rows=["company"]).json()
    assert d["truncated"] is True and d["scanned"] <= 3 and any("stopped after 3 cells" in n for n in d["notes"])


# == the same answer from a store, asking it only for what it needs ==
@pytest.fixture
def stored(tmp_path):
    model().model.to_jsonl(tmp_path / "v.jsonl")
    rows = [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]
    with PersistentStore(tmp_path / "s.sqlite", write=True) as w:
        w.import_model("t", model().model.to_dict(), rows, title="Test")
    return PersistentStore(tmp_path / "s.sqlite")


def test_a_store_answers_as_a_model_in_memory_does(stored):
    asks = [{"measures": ["sales", "cost"], "rows": ["company"], "columns": ["period"]},
            {"measures": ["sales", "rate"], "rows": ["ccy"], "where": {"company": ["acme"]}},
            {"measures": ["sales"], "rows": ["period"], "where": {"company": ["core", "bolt"]}, "how": "avg"}]
    here, there = TestClient(create_app(studio())), TestClient(create_app(open_store_studio(stored, "t", "tester"), stored, "tester"))
    for ask in asks:
        a, b = post(here, **ask).json(), post(there, **ask).json()
        assert {k: a[k] for k in ("rows", "columns", "data", "scanned")} == {k: b[k] for k in ("rows", "columns", "data", "scanned")}


def test_a_store_is_asked_for_the_cells_that_match_not_the_item(stored, monkeypatch):
    seen = []
    real = PersistentStore.read_cells

    def spy(self, name, items, **kw):
        seen.append((list(items), kw.get("where"), kw.get("limit")))
        return real(self, name, items, **kw)

    monkeypatch.setattr(PersistentStore, "read_cells", spy)
    c = TestClient(create_app(open_store_studio(stored, "t", "tester"), stored, "tester"))
    post(c, measures=["sales", "rate"], rows=["company"], where={"company": ["acme"], "ccy": ["X"]})
    assert seen[0][:2] == (["sales"], {"company": ["acme"]}) and seen[1][:2] == (["rate"], {"ccy": ["X"]}) and seen[0][2] > 1000


def test_a_read_only_store_still_answers_and_keeps_views_but_changes_no_model(stored):
    c = TestClient(create_app(open_store_studio(stored, "t", "tester"), stored, "tester"))
    assert post(c, measures=["sales"]).status_code == 200
    assert c.post("/api/queries", json={"title": "x", "query": {"measures": ["sales"]}}).status_code == 200
    assert c.put("/api/value", json={"item": "sales", "coords": {"company": "acme", "period": "P1"}, "value": 1}).status_code == 405


# == saved queries ==
def test_a_query_is_saved_listed_replaced_and_dropped(client):
    assert client.get("/api/queries").json() == []
    kept = client.post("/api/queries", json={"title": "  Sales   by company ", "query": {"measures": ["sales"], "rows": ["company"]}}).json()
    assert kept["title"] == "Sales by company" and kept["query"] == {"measures": ["sales"], "rows": ["company"], "columns": [], "where": {}, "how": "sum"}
    assert client.get("/api/queries").json() == [kept] and client.get("/api/model").json()["queries"] == [kept]
    again = client.post("/api/queries", json={"id": kept["id"], "title": "Sales", "query": {"measures": ["sales", "cost"], "rows": ["company"]}}).json()
    assert again["id"] == kept["id"] and [x["title"] for x in client.get("/api/queries").json()] == ["Sales"]
    assert client.delete(f"/api/queries/{kept['id']}").json() == {"ok": True} and client.get("/api/queries").json() == []


def test_a_saved_query_that_is_wrong_is_refused(client):
    assert client.post("/api/queries", json={"title": "", "query": {"measures": ["sales"]}}).status_code == 422
    assert client.post("/api/queries", json={"title": "x" * 200, "query": {"measures": ["sales"]}}).status_code == 422
    assert client.post("/api/queries", json={"title": "x", "query": {"measures": ["nope"]}}).status_code == 422
    assert client.post("/api/queries", json={"id": "nope", "title": "x", "query": {"measures": ["sales"]}}).status_code == 422
    assert client.delete("/api/queries/nope").status_code == 422
    assert client.get("/api/queries").json() == []


def test_saved_queries_of_a_repo_are_kept_in_its_studio_json(tmp_path):
    repo_dir = tmp_path / "repo"
    repo = tm.Repo.open(repo_dir, "tester")
    repo.model.add_dimension("t", ["A"])
    repo.model.add_item("n", ("t",))
    repo.commit("start")
    (repo_dir / "studio.json").write_text(json.dumps({"title": "Mine", "views": [{"id": "v", "title": "V", "items": ["n"]}]}))
    c = TestClient(create_app(open_studio(repo_dir, "tester")))
    kept = c.post("/api/queries", json={"title": "Q", "query": {"measures": ["n"], "rows": ["t"]}}).json()
    on_disk = json.loads((repo_dir / "studio.json").read_text())
    assert on_disk["title"] == "Mine" and on_disk["views"][0]["id"] == "v" and on_disk["queries"] == [kept]   # the rest of the file is left alone
    assert (repo_dir / "studio.json").stat().st_mode & 0o077 == 0
    reopened = TestClient(create_app(open_studio(repo_dir, "tester")))
    assert reopened.get("/api/queries").json() == [kept]


def test_saved_queries_of_a_store_sit_beside_it_per_model(stored, tmp_path):
    c = TestClient(create_app(open_store_studio(stored, "t", "tester"), stored, "tester"))
    kept = c.post("/api/queries", json={"title": "Q", "query": {"measures": ["sales"], "rows": ["company"]}}).json()
    side = tmp_path / "s.sqlite.studio.json"
    assert json.loads(side.read_text()) == {"models": {"t": {"queries": [kept]}}}
    again = TestClient(create_app(open_store_studio(stored, "t", "tester"), stored, "tester"))
    assert again.get("/api/queries").json() == [kept]


def test_a_studio_file_that_is_not_json_is_said_so(tmp_path):
    side = tmp_path / "x.json"
    side.write_text("{ nope")
    with pytest.raises(ValueError, match="not valid JSON"):
        qry.Settings(side).load()
