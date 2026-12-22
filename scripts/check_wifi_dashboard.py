"""Loopback-only Wi-Fi dashboard check with synthetic stores and radio history.

uv run --no-project --python 3.12 --with playwright python scripts/check_wifi_dashboard.py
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
from smokemon import config, core, hub, schema  # noqa: E402


def seed(db):
    now = time.time() - 15
    a, b = "AP-1234abcdef", "AP-abcde12345"
    events = [
        dict(ts=now - 100, kind="roam", **{"from": a, "to": b}, active=True, gateway_loss=2),
        dict(ts=now - 60, kind="disconnect", **{"from": b}),
        dict(ts=now - 25, kind="reconnect", to=b, gap_s=35, gateway_loss=9),
    ]

    def beat(name, site, radio, route="wlan0", age=0, router=None, gateway=0, external=0):
        schema.insert_one(db, "heartbeats", dict(
            ts=now - age, interval_s=300, signals=12, site=site, ping_iface=route,
            wifi_json=json.dumps(radio) if radio else None, router_json=json.dumps(router) if router else None,
            ping_gateway_loss_pct=gateway, ping_loss_pct=external,
        ), node=name)

    def wifi(dbm, tx=144):
        return dict(iface="wlan0", ap=b, state="connected", rssi=dbm, rssi_med=dbm, rssi_min=dbm-4,
                    rssi_max=dbm+6, tx_min=tx/2, tx_med=tx, tx_max=tx+20, tx_mbps=tx, freq_mhz=5180,
                    rssi_samples=10, weak=9 if dbm < -75 else 0, retries=14, failed=0, tx_packets=1500)

    for i in range(287, 0, -1):
        if 110 < i < 145:
            continue
        rssi = -67 - (i // 12) % 4 * 3 - i % 4
        beat("till-01", "South", wifi(rssi, 72 + i % 9 * 6), age=i*300,
             gateway=i%4 if i%12==1 else 0, external=i%7 if i%11==1 else 0)
    decision = dict(state="restored", reason="worse", ts=now - 15, source="5", target="2.4", until=now + 3600,
                    before=dict(loss=3.5, rtt=22, failures=0.3), after=dict(loss=10.4, rtt=41, failures=2.1))
    beat("till-01", "South", dict(wifi(-82), adaptive=decision, roams=1, disconnects=1, reconnects=1,
                                   events=events, unstable=True, unstable_reasons=["disconnects"]), gateway=8, external=10)
    beat("till-02", "North", dict(wifi(-54), adaptive=dict(state="watching", reason="healthy", ts=now)), external=30)
    preferred = dict(reason="preferred", ts=now, source="5", target="2.4")
    beat("till-03", "North", dict(wifi(-60), adaptive=dict(preferred, state="returning")))
    beat("till-04", "North", dict(wifi(-60), freq_mhz=2412, adaptive=dict(preferred, state="returned")))
    beat("till-05", "North", dict(wifi(-60), adaptive=dict(decision, state="fallback", source="2.4", target="5")))
    beat("standby", "North", wifi(-63), route="enp2s0", external=99)
    beat("wired", "South", None, route="eth0")
    beat("legacy", "North", None, route=None)
    beat("silent", "Depot", wifi(-91), age=2 * 86400)
    beat("router", "South", None, route="eth0", router=dict(
        wifi_rssi_dbm=-60, wifi_rssi_min_dbm=-80, wifi_clients=6, wifi_measured=5, wifi_weak=1))
    beat("shop&lab", "Test <site>", {
        "state": "unavailable", "reason": "<img src=bad>",
        "events": [dict(events[0], active=False, gateway_loss=88)],
    }, route=None)
    schema.insert_one(db, "incidents", dict(ts=now, opened_ts=now, signal="wifi.unstable", entity="",
                                            uid="unstable", severity="warn", transition="open", value=1),
                      node="till-01")
    for name, value in (("swings", 4), ("disconnects", 2), ("retries", 110), ("failures", 5)):
        schema.insert_one(db, "incident_samples", dict(ts=now, phase="context", uid="unstable",
                          signal="wifi." + name, value=value), node="till-01")
    db.commit()


def check(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(5000)
    page.goto(base + "/?refresh=600")
    page.wait_for_selector('button[data-v="wifi"]')
    page.keyboard.press("g")
    page.keyboard.press("w")
    page.wait_for_selector("#wifi-summary .stat")
    assert "Waiting for the first node report" in page.locator("#wifi-table").inner_text()
    seed(hub._conn)
    page.evaluate("refresh()")
    ranks = page.locator("#wifi-ranks .wf-store")
    assert ranks.all_inner_texts() == ["1. South", "2. North"]
    table = page.locator("#wifi-table")
    for finding in ("Weak reception", "upstream", "Wi-Fi standby", "Offline", "Client mean", "Ethernet", "Test <site>",
                    "5 GHz · Traffic via enp2s0", "1 weak client", "Adaptive · Restored 5 GHz", "Adaptive · Monitoring",
                    "Adaptive · Returning to 2.4 GHz", "Adaptive · Returned to 2.4 GHz"):
        assert finding in table.text_content(), finding
    assert table.get_by_text("Adaptive · On fallback", exact=True).count() == 1
    assert "-91" not in table.inner_text() and "99%" not in table.inner_text()
    ranks.first.click()
    assert table.locator("tbody tr").count() == 3
    page.locator("#wifi-filter").fill("till")
    page.evaluate("refresh()")
    assert table.locator("tbody tr").count() == 1
    table.get_by_role("link", name="till-01").click()
    page.wait_for_selector("#wifi-detail .wf-plot")
    detail = page.locator("#wifi-detail")
    assert page.evaluate("window.scrollY === 0")
    assert detail.locator(".wf-plot").count() == 3
    assert detail.locator(".wf-timeline tbody tr").count() == 3
    for part in ("35s", "9%", "reconnect", "AP-abcde12345", "roam", "disconnect", "1 reconnect",
                 "Adaptive band selection", "Link quality fell during the trial.", "Next trial allowed",
                 "Failures per 100 TX packets", "2.4 GHz", "10.4%", "22 ms"):
        assert part in detail.text_content(), part
    first = detail.locator(".wf-plot").first
    assert detail.locator(".wf-tick").evaluate_all("els => els.length === 9 && els.every(el => el.offsetHeight < 20)")
    assert first.locator("path").first.get_attribute("d").count("M") >= 2
    first.press("Home")
    assert first.get_attribute("aria-valuenow") == "0"
    first.press("ArrowRight")
    assert detail.locator('.wf-plot[aria-valuenow="1"]').count() == 3
    page.emulate_media(color_scheme="dark")
    assert page.locator("html").evaluate("el => getComputedStyle(el).colorScheme") == "dark"
    for hours in ("168", "720", "24"):
        with page.expect_response("**/api/wifi?node=till-01&hours=" + hours):
            page.locator("#wifi-hours").select_option(hours)
        first.wait_for()
    page.route("**/api/wifi?*", lambda route: route.fulfill(status=503))
    page.evaluate("refresh()")
    assert not detail.count() and "unavailable" in page.locator("#v-wifi").inner_text()
    page.unroute("**/api/wifi?*")
    page.evaluate("refresh()")
    first.wait_for()
    page.set_viewport_size({"width": 375, "height": 810})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for name, expected in (("till-03", "Trying the preferred Wi-Fi profile."),
                           ("till-04", "The hub responded on the preferred band."), ("till-05", "Retry allowed"),
                           ("standby", "No ping measurements"), ("wired", "No Wi-Fi reports"),
                           ("router", "Weakest"), ("silent", "No recent report"),
                           ("shop&lab", "<img src=bad>"), ("", "Node quality")):
        page.locator("#wifi-node").select_option(name)
        page.get_by_text(expected, exact=False).first.wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
        assert not page.locator("#v-wifi img").count()
        if name == "till-05":
            assert "Link quality fell during the trial. The hub was reachable on the fallback band." in detail.inner_text()
        if name == "router":
            assert "TX link" not in detail.inner_text()
            assert "Adaptive band selection" not in detail.inner_text()
        if name == "shop&lab":
            assert "Standby" in detail.locator(".wf-timeline").inner_text() and "88%" not in detail.inner_text()
        if name == "":
            assert table.locator("tbody tr").count() == 1
            page.locator("#wifi-filter").fill("")
            page.locator("#wifi-site").select_option("")
            assert table.locator("tbody tr").count() == 11
    page.goto(base + "/?refresh=600#incident=unstable")
    page.wait_for_selector("#incident-body")
    text = page.locator("#incident-body").text_content()
    assert "110 per 100 TX packets" in text and "1 = unstable" in text and "% loss" not in text
    assert not errors, errors


def main():
    config.HUB_CACHE_TTL_S = 0
    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        db_path = str(Path(td) / "hub.db")
        hub._conn = core.connect(db_path, check_same_thread=False)
        schema.init_hub(hub._conn)
        hub._ro_conn = core.connect_ro(db_path)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                chrome = pw.chromium.launch(channel="chrome", headless=True)
                check(chrome.new_page(), f"http://127.0.0.1:{server.server_port}")
                chrome.close()
        finally:
            server.shutdown()
            hub._ro_conn.close()
            hub._conn.close()
    print("Wi-Fi dashboard check passed")


if __name__ == "__main__":
    main()
