"""query, check and log: the library's reads, in a few lines each."""

import pytest

import tracemodel as tm

pytest.importorskip("mcp")

from tracemodel.mcp.server import build_server

SRC = {"document": "Report", "page": 3}


def repo():
    r = tm.Repo.memory("agent")
    m = r.model
    with m.transaction():
        m.add_dimension("period", ["P1", "P2"])
        m.add_dimension("segment", ["A", "B"])
        m.add_item("revenue", ("segment", "period"))
        m.add_item("cost", ("segment", "period"), formula=lambda revenue: revenue * 0.5)
        m.add_item("total", ("period",), formula=lambda revenue: revenue.sel(segment="A") + revenue.sel(segment="B"))
        m.add_check("COST-LT-REV", coords={"period": tm.ANY, "segment": tm.ANY},
                    expect=lambda cost, revenue: cost < revenue)
        for p in ("P1", "P2"):
            m.set_value("revenue", {"segment": "A", "period": p}, 10.0, SRC)
            m.set_value("revenue", {"segment": "B", "period": p}, 30.0, SRC)
    r.commit("first model")
    return r


def text(result):
    assert not result.is_error, result.content
    return result.content[0].text


@pytest.fixture
def conn(connect):
    r = repo()
    c = connect(build_server(r))
    c.repo = r
    return c


def test_query_a_cell_gives_the_value_and_its_source(conn):
    out = text(conn.call("query", what="cell", item="revenue", coords={"segment": "A", "period": "P1"}))
    assert out.startswith("revenue[segment=A, period=P1] = 10.0") and "'page': 3" in out


def test_query_a_calculated_cell_says_so(conn):
    out = text(conn.call("query", what="cell", item="cost", coords={"segment": "A", "period": "P1"}))
    assert "= 5.0" in out and "calculated" in out


def test_query_with_some_dims_lists_the_entries(conn):
    out = text(conn.call("query", what="cell", item="revenue", coords={"segment": "A"}))
    assert "revenue entries" in out and "P1" in out and "P2" in out and "B" not in out.split("entries", 1)[1].split("\n", 1)[1]


def test_query_a_table_matches_the_library(conn):
    assert text(conn.call("query", what="table", item="total")) == str(conn.repo.model.table("total"))


def test_query_precedents_and_dependents(conn):
    pre = text(conn.call("query", what="precedents", item="total", coords={"period": "P1"}))
    assert "revenue[segment=A, period=P1]" in pre and "revenue[segment=B, period=P1]" in pre
    dep = text(conn.call("query", what="dependents", item="revenue", coords={"segment": "A", "period": "P1"}))
    assert "cost[segment=A, period=P1]" in dep and "check COST-LT-REV" in dep
    deep = text(conn.call("query", what="precedents", item="total", coords={"period": "P1"}, deep=True))
    assert len(deep.splitlines()) >= len(pre.splitlines())


def test_query_evaluate(conn):
    out = text(conn.call("query", what="evaluate", formula='lambda revenue, cost: revenue - cost'))
    assert "5" in out


def test_query_errors_name_what_is_wrong(conn):
    assert "cell" in text_of_error(conn.call("query", what="bogus"))
    assert "needs item" in text_of_error(conn.call("query", what="table"))
    assert "nope" in text_of_error(conn.call("query", what="cell", item="nope", coords={}))


def text_of_error(result):
    assert result.is_error
    return result.content[0].text


def test_check_lists_failures_first_then_counts(conn):
    assert text(conn.call("check")).startswith("4/4 check runs passed, 0 errors, 0 warnings")
    with conn.repo.model.transaction():
        conn.repo.model.set_value("revenue", {"segment": "A", "period": "P1"}, -4.0, SRC)
    out = text(conn.call("check")).splitlines()
    assert out[0].startswith("3/4") and out[1].startswith("FAIL COST-LT-REV[period=P1, segment=A]")
    assert text(conn.call("check", scope="COST-LT-REV")).startswith("3/4")
    assert "no check" in text_of_error(conn.call("check", scope="nope"))


def test_log_show_diff_and_history_agree_with_the_repo(conn):
    r = conn.repo
    with r.model.transaction():
        r.model.set_value("revenue", {"segment": "A", "period": "P1"}, 12.0, SRC)
    second = r.commit("revise A in P1")
    log = text(conn.call("log")).splitlines()
    assert [x.split()[0] for x in log] == [c.short for c in r.log()] and "revise A in P1" in log[0]
    assert "value.set value:revenue[segment=A, period=P1]" in text(conn.call("log", what="show", ref=second.id))
    assert text(conn.call("log", what="diff", ref=r.log()[-1].id, other=second.id)) == str(
        r.diff(r.log()[-1].id, second.id))
    hist = text(conn.call("log", what="history", item="revenue", coords={"segment": "A", "period": "P1"}))
    assert len(hist.splitlines()) == 2


def test_log_of_an_empty_repo(connect):
    c = connect(build_server(tm.Repo.memory("agent")))
    assert text(c.call("log")) == "(no commits)"
    assert "history" in text_of_error(c.call("log", what="bogus"))


def test_a_long_result_is_cut_and_says_so(connect):
    r = tm.Repo.memory("agent")
    with r.model.transaction():
        r.model.add_dimension("period", ["P1", "P2"])
        r.model.add_dimension("unit", [f"U{n}" for n in range(200)])
        r.model.add_item("level", ("unit", "period"))
    r.commit("many")
    out = text(connect(build_server(r)).call("query", what="table", item="level"))
    assert "more lines" in out and len(out.splitlines()) < 150


def test_a_wide_result_on_few_lines_is_cut_by_characters():
    from tracemodel.mcp.tools import CHARS, _cut

    out = _cut("x" * (CHARS * 2), "ask for less")
    assert len(out) < CHARS + 100 and out.endswith("ask for less")


def test_no_read_tool_changes_the_repo(conn):
    before = (conn.repo.head, conn.repo.status())
    for args in ({"what": "table", "item": "total"}, {"what": "evaluate", "formula": 'lambda revenue: revenue'}):
        conn.call("query", **args)
    conn.call("check")
    conn.call("log")
    conn.call("describe")
    assert (conn.repo.head, conn.repo.status()) == before


def test_many_failures_and_many_commits_are_cut_with_a_note(connect):
    from tracemodel.mcp.describe import CAP

    r = tm.Repo.memory("agent")
    with r.model.transaction():
        r.model.add_dimension("period", [f"P{n}" for n in range(CAP + 5)])
        r.model.add_item("level", ("period",))
        r.model.add_check("NEG", coords={"period": tm.ANY}, expect=lambda level: level < 0)
        for n in range(CAP + 5):
            r.model.set_value("level", {"period": f"P{n}"}, 1.0, SRC)
    r.commit("many failing")
    for n in range(CAP + 1):
        r.model.set_value("level", {"period": "P0"}, float(n), SRC)
        r.commit(f"revise {n}")
    c = connect(build_server(r))
    failures = text(c.call("check")).splitlines()
    assert failures[0].startswith("0/45 check runs passed") and "5 more failures" in failures[-1]
    assert "older commits" in text(c.call("log")).splitlines()[-1]


def lines(out):
    return out.splitlines()


def test_slice_by_coords_reads_every_item_that_has_the_dim(conn):
    out = text(conn.call("query", what="slice", coords={"segment": "A"}))
    got = lines(out)
    assert len(got) == 4  # revenue and cost, P1 and P2; total has no segment
    assert "revenue[segment=A, period=P1] = 10.0" in got[0] and "source" not in got[0]
    assert any("cost[segment=A, period=P2] = 5.0  (calculated)" in x for x in got)
    assert "total" not in out


def test_slice_with_sources_adds_them_to_entered_cells_only(conn):
    got = lines(text(conn.call("query", what="slice", coords={"segment": "B", "period": "P1"}, sources=True)))
    assert "source Report, p. 3" in got[0] and "source" not in got[1] and "calculated" in got[1]


def test_slice_of_named_items_reads_scalars_and_expands_free_dims(conn):
    got = lines(text(conn.call("query", what="slice", items=["total", "revenue"], coords={"period": "P2"})))
    assert got[0] == "total[period=P2] = 40.0  (calculated)"
    assert len(got) == 3 and all("period=P2" in x for x in got)  # total, then revenue for A and B


def test_slice_of_items_alone_reads_every_cell_of_each(conn):
    assert len(lines(text(conn.call("query", what="slice", items=["total"])))) == 2


def test_slice_says_which_cell_is_missing_and_still_reads_the_rest(connect):
    r = tm.Repo.memory("agent")
    m = r.model
    with m.transaction():
        m.add_dimension("period", ["P1", "P2"])
        m.add_item("revenue", ("period",))
        m.add_item("cost", ("period",), formula=lambda revenue: revenue * 0.5)
        m.set_value("revenue", {"period": "P1"}, 8.0, SRC)
    r.commit("one value")
    got = lines(text(connect(build_server(r)).call("query", what="slice", items=["cost"], coords={"period": "P1"})))
    assert got == ["cost[period=P1] = 4.0  (calculated)"]
    got = lines(text(connect(build_server(r)).call("query", what="slice", items=["cost"])))
    assert got[0].endswith("(calculated)") and got[1] == "cost[period=P2] = missing"


@pytest.mark.parametrize("args,words", [
    ({}, "items, coords"),
    ({"coords": {"nope": "x"}}, "no dimension 'nope'"),
    ({"coords": {"segment": "Z"}}, "not a coord"),
    ({"items": ["nope"]}, "'nope' is not a declared item"),
    ({"items": ["total"], "coords": {"segment": "A"}}, "total has no dim 'segment'"),
])
def test_slice_errors_name_what_is_wrong(conn, args, words):
    result = conn.call("query", what="slice", **args)
    assert result.is_error and words in result.content[0].text


def test_slice_with_no_matching_item_says_so(connect):
    r = tm.Repo.memory("agent")
    with r.model.transaction():
        r.model.add_dimension("segment", ["A"])
        r.model.add_dimension("period", ["P1"])
        r.model.add_item("revenue", ("period",))
    r.commit("m")
    assert text(connect(build_server(r)).call("query", what="slice", coords={"segment": "A"})).startswith("no item")


def test_a_long_slice_is_cut_and_says_how_to_narrow(connect):
    r = tm.Repo.memory("agent")
    with r.model.transaction():
        r.model.add_dimension("period", [f"P{i}" for i in range(200)])
        r.model.add_dimension("use", ["a"])
        r.model.add_item("revenue", ("use", "period"))
    r.commit("m")
    got = lines(text(connect(build_server(r)).call("query", what="slice", coords={"use": "a"})))
    assert got[0] == "revenue[use=a, period=P0] = missing"
    assert len(got) < 121 and "narrow" in got[-1]  # the 4000-character cut comes first on long lines


def test_slice_does_not_change_the_repo(conn):
    head, status = conn.repo.head, conn.repo.status()
    conn.call("query", what="slice", coords={"segment": "A"})
    assert conn.repo.head == head and conn.repo.status() == status
