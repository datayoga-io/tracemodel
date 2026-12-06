"""The page, driven in a real browser. Skipped without Playwright and Chrome:

    uv run --with playwright pytest tests/test_ui.py
"""

import socket
import threading
import time
import urllib.request

import pytest

pytest.importorskip("playwright")
import uvicorn
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from studio.app import create_app, sample_studio


@pytest.fixture
def base():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(create_app(sample_studio("tester")), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def page(base):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except PlaywrightError as e:  # no Chrome here
            pytest.skip(f"no Chrome: {e}")
        pg = browser.new_page(viewport={"width": 1440, "height": 900})
        pg.errors = []
        pg.on("console", lambda m: pg.errors.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.base = base
        pg.set_default_timeout(6000)
        pg.goto(base)
        pg.wait_for_selector("#grid .tabulator-row")
        yield pg
        browser.close()


def branch_name(page):
    return page.inner_text("#branch .bn")


# == the branch switcher ==
def test_branch_menu_lists_branches_and_switches(page):
    assert branch_name(page) == "main"
    page.click("#branch")
    page.wait_for_selector("#branch-menu")
    rows = page.locator(".branch-row")
    assert rows.count() == 2
    assert "1 ahead" in page.locator('.branch-row[data-branch="agent/price-review"]').inner_text()
    page.click('.branch-row[data-branch="agent/price-review"]')
    page.wait_for_function("document.querySelector('#branch .bn').textContent === 'agent/price-review'")
    assert page.locator("#branch-menu").count() == 0
    page.wait_for_selector("#branch-banner:not([hidden])")
    assert "ahead of main" in page.inner_text("#branch-banner")


def test_creating_a_branch_with_a_slash_name(page):
    page.click("#branch")
    page.fill("#branch-filter", "feat/x")
    page.click("[data-create]")
    page.wait_for_function("document.querySelector('#branch .bn').textContent === 'feat/x'")


def test_switching_with_pending_changes_shows_the_refusal_in_the_menu(page):
    page.request.put(page.base + "/api/value", data={"item": "price_rate", "coords": {"line": "L11"}, "value": 0.3})
    page.reload()
    page.wait_for_selector("#grid .tabulator-row")
    page.click("#branch")
    page.click('.branch-row[data-branch="agent/price-review"]')
    page.wait_for_selector("#branch-msg:not(:empty)")
    assert "pending" in page.inner_text("#branch-msg")
    assert branch_name(page) == "main"


def test_a_branch_name_with_markup_is_text(page):
    page.click("#branch")
    page.fill("#branch-filter", "<img src=x onerror=window.pwned=1>")
    assert page.locator("#branch-menu img").count() == 0
    assert page.evaluate("window.pwned") is None


def test_page_has_no_console_errors(page):
    page.click("#branch")
    page.keyboard.press("Escape")
    assert page.locator("#branch-menu").count() == 0
    assert page.errors == []


# == the changes bar and drawer ==
def put(page, item, line, value):
    page.request.put(page.base + "/api/value", data={"item": item, "coords": {"line": line}, "value": value})


def with_two_changes(page):
    put(page, "price_rate", "L11", 0.3)
    put(page, "price_rate", "L05", 0.55)
    page.reload()
    page.wait_for_selector("#grid .tabulator-row")


def test_editing_a_cell_shows_the_bar_and_the_drawer_diff(page):
    assert page.locator("#changebar").is_hidden()
    with_two_changes(page)
    assert "2 pending changes" in page.inner_text("#changebar") and "main" in page.inner_text("#changebar")
    page.click("#review-changes")
    page.wait_for_selector("#drawer .diff-row")
    assert page.locator("#drawer .diff-row").count() == 2
    text = page.inner_text("#drawer")
    assert "price_rate" in text and "0.3" in text and "0.55" in text
    assert page.locator("#drawer .diff-before").count() == 1   # L11 had no value before


def test_commit_is_disabled_without_a_summary(page):
    with_two_changes(page)
    page.click("#review-changes")
    assert page.is_disabled("#commit-go")
    page.fill("#commit-summary", "   ")
    assert page.is_disabled("#commit-go")
    page.fill("#commit-summary", "Raise two rates")
    assert page.is_enabled("#commit-go")
    assert "Commit to main" in page.inner_text("#commit-go")


def test_commit_clears_the_bar_and_discard_asks_first(page):
    with_two_changes(page)
    page.click("#changebar [data-discard-ask]")
    page.wait_for_selector("#dlg:not([hidden])")
    page.click("[data-dlg-cancel]")
    assert page.locator("#changebar").is_visible()
    page.click("#review-changes")
    page.fill("#commit-summary", "Raise two rates")
    page.fill("#commit-desc", "Cost plan, revision C")
    page.click("#commit-go")
    page.wait_for_selector("#changebar", state="hidden")
    assert page.locator("#drawer").is_hidden()
    log = page.request.get(page.base + "/api/log").json()
    assert log[0]["message"].startswith("Raise two rates") and "revision C" in log[0]["message"]
    put(page, "price_rate", "L11", 0.4)
    page.reload()
    page.wait_for_selector("#changebar")
    page.click("#changebar [data-discard-ask]")
    page.click("#dlg-go")
    page.wait_for_selector("#changebar", state="hidden")
    assert page.errors == []


# == history ==
def test_history_lists_commits_and_expands_one(page):
    page.click('#tabs [data-tab="history"]')
    page.wait_for_selector(".commit-row")
    assert page.locator(".commit-row").count() == 13
    assert page.locator("#model-tab").is_hidden()
    first = page.locator(".commit-row").first
    first.click()
    page.wait_for_selector(".commit-detail .diff-row")
    assert page.locator(".commit-detail .diff-row").count() >= 1
    first.click()
    assert page.locator(".commit-detail").count() == 0


def test_a_message_with_markup_is_text(page):
    put(page, "price_rate", "L11", 0.3)
    page.request.post(page.base + "/api/commit", data={"message": "<img src=x onerror=window.pwned=1>"})
    page.reload()
    page.wait_for_selector("#grid .tabulator-row")
    page.click('#tabs [data-tab="history"]')
    page.wait_for_selector(".commit-row")
    assert "<img src=x" in page.inner_text(".commit-row")
    assert page.locator("#vcs img").count() == 0
    assert page.evaluate("window.pwned") is None


# == compare and merge ==
PROPOSAL = "agent/price-review"


def open_compare(page):
    page.click('#tabs [data-tab="compare"]')
    page.wait_for_selector(".change-row")


def rate(page, line):
    cells = page.request.get(page.base + "/api/cells").json()["cells"]["price_rate"]
    return cells[line]["v"]


def test_compare_shows_the_agent_branch_and_merge_is_disabled_until_accepted(page):
    open_compare(page)
    assert page.input_value("#compare-branch") == PROPOSAL
    assert page.locator(".change-row").count() == 3
    assert "Nothing is accepted yet" in page.inner_text("#merge-box")
    assert page.is_disabled("#merge-go")
    assert page.locator(".calc-row").count() >= 1
    assert page.locator(".change-row [data-accept]").count() == 3


def test_accept_all_then_merge_lands_on_main_and_history_shows_it(page):
    open_compare(page)
    page.click("#accept-all")
    page.wait_for_selector("#merge-go:not([disabled])")
    page.fill("#merge-msg", "Land the rates")
    page.click("#merge-go")
    page.wait_for_selector("#toast:not([hidden])")
    assert "Merged" in page.inner_text("#toast")
    assert rate(page, "L03") == 0.04
    page.click('#tabs [data-tab="history"]')
    page.wait_for_selector(".commit-row")
    assert "Land the rates" in page.inner_text(".commit-row")


def test_reject_keeps_a_change_off_main(page):
    open_compare(page)
    page.click("#accept-all")
    page.wait_for_selector("#merge-go:not([disabled])")
    page.click('.change-row:has-text("L06") [data-reject]')
    page.wait_for_selector('.change-row:has-text("L06").rejected')
    page.click("#merge-go")
    page.wait_for_selector("#toast:not([hidden])")
    assert rate(page, "L03") == 0.04 and rate(page, "L06") == 0.25


def test_comment_requires_a_note(page):
    open_compare(page)
    page.click(".change-row [data-comment]")
    page.wait_for_selector("#dlg:not([hidden])")
    page.fill("#c-note", "  ")
    page.click("#dlg-form button[type=submit]")
    page.wait_for_selector("#dlg-err:not([hidden])")
    page.fill("#c-note", "why this rate?")
    page.click("#dlg-form button[type=submit]")
    page.wait_for_selector(".change-row .comment")
    assert "why this rate?" in page.inner_text(".change-row .comment")
    assert [e for e in page.errors if "422" not in e] == []   # the blank note was refused, which the browser logs


# == the formula editor ==
NEW_FORMULA = "lambda price_rate: price_rate * 2"


def formula_of(page, item):
    return page.request.get(page.base + "/api/model").json()["items"][item]["formula"]


def test_formula_dialog_uses_monaco_and_saves(page):
    try:
        urllib.request.urlopen("https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min/vs/loader.js", timeout=5)
    except OSError:
        pytest.skip("Monaco's CDN is not reachable from here")
    page.evaluate("openEditFormula('payment_amount')")
    page.wait_for_selector("#dlg .monaco-editor", timeout=20000)
    assert page.evaluate("monaco.editor.getEditors().length") == 1
    assert "price_rate" in page.evaluate("monaco.editor.getEditors()[0].getValue()")
    page.evaluate(f"monaco.editor.getEditors()[0].setValue({NEW_FORMULA!r})")
    page.click("#dlg-form button[type=submit]")
    page.wait_for_selector("#dlg", state="hidden")
    assert formula_of(page, "payment_amount") == NEW_FORMULA
    assert "1 pending change" in page.inner_text("#changebar")


def test_a_formula_the_model_refuses_shows_under_the_editor(page):
    page.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
    page.evaluate("openEditFormula('payment_amount')")
    page.wait_for_selector("textarea.formula-fallback", timeout=10000)
    page.fill("textarea.formula-fallback", "lambda x: import os")
    page.click("#dlg-form button[type=submit]")
    page.wait_for_selector("#dlg-err:not([hidden])")
    assert page.locator("#dlg").is_visible()


def test_formula_dialog_falls_back_to_a_textarea_when_the_cdn_is_blocked(page):
    page.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
    page.evaluate("openEditFormula('payment_amount')")
    page.wait_for_selector("textarea.formula-fallback", timeout=10000)
    assert page.locator(".monaco-editor").count() == 0
    page.fill("textarea.formula-fallback", NEW_FORMULA)
    page.click("#dlg-form button[type=submit]")
    page.wait_for_selector("#dlg", state="hidden")
    assert formula_of(page, "payment_amount") == NEW_FORMULA


def test_the_editor_suggests_the_models_item_names(page):
    try:
        urllib.request.urlopen("https://cdn.jsdelivr.net/npm/monaco-editor@0.52.2/min/vs/loader.js", timeout=5)
    except OSError:
        pytest.skip("Monaco's CDN is not reachable from here")
    page.evaluate("openEditFormula('payment_amount')")
    page.wait_for_selector("#dlg .monaco-editor", timeout=20000)
    page.evaluate("""(() => { const e = monaco.editor.getEditors()[0]; e.setValue("lambda x: x['price_r"); e.setPosition({lineNumber: 1, column: 100}); e.focus(); e.trigger('', 'editor.action.triggerSuggest', {}); })()""")
    page.wait_for_selector(".suggest-widget.visible")
    assert "price_rate" in page.inner_text(".suggest-widget")
    page.keyboard.press("Escape")
    assert page.locator("#dlg").is_visible()   # Escape closed the suggestions, not the dialog


# == usability ==
def open_view(page, title):
    page.click(f'#items-model button:has-text("{title}"), #items-view button:has-text("{title}")')
    page.wait_for_selector("#grid .tabulator-row")


def test_failing_cell_is_marked_with_a_reason(page):
    open_view(page, "Payment line")
    cell = page.locator(".t-fail").first
    assert "lines_have_terms" in (cell.get_attribute("title") or "") or "within_contract_value" in (cell.get_attribute("title") or "")
    assert cell.evaluate("e => getComputedStyle(e).backgroundColor") != "rgba(0, 0, 0, 0)"


def test_checks_banner_is_a_summary_that_expands(page):
    assert "3 checks failing" in page.inner_text("#checks .chk-summary")
    assert page.locator("#checks .chk-list").is_hidden()
    page.click("#checks .chk-summary")
    assert page.locator("#checks .chk-item").count() == 3
    page.click('#checks [data-show-fail="lines_have_terms"]')
    page.wait_for_selector(".t-sel")   # the table the check points into loads its cells first
    assert page.locator(".t-sel").count() == 1


def test_formula_in_the_panel_collapses_and_expands(page):
    assert page.locator("#detail .fline.collapsed").count() == 1
    assert page.inner_text("[data-formula-toggle]") == "Show more"
    page.click("[data-formula-toggle]")
    assert page.locator("#detail .fline.collapsed").count() == 0
    assert page.inner_text("[data-formula-toggle]") == "Show less"
    page.click("[data-edit-formula]")
    page.wait_for_selector("#dlg:not([hidden])")


def test_switching_view_clears_the_cell_panel(page):
    page.wait_for_function("document.querySelector('#detail').innerText.includes('Payment amount')")   # the panel fills from its own request
    open_view(page, "Contract")
    assert "Select a cell" in page.inner_text("#detail")


def test_question_mark_opens_the_shortcuts(page):
    page.keyboard.press("?")
    page.wait_for_selector("#dlg:not([hidden])")
    assert "Enter" in page.inner_text("#dlg") and "Esc" in page.inner_text("#dlg")


def test_the_intro_is_folded_away_and_headers_have_tooltips(page):
    assert page.evaluate("document.getElementById('about').open") is False
    assert page.locator(".tabulator-header .htip[title]").count() >= 1
    assert page.get_attribute("#toast", "aria-live") == "polite"


# == found by the final review ==
def test_enter_in_a_textarea_does_not_open_the_cell_editor(page):
    put(page, "price_rate", "L11", 0.3)
    page.reload()
    page.wait_for_selector("#grid .tabulator-row")
    open_view(page, "Payment line")
    page.locator('.tabulator-cell:text-is("0.05")').first.click()
    page.click("#review-changes")
    page.click("#commit-desc")
    page.keyboard.type("one")
    page.keyboard.press("Enter")
    page.keyboard.type("two")
    assert page.input_value("#commit-desc") == "one\ntwo"
    assert page.locator(".tabulator-cell.tabulator-editing").count() == 0


def test_a_slow_answer_for_the_branch_left_behind_does_not_replace_the_one_chosen(page):
    page.request.post(page.base + "/api/branches", data={"name": "zz"})
    page.request.post(page.base + "/api/checkout", data={"name": "main"})
    page.reload()
    page.wait_for_selector("#grid .tabulator-row")
    page.evaluate("""(() => { const f = window.fetch; window.fetch = (u, o) => String(u).includes('compare?branch=agent')
        ? new Promise(r => setTimeout(r, 1500)).then(() => f(u, o)) : f(u, o); })()""")
    page.click('#tabs [data-tab="compare"]')
    page.wait_for_selector("#compare-branch, #vcs .hint")
    page.select_option("#compare-branch", "zz")
    page.wait_for_timeout(2500)
    assert page.input_value("#compare-branch") == "zz"
    assert page.get_attribute("#vcs", "data-branch") == "zz"
    assert page.locator(".change-row").count() == 0
