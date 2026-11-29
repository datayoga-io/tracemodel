"""A browser on a studio served for the test. Skipped without Playwright and Chrome:

    uv run --with playwright python -m pytest tests/test_ui_pager.py tests/test_ui_state.py
"""

import json
import socket
import threading
import time

import pytest


def serve(studio):
    import uvicorn
    from studio.app import create_app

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
    """`go(studio, hash="")` opens the page on a studio. The page records `asked` (the items each cell fetch named) and `errors`."""
    pytest.importorskip("playwright")
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    stop = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", args=["--no-sandbox"])
        except PlaywrightError as e:
            pytest.skip(f"no Chrome: {e}")

        def go(studio, hash=""):
            server, thread, base = serve(studio)
            stop.append((server, thread))
            pg = browser.new_page(viewport={"width": 1440, "height": 900})
            pg.base = base
            pg.asked = []
            pg.errors = []
            pg.on("request", lambda r: pg.asked.append(json.loads(r.post_data)["items"]) if r.url.endswith("/api/cells/items") and r.post_data else None)
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.set_default_timeout(6000)
            pg.goto(base + hash)
            pg.wait_for_selector("#grid .tabulator-row")
            return pg

        yield go
        browser.close()
    for server, thread in stop:
        server.should_exit = True
        thread.join(5)
