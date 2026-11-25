"""A table with many items shows a page of them at a time, and fetches the cells of that page only. Skipped without Playwright and Chrome:

    uv run --with playwright python -m pytest tests/test_ui_pager.py
"""

import json
import socket
import threading
import time

import pytest

pytest.importorskip("playwright")
import uvicorn
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from studio.app import create_app, sample_studio
from studio.service import Studio

import tracemodel as tm

N = 95


def many():
    repo = tm.Repo.memory("tester")
    m = repo.model
    m.add_dimension("d", ["A", "B"])
    for i in range(N):
        m.add_item(f"item_{i:02d}", ("d",), description=f"Line {i:02d}")
    with m.transaction():
        for i in range(N):
            m.set_value(f"item_{i:02d}", {"d": "A"}, float(i), {"document": "Doc"})
    repo.commit("load")
    return Studio(repo, "Many items", [])


def serve(studio):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(create_app(studio), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    return server, thread, f"http://127.0.0.1:{port}"


@pytest.fixture
def open_page():
    stop = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except PlaywrightError as e:
            pytest.skip(f"no Chrome: {e}")

        def go(studio):
            server, thread, base = serve(studio)
            stop.append((server, thread))
            pg = browser.new_page(viewport={"width": 1440, "height": 900})
            pg.asked = []
            pg.errors = []
            pg.on("request", lambda r: pg.asked.append(json.loads(r.post_data)["items"]) if r.url.endswith("/api/cells/items") and r.post_data else None)
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.set_default_timeout(6000)
            pg.goto(base)
            pg.wait_for_selector("#grid .tabulator-row")
            return pg

        yield go
        browser.close()
    for server, thread in stop:
        server.should_exit = True
        thread.join(5)


def pager(pg):
    return pg.inner_text("#itempager").split("\n")[0]


def test_a_table_with_many_items_shows_a_page_and_fetches_only_it(open_page):
    pg = open_page(many())
    assert pager(pg) == f"Items 1–40 of {N}"
    assert pg.locator('[data-ipage="-1"]').is_disabled()
    asked = [i for batch in pg.asked for i in batch]
    assert len(asked) == 40 and asked[0] == "item_00" and "item_40" not in asked   # not the other 55
    pg.click('[data-ipage="1"]')
    pg.wait_for_function("document.querySelector('#itempager').innerText.indexOf('41–80')>=0")
    assert pager(pg) == f"Items 41–80 of {N}"
    assert "item_40" in pg.asked[-1] and "item_00" not in pg.asked[-1]
    pg.click('[data-ipage="1"]')
    pg.wait_for_function("document.querySelector('#itempager').innerText.indexOf('81–95')>=0")
    assert pg.locator('[data-ipage="1"]').is_disabled()
    assert not pg.errors


def test_searching_narrows_the_items_and_fetches_only_those(open_page):
    pg = open_page(many())
    pg.fill("#ipq", "line 77")
    pg.press("#ipq", "Enter")
    pg.wait_for_function("document.querySelector('#itempager').innerText.indexOf('matching')>=0")
    assert pager(pg) == "Items 1–1 of 1 matching"
    assert pg.asked[-1] == ["item_77"]   # only the one that was not loaded yet
    assert "Line 77" in pg.inner_text("#grid")
    assert not pg.errors


def test_a_small_table_has_no_pager(open_page):
    pg = open_page(sample_studio("tester"))
    assert pg.locator("#itempager").is_hidden()
