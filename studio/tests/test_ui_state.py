"""The address keeps where you are, and a table that would cross thousands of empty combinations is drawn from its cells. Skipped without
Playwright and Chrome (see conftest.py)."""

import time
from urllib.parse import unquote

import pytest

pytest.importorskip("playwright")
from studio.service import Studio

import tracemodel as tm


def wide():
    """Four dimensions of 60, 12, 40 and 8 labels (1.2 million combinations) with 60 cells among them."""
    repo = tm.Repo.memory("tester")
    m = repo.model
    m.add_dimension("company", [f"C{i:02d}" for i in range(60)])
    m.add_dimension("period", [f"P{i:02d}" for i in range(12)])
    m.add_dimension("klass", [f"K{i:02d}" for i in range(40)])
    m.add_dimension("meaning", [f"M{i}" for i in range(8)])
    m.add_item("cost", ("company", "period", "klass", "meaning"), description="Cost")
    m.add_item("depr", ("company", "period", "klass", "meaning"), description="Depreciation")
    with m.transaction():
        for i in range(30):
            c = {"company": f"C{i:02d}", "period": f"P{i % 12:02d}", "klass": f"K{i % 40:02d}", "meaning": f"M{i % 8}"}
            m.set_value("cost", c, float(i + 1), {"document": "Doc"})
            m.set_value("depr", c, float(i + 1) / 2, {"document": "Doc"})
    repo.commit("load")
    return Studio(repo, "Wide", [])


def leaf_rows(pg):
    return pg.evaluate("[...document.querySelectorAll('#grid .tabulator-row')].filter(r => !r.classList.contains('t-group') && !r.classList.contains('t-ghost')).length")


def test_a_table_crossing_many_empty_combinations_draws_only_the_cells_that_exist(open_page):
    t = time.time()
    pg = open_page(wide())
    assert time.time() - t < 5   # the crossing is 1.2 million rows: walking it takes minutes
    assert "Only combinations with a value" in pg.inner_text("#controls")
    # 30 companies hold the 60 cells: each is a group, with its period, class and meaning under it
    roots = pg.evaluate("table.getData().filter(r => !r._ghost).map(r => r.label)")
    assert len(roots) == 30 and roots[0].startswith("C00") and roots[-1].startswith("C29")
    assert not pg.errors


def test_defined_only_on_the_wide_table_is_quick(open_page):
    pg = open_page(wide())
    pg.click('[data-layout="1"]')
    t = time.time()
    pg.check('input[data-dense="rows"]')
    pg.wait_for_function("document.querySelector('.densenote').innerText.indexOf('Empty rows hidden')>=0")
    assert time.time() - t < 3
    assert not pg.errors


def test_the_address_returns_to_the_same_place(open_page):
    pg = open_page(wide())
    pg.click('[data-layout="1"]')
    pg.check('input[data-dense="rows"]')
    pg.wait_for_function("layouts[current].dense.rows")
    pg.evaluate("moveDim(current, 'meaning', 'columns'); render()")
    pg.locator("#grid .tabulator-cell").nth(3).click()
    state = "JSON.stringify([current, layouts[current].rows, layouts[current].columns, layouts[current].unused, layouts[current].dense, layoutOpen])"
    before = pg.evaluate(state)
    assert "view=group" in unquote(pg.evaluate("location.hash")) and "dense=r" in pg.evaluate("location.hash")
    pg.reload()
    pg.wait_for_selector("#grid .tabulator-row")
    assert pg.evaluate(state) == before
    assert not pg.errors


def test_the_address_keeps_the_page_of_items_and_the_tab(open_page):
    repo = tm.Repo.memory("tester")
    m = repo.model
    m.add_dimension("d", ["A", "B"])
    for i in range(95):
        m.add_item(f"item_{i:02d}", ("d",), description=f"Line {i:02d}")
    repo.commit("load")
    pg = open_page(Studio(repo, "Many", []))
    pg.click('[data-ipage="1"]')
    pg.wait_for_function("document.querySelector('#itempager').innerText.indexOf('41–80')>=0")
    pg.reload()
    pg.wait_for_selector("#grid .tabulator-row")
    assert pg.inner_text("#itempager").split("\n")[0] == "Items 41–80 of 95"
    pg.click('#tabs [data-tab="history"]')
    pg.reload()
    pg.wait_for_function("TAB === 'history'")
    assert not pg.errors


def test_an_address_naming_what_the_model_lacks_opens_the_start(open_page):
    pg = open_page(wide(), "#view=group%3Anope&rows=zzz&cols=company&pick=%7Bbad&cell=%5B%22x%22%5D&page=%22oops%22")
    assert pg.evaluate("current") != "group:nope" and not pg.errors
