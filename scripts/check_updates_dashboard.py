"""Loopback Chrome check with a temporary hub, test packages and simulated node polls.

uv run --no-project --python 3.12 --with playwright python scripts/check_updates_dashboard.py
"""

import hashlib
import sys
import tempfile
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import __version__, config, core, hub, schema  # noqa: E402


def publish(revision):
    path = Path(config.ENROLL_ARCHIVE)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("__main__.py", revision)
        archive.writestr("smokemon/__main__.py", revision)
        archive.writestr("smokemon/static/openwrt/sender.sh", "sender")
        archive.writestr("smokemon/static/openwrt/probe.uc", "probe")
    path.chmod(0o644)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(page, base):
    errors, requests = [], []
    endpoint = base + "/api/updates"
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on("request", lambda r: requests.append(r.method) if r.url == endpoint else None)
    page.set_default_timeout(5000)

    def poll(name, current="b" * 64, kind="linux", **extra):
        r = page.request.post(endpoint + "/poll", headers={"X-Smokemon-Key": config.HUB_SECRET},
                              data=dict(node=name, kind=kind, current=current, **extra))
        assert r.ok, r.text()
        return r.json()["job"]

    release = publish("first")
    for name in ("pi-a", "pi-b", "ap", "legacy"):
        schema.insert_one(hub._conn, "heartbeats", dict(ts=time.time(), site="North", interval_s=300,
                          ver="openwrt/test" if name == "ap" else "test"), node=name)
    hub._conn.commit()
    poll("pi-a")
    poll("pi-b")
    poll("ap", hashlib.sha256(b"senderprobe").hexdigest(), kind="openwrt")
    with hub._conn:
        hub._conn.execute("UPDATE node_updates SET seen=0 WHERE node='pi-b'")

    page.goto(base + "/?refresh=600")
    page.wait_for_selector("#summary .stat")
    assert not requests
    page.get_by_role("button", name="Sites & nodes").click()
    panel = page.locator("#node-updates")
    button = panel.get_by_role("button", name="Update all nodes")
    expect(button).to_be_enabled()
    expect(panel).to_contain_text("1/4 up to date")
    assert __version__ in panel.text_content() and release[:10] in panel.text_content()
    assert "2 ready" in panel.text_content() and "Offline nodes" in panel.text_content()
    panel.locator("summary").click()
    assert panel.locator("tbody tr").count() == 4 and "OpenWrt" in panel.text_content()
    assert "No updater" in panel.text_content()
    # Two clicks in the same event-loop turn must queue just one request.
    button.evaluate("el => { el.click(); el.click(); }")
    expect(button).to_be_disabled()
    expect(panel).to_contain_text("2 queued")
    assert requests.count("POST") == 1 and panel.locator("details[open]").count()
    assert "Updater offline" in panel.locator("tr").filter(has_text="pi-b").text_content()
    job = poll("pi-a")
    assert job["sha256"] == release
    page.evaluate("refresh()")
    expect(panel).to_contain_text("1 updating")
    expect(panel).to_contain_text("1 queued")
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 375, "height": 810})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert panel.locator(".scroll").evaluate("el => el.scrollWidth <= el.clientWidth")
    poll("pi-a", id=job["id"], result="rolled_back")
    poll("pi-b", id=poll("pi-b")["id"], result="failed")
    page.evaluate("refresh()")
    expect(button).to_be_enabled()
    assert "1 rolled back" in panel.text_content() and "1 failed" in panel.text_content()

    # An old page cannot queue a release the user has not seen or bypass lost permissions.
    release = publish("second")
    button.click()
    expect(panel).to_contain_text("release changed")
    expect(panel).to_contain_text(release[:10])
    assert not poll("pi-a")
    config.UPDATE_ADMINS = {"100.64.0.2"}
    button.click()
    expect(panel).to_contain_text("authorized device")
    expect(panel).to_contain_text("read-only")
    expect(button).to_be_disabled()
    assert not poll("pi-b")
    page.route(endpoint, lambda route: route.fulfill(status=503))
    page.evaluate("refresh()")
    assert not panel.count()
    assert "unavailable" in page.locator("#v-fleet").inner_text() and page.locator("#fleet-full .node").count() == 4
    page.unroute(endpoint)
    config.UPDATE_ADMINS = {"127.0.0.1"}
    page.evaluate("refresh()")
    button.click()
    expect(panel).to_contain_text("2 queued")
    for name in ("pi-a", "pi-b"):
        job = poll(name)
        assert job["sha256"] == release
        poll(name, current=release, id=job["id"], result="updated")
    page.evaluate("refresh()")
    expect(panel).to_contain_text("3/4 up to date")
    expect(button).to_be_disabled()
    assert not panel.locator("[role=alert]").text_content()
    config.UPDATE_ADMINS = set()
    page.evaluate("refresh()")
    assert not panel.count()
    count = len(requests)
    page.get_by_role("button", name="Overview").click()
    page.wait_for_selector("#summary .stat")
    page.evaluate("refresh()")
    assert len(requests) == count and requests.count("POST") == 4 and not errors, errors


def main():
    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        config.PUBLIC_URL = f"http://127.0.0.1:{server.server_port}"
        config.HUB_CACHE_TTL_S = 0
        config.HUB_SECRET = "test-only"
        config.WEB_INVITE_ORIGINS = {config.PUBLIC_URL}
        config.UPDATE_ADMINS = {"127.0.0.1"}
        config.UPDATE_LEGACY = {f"{node}=127.0.0.1" for node in ("pi-a", "pi-b", "ap")}
        config.ENROLL_ARCHIVE = str(Path(td) / "fixture.pyz")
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
    print("Node update dashboard check passed")


if __name__ == "__main__":
    main()
