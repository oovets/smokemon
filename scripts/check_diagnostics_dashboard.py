"""Optional browser regression. Run from a checkout with Chrome installed:
uv run --no-project --python 3.12 --with playwright python scripts/check_diagnostics_dashboard.py
"""

import json
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, hub, kpi, schema  # noqa: E402


def seed(db):
    node = "field-1"
    now = time.time()
    # Only the daily archive should still know about the weaker signal and hotter GPU.
    for age, temp, rssi in ((200 * 86400, 84, -89), (12, 62, -64)):
        schema.insert(db, "heartbeats", [dict(
            ts=now - age, interval_s=300, site="Stockholm", ping_iface="wlan0",
            wifi_json=json.dumps(dict(active=True, iface="wlan0", rssi_min=rssi)),
            hardware_json=json.dumps(dict(gpu_temp_c=temp, cpu_mhz=1400, power_w=12)),
        )], node=node)
    db.commit()
    kpi.maintain(db, now)
    db.execute("DELETE FROM heartbeats WHERE ts<?", (now - 90 * 86400,))
    for phase, age, gpu, cpu in (("open", 900, 91, 136), ("close", 400, 71, 8)):
        processes = dict(interval_s=30, rank_by="cpu", rows=[
            dict(name="<i>worker</i>", pid=412, cpu_pct=cpu, rss_mb=512),
        ])
        schema.insert(db, "incidents", [dict(
            ts=now - age, uid="heat01", transition=phase, signal="host.temp", severity="warn",
            opened_ts=now - 900, worst_value=91, threshold=85,
            diagnostics_json=json.dumps(dict(processes=processes, hardware=dict(gpu_temp_c=gpu))),
        )], node=node)
    network = dict(iface="wlan0", interval_s=20, retrans_delta=21, rx_bps=2300000,
                   wifi=dict(state="connected", rssi_min=-82, tx_packets=50, retries=9))
    schema.insert(db, "incidents", [dict(
        ts=now - 200, uid="loss01", transition="open", signal="ping.loss", entity="wan",
        severity="crit", opened_ts=now - 200, worst_value=50, threshold=20,
        diagnostics_json=json.dumps(dict(network=network)),
    )], node=node)
    schema.insert(db, "incident_samples", [dict(
        ts=now - 200, uid="loss01", phase="context", signal="ping.gateway_loss", value=40, entity="router",
    )], node=node)
    db.commit()


def check(page, base):
    errors = []
    page.set_default_timeout(5000)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("response", lambda r: errors.append(r.url) if r.status >= 400 else None)

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
        assert not page.locator("#failure").text_content(), page.url
        assert not errors, errors

    for width in (1160, 375):
        page.set_viewport_size({"width": width, "height": 810})
        page.goto(base + "/?refresh=600#hardware")
        page.locator('#hardware-table a[href="#hardware=field-1"]').click()
        sensors = page.locator("#v-hardware .hw-evidence")
        assert "62 °C" in sensors.text_content() and "1400 MHz" in sensors.text_content()
        fits()

        page.locator('#v-hardware a[href="#trend=field-1"]').click()
        page.locator("#trend-hours").select_option("24")
        page.wait_for_selector('#trend-body .trend-row span:text("62 °C")')
        assert "84 °C" not in page.locator("#trend-body").text_content()
        page.locator("#trend-hours").select_option("8760")
        page.wait_for_selector('#trend-body .trend-row span:text("84 °C")')
        assert "-89 dBm" in page.locator("#trend-body").text_content()
        assert "2 reports" in page.locator("#trend-body").text_content()
        assert "incident details for 90 days" in page.locator("#trend-body").text_content()
        dates = page.locator("#trend-body .title-row b").inner_text().split(" → ")
        assert len(dates) == 2 and dates[0] != dates[1]
        page.locator(".trend-inspector input").press("ArrowLeft")
        page.wait_for_selector("#trend-body .inspect")
        page.locator(".trend-inspector button").click()
        page.wait_for_selector('#trend-body .trend-row span:text("84 °C")')
        fits()

        page.goto(base + "/?refresh=600#incident=heat01")
        opened = page.locator(".snapshots details[open]")
        assert "136%" in opened.locator(".processes").text_content()
        assert "<i>worker</i>" in opened.text_content() and not opened.locator("i").count()
        assert "91 °C" in opened.locator(".hw-evidence").text_content()
        recovery = page.locator(".snapshots details").filter(has_text="Recovery")
        recovery.locator("summary").click()
        recovery.locator(".processes").wait_for()
        assert "8%" in recovery.text_content() and "71 °C" in recovery.text_content()
        assert page.locator("#detail").evaluate("el => el.scrollWidth <= el.clientWidth")
        fits()

        page.goto(base + "/?refresh=600#incident=loss01")
        network = page.locator(".snapshots .snapshot-part")
        network.get_by_text("TCP retransmits").wait_for()
        assert all(t in network.text_content() for t in ("wlan0", "21", "2.3 Mb/s", "-82 dBm", "18"))
        assert not page.locator(".snapshots .processes").count()
        assert page.locator("#detail").evaluate("el => el.scrollWidth <= el.clientWidth")
        fits()
        page.keyboard.press("Escape")
        page.wait_for_selector("#detail", state="hidden")


def main():
    config.HUB_CACHE_TTL_S = 0
    config.HUB_RETENTION_DAYS = 90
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
    print("Diagnostics dashboard check passed")


if __name__ == "__main__":
    main()
