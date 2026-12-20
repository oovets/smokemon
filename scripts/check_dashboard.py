"""Optional browser regression. Run from a checkout with Chrome installed:
uv run --no-project --python 3.12 --with playwright python scripts/check_dashboard.py
"""

import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, hub, schema  # noqa: E402


def seed(db):
    now = time.time()
    for name, age in (("pi-a", 10), ("pi-b", 1100), ("pi-c", 35)):
        schema.insert(
            db,
            "heartbeats",
            [dict(ts=now - age, interval_s=300, site="Stockholm", temp_c=42, disk_used_pct=64, signals=15)],
            node=name,
        )
        if name == "pi-b":
            continue
        uid = "active-" + name
        schema.insert(
            db,
            "incidents",
            [
                dict(
                    ts=now - 30000,
                    uid=uid,
                    transition="open",
                    signal="ping.loss",
                    entity="wan",
                    severity="crit",
                    opened_ts=now - 30000,
                    worst_value=100,
                    threshold=20,
                )
            ],
            node=name,
        )
        schema.insert(
            db,
            "incident_samples",
            [
                dict(ts=now - 30000, uid=uid, phase="context", signal="ping.gateway_loss", value=0, entity="router"),
                dict(ts=now - 30000, uid=uid, phase="during", signal="ping.loss", value=100, entity="wan"),
            ],
            node=name,
        )
    for j in range(200):
        t = now - 28000 + j * 100
        schema.insert(
            db,
            "incidents",
            [
                dict(ts=t + d, uid="c" + str(j), transition=op, signal="host.mem", severity=sev, opened_ts=t)
                for d, op, sev in [(0, "open", "warn"), (70, "close", "info")]
            ],
            node="pi-a",
        )
    db.commit()


def check(page, base):
    errors = []
    page.set_default_timeout(5000)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("response", lambda r: errors.append(r.url) if r.status >= 400 else None)
    page.goto(base + "/?refresh=600")
    page.wait_for_selector("#issues article")
    assert page.locator("#issues article").count() == 1
    # text_content, not inner_text: problem headlines are set in capitals by CSS.
    assert "Multiple nodes" in page.locator("#issues").text_content()
    assert "pi-b" in page.locator("#coverage").inner_text()
    assert "200×" in page.locator("#recurring").inner_text()
    page.locator("#issues .actions a").first.click()
    page.wait_for_selector("#win")
    assert "router" in page.locator("#detail").inner_text()
    page.locator("#detail summary").click()
    page.locator("#detail input[name=note]").fill("Looking into <router>")
    page.locator("#detail input[name=token]").fill(config.OPERATOR_TOKEN)
    page.locator("#detail form button").click()
    page.wait_for_selector("#detail .ack")
    assert "Looking into <router>" in page.locator("#detail").inner_text()
    page.keyboard.press("Escape")
    page.wait_for_selector("#detail", state="hidden")
    page.locator('button[data-v="history"]').click()
    page.wait_for_selector("#hist-wrap tr.inc")
    assert page.locator("#hist-wrap tr.inc").count() == 50
    page.locator("#hist-page button").last.click()
    page.wait_for_selector('#hist-page span:text("Page 2")')
    page.locator('button[data-v="incidents"]').click()
    page.wait_for_selector("#inc-wrap tr.inc")
    assert page.locator("#inc-wrap tr.inc").count() == 2
    page.locator('button[data-v="fleet"]').click()
    page.locator('#fleet-full .n a[href="#node=pi-b"]').click()
    page.locator("#selected-node summary").click()
    page.locator("#selected-node input[name=token]").fill(config.OPERATOR_TOKEN)
    page.locator("#selected-node form button").click()
    page.wait_for_selector('#selected-node .tag:text("Maintenance until")')
    page.locator('#selected-node a[href="#trend=pi-b"]').click()
    page.wait_for_selector("#trend-body .bars")
    page.set_viewport_size({"width": 375, "height": 810})
    for tab, selector in [
        ("trends", "#trend-body .bars"),
        ("health", "#storage .stat"),
        ("density", "#density tr"),
        ("logs", "#logs .empty"),
        ("alerts", "#alerts .destination"),
        ("fleet", "#fleet-full .node"),
        ("overview", "#issues .case"),
    ]:
        page.locator(f'button[data-v="{tab}"]').click()
        page.wait_for_selector(selector)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), tab
        assert not page.locator("#failure").inner_text()
    page.goto(base + "/#incident=active-pi-c")
    page.wait_for_selector("#win")
    assert not errors, errors


def main():
    config.HUB_CACHE_TTL_S = 0
    config.OPERATOR_TOKEN = "test-only"
    with tempfile.TemporaryDirectory() as td:
        path = td + "/hub.db"
        db = core.connect(path, check_same_thread=False)
        schema.init_hub(db)
        hub._conn = db
        hub._ro_conn = core.connect_ro(path)
        seed(db)
        with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as s:
            threading.Thread(target=s.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(channel="chrome", headless=True)
                    page = browser.new_page(viewport={"width": 1160, "height": 800})
                    check(page, f"http://127.0.0.1:{s.server_port}")
                    browser.close()
            finally:
                s.shutdown()
                hub._ro_conn.close()
                db.close()
    print("Dashboard check passed")


if __name__ == "__main__":
    main()
