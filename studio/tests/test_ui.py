"""The page, driven in a real browser. Skipped without Playwright and Chrome:

    uv run --with playwright pytest tests/test_ui.py
"""

import socket
import threading
import time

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
