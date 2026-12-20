"""Loopback Chrome check for site edits on a temporary hub with simulated nodes.

uv run --no-project --python 3.12 --with playwright python scripts/check_sites_dashboard.py
"""

import json
import sys
import tempfile
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, hub, schema  # noqa: E402


def beat(node, site, seq=1):
    radio = dict(iface="wlan0", state="connected", rssi=-64, rssi_med=-64, rssi_samples=10)
    row = dict(id=seq, ts=time.time(), site=site, interval_s=300, signals=12, ver=f"test-{seq}",
               ping_iface="wlan0", wifi_json=json.dumps(radio))
    table = dict(columns=list(row), rows=[list(row.values())])
    assert hub.ingest(dict(node=node, tables={"heartbeats": table})) == {"heartbeats": 1}


def check(page, base):
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(5000)
    endpoint = base + "/api/sites"
    headers = {"Origin": base, "X-Smokemon-Action": "sites"}
    manage = page.locator("#manage-sites")
    editor = page.locator("#sites-editor")
    save = editor.locator("#save-sites")
    search = editor.locator("#site-search")
    unassigned = editor.locator("#site-unassigned")

    def row(node):
        return editor.locator(f'[data-site-row="{node}"]')

    def field(node):
        return row(node).locator('input[type="text"]')

    def save_changes(*changes):
        with page.expect_response(endpoint) as response:
            save.click()
        r = response.value
        assert r.ok, r.text()
        actual = r.request.post_data_json["changes"]
        assert sorted(actual, key=lambda change: change["node"]) == list(changes), actual
        assert r.json()["changed"] == len(changes)
        expect(editor).to_be_hidden()

    beat("till-a", "")
    beat("till-b", "")
    beat("till-c", "Depot")
    # Warm the Wi-Fi cache before saving so this also tests immediate invalidation.
    wifi = base + "/api/wifi"
    assert {s["site"] for s in page.request.get(wifi).json()["sites"]} == {"till-a", "till-b", "Depot"}
    page.goto(base + "/?refresh=600#fleet")
    manage.click()
    expect(save).to_be_disabled()
    unassigned.check()
    expect(row("till-c")).to_be_hidden()
    search.fill("till-a")
    expect(row("till-b")).to_be_hidden()
    field("till-a").fill("Täby Centrum")
    search.fill("till-b")
    expect(row("till-a")).to_be_hidden()
    field("till-b").fill("Malmö")
    expect(editor.locator("[role=status]")).to_contain_text("1 hidden")
    page.evaluate("refresh()")
    search.fill("")
    expect(field("till-a")).to_have_value("Täby Centrum")
    save_changes(dict(node="till-a", site="Täby Centrum", revision=0), dict(node="till-b", site="Malmö", revision=0))
    expect(page.locator("#site-saved")).to_contain_text("2 nodes")
    groups = page.locator("#fleet-full .site-plan")
    expect(groups.filter(has_text="Täby Centrum")).to_contain_text("till-a")
    expect(groups.filter(has_text="Malmö")).to_contain_text("till-b")
    assert {s["site"] for s in page.request.get(wifi).json()["sites"]} == {"Täby Centrum", "Malmö", "Depot"}

    # Force a fresh read of a later report from a node still using its original installation.
    beat("till-a", "", seq=2)
    config.HUB_CACHE_TTL_S = 0
    page.reload()
    expect(groups.filter(has_text="Täby Centrum")).to_contain_text("till-a")
    fleet = {n["node"]: n for n in page.request.get(base + "/api/overview").json()["fleet"]}
    a = fleet["till-a"]
    assert a["heartbeat"]["ver"] == "test-2" and a["reported_site"] == ""
    assert a["site"] == a["site_override"] == "Täby Centrum"
    page.locator('button[data-v="wifi"]').click()
    expect(page.locator("#wifi-table tbody tr").filter(has_text="till-a")).to_contain_text("Täby Centrum")
    rank = page.locator("#wifi-ranks tbody tr").filter(has_text="Täby Centrum")
    expect(rank.locator("td").last).to_have_text("2")
    page.locator('button[data-v="fleet"]').click()

    # Explicitly unassigning a node differs from returning to its reported site.
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 375, "height": 810})
    edit = page.locator('.node button[data-edit-site="till-c"]')
    edit.click()
    expect(editor.locator("[data-site-row]")).to_have_count(1)
    expect(field("till-c")).to_have_value("Depot")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert editor.evaluate("el => el.scrollWidth <= el.clientWidth")
    row("till-c").get_by_role("button", name="Clear").click()
    save_changes(dict(node="till-c", site="", revision=0))
    expect(groups.filter(has_text="Unassigned")).to_contain_text("till-c")
    edit.click()
    expect(field("till-c")).to_have_value("")
    row("till-c").get_by_role("button", name="Use reported").click()
    save_changes(dict(node="till-c", site=None, revision=1))
    expect(groups.filter(has_text="Depot")).to_contain_text("till-c")

    # A second admin saved first. The stale editor must show the error and keep the draft.
    manage.click()
    assert editor.evaluate("el => el.scrollWidth <= el.clientWidth")
    field("till-a").fill("Draft")
    data = {"changes": [dict(node="till-a", site="Uppsala", revision=1)]}
    assert page.request.post(endpoint, headers=headers, data=data).ok
    with page.expect_response(endpoint) as conflict:
        save.click()
    assert conflict.value.status == 409
    expect(editor.locator("#site-error")).to_contain_text("changed")
    expect(field("till-a")).to_have_value("Draft")
    editor.locator("#cancel-sites").click()
    config.UPDATE_ADMINS = {"100.64.0.2"}
    page.evaluate("refresh()")
    expect(groups.filter(has_text="Uppsala")).to_contain_text("till-a")
    expect(manage).to_be_hidden()
    expect(page.locator("[data-edit-site]")).to_have_count(0)
    assert page.request.post(endpoint, headers=headers, data=data).status == 403
    assert not errors, errors


def main():
    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        config.PUBLIC_URL = f"http://127.0.0.1:{server.server_port}"
        config.HUB_CACHE_TTL_S = 30
        config.HUB_SECRET = "test-only"
        config.WEB_INVITE_ORIGINS = {config.PUBLIC_URL}
        config.UPDATE_ADMINS = {"127.0.0.1"}
        config.ENROLL_ARCHIVE = str(Path(td) / "fixture.pyz")
        with zipfile.ZipFile(config.ENROLL_ARCHIVE, "w") as archive:
            archive.writestr("__main__.py", "fixture")
            archive.writestr("smokemon/__main__.py", "fixture")
        Path(config.ENROLL_ARCHIVE).chmod(0o644)
        db_path = str(Path(td) / "hub.db")
        hub._conn = core.connect(db_path, check_same_thread=False)
        schema.init_hub(hub._conn)
        hub._ro_conn = core.connect_ro(db_path)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                chrome = pw.chromium.launch(channel="chrome", headless=True, args=["--no-proxy-server"])
                check(chrome.new_page(), config.PUBLIC_URL)
                chrome.close()
        finally:
            server.shutdown()
            hub._ro_conn.close()
            hub._conn.close()
    print("Site editor dashboard check passed")


if __name__ == "__main__":
    main()
