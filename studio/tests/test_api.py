"""The studio's API over the sample model, and the sample itself."""

import json

import pytest
from fastapi.testclient import TestClient
from studio.app import create_app, open_studio, sample_studio
from studio.service import tables_of

import tracemodel as tm
from studio import sample


@pytest.fixture
def client():
    return TestClient(create_app(sample_studio("tester")))


def cells(client):
    return client.get("/api/cells").json()


def value(client, item, key):
    return cells(client)["cells"][item][key]["v"]


# == the sample ==
def test_the_sample_is_a_short_history_by_different_authors():
    repo = sample.build()
    log = repo.log()
    assert len(log) == 13
    assert {c.author for c in log} == {"modeler", "project-manager", "forecast-agent"}
    assert [c.at for c in reversed(log)] == sorted(c.at for c in log)  # in the order they happened


def test_the_sample_calculates_through_its_pointers():
    m = sample.build().model
    assert m.get("payment_date", line="L05") == __import__("datetime").date(2026, 8, 30)
    assert m.get("payment_amount", line="L05") == pytest.approx(2421)
    assert m.get("payment_amount", line="L08") == pytest.approx(307.74)
    assert m.get("engagement_amount", engagement="E03") == pytest.approx(3021)
    assert m.get("contract_committed", contract="C01") == pytest.approx(469)


def test_what_a_unit_type_is_used_for_is_in_the_model_not_in_the_formulas():
    m = sample.build().model
    assert m.get("unit_use", unit_type="Retail") == "retail"
    before = m.get("payment_amount", line="L03")  # priced per sqm of residential area
    m.set_value("unit_use", {"unit_type": "Studio"}, "retail", sample._source("unit_use"))
    assert m.get("payment_amount", line="L03") < before


# == reading ==
def test_the_model_lists_dimensions_items_checks_and_views(client):
    body = client.get("/api/model").json()
    assert body["title"] == sample.TITLE and body["branch"] == "main" and len(body["head"]) == 8
    assert [x["code"] for x in body["dimensions"]["project"]["labels"]] == ["PA", "PB"]
    assert body["dimensions"]["project"]["labels"][0]["description"] == "Harbour Quarter"
    pointer = body["items"]["line_engagement"]
    assert pointer["dtype"] == "ref" and pointer["ref"] == "engagement" and pointer["kind"] == "entered"
    amount = body["items"]["payment_amount"]
    assert amount["kind"] == "calc" and amount["formula"].startswith("lambda ") and amount["dims"] == ["line"]
    assert body["items"]["milestone_date"]["dtype"] == "date"
    assert body["dimensions"]["unit_type"]["title"] == "Unit type" and body["dimensions"]["project"]["title"] == "Project"
    assert body["items"]["site_area"]["description"] == "Site area"   # the name the grid shows
    assert body["items"]["site_area"]["note"] == "The plot the project is built on"
    assert {c["id"] for c in body["checks"]} == {"lines_have_terms", "milestones_dated", "within_contract_value"}
    assert [t["id"] for t in body["tables"]][:2] == ["project-unit_type", "project-milestone"]
    assert body["tables"][0]["title"] == "Project × Unit type"
    assert body["tables"][0]["levels"] is True   # the grid shows the model, each project and each unit type as rows
    assert body["items"]["vat_rate"]["dims"] == [] and body["items"]["fit_out_cost"]["dims"] == ["unit_type"]
    assert {v["id"] for v in body["views"]} == {"cashflow", "unitmix", "commitments"}


def test_the_cells_hold_every_item_by_key(client):
    body = cells(client)
    assert body["pending"] == []
    assert body["cells"]["payment_amount"]["L05"] == {"v": pytest.approx(2421)}
    assert body["cells"]["payment_date"]["L05"]["v"] == "2026-08-30"
    assert body["cells"]["unit_count"]["PA|Studio"]["v"] == 20
    assert body["cells"]["unit_count"]["PA|Penthouse"] == {"v": None, "nil": True}  # n/a
    assert body["cells"]["price_rate"]["L11"] == {"v": None}                          # not entered
    assert body["cells"]["engagement_amount"]["E06"]["v"] is None                     # reads a missing rate


def test_a_cell_says_who_entered_it_and_what_it_replaced(client):
    d = client.get("/api/cell", params={"item": "price_rate", "coords": json.dumps({"line": "L05"})}).json()
    assert d["kind"] == "entered" and d["v"] == 0.45
    assert d["source"] == {"document": "Contract", "section": "Payment terms", "url": "https://example.com/contract-payment-terms.pdf"}
    assert [(h["author"], h["value"]) for h in d["history"]] == [("forecast-agent", 0.45), ("forecast-agent", 0.4)]
    assert d["history"][1]["source"]["document"] == "Contract draft v1"
    assert d["history"][0]["message"] == "payment terms from the signed contracts"
    assert d["approved_by"] == "forecast-agent"


def test_a_calculated_cell_shows_its_formula_and_what_it_read(client):
    d = client.get("/api/cell", params={"item": "payment_date", "coords": json.dumps({"line": "L05"})}).json()
    assert d["kind"] == "calc" and "milestone_date" in d["formula"]
    reads = {(r["item"], tuple(r["coords"].values())): r["v"] for r in d["reads"]}
    assert reads[("line_engagement", ("L05",))] == "E03"
    assert reads[("engagement_project", ("E03",))] == "PA"
    assert reads[("milestone_date", ("PA", "Structure"))] == "2026-07-31"
    assert ("milestone_date", ("PB", "Structure")) not in reads  # only what it read, not what it could


def test_an_unknown_cell_is_a_404(client):
    assert client.get("/api/cell", params={"item": "nope", "coords": "{}"}).status_code == 404
    assert client.get("/api/cell", params={"item": "price_rate", "coords": "not json"}).status_code == 404


def test_the_checks_name_the_cells_that_fail(client):
    by_id = {c["id"]: c for c in client.get("/api/checks").json()}
    terms = by_id["lines_have_terms"]["failing"]
    assert [r["at"] for r in terms] == [{"line": "L11"}]
    assert terms[0]["cells"] == [{"item": "price_rate", "coords": {"line": "L11"}}]
    assert "price_rate" in terms[0]["why"] and "has no value" in terms[0]["why"]
    dated = by_id["milestones_dated"]["failing"]
    assert [r["at"] for r in dated] == [{"line": "L09"}]
    assert {"item": "milestone_date", "coords": {"project": "PB", "milestone": "Permit"}} in dated[0]["cells"]
    assert [r["at"] for r in by_id["within_contract_value"]["failing"]] == [{"contract": "C02"}]


# == changing ==
def put(client, item, coords, v=None, nil=False):
    return client.put("/api/value", json={"item": item, "coords": coords, "value": v, "nil": nil})


def test_a_change_recalculates_and_stays_pending_until_committed(client):
    assert put(client, "price_rate", {"line": "L11"}, 200).json() == {"ok": True}
    body = cells(client)
    assert "price_rate|L11" in body["pending"]
    assert body["cells"]["payment_amount"]["L11"]["v"] == 200
    assert body["cells"]["engagement_amount"]["E06"]["v"] == pytest.approx(400 + 1386 + 200)
    assert body["cells"]["contract_committed"]["C02"]["v"] == pytest.approx(3021 + 1495 + 1986)
    by_id = {c["id"]: c for c in client.get("/api/checks").json()}
    assert by_id["lines_have_terms"]["failing"] == []
    failing = by_id["within_contract_value"]["failing"][0]
    assert failing["at"] == {"contract": "C02"} and "against" in failing["why"]  # now over, not missing
    assert {(c["item"], tuple(c["coords"].values())) for c in failing["cells"]} == {
        ("contract_committed", ("C02",)), ("contract_value", ("C02",))}  # the two it compares, not their inputs


def test_changing_a_pointer_moves_a_line_to_another_project(client):
    before = value(client, "payment_amount", "L10")
    assert put(client, "engagement_project", {"engagement": "E06"}, "PA").status_code == 200
    assert value(client, "payment_amount", "L10") == pytest.approx(2421) and before == pytest.approx(1386)
    assert value(client, "payment_date", "L09") == "2026-03-20"  # now from project PA's Permit date


def test_a_pointer_must_name_a_real_label(client):
    r = put(client, "engagement_project", {"engagement": "E06"}, "PZ")
    assert r.status_code == 422 and "is not one of its labels" in r.json()["detail"]
    assert value(client, "engagement_project", "E06") == "PB"


def test_a_cell_can_be_marked_nil_or_cleared(client):
    assert put(client, "unit_count", {"project": "PA", "unit_type": "Retail"}, nil=True).status_code == 200
    assert cells(client)["cells"]["unit_count"]["PA|Retail"] == {"v": None, "nil": True}
    assert put(client, "unit_count", {"project": "PA", "unit_type": "Retail"}).status_code == 200  # cleared
    assert cells(client)["cells"]["unit_count"]["PA|Retail"] == {"v": None}


def test_a_bad_value_is_refused_with_a_reason(client):
    r = put(client, "date_offset_days", {"line": "L01"}, 2.5)
    assert r.status_code == 422 and "int" in r.json()["detail"]
    assert put(client, "milestone_date", {"project": "PA", "milestone": "Permit"}, "soon").status_code == 422


def test_discard_drops_the_changes(client):
    put(client, "price_rate", {"line": "L11"}, 200)
    assert client.post("/api/discard").json() == {"ok": True}
    body = cells(client)
    assert body["pending"] == [] and body["cells"]["price_rate"]["L11"] == {"v": None}


def test_a_commit_needs_a_message_and_keeps_the_change(client):
    put(client, "price_rate", {"line": "L11"}, 200)
    assert client.post("/api/commit", json={"message": " "}).status_code == 422
    done = client.post("/api/commit", json={"message": "L11 rate from the amendment"}).json()
    assert done["author"] == "tester" and done["changes"] == 1
    body = cells(client)
    assert body["pending"] == [] and body["cells"]["price_rate"]["L11"]["v"] == 200
    assert body["head"] == done["id"]
    log = client.get("/api/log").json()
    assert log[0]["message"] == "L11 rate from the amendment" and len(log) == 14
    d = client.get("/api/cell", params={"item": "price_rate", "coords": json.dumps({"line": "L11"})}).json()
    assert d["history"][0]["author"] == "tester" and d["approved_by"] == "tester"


def test_nothing_to_commit_is_refused(client):
    assert client.post("/api/commit", json={"message": "nothing"}).status_code == 422


def test_the_page_is_served(client):
    assert client.get("/").status_code == 200


# == the shape: rows (members) and columns (items) ==
def post(client, url, body):
    return client.post(url, json=body)


def test_a_row_is_added_with_its_pointer_and_stays_pending(client):
    r = post(client, "/api/members", {"dim": "line", "code": "L12", "description": "Extra fee", "values": {"line_engagement": "E03"}})
    assert r.status_code == 200
    body = cells(client)
    assert body["changes"] == 2 and "line_engagement|L12" in body["pending"]
    assert body["cells"]["line_engagement"]["L12"]["v"] == "E03"
    assert body["cells"]["price_rate"]["L12"] == {"v": None}
    assert "L12" in [x["code"] for x in client.get("/api/model").json()["dimensions"]["line"]["labels"]]
    checks = {c["id"]: c for c in client.get("/api/checks").json()}
    assert {"line": "L12"} in [r["at"] for r in checks["lines_have_terms"]["failing"]]  # what a new line is missing


def test_a_new_row_needs_a_new_code_and_a_real_pointer(client):
    assert post(client, "/api/members", {"dim": "line", "code": "L05"}).status_code == 422
    assert post(client, "/api/members", {"dim": "line", "code": " "}).status_code == 422
    bad = post(client, "/api/members", {"dim": "line", "code": "L13", "values": {"line_engagement": "E99"}})
    assert bad.status_code == 422 and "not one of its labels" in bad.json()["detail"]
    assert "L13" not in [x["code"] for x in client.get("/api/model").json()["dimensions"]["line"]["labels"]]  # all or none


def test_removing_a_row_says_what_it_takes_and_what_stops_it(client):
    free = client.get("/api/impact/member", params={"dim": "line", "code": "L11"}).json()
    assert free["pointed_by"] == [] and free["values"] >= 4
    held = client.get("/api/impact/member", params={"dim": "engagement", "code": "E03"}).json()
    assert {(p["item"], p["coords"]["line"]) for p in held["pointed_by"]} == {("line_engagement", "L04"), ("line_engagement", "L05")}
    refused = client.delete("/api/members", params={"dim": "engagement", "code": "E03"})
    assert refused.status_code == 422 and "still pointed at by" in refused.json()["detail"]
    assert client.delete("/api/members", params={"dim": "line", "code": "L11"}).status_code == 200
    assert "L11" not in [x["code"] for x in client.get("/api/model").json()["dimensions"]["line"]["labels"]]
    assert client.post("/api/discard").status_code == 200
    assert "L11" in [x["code"] for x in client.get("/api/model").json()["dimensions"]["line"]["labels"]]  # discard brings it back


def test_a_column_is_added_as_an_item_and_calculated_from_others(client):
    r = post(client, "/api/items", {"name": "area_gross", "dims": ["project", "unit_type"], "dtype": "float",
                                    "unit": "sqm", "description": "Floor area with 10% for walls",
                                    "formula": 'lambda area_total: area_total * 1.1'})
    assert r.status_code == 200
    item = client.get("/api/model").json()["items"]["area_gross"]
    assert item["kind"] == "calc" and item["unit"] == "sqm" and item["dims"] == ["project", "unit_type"]
    assert cells(client)["cells"]["area_gross"]["PA|Studio"]["v"] == pytest.approx(770)
    assert cells(client)["changes"] == 1


def test_a_column_that_cannot_be_made_says_why(client):
    assert post(client, "/api/items", {"name": "price_rate", "dims": ["line"]}).status_code == 422
    r = post(client, "/api/items", {"name": "bad", "dims": ["line"], "formula": 'lambda nothing: nothing'})
    assert r.status_code == 422 and "nothing" in r.json()["detail"]
    assert post(client, "/api/items", {"name": "p", "dims": ["line"], "dtype": "ref", "ref": "nowhere"}).status_code == 422


def test_a_column_is_changed_or_removed_only_when_nothing_reads_it(client):
    ok = client.patch("/api/items/price_rate", json={"description": "The line's rate", "unit": "percent or amount"})
    assert ok.status_code == 200
    item = client.get("/api/model").json()["items"]["price_rate"]
    assert item["description"] == "The line's rate" and item["unit"] == "percent or amount"
    impact = client.get("/api/impact/item", params={"name": "price_rate"}).json()
    assert "payment_amount" in impact["read_by"] and "lines_have_terms" in impact["read_by"] and impact["values"] == 10
    refused = client.delete("/api/items/price_rate")
    assert refused.status_code == 422
    assert client.delete("/api/items/project_location").status_code == 200
    assert "project_location" not in client.get("/api/model").json()["items"]


def test_a_formula_can_be_replaced_or_removed(client):
    assert client.patch("/api/items/area_total", json={"formula": 'lambda unit_count, area_per_unit: unit_count * area_per_unit + 1'}).status_code == 200
    assert cells(client)["cells"]["area_total"]["PA|Studio"]["v"] == 701
    assert client.patch("/api/items/area_total", json={"formula": "lambda nothing: nothing"}).status_code == 422
    assert cells(client)["cells"]["area_total"]["PA|Studio"]["v"] == 701  # the refused one changed nothing


# == opening a saved repo ==
def test_a_saved_repo_opens_with_tables_found_from_its_model_and_its_own_settings(tmp_path):
    path = tmp_path / "forecast"
    repo = tm.Repo.open(path, "tester")
    repo.model.add_dimension("region", ["N", "S"], "Region")
    repo.model.add_dimension("year", ["2026", "2027"])
    repo.model.add_item("target", ("region",), attrs={"unit": "units"})
    repo.model.add_item("sales", ("region", "year"))
    repo.commit("the model")
    assert open_studio(path).title == "forecast"   # no studio.json yet
    (path / "studio.json").write_text(json.dumps({"title": "Forecast", "views": sample.VIEWS[:1]}))
    body = TestClient(create_app(open_studio(path))).get("/api/model").json()
    assert body["title"] == "Forecast" and [v["id"] for v in body["views"]] == ["cashflow"]
    assert [(t["title"], t["levels"]) for t in body["tables"]] == [("Region × year", True)]   # target is the region level of it


# == found in review ==
def test_removing_an_item_that_holds_values_leaves_the_cells_readable(client):
    assert client.delete("/api/items/project_location").status_code == 200
    r = client.get("/api/cells")
    assert r.status_code == 200 and "project_location" not in r.json()["cells"]


def test_a_malformed_cell_request_is_a_404_not_a_500(client):
    for coords in ("{}", "[1]", "3", "not json"):
        assert client.get("/api/cell", params={"item": "payment_amount", "coords": coords}).status_code == 404


def test_a_write_from_another_origin_is_refused_but_the_page_itself_may_write(client):
    assert client.post("/api/discard", headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/discard", headers={"origin": "http://testserver"}).status_code == 200
    assert client.post("/api/discard").status_code == 200   # no Origin: not a browser page


def test_a_label_without_a_description_sends_none_not_its_code(client):
    labels = {l["code"]: l["description"] for l in client.get("/api/model").json()["dimensions"]["unit_type"]["labels"]}
    assert labels["Studio"] is None
    labels = {l["code"]: l["description"] for l in client.get("/api/model").json()["dimensions"]["project"]["labels"]}
    assert labels["PA"] == "Harbour Quarter"


def test_tables_found_from_unusual_models():
    m = tm.Model()
    m.add_dimension("line", ["L1"])
    m.add_dimension("year", ["2026"])
    m.add_item("rate", ())                      # no dimension, and no table wider than one dimension
    m.add_item("amt", ("line",))
    assert [(t["rows"], t["levels"]) for t in tables_of(m)] == [(["line"], True)]
    m.add_item("by_year", ("year", "line"))
    m.add_item("by_line_year", ("line", "year"))  # the same dimensions in another order: the same table
    assert [t["rows"] for t in tables_of(m)] == [["year", "line"]]
    assert tables_of(tm.Model()) == []


def test_a_studio_json_that_is_not_valid_says_so(tmp_path):
    (tmp_path / "studio.json").write_text("{nope")
    with pytest.raises(ValueError, match="not valid JSON"):
        open_studio(tmp_path)
    (tmp_path / "studio.json").write_text(json.dumps({"views": [{"id": "x"}]}))
    with pytest.raises(ValueError, match="should be"):
        open_studio(tmp_path)


# == branches ==
def branches(client):
    return {b["name"]: b for b in client.get("/api/branches").json()}


def branch_of(client):
    return client.get("/api/model").json()["branch"]


def edit(client, item="price_rate", line="L11", value=0.3):
    return client.put("/api/value", json={"item": item, "coords": {"line": line}, "value": value})


def test_branches_lists_main_and_current(client):
    got = branches(client)["main"]
    assert got["current"] and got["default"] and got["ahead"] == 0
    assert len(got["head"]) == 8 and got["author"] and got["message"]


def test_create_branch_checks_it_out_and_lists_ahead_zero(client):
    assert client.post("/api/branches", json={"name": "try-rates"}).status_code == 200
    assert branch_of(client) == "try-rates"
    got = branches(client)
    assert got["try-rates"]["current"] and got["try-rates"]["ahead"] == 0 and not got["main"]["current"]
    assert edit(client).status_code == 200
    client.post("/api/commit", json={"message": "try a rate"})
    assert branches(client)["try-rates"]["ahead"] == 1 and branches(client)["main"]["ahead"] == 0


def test_checkout_with_pending_changes_is_refused_422_and_stays_put(client):
    client.post("/api/branches", json={"name": "other"})
    client.post("/api/checkout", json={"name": "main"})
    edit(client)
    r = client.post("/api/checkout", json={"name": "other"})
    assert r.status_code == 422 and "pending" in r.json()["detail"]
    assert branch_of(client) == "main"
    client.post("/api/discard")
    assert client.post("/api/checkout", json={"name": "other"}).status_code == 200


@pytest.mark.parametrize("name", ["", "   ", "has space", "main", " lead"])
def test_branch_names_with_space_empty_or_duplicate_are_422(client, name):
    assert client.post("/api/branches", json={"name": name}).status_code == 422
    assert branch_of(client) == "main"


def test_delete_current_or_main_is_422_and_other_branch_is_removed(client):
    client.post("/api/branches", json={"name": "scratch"})
    assert client.delete("/api/branches", params={"name": "scratch"}).status_code == 422   # checked out
    client.post("/api/checkout", json={"name": "main"})
    assert client.delete("/api/branches", params={"name": "main"}).status_code == 422
    assert client.delete("/api/branches", params={"name": "scratch"}).status_code == 200
    assert "scratch" not in branches(client)
    assert client.delete("/api/branches", params={"name": "nope"}).status_code == 422


def test_a_slash_in_a_branch_name_works(client):
    assert client.post("/api/branches", json={"name": "feat/x"}).status_code == 200
    assert branch_of(client) == "feat/x"
    client.post("/api/checkout", json={"name": "main"})
    assert client.post("/api/checkout", json={"name": "feat/x"}).status_code == 200
    client.post("/api/checkout", json={"name": "main"})
    assert client.delete("/api/branches", params={"name": "feat/x"}).status_code == 200


# == pending changes, history, commit detail ==
def changes(client):
    return client.get("/api/changes").json()


def test_changes_lists_a_pending_value_with_before_and_after(client):
    assert changes(client)["rows"] == []
    edit(client, value=0.3)                       # L11 had no price rate
    edit(client, line="L05", value=0.5)           # L05 had 0.45
    edit(client, line="L05", value=0.55)          # a second edit of the same cell is still one change
    got = changes(client)
    assert got["branch"] == "main"
    rows = {r["title"]: r for r in got["rows"]}
    assert len(rows) == 2
    new = next(r for t, r in rows.items() if "L11" in t)
    old = next(r for t, r in rows.items() if "L05" in t)
    assert (new["kind"], new["change"], new["before"], new["after"]) == ("value", "added", None, 0.3)
    assert (old["change"], old["before"], old["after"]) == ("changed", 0.45, 0.55)
    assert "price_rate" in new["title"]


def test_an_edit_put_back_is_still_a_change_of_source(client):
    edit(client, line="L05", value=0.5)
    edit(client, line="L05", value=0.45)
    (row,) = changes(client)["rows"]
    assert row["before"] == row["after"] == 0.45 and row["note"] == "source changed"


def test_changes_is_empty_after_commit(client):
    edit(client)
    client.post("/api/commit", json={"message": "a rate"})
    assert changes(client)["rows"] == []


def test_commit_detail_has_rows_of_that_commit(client):
    edit(client)
    made = client.post("/api/commit", json={"message": "a rate"}).json()
    got = client.get(f"/api/commits/{made['id']}").json()
    assert got["message"] == "a rate" and got["author"] == "tester"
    assert [r["after"] for r in got["rows"]] == [0.3] and got["rows"][0]["kind"] == "value"


def test_log_of_another_branch(client):
    client.post("/api/branches", json={"name": "side"})
    edit(client)
    client.post("/api/commit", json={"message": "on side"})
    client.post("/api/checkout", json={"name": "main"})
    assert client.get("/api/log").json()[0]["message"] != "on side"
    assert client.get("/api/log", params={"branch": "side"}).json()[0]["message"] == "on side"


def test_unknown_commit_is_404(client):
    assert client.get("/api/commits/deadbeef").status_code == 404


def test_definition_changes_show_as_rows(client):
    client.patch("/api/items/price_rate", json={"description": "Rate"})
    row = changes(client)["rows"][0]
    assert row["kind"] == "item" and row["change"] == "changed" and "price_rate" in row["title"]


# == compare, review and merge ==
PROPOSAL = "agent/price-review"


def compare(client, branch=PROPOSAL):
    r = client.get("/api/compare", params={"branch": branch})
    assert r.status_code == 200, r.text
    return r.json()


def rule(client, action, scopes, note="", branch=PROPOSAL):
    return client.post("/api/review", json={"branch": branch, "action": action, "scopes": scopes, "note": note})


def merge(client, message="land it", branch=PROPOSAL):
    return client.post("/api/merge", json={"branch": branch, "message": message})


def rate(client, line):
    return value(client, "price_rate", line)


def test_the_sample_has_a_proposal_branch_by_an_agent(client):
    got = branches(client)[PROPOSAL]
    assert got["author"] == "agent" and got["ahead"] == 1 and not got["current"]
    assert branch_of(client) == "main"


def test_compare_lists_the_branch_changes_undecided(client):
    got = compare(client)
    assert (got["branch"], got["onto"], got["ahead"]) == (PROPOSAL, "main", 1)
    kinds = sorted(i["kind"] for i in got["items"])
    assert kinds == ["item", "value", "value"]
    assert all(i["decision"] is None and not i["own"] and i["author"] == "agent" for i in got["items"])
    assert got["mergeable"] is False and "accepted" in got["reason"]
    assert got["conflicts"] == []
    assert got["calculated"] and all({"target", "before", "after", "waiting"} <= c.keys() for c in got["calculated"])
    v = next(i for i in got["items"] if "L03" in i["target"])
    assert (v["before"], v["after"]) == (0.05, 0.04)


def test_accepting_marks_them_and_merge_lands_one_commit_on_main(client):
    before = len(client.get("/api/log").json())
    assert rule(client, "accept", ["*"]).status_code == 200
    got = compare(client)
    assert all(i["decision"] == "accepted" for i in got["items"]) and got["mergeable"] is True
    r = merge(client)
    assert r.status_code == 200 and r.json()["commit"]["message"] == "land it" and len(r.json()["landed"]) == 3
    assert rate(client, "L03") == 0.04 and rate(client, "L06") == 0.2
    assert len(client.get("/api/log").json()) == before + 1


def test_a_rejected_change_stays_on_the_branch(client):
    rule(client, "accept", ["*"])
    target = next(i["target"] for i in compare(client)["items"] if "L06" in i["target"])
    rule(client, "reject", [target], "too high")
    got = compare(client)
    assert {i["decision"] for i in got["items"]} == {"accepted", "rejected"}
    assert merge(client).status_code == 200
    assert rate(client, "L03") == 0.04 and rate(client, "L06") == 0.25
    assert any(i["decision"] == "rejected" and i["note"] == "too high" for i in compare(client)["items"])


def test_merge_with_nothing_accepted_is_422(client):
    r = merge(client)
    assert r.status_code == 422 and "accepted" in r.json()["detail"]
    assert rate(client, "L03") == 0.05


def test_merge_with_pending_changes_is_422(client):
    rule(client, "accept", ["*"])
    edit(client)
    assert merge(client).status_code == 422
    assert compare(client)["mergeable"] is False and "pending" in compare(client)["reason"]


def test_comment_needs_a_note_and_is_kept(client):
    target = compare(client)["items"][0]["target"]
    assert rule(client, "comment", [target], "  ").status_code == 422
    assert rule(client, "comment", [target], "why this rate?").status_code == 200
    got = next(i for i in compare(client)["items"] if i["target"] == target)
    assert got["decision"] is None and [c.endswith("why this rate?") for c in got["comments"]] == [True]


def test_unknown_action_or_branch_is_422(client):
    assert rule(client, "approve-ish", ["*"]).status_code == 422
    assert client.get("/api/compare", params={"branch": "nope"}).status_code in (404, 422)


def test_own_changes_are_flagged_own_and_merge(client):
    client.post("/api/branches", json={"name": "mine"})
    edit(client, line="L05", value=0.5)
    client.post("/api/commit", json={"message": "my rate"})
    got = compare(client, "mine")
    assert [i["own"] for i in got["items"]] == [True] and got["items"][0]["decision"] == "accepted"
    assert got["mergeable"] is True
    client.post("/api/checkout", json={"name": "main"})
    assert merge(client, "mine lands", "mine").status_code == 200
    assert rate(client, "L05") == 0.5


def test_conflict_is_listed_and_merge_refused(client):
    client.post("/api/branches", json={"name": "mine"})
    edit(client, line="L05", value=0.5)
    client.post("/api/commit", json={"message": "mine"})
    client.post("/api/checkout", json={"name": "main"})
    edit(client, line="L05", value=0.6)
    client.post("/api/commit", json={"message": "theirs"})
    got = compare(client, "mine")
    assert [c["target"] for c in got["conflicts"]] == ["value:price_rate[line=L05]"]
    assert (got["conflicts"][0]["base"], got["conflicts"][0]["ours"], got["conflicts"][0]["theirs"]) == (0.45, 0.5, 0.6)
    assert got["mergeable"] is False and "conflict" in got["reason"]
    r = merge(client, "x", "mine")
    assert r.status_code == 422 and "conflict" in r.json()["detail"]
    assert rate(client, "L05") == 0.6


def test_a_merge_that_breaks_a_check_is_422_and_changes_nothing(client):
    client.post("/api/branches", json={"name": "pricey"})
    edit(client, item="price_rate", line="L03", value=0.5)
    client.post("/api/commit", json={"message": "a big rate"})
    client.post("/api/checkout", json={"name": "main"})
    r = merge(client, "x", "pricey")
    assert r.status_code == 422 and "breaks checks" in r.json()["detail"]
    assert rate(client, "L03") == 0.05


# == found by the final review ==
def test_after_a_merge_compare_is_not_mergeable_and_merging_again_is_refused(client):
    rule(client, "accept", ["*"])
    assert merge(client).status_code == 200
    got = compare(client)
    assert got["items"] == [] and got["mergeable"] is False
    again = merge(client)
    assert again.status_code == 422 and "already" in again.json()["detail"]


def test_after_a_partial_merge_only_the_rejected_change_is_left(client):
    rule(client, "accept", ["*"])
    target = next(i["target"] for i in compare(client)["items"] if "L06" in i["target"])
    rule(client, "reject", [target])
    merge(client)
    got = compare(client)
    assert [i["target"] for i in got["items"]] == [target]
    assert got["mergeable"] is False and "accepted" in got["reason"]


def test_a_definition_change_that_the_summary_cannot_show_is_not_called_a_source_change(client):
    client.patch("/api/items/price_rate", json={"unit": "pct"})
    row = changes(client)["rows"][0]
    assert row["note"] != "source changed" and row["before"] != row["after"]


def test_a_new_label_shows_in_the_summary_of_its_dimension(client):
    client.post("/api/members", json={"dim": "line", "code": "L99", "description": "Spare"})
    row = next(r for r in changes(client)["rows"] if r["kind"] == "dimension")
    assert row["before"] != row["after"] and row["note"] != "source changed"


def test_the_pending_count_is_the_number_of_rows_in_the_drawer(client):
    edit(client, value=0.3)
    edit(client, value=0.31)
    assert cells(client)["changes"] == len(changes(client)["rows"]) == 1
