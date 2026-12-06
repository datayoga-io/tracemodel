"""describe: an outline small enough to read first, objects as the ops that make them, and the op shapes."""

import json
import re

import pytest

import tracemodel as tm

pytest.importorskip("mcp")

from tracemodel.mcp import describe as d
from tracemodel.mcp.server import build_server


def small():
    m = tm.Model()
    m.add_dimension("period", ["FY1", "FY2", "FY3"], "Reporting period")
    m.add_dimension("segment", tm.Hierarchy([("/", "Total"), ("/a", "Segment A"), ("/b", "Segment B")]))
    m.add_item("revenue", ("segment", "period"), attrs={"units": "unit", "scale": "thousands"}, description="Net revenue")
    m.add_item("cost", ("segment", "period"), formula=lambda revenue: revenue * 0.6, description="Cost of revenue")
    m.add_check("REV-TOTAL", coords={"period": tm.ANY},
                expect=lambda revenue: revenue.sel(segment="/") == revenue.sel(segment="/a") + revenue.sel(segment="/b"),
                description="Segments add up to the total")
    for p in ("FY1", "FY2", "FY3"):
        m.set_value("revenue", {"segment": "/a", "period": p}, 60.0, {"document": "Report"})
        m.set_value("revenue", {"segment": "/b", "period": p}, 40.0, {"document": "Report"})
        m.set_value("revenue", {"segment": "/", "period": p}, 100.0, {"document": "Report"})
    return m


def test_the_outline_names_every_dimension_item_and_check_with_counts():
    out = d.describe(small())
    assert out.splitlines()[0] == "model: 2 dimensions, 2 items, 1 checks, 9 values"
    for name in ("period", "segment", "revenue", "cost", "REV-TOTAL"):
        assert name in out
    assert "Net revenue" in out and "units=unit" in out and "= calc" in out and "(3, hierarchy)" in out


def test_depth_zero_is_names_only_and_depth_two_shows_formulas():
    zero = d.describe(small(), depth=0)
    assert "Net revenue" not in zero and "revenue" in zero and len(zero) < len(d.describe(small()))
    assert "revenue * 0.6" in d.describe(small(), depth=2)


def test_a_model_of_a_few_hundred_cells_has_a_small_outline():
    m = tm.Model()
    m.add_dimension("period", [f"FY{y}" for y in range(2020, 2030)])
    m.add_dimension("unit", [f"U{n}" for n in range(1, 31)])
    for n in range(12):
        m.add_item(f"item{n}", ("unit", "period"), description=f"Item number {n}", attrs={"units": "unit"})
    for n in range(6):
        m.add_check(f"CHK-{n}", coords={"period": tm.ANY}, expect=lambda item0: item0.sel(unit="U1") >= 0, description="A check")
    out = d.describe(m)
    assert len(out) < 1500, len(out)  # measured 1030, about 300 tokens
    assert "… +" in out  # long coord lists are cut


def test_a_long_list_is_cut_and_says_how_to_get_the_rest():
    m = tm.Model()
    m.add_dimension("period", ["P1"])
    for n in range(d.CAP + 5):
        m.add_item(f"item{n}", ("period",))
    out = d.describe(m)
    assert "5 more: describe(scope='items', offset=40)" in out
    assert "item44" in d.describe(m, "items", offset=40) and "more" not in d.describe(m, "items", offset=40)


def test_a_ref_gives_the_op_that_makes_the_object():
    m = small()
    item = json.loads(d.describe(m, "item:revenue"))
    assert item["kind"] == "item.add" and item["key"] == "revenue" and item["new"]["dims"] == ["segment", "period"]
    assert json.loads(d.describe(m, "dimension:period"))["new"]["coords"] == ["FY1", "FY2", "FY3"]
    assert json.loads(d.describe(m, "check:REV-TOTAL"))["kind"] == "check.set"
    value = json.loads(d.describe(m, "value:revenue[segment=/a, period=FY1]"))
    assert value["kind"] == "value.set" and value["new"]["value"] == 60.0 and value["new"]["source"] == {"document": "Report"}


def test_a_described_object_applies_to_a_fresh_model():
    m = small()
    fresh = tm.Model()
    for scope in ("dimension:period", "dimension:segment", "item:revenue", "item:cost", "check:REV-TOTAL"):
        tm.ops.apply(fresh, tm.Op.from_data(json.loads(d.describe(m, scope))))
    assert list(fresh.items) == ["revenue", "cost"] and list(fresh.checks) == ["REV-TOTAL"]


@pytest.mark.parametrize("scope", ["item:nope", "dimension:nope", "check:nope", "bogus", "value:revenue[segment=/a]"])
def test_a_bad_ref_is_an_error_that_says_what_would_work(scope):
    with pytest.raises(tm.TraceModelError) as e:
        d.describe(small(), scope)
    assert re.search(r"are:|use |name every", str(e.value))


def test_describe_ops_lists_every_kind_and_each_example_applies():
    shapes = d.describe(tm.Model(), "ops")
    lines = [json.loads(x) for x in shapes.splitlines()[1:-1]]
    assert [x["kind"] for x in lines] == list(tm.ops.KINDS)
    by_kind = {x["kind"]: x for x in lines}
    calculated = json.loads(shapes.splitlines()[-1].split(": ", 1)[1])
    m = tm.Model()
    order = ["dimension.add", "dimension.update", "coords.add", "item.add", "item.update", "check.set", "value.set",
             "value.clear", "check.remove", "coords.remove"]
    for kind in order:
        tm.ops.apply(m, tm.Op.from_data(by_kind[kind]))
    tm.ops.apply(m, tm.Op.from_data(calculated))  # an item with a formula
    tm.ops.apply(m, tm.Op.from_data(by_kind["item.remove"]))
    m.remove_item("revenue")
    tm.ops.apply(m, tm.Op.from_data(by_kind["dimension.remove"]))
    assert not m.dimensions and not m.items


def test_a_negative_offset_is_refused():
    with pytest.raises(tm.DefinitionError, match="offset"):
        d.describe(small(), "items", offset=-1)


def test_the_tool_describes_the_repos_model(connect):
    repo = tm.Repo.memory("agent")
    server = build_server(repo)
    conn = connect(server)
    assert conn.call("describe").content[0].text.startswith("model: 0 dimensions")
    with repo.model.transaction():
        repo.model.add_dimension("period", ["P1"])
    repo.commit("add a dimension")
    assert "period (1)" in conn.call("describe").content[0].text
    assert conn.call("describe", scope="item:nope").is_error
