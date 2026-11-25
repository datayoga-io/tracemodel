"""The studio over models kept in a DuckDB file: the same grid, read-only, with a picker for the models in the file."""

import json
import sys

import pytest

pytest.importorskip("duckdb")

from fastapi.testclient import TestClient
from studio.app import create_app, open_duck_studio, sample_studio
from studio.duckstore import DuckStore

import tracemodel as tm
from studio import __main__ as cli
from studio import sample


def parts(model, tmp_path, name):
    model.to_jsonl(tmp_path / f"{name}.jsonl")
    return model.to_dict(), [json.loads(x) for x in (tmp_path / f"{name}.jsonl").read_text().splitlines()]


def small():
    m = tm.Model()
    m.add_dimension("t", ["A", "B"])
    m.add_item("n", ("t",), description="A number")
    m.set_value("n", {"t": "A"}, 7, {"document": "Doc"})
    return m


@pytest.fixture
def store(tmp_path):
    s = DuckStore(tmp_path / "models.duckdb", write=True)
    s.import_model("sample", *parts(sample.build().model, tmp_path, "a"), title="Payment forecast")
    s.import_model("small", *parts(small(), tmp_path, "b"))
    s.close()
    return DuckStore(tmp_path / "models.duckdb")


@pytest.fixture
def client(store):
    return TestClient(create_app(open_duck_studio(store, "sample", "tester"), store, "tester"))


# == the picker ==
def test_the_models_in_the_file_are_listed_with_the_open_one(client):
    r = client.get("/api/models").json()
    assert r["current"] == "sample"
    assert [(m["name"], m["title"]) for m in r["models"]] == [("sample", "Payment forecast"), ("small", "small")]
    assert r["models"][1]["cells"] == 1


def test_a_studio_without_a_file_has_no_models():
    c = TestClient(create_app(sample_studio("tester")))
    assert c.get("/api/models").json() == {"models": [], "current": None}
    assert c.post("/api/models/open", json={"name": "x"}).status_code == 404
    assert c.get("/api/model").json()["readOnly"] is False


def test_opening_another_model_swaps_what_the_grid_shows(client):
    assert client.get("/api/model").json()["title"] == "Payment forecast"
    assert client.post("/api/models/open", json={"name": "small"}).json()["title"] == "small"
    d = client.get("/api/model").json()
    assert d["title"] == "small" and list(d["items"]) == ["n"] and d["readOnly"] is True
    assert client.get("/api/cells").json()["cells"]["n"]["A"]["v"] == 7
    assert client.get("/api/models").json()["current"] == "small"


def test_an_unknown_model_is_a_404_and_changes_nothing(client):
    r = client.post("/api/models/open", json={"name": "nope"})
    assert r.status_code == 404 and "nope" in r.json()["detail"]
    assert client.get("/api/model").json()["title"] == "Payment forecast"


# == the grid is the same grid ==
def test_the_model_reads_like_the_one_it_was_stored_from(client):
    direct = TestClient(create_app(sample_studio("tester")))
    mine, theirs = client.get("/api/model").json(), direct.get("/api/model").json()
    assert mine["items"] == theirs["items"] and mine["dimensions"] == theirs["dimensions"] and mine["checks"] == theirs["checks"]
    cells = client.get("/api/cells").json()["cells"]
    assert cells["payment_amount"]["L05"]["v"] == pytest.approx(2421)       # a calculated cell, through its pointers
    one = client.get("/api/cell", params={"item": "payment_amount", "coords": json.dumps({"line": "L05"})}).json()
    assert one["formula"] and one["reads"]                                   # its formula and what it read, as in the sample
    assert client.get("/api/checks").status_code == 200 and client.get("/api/log").json()[0]["message"].startswith("Loaded sample")


# == read-only ==
@pytest.mark.parametrize("method, url, body", [
    ("put", "/api/value", {"item": "payment_amount", "coords": {"line": "L05"}, "value": 1}),
    ("post", "/api/commit", {"message": "x"}),
    ("post", "/api/branches", {"name": "b"}),
    ("post", "/api/discard", None),
    ("delete", "/api/items/payment_amount", None),
])
def test_every_change_is_refused_and_says_why(client, method, url, body):
    r = getattr(client, method)(url, **({"json": body} if body is not None else {}))
    assert r.status_code == 405 and "read-only" in r.json()["detail"]


def test_a_refused_change_leaves_the_model_alone(client):
    before = client.get("/api/cells").json()["cells"]["payment_amount"]["L05"]["v"]
    client.put("/api/value", json={"item": "payment_amount", "coords": {"line": "L05"}, "value": 1})
    assert client.get("/api/cells").json()["cells"]["payment_amount"]["L05"]["v"] == before
    assert client.get("/api/changes").json()  # still readable


# == the command ==
def run(monkeypatch, *args):
    served = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: served.update(app=app, **kw))
    monkeypatch.setattr(sys, "argv", ["tracemodel-studio", *args])
    cli.main()
    return served


def test_the_command_imports_runs_then_serves_the_first_model(monkeypatch, tmp_path, capsys):
    run_dir = tmp_path / "run7"
    run_dir.mkdir()
    definition, rows = parts(small(), tmp_path, "r")
    (run_dir / "model.json").write_text(json.dumps(definition))
    (run_dir / "values.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    served = run(monkeypatch, "--duckdb", str(tmp_path / "f.duckdb"), "--import", str(run_dir))
    assert "added run7" in capsys.readouterr().out
    c = TestClient(served["app"])
    assert c.get("/api/models").json()["current"] == "run7" and c.get("/api/model").json()["readOnly"] is True


def test_the_command_opens_the_named_model(monkeypatch, store, tmp_path):
    served = run(monkeypatch, "--duckdb", str(store.path), "--model", "small")
    assert TestClient(served["app"]).get("/api/models").json()["current"] == "small"


@pytest.mark.parametrize("args, message", [
    (["--import", "somewhere"], "--import needs --duckdb"),
    (["a-repo", "--duckdb", "f.duckdb"], "not both"),
])
def test_the_command_refuses_a_confused_line(monkeypatch, capsys, args, message):
    with pytest.raises(SystemExit):
        run(monkeypatch, *args)
    assert message in capsys.readouterr().err


def test_the_command_says_when_the_file_or_model_is_wrong(monkeypatch, store, tmp_path, capsys):
    with pytest.raises(SystemExit):
        run(monkeypatch, "--duckdb", str(tmp_path / "nope.duckdb"))
    assert "no DuckDB file" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(monkeypatch, "--duckdb", str(store.path), "--model", "nope")
    err = capsys.readouterr().err
    assert "no model 'nope'" in err and "sample, small" in err


# == cells come a table at a time ==
def test_cells_can_be_asked_for_by_item(client):
    everything = client.get("/api/cells").json()
    some = client.post("/api/cells/items", json={"items": ["payment_amount", "no_such_item"]}).json()
    assert list(some["cells"]) == ["payment_amount"]                      # an unknown name is skipped
    assert some["cells"]["payment_amount"] == everything["cells"]["payment_amount"]
    assert some["pending"] == everything["pending"] and some["head"] == everything["head"]
    assert client.post("/api/cells/items", json={"items": []}).json()["cells"] == {}
    assert len(everything["cells"]) > 1                                    # the full call still gives every item


def test_asking_for_cells_is_allowed_on_a_read_only_model(client):
    assert client.post("/api/cells/items", json={"items": ["payment_amount"]}).status_code == 200


def test_a_large_item_sends_only_the_cells_that_exist(client, monkeypatch):
    client.post("/api/models/open", json={"name": "small"})
    assert client.post("/api/cells/items", json={"items": ["n"]}).json()["cells"]["n"] == {"A": {"v": 7}, "B": {"v": None}}   # a blank for each combination
    monkeypatch.setattr("studio.service.DENSE_LIMIT", 1)
    assert client.post("/api/cells/items", json={"items": ["n"]}).json()["cells"]["n"] == {"A": {"v": 7}}                      # only what was entered
