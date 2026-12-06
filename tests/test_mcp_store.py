"""The MCP server over a model in a persistent store: the repo server's tools, answering the same, read through the store's queries and
written through `Store.apply`. A model of any size is served without loading it."""

import json

import pytest

import tracemodel as tm

pytest.importorskip("mcp")

from tracemodel.mcp import store_tools
from tracemodel.mcp.server import Options, build_server, build_store_server, main
from tracemodel.store import open_store
from tracemodel.store.persistent import PersistentStore

SRC = {"document": "Report", "page": 3}


def memory_repo():
    r = tm.Repo.memory("agent")
    m = r.model
    with m.transaction():
        m.add_dimension("period", ["P1", "P2"])
        m.add_dimension("segment", ["A", "B"])
        m.add_item("revenue", ("segment", "period"))
        m.add_item("cost", ("segment", "period"), formula=lambda revenue: revenue * 0.5)
        m.add_item("total", ("period",), formula=lambda revenue: revenue.sel(segment="A") + revenue.sel(segment="B"))
        m.add_check("COST-LT-REV", coords={"period": tm.ANY, "segment": tm.ANY}, expect=lambda cost, revenue: cost < revenue)
        for p in ("P1", "P2"):
            m.set_value("revenue", {"segment": "A", "period": p}, 10.0, SRC)
            m.set_value("revenue", {"segment": "B", "period": p}, 30.0, SRC)
    r.commit("first model")
    return r


def text(result):
    assert not result.is_error, result.content
    return result.content[0].text


def error(result):
    assert result.is_error
    return result.content[0].text


@pytest.fixture
def stored(tmp_path):
    r = memory_repo()
    r.model.to_jsonl(tmp_path / "v.jsonl")
    rows = [json.loads(x) for x in (tmp_path / "v.jsonl").read_text().splitlines()]
    with open_store(tmp_path / "s.store", write=True) as w:
        w.import_model("m", r.model.to_dict(), rows, commits=["first model"])
    return tmp_path / "s.store"


@pytest.fixture
def pair(connect, stored):
    """The same model served from a repo and from a store."""
    store = open_store(stored, write=True)
    yield connect(build_server(memory_repo())), connect(build_store_server(store, "m", "agent")), store
    store.close()


def test_the_store_server_has_the_repo_servers_tools(pair):
    repo, st, _ = pair
    assert set(st.tools()) == set(repo.tools())


@pytest.mark.parametrize("args", [
    {}, {"depth": 0}, {"depth": 2}, {"scope": "items"}, {"scope": "dimensions"}, {"scope": "checks"}, {"scope": "ops"},
    {"scope": "item:cost"}, {"scope": "dimension:period"}, {"scope": "check:COST-LT-REV"},
    {"scope": "value:revenue[segment=A,period=P1]"},
])
def test_describe_says_what_the_repo_server_says(pair, args):
    repo, st, _ = pair
    assert text(st.call("describe", **args)) == text(repo.call("describe", **args))


def test_describe_a_value_names_its_source_and_a_missing_one_is_refused(pair):
    _, st, _ = pair
    assert json.loads(text(st.call("describe", scope="value:revenue[segment=A,period=P1]")))["new"]["source"] == SRC
    assert "no entered value" in error(st.call("describe", scope="value:cost[segment=A,period=P1]"))
    assert "more than one cell" in error(st.call("describe", scope="value:revenue[segment=A]"))


@pytest.mark.parametrize("args", [
    {"what": "cell", "item": "revenue", "coords": {"segment": "A", "period": "P1"}},
    {"what": "cell", "item": "cost", "coords": {"segment": "A", "period": "P1"}},
    {"what": "cell", "item": "total", "coords": {"period": "P2"}},
    {"what": "table", "item": "total"},
    {"what": "precedents", "item": "total", "coords": {"period": "P1"}},
    {"what": "dependents", "item": "revenue", "coords": {"segment": "A", "period": "P1"}},
    {"what": "precedents", "item": "total", "coords": {"period": "P1"}, "deep": True},
    {"what": "evaluate", "formula": 'lambda revenue, cost: revenue - cost'},
])
def test_query_says_what_the_repo_server_says(pair, args):
    repo, st, _ = pair
    assert text(st.call("query", **args)) == text(repo.call("query", **args))


def test_query_a_slice_has_the_cells_of_the_items_and_their_sources(pair):
    repo, st, _ = pair
    got = sorted(text(st.call("query", what="slice", items=["revenue", "total"], coords={"period": "P1"}, sources=True)).splitlines())
    want = sorted(text(repo.call("query", what="slice", items=["revenue", "total"], coords={"period": "P1"}, sources=True)).splitlines())
    assert got == want
    by_dim = text(st.call("query", what="slice", coords={"segment": "A"})).splitlines()
    assert len(by_dim) == 4 and all("segment=A" in line for line in by_dim)      # revenue and cost at two periods, and nothing else


def test_query_with_some_dims_lists_the_cells_that_match(pair):
    _, st, _ = pair
    out = text(st.call("query", what="cell", item="revenue", coords={"segment": "A"})).splitlines()
    assert len(out) == 2 and all("segment=A" in line for line in out)


def test_query_errors_name_what_is_wrong(pair):
    _, st, _ = pair
    assert "needs item" in error(st.call("query", what="table"))
    assert "nope" in error(st.call("query", what="cell", item="nope", coords={}))
    assert "no dimension" in error(st.call("query", what="slice", coords={"nope": "x"}))


def test_check_counts_runs_and_lists_failures(pair):
    _, st, store = pair
    assert text(st.call("check")).startswith("4/4 check runs passed, 0 failing")
    store.apply("m", [tm.ops.Op("value.set", {"item": "revenue", "coords": {"segment": "A", "period": "P1"}}, None, {"value": -4.0})])
    out = text(st.call("check")).splitlines()
    assert out[0].startswith("3/4") and out[1].startswith("FAIL COST-LT-REV[period=P1, segment=A]")
    assert text(st.call("check", scope="COST-LT-REV")).startswith("3/4")
    assert "no check" in error(st.call("check", scope="nope"))


def test_log_show_and_history(pair):
    _, st, store = pair
    store.apply("m", [tm.ops.Op("value.set", {"item": "revenue", "coords": {"segment": "A", "period": "P1"}}, None, {"value": 12.0, "source": SRC})], "revised")
    log = text(st.call("log")).splitlines()
    assert log[0].endswith("revised") and log[1].endswith("first model")
    shown = text(st.call("log", what="show", ref="2"))
    assert "revised" in shown and "revenue[segment=A, period=P1] = 12.0" in shown
    hist = text(st.call("log", what="history", item="revenue", coords={"segment": "A", "period": "P1"}))
    assert "= 10.0" in hist and "= 12.0" in hist and "revised" in hist
    assert "not available" in error(st.call("log", what="diff", ref="1"))
    assert "no commit 9" in error(st.call("log", what="show", ref="9"))


def test_status_names_the_store_the_model_and_the_head(pair):
    _, st, _ = pair
    out = json.loads(text(st.call("status")))
    assert out["model"] == "m" and out["head"] == 1 and out["author"] == "agent" and not out["read_only"]


# == writing ==================================================================================================
VALUE = {"kind": "value.set", "key": {"item": "revenue", "coords": {"segment": "A", "period": "P1"}}, "new": {"value": 11.0, "source": SRC}}
ITEM = {"kind": "item.add", "key": "margin", "new": {"name": "margin", "dims": ["period"], "dtype": "float",
                                                      "formula": 'lambda total, cost: total - cost.sel(segment="A") - cost.sel(segment="B")'}}


def test_a_batch_is_one_commit_and_the_reads_see_it(pair):
    _, st, store = pair
    out = text(st.call("apply", ops=[ITEM, VALUE], message="add margin"))
    assert out.startswith("committed 2: 2 changes") and "item.add item:margin" in out
    assert store.commits("m")[-1] == (2, "add margin")
    assert "margin" in text(st.call("describe", scope="items"))
    assert text(st.call("query", what="cell", item="margin", coords={"period": "P1"})).startswith("margin[period=P1] = 20.5")   # 41 - 5.5 - 15
    assert "= 11.0" in text(st.call("query", what="cell", item="revenue", coords={"segment": "A", "period": "P1"}))


def test_a_change_of_values_keeps_the_definition_and_a_change_of_the_definition_does_not(pair, monkeypatch):
    _, st, _ = pair
    read, real = [], PersistentStore.definition
    monkeypatch.setattr(PersistentStore, "definition", lambda self, name: (read.append(name), real(self, name))[1])
    text(st.call("describe"))
    text(st.call("apply", ops=[VALUE], message="a value"))
    text(st.call("describe"))
    assert len(read) == 1          # the definition was read once, and the change of a value did not drop it
    text(st.call("apply", ops=[ITEM], message="an item"))
    assert "margin" in text(st.call("describe", scope="items")) and len(read) == 2


def test_an_invalid_op_commits_nothing(pair):
    _, st, store = pair
    bad = VALUE | {"key": {"item": "revenue", "coords": {"segment": "A", "period": "P9"}}}
    out = error(st.call("apply", ops=[ITEM, bad], message="m"))
    assert "P9" in out and "nothing was committed" in out
    assert store.commits("m") == [(1, "first model")] and "margin" not in text(st.call("describe", scope="items"))


def test_a_batch_that_breaks_a_passing_check_is_refused(pair):
    _, st, store = pair
    out = error(st.call("apply", ops=[VALUE | {"new": {"value": -5.0, "source": SRC}}], message="bad number"))
    assert "COST-LT-REV" in out and "nothing was committed" in out and len(store.commits("m")) == 1


def test_a_model_that_already_fails_can_still_be_edited(pair):
    _, st, store = pair
    store.apply("m", [tm.ops.Op("value.set", {"item": "revenue", "coords": {"segment": "A", "period": "P1"}}, None, {"value": -1.0})])
    other = {"kind": "value.set", "key": {"item": "revenue", "coords": {"segment": "B", "period": "P2"}}, "new": {"value": 7.0, "source": SRC}}
    assert "checks still failing: 1" in text(st.call("apply", ops=[other], message="more data"))


@pytest.mark.parametrize("ops, hint", [([], "list of ops"), ([{"key": "x"}], "op 1 is not an op"), ([{"kind": "nope.add", "key": "x"}], "op 1 is not an op")])
def test_a_malformed_batch_is_refused_with_a_pointer_to_the_shapes(pair, ops, hint):
    assert hint in error(pair[1].call("apply", ops=ops, message="m"))


def test_a_message_is_required(pair):
    assert "message" in error(pair[1].call("apply", ops=[VALUE], message="  "))


def test_an_op_that_says_what_it_replaces_must_find_it_so(pair):
    _, st, _ = pair
    stale = {"kind": "dimension.update", "key": "period", "old": {"name": "period", "coords": ["X"]}, "new": {"description": "p"}}
    assert "is not as the op says it was" in error(st.call("apply", ops=[stale], message="m"))


def test_the_policy_sees_every_op_before_any_is_applied(connect, stored):
    seen = []

    def policy(actor, op):
        seen.append((actor, op.kind))
        if op.kind == "item.add":
            from tracemodel.mcp.authorize import Denied
            raise Denied("no new items")

    store = open_store(stored, write=True)
    conn = connect(build_store_server(store, "m", "agent", authorize=policy))
    assert "denied: no new items" in error(conn.call("apply", ops=[VALUE, ITEM], message="m"))
    assert seen[0] == ("agent", "value.set") and store.commits("m") == [(1, "first model")]
    store.close()


def test_read_only_offers_no_write_tool_and_a_read_only_store_neither(connect, stored):
    store = open_store(stored, write=True)
    assert "apply" not in connect(build_store_server(store, "m", "agent", Options(read_only=True))).tools()
    store.close()
    ro = open_store(stored)
    conn = connect(build_store_server(ro, "m", "agent"))
    assert "apply" not in conn.tools() and "describe" in conn.tools()
    ro.close()


def test_another_process_changing_the_model_is_seen_by_the_next_call(connect, stored):
    ours = open_store(stored)
    conn = connect(build_store_server(ours, "m", "agent"))
    assert "margin" not in text(conn.call("describe", scope="items"))
    with open_store(stored, write=True) as theirs:
        theirs.apply("m", [tm.ops.Op(ITEM["kind"], "margin", None, ITEM["new"])], "theirs")
    assert "margin" in text(conn.call("describe", scope="items"))
    assert text(conn.call("log")).splitlines()[0].endswith("theirs")
    ours.close()


# == a large model is not loaded ==============================================================================
def test_reads_and_writes_never_load_the_model(connect, stored, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the model was loaded whole")

    monkeypatch.setattr(PersistentStore, "repo", boom)
    monkeypatch.setattr(PersistentStore, "cells", boom)
    store = open_store(stored, write=True)
    conn = connect(build_store_server(store, "m", "agent"))
    text(conn.call("describe"))
    text(conn.call("query", what="cell", item="cost", coords={"segment": "A", "period": "P1"}))
    text(conn.call("query", what="slice", items=["revenue"], coords={"period": "P1"}))
    text(conn.call("query", what="precedents", item="total", coords={"period": "P1"}))
    text(conn.call("check"))
    text(conn.call("log"))
    text(conn.call("apply", ops=[VALUE, ITEM], message="m"))
    store.close()


def test_a_grid_or_a_formula_over_a_model_too_big_to_load_is_refused_with_the_way_out(connect, stored, monkeypatch):
    monkeypatch.setattr(store_tools, "WHOLE_LIMIT", 3)
    store = open_store(stored, write=True)
    conn = connect(build_store_server(store, "m", "agent"))
    for args in ({"what": "table", "item": "total"}, {"what": "evaluate", "formula": 'lambda revenue: revenue'}):
        out = error(conn.call("query", **args))
        assert "whole model in memory" in out and "what='slice'" in out
    store.close()


# == the command ==============================================================================================
def test_the_command_serves_a_store(stored, monkeypatch):
    ran = []
    monkeypatch.setattr("mcp.server.mcpserver.MCPServer.run", lambda self, transport: ran.append((self.session.name, transport)))
    assert main(["--store", str(stored), "--author", "agent"]) == 0
    assert ran == [("m", "stdio")]


@pytest.mark.parametrize("argv, hint", [
    (["--store", "nope.store", "--author", "a"], "no store file"),
    (["--store", "S", "--author", "a", "--model", "zzz"], "no model 'zzz'"),
    (["--repo", "r", "--model", "m", "--author", "a"], "--model goes with --store"),
])
def test_the_command_refuses_what_it_cannot_serve(stored, capsys, argv, hint):
    argv = [str(stored) if a == "S" else a for a in argv]
    with pytest.raises(SystemExit):
        main(argv)
    assert hint in capsys.readouterr().err


def test_the_command_asks_which_model_when_the_store_has_several(stored, capsys):
    with open_store(stored, write=True) as w:
        w.import_model("other", memory_repo().model.to_dict(), [])
    with pytest.raises(SystemExit):
        main(["--store", str(stored), "--author", "a"])
    assert "say which with --model" in capsys.readouterr().err
