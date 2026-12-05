"""One kind of formula: a lambda of the cell, checked and compiled, the same in the session and after load."""

import math
from datetime import date

import pytest

import tracemodel as tm
from tracemodel.formula import Formula

SRC = {"document": "Contract C-201", "url": "https://example.com/c201.pdf", "section": "Fees"}


@pytest.fixture
def m():
    m = tm.Model()
    m.add_dimension("month", tm.period_range("2026-01", "2026-06", freq="M"))
    m.add_dimension("line", tm.Hierarchy([("/", "Total"), "/a", "/b", "/b/x", "/b/y"]))
    m.add_item("fee", ())
    m.add_item("start", (), dtype="date")
    m.add_item("end", (), dtype="date")
    m.add_item("sales", ("line", "month"))
    with m.transaction():
        m.set_value("fee", {}, 31_000, SRC)
        m.set_value("start", {}, "2026-03-16", SRC)
        m.set_value("end", {}, "2026-05-31", SRC)
        for line, v in [("/", 100), ("/a", 40), ("/b", 60), ("/b/x", 25), ("/b/y", 35)]:
            for month in m.dimensions["month"].coords:
                m.set_value("sales", {"line": line, "month": month}, v, SRC)
    return m


# -- a function and its source text are the same formula ------------------------

def test_function_and_source_give_the_same_formula(m):
    from_fn = Formula.of(lambda fee, start, end: fee * fee.period.overlap(start, end))
    from_text = Formula.of('lambda fee, start, end: fee * fee.period.overlap(start, end)')
    assert from_fn == from_text and from_fn.source == "lambda fee, start, end: fee * fee.period.overlap(start, end)"
    m.add_item("by_fn", ("month",), formula=lambda fee, start, end: fee * fee.period.overlap(start, end))
    m.add_item("by_text", ("month",), formula='lambda fee, start, end: fee * fee.period.overlap(start, end)')
    assert m.get("by_fn", month="2026-03") == m.get("by_text", month="2026-03") == 16_000


def test_the_function_itself_is_never_called(m):
    calls = []

    def spy(x):
        calls.append(x)
        return 1

    with pytest.raises(tm.DefinitionError, match="a formula is one lambda"):
        m.add_item("spied", ("month",), formula=spy)
    assert calls == []


@pytest.mark.parametrize("formula, value", [
    (lambda fee: 0 <= fee <= 1e9, True),                                         # chained
    (lambda fee: fee if fee > 30_000 else 0, 31_000),                       # if / else
    (lambda fee: max(0, 40_000 - fee), 9_000),
    (lambda fee: round(fee / 7, 2), 4428.57),
    (lambda sales: sum(sales.sel(line=c, month="2026-01") for c in ["/a", "/b"]), 100),
    (lambda fee: math.log(fee), math.log(31_000)),
    (lambda end, start: (end - start).days, 76),
    (lambda start: start.dt.month, 3),
    (lambda end, start: end > date(2026, 5, 1) and start < "2026-04-01", True),
    (lambda coords: (1 + 0.05) ** 12 * 100, 1.05 ** 12 * 100),
    (lambda fee: fee * 1.03 ** 2, 31_000 * 1.03 ** 2),
    (lambda v: len([c for c in v.labels("line") if c.startswith("/b")]), 3),    # the labels of its own item's dims
    (lambda coords: {"a": 1, "b": 2}.get("b") + [1, 2, 3][-1], 5),
])
def test_what_a_formula_can_say(m, formula, value):
    m.add_check("C", expect=formula) if isinstance(value, bool) else m.add_item("v", (), formula=formula)
    if isinstance(value, bool):
        assert m.check().ok is value
    else:
        assert m.get("v") == pytest.approx(value)


def test_comparisons_keep_float_slack_and_refuse_dates_against_numbers(m):
    m.add_item("a", ())
    m.set_value("a", {}, 391_035.2, SRC)
    m.add_check("SLACK", expect=lambda a: abs(a - 391_035) <= 0.2)      # 0.2000000000116
    m.add_check("EQ", expect=lambda coords: 0.1 + 0.2 == 0.3)
    assert m.check().ok
    m.add_check("MIXED", expect=lambda start: start > 0)
    run = m.check().filter("MIXED").results[0]
    assert not run.passed and "can't compare a date with a number" in run.error


def test_a_formula_is_one_lambda_of_one_cell():
    for bad, match in [("x['a'] * 2", "must be a lambda"), ("lambda: 1", "a formula names the items it reads"),
                       ("lambda x: x['a'] * 2", "formulas name their inputs"), ("lambda *a: 1", r"\*args"),
                       ("lambda a, a: 1", "an input is named twice"),
                       ("def f(x): return 1", "a formula is one lambda"), (42, "must be a lambda")]:
        with pytest.raises(tm.DefinitionError, match=match):
            Formula.of(bad)


def test_two_lambdas_on_one_line_keep_their_own_source():
    up, down = Formula.of(lambda a: a + 1), Formula.of(lambda a: a - 1)
    assert (up.body, down.body) == ("a + 1", "a - 1")


def test_closure_values_are_saved_as_data(m):
    rate, cutoff, names = 0.05, date(2026, 4, 1), ["/a", "/b"]
    f = Formula.of(lambda fee, coords: fee * (1 + rate) if fee.period > cutoff and coords["line"] in names else 0)
    assert f.env == {"rate": 0.05, "cutoff": date(2026, 4, 1), "names": ["/a", "/b"]}
    assert f.to_data()["env"] == {"rate": 0.05, "cutoff": {"$date": "2026-04-01"}, "names": ["/a", "/b"]}


@pytest.mark.parametrize("value", [object(), print, tm.Model(), [object()]])
def test_closures_that_are_not_data_are_refused(value):
    with pytest.raises(tm.DefinitionError, match="uses 'value'"):
        Formula.of(lambda a: a if value else 0)


def test_a_closure_over_the_model_or_a_cell_says_to_name_the_input(m):
    cell = m["fee"]
    with pytest.raises(tm.DefinitionError, match="name the item as an input instead"):
        Formula.of(lambda coords: m.get("fee") + 1)
    with pytest.raises(tm.DefinitionError, match="name the item as an input instead"):
        Formula.of(lambda coords: cell + 1)


@pytest.mark.parametrize("env, match", [
    ({"_getattr_": 1}, "can't be a name"),
    ({"max": 1}, "can't be a name"),
    ({"lambda": 1}, "can't be a name"),
    ({"k": print}, "uses 'k'"),
    ({"k": {"$model": True}}, None),  # a plain dict of data is fine when it is passed in directly
])
def test_closure_names_and_values_are_checked(env, match):
    if match is None:
        assert Formula("lambda coords: k", env).env == env
    else:
        with pytest.raises(tm.DefinitionError, match=match):
            Formula("lambda coords: k", env)


def test_a_lambda_without_source_says_to_pass_its_text():
    fn = eval("lambda a: a * 2")
    with pytest.raises(tm.DefinitionError, match="pass the source text instead"):
        Formula.of(fn)
    assert Formula.of("lambda a: a * 2").body == "a * 2"


@pytest.mark.parametrize("source", [
    "lambda coords: [0] * 10**9",
    "lambda coords: 'a' * 10**10",
    "lambda coords: 2 ** 10**6",
    "lambda coords: sum(range(10**12))",
])
def test_huge_values_raise_quickly_when_the_formula_is_added(m, source):
    m.add_item("big", ())
    with pytest.raises(tm.DefinitionError, match="at most|too large|takes more than"):
        m.set_value("big", {}, source, SRC)
    assert not any(e.item == "big" for e in m)


def test_a_huge_loop_raises_quickly_when_the_formula_runs(m):
    """A lambda of x was walked with its constants when added, so this failed there; read patterns don't run a loop,
    so it fails, as quickly, when the cell is calculated."""
    m.add_item("big", ())
    m.set_value("big", {}, "lambda coords: sum(1 for a in range(100_000) for b in range(100_000))", SRC)
    with pytest.raises(tm.DefinitionError, match="at most"):
        m.get("big")


@pytest.mark.parametrize("source", [
    "lambda n: len([0] * int(n))",
    "lambda n: len('a' * int(n))",
    "lambda n: int(n) ** int(n)",
    "lambda n: sum(range(int(n)))",
])
def test_huge_values_that_depend_on_a_value_raise_when_run(m, source):
    m.add_item("n", ())
    m.add_item("big", ())
    m.set_value("n", {}, 10**9, SRC)
    m.set_value("big", {}, source, SRC)
    with pytest.raises(tm.DefinitionError, match="at most|too large"):
        m.get("big")


# -- x: one cell object for formulas and checks ---------------------------------

def test_rollup_check_with_children_covers_labels_added_later(m):
    m.add_check("ROLLUP", coords={"line": ["/", "/b"], "month": tm.ANY},
                expect=lambda sales: abs(sales - sum(sales.sel(line=c) for c in sales.children("line"))) <= 0.2)
    assert m.check().ok
    m.add_coords("line", ["/b/z"])
    report = m.check()
    assert not report.ok and {r.at["line"] for r in report.failures} == {"/b"}   # /b/z has no value yet
    for month in m.dimensions["month"].coords:
        m.set_value("sales", {"line": "/b/z", "month": month}, 0, SRC)
    assert m.check().ok
    explained = m.check().explain("ROLLUP")
    assert "sales[line=/b, month=2026-01]" in explained and "sales[line=/b/z, month=2026-01]" in explained


def test_children_parent_and_labels(m):
    m.add_item("kids", ("line",), formula=lambda kids: len(kids.children("line")))
    m.add_item("top", ("line",), dtype=int, formula=lambda top: int(top.parent("line") is None))
    assert [m.get("kids", line=c) for c in ["/", "/b", "/b/x"]] == [2, 2, 0]   # a leaf: sum is 0
    assert [m.get("top", line=c) for c in ["/", "/b/x"]] == [1, 0]
    with pytest.raises(tm.DefinitionError, match="'month' is not a hierarchy"):
        m.add_item("bad", ("month",), formula=lambda bad: len(bad.children("month")))
    with pytest.raises(tm.DefinitionError, match="this cell has no 'line' label"):
        m.add_item("worse", ("month",), formula=lambda worse: len(worse.children("line")))


def test_a_check_reads_items_at_the_runs_labels(m):
    with pytest.raises(tm.DefinitionError, match="sales leaves line unresolved"):
        m.add_check("OPEN", coords={"month": tm.ANY}, expect=lambda sales: sales.lag("month") > 0)
    with pytest.raises(tm.DefinitionError, match="'month' is not an item, an alias or coords"):
        m.add_check("DIM", coords={"month": tm.ANY}, expect=lambda month: month > 0)


def test_set_value_with_lambda_text_is_a_cell_formula(m):
    m.add_item("bonus", ("month",), formula=lambda coords: 0)
    m.set_value("bonus", {"month": "2026-06"}, "lambda fee: fee * 0.1", SRC)
    assert m.get("bonus", month="2026-06") == 3_100
    assert "= fee * 0.1" in str(m.entry("bonus"))


def test_formulas_off_keeps_the_text_and_runs_nothing(m, tmp_path):
    m.add_item("bonus", ("month",), formula=lambda fee: fee * 0.1)
    m.add_check("POS", coords={"month": tm.ANY}, expect=lambda bonus: bonus >= 0)
    m.set_value("fee", {}, "lambda coords: 31_000", SRC)
    m.save(tmp_path / "m.json")
    m.to_jsonl(tmp_path / "v.jsonl")
    off = tm.load(tmp_path / "m.json", formulas="off")
    off.load_jsonl(tmp_path / "v.jsonl", formulas="off")
    assert "lambda fee: fee * 0.1" in repr(off) and "formulas='off'" in repr(off)
    with pytest.raises(tm.MissingValue):
        off.get("bonus", month="2026-01")
    assert all("formulas='off'" in r.error for r in off.check().filter("POS").results)
    assert off.to_dict() == m.to_dict()                                   # saved back unchanged
    with pytest.raises(tm.DefinitionError, match="'on' or 'off'"):
        tm.load(tmp_path / "m.json", formulas="maybe")


# -- review fixes -----------------------------------------------------------------

def test_a_deep_branched_chain_read_through_another_formula(m):
    m.add_dimension("p", [f"P{i:03}" for i in range(120)])
    m.add_item("flag", ())
    m.add_item("b", ("p",), formula=lambda b, flag, coords: b.lag("p") + 1 if flag > 0 and coords["p"] != "P000" else 0)
    m.add_item("r", ("p",), formula=lambda b: b * 2)
    m.add_check("POS", coords={"p": ["P119"]}, expect=lambda r: r > 0)
    m.set_value("flag", {}, 1, SRC)
    assert m.get("r", p="P119") == 238
    assert m.check().filter("POS").ok


def test_a_rejected_cell_formula_leaves_the_cell_as_it_was(m):
    m.add_item("bonus", ())
    m.set_value("bonus", {}, 5, SRC)
    with pytest.raises((tm.DefinitionError, tm.UnknownItem)):
        m.set_value("bonus", {}, "lambda coords: int('abc')", SRC)
    assert m.get("bonus") == 5 and m.entry("bonus").value == 5


def test_floor_division(m):
    m.add_item("weeks", (), formula=lambda fee: fee // 7)
    assert m.get("weeks") == 31_000 // 7


def test_a_comparison_with_a_side_that_is_none(m):
    m.add_check("NO-KIND", coords={"month": ["2026-01"]},
                expect=lambda coords: {"2026-02": "forecast"}.get(coords["month"]) != "forecast")   # None != "forecast"
    assert m.check().filter("NO-KIND").ok


def test_a_formula_made_of_canonical_text_is_written_without_doubled_parentheses():
    assert Formula("lambda coords: sum(c for c in [1, 2])").source == "lambda coords: sum(c for c in [1, 2])"
    assert Formula("lambda coords: max((c for c in [1]), default=0)").source == (
        "lambda coords: max((c for c in [1]), default=0)")


def test_walk_errors_are_definition_errors(m):
    with pytest.raises(tm.DefinitionError, match="ValueError"):
        m.add_item("bad", (), formula="lambda coords: int('abc')")


# == the saved text of a formula does not depend on the Python version =========
# ast.unparse writes sum((c for c in cs)); a formula is saved and shown as sum(c for c in cs). Python 3.14 removed the private
# private unparser class this used to subclass, which broke `import tracemodel`, so only the public ast.unparse is used.

@pytest.mark.parametrize("source, text", [
    ("sum(c for c in cs)", "sum(c for c in cs)"),
    ("1 + sum(c for c in cs if c > 0)", "1 + sum(c for c in cs if c > 0)"),
    ("sum(a for a in (b for b in c))", "sum(a for a in (b for b in c))"),
    ("sum(c for c in cs if sum(d for d in c) > 1) + max(e for e in es)",
     "sum(c for c in cs if sum(d for d in c) > 1) + max(e for e in es)"),
    ("sum(a * b for a, b in z)", "sum(a * b for a, b in z)"),
    ("x.y.f(a for a in b)", "x.y.f(a for a in b)"),
    ("(a if b else c)(d for d in e)", "(a if b else c)(d for d in e)"),
    ("f(a for a in b)(c for c in d)", "f(a for a in b)(c for c in d)"),
    ("-sum(a for a in b) ** 2", "-sum(a for a in b) ** 2"),
    ("f(x=(a for a in b))", "f(x=(a for a in b))"),         # a keyword keeps its parentheses
    ("f((a for a in b), 2)", "f((a for a in b), 2)"),        # so does one of several arguments
    ("'_tmgen0_' + sum(a for a in b)", "'_tmgen0_' + sum(a for a in b)"),   # text that looks like the swap name
])
def test_unparse_writes_a_lone_generator_argument_without_extra_parentheses(source, text):
    import ast

    from tracemodel.formula import unparse
    tree = ast.parse(source, mode="eval")
    before = ast.dump(tree)
    assert unparse(tree) == text
    assert ast.dump(tree) == before                           # the tree it was given is not changed
    assert ast.dump(ast.parse(text, mode="eval")) == before   # and the text means the same


def test_a_formula_saves_its_generator_without_extra_parentheses():
    f = Formula("lambda a: sum(a.sel(line=c) for c in a.labels('line'))")
    assert f.body == "sum(a.sel(line=c) for c in a.labels('line'))"


def test_the_package_uses_no_private_part_of_the_standard_library_or_a_dependency():
    """A private name goes without notice in a new Python (ast._Unparser did in 3.14), and fails at import. Only names
    that a module of the package itself defines may start with an underscore here."""
    import ast
    from pathlib import Path

    import tracemodel

    def private(name):
        return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))

    found = []
    for path in sorted(Path(tracemodel.__file__).parent.rglob("*.py")):
        tree = ast.parse(path.read_text())
        outside = set()   # the names this file binds to something outside the package
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                for a in n.names:
                    if private(a.name.split(".")[0]) or any(private(part) for part in a.name.split(".")):
                        found.append(f"{path.name}:{n.lineno}: import {a.name}")
                    if a.name.split(".")[0] != "tracemodel":
                        outside.add((a.asname or a.name).split(".")[0])
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and not (n.module or "").startswith("tracemodel"):
                if any(private(part) for part in (n.module or "").split(".")):
                    found.append(f"{path.name}:{n.lineno}: from {n.module} import ...")
                for a in n.names:
                    if private(a.name):
                        found.append(f"{path.name}:{n.lineno}: from {n.module} import {a.name}")
                    outside.add(a.asname or a.name)
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and private(n.attr):
                root = n.value
                while isinstance(root, ast.Attribute):
                    root = root.value
                if isinstance(root, ast.Name) and root.id in outside:
                    found.append(f"{path.name}:{n.lineno}: {ast.unparse(n)}")
    assert not found, found
