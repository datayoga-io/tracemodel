"""The Query tab in a browser: drag dimensions and measures into wells, see the answer, keep it as a view. Skipped without Playwright and Chrome
(see conftest.py)."""

import pytest

pytest.importorskip("playwright")
from studio.service import Studio

import tracemodel as tm


def studio():
    """Sales and cost by company and period, a rate by currency: made up for these tests."""
    repo = tm.Repo.memory("tester")
    m = repo.model
    m.add_dimension("company", ["acme", "bolt", "core"])
    m.add_dimension("period", ["P1", "P2", "P3"])
    m.add_dimension("ccy", ["X", "Y"])
    m.add_item("sales", ("company", "period"), description="Sales")
    m.add_item("cost", ("company", "period"), description="Cost")
    m.add_item("rate", ("ccy",), description="Rate")
    src = {"document": "Doc"}
    for company, vals in {"acme": (10, 20, 30), "bolt": (1, 2, None), "core": (5, None, 7)}.items():
        for p, v in zip(("P1", "P2", "P3"), vals, strict=True):
            if v is not None:
                m.set_value("sales", {"company": company, "period": p}, v, src)
                m.set_value("cost", {"company": company, "period": p}, v / 2, src)
    m.set_value("rate", {"ccy": "X"}, 1.5, src)
    repo.commit("load")
    return Studio(repo, "Test", [])


def open_query(open_page):
    pg = open_page(studio())
    pg.click('[data-tab="query"]')
    pg.wait_for_selector(".qwrap")
    return pg


def drag(pg, kind, name, well):
    pg.locator(f'.qside .qchip[data-qk="{kind}"][data-qn="{name}"]').drag_to(pg.locator(f'[data-qwell="{well}"]'))


def table(pg):
    pg.wait_for_selector(".qtable")
    return [[c.strip() for c in r.split("\t")] for r in pg.inner_text(".qtable tbody").splitlines() if r.strip()]


def test_dragging_a_measure_and_dimensions_shows_the_pivot(open_page):
    pg = open_query(open_page)
    assert pg.locator(".qhelp").count() == 1                      # nothing yet: it says what to do
    drag(pg, "m", "sales", "measures")
    drag(pg, "d", "company", "rows")
    drag(pg, "d", "period", "columns")
    pg.wait_for_function("document.querySelectorAll('.qtable tbody tr').length === 3")
    assert table(pg) == [["acme", "10", "20", "30"], ["bolt", "1", "2", ""], ["core", "5", "", "7"]]
    assert "3 rows × 3 columns · 7 cells read" in pg.inner_text("#q-status")
    assert pg.inner_text(".qtable thead").split() == ["COMPANY", "P1", "Sales", "P2", "Sales", "P3", "Sales"]
    assert not pg.errors


def test_the_plus_buttons_place_a_dimension_without_dragging_it(open_page):
    pg = open_query(open_page)
    pg.click('.qside [data-qadd="m:sales"]')
    pg.click('.qside [data-qadd="d:company"]')
    pg.click('.qmenu [data-qmenu="rows"]')
    pg.wait_for_function("document.querySelectorAll('.qtable tbody tr').length === 3")
    assert table(pg)[0] == ["acme", "60"]
    pg.select_option("#q-how", "count")
    pg.wait_for_function("(document.querySelector('.qtable tbody td') || {}).innerText === '3'")
    assert table(pg)[0] == ["acme", "3"]
    pg.click('[data-qdrop="rows:company"]')                       # remove it again: one total row
    pg.wait_for_function("document.querySelectorAll('.qtable tbody tr').length === 1")
    assert table(pg) == [["All", "7"]]
    assert not pg.errors


def test_a_dimension_moves_between_rows_and_columns_and_a_measure_cannot_go_where_a_dimension_goes(open_page):
    pg = open_query(open_page)
    drag(pg, "m", "sales", "measures")
    drag(pg, "d", "company", "rows")
    pg.locator('[data-qwell="rows"] .qchip').drag_to(pg.locator('[data-qwell="columns"]'))
    pg.wait_for_function("document.querySelectorAll('[data-qwell=\"columns\"] .qchip').length === 1")
    assert pg.locator('[data-qwell="rows"] .qchip').count() == 0   # moved, not copied
    drag(pg, "m", "cost", "rows")
    assert "Drop a measure in Measures" in pg.inner_text("#toast")
    assert pg.locator('[data-qwell="rows"] .qchip').count() == 0
    assert not pg.errors


def test_a_filter_keeps_only_the_labels_chosen_and_its_list_is_not_clipped(open_page):
    pg = open_query(open_page)
    drag(pg, "m", "sales", "measures")
    drag(pg, "d", "company", "rows")
    drag(pg, "d", "company", "filters")
    pg.wait_for_selector(".qpop")                                  # dropping it opens the labels to choose from
    got = pg.evaluate("""() => { const r = document.querySelector('.qpop').getBoundingClientRect(), hit = document.elementFromPoint(r.left + r.width / 2, r.bottom - 6);
        return {over: !!hit && !!hit.closest('.qpop'), inside: r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight}; }""")
    assert got == {"over": True, "inside": True}
    pg.check('.qpop [data-qpval="acme"]')
    pg.check('.qpop [data-qpval="core"]')
    pg.wait_for_function("document.querySelectorAll('.qtable tbody tr').length === 2")
    assert [r[0] for r in table(pg)] == ["acme", "core"]
    assert "2/3" in pg.inner_text('[data-qwell="filters"]')
    pg.fill(".qpsearch", "bo")                                     # a long list is searched
    assert pg.locator(".qpop [data-qpval]").count() == 1
    pg.keyboard.press("Escape")
    assert pg.locator(".qpop").count() == 0
    assert not pg.errors


def test_a_query_is_saved_as_a_view_listed_reopened_updated_and_deleted(open_page):
    pg = open_query(open_page)
    assert pg.is_disabled("#q-save")                               # nothing to save yet
    drag(pg, "m", "sales", "measures")
    drag(pg, "d", "company", "rows")
    pg.wait_for_selector(".qtable")
    pg.fill("#q-title", "Sales by company")
    pg.click("#q-save")
    pg.wait_for_selector("#q-update")                              # it is a saved view now
    assert "Sales by company" in pg.inner_text("#q-saved")
    pg.click('[data-tab="model"]')                                 # and the Model tab lists it with the views
    pg.wait_for_selector('#items-view [data-query]')
    assert "Sales by company" in pg.inner_text("#items-view") and "query" in pg.inner_text("#items-view [data-query]")
    pg.click('#items-view [data-query]')                           # opening it from there goes to the Query tab, built and answered
    pg.wait_for_selector(".qtable")
    assert pg.locator('[data-qwell="measures"] .qchip').count() == 1 and pg.locator('[data-qwell="rows"] .qchip').count() == 1
    assert pg.input_value("#q-title") == "Sales by company"
    drag(pg, "m", "cost", "measures")                              # change it and update the same view
    pg.wait_for_function("document.querySelectorAll('.qtable thead .cm').length === 2")
    pg.click("#q-update")
    pg.wait_for_function("document.querySelector('#toast') && !document.querySelector('#toast').hidden && document.querySelector('#toast').innerText.indexOf('Saved') >= 0")
    assert pg.locator("#q-saved .item").count() == 1               # one view, changed
    pg.reload()
    pg.wait_for_selector(".qwrap")                                 # the address keeps the tab, and the saved view is still listed
    pg.click('#q-saved [data-query]')
    pg.wait_for_selector("#q-delete")
    pg.click("#q-delete")                                          # two clicks to delete
    assert pg.inner_text("#q-delete") == "Click again to delete"
    pg.click("#q-delete")
    pg.wait_for_function("document.querySelectorAll('#q-saved .item').length === 0")
    assert not pg.errors
