"""Local end-to-end notification check. Run with uv run --no-project --with playwright python scripts/check_alert_dashboard.py."""

import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, hub, schema  # noqa: E402

messages = []


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        messages.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


def check(page, base, recipient):
    errors = []
    page.set_default_timeout(5000)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(base + "/?refresh=600#integrations")
    form = page.locator(".route-editor")

    def click(text):
        page.get_by_role("button", name=text, exact=True).first.click()

    def authorize(text):
        form.locator("input[name=operator]").fill(config.OPERATOR_TOKEN)
        form.get_by_role("button", name=text, exact=True).click()

    def mobile():
        page.set_viewport_size({"width": 375, "height": 810})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
        page.set_viewport_size({"width": 1230, "height": 850})

    click("+ Add integration")
    form.locator("input[name=name]").fill("Store team")
    form.locator("select[name=kind]").select_option("generic")
    form.locator("input[name=url]").fill(recipient + "/private-hook")
    mobile()
    authorize("Create integration")
    page.wait_for_selector(".route-card")
    assert "/private-hook" not in page.content()
    click("Send test")
    authorize("Send test")
    page.wait_for_selector(".delivery-history .tag.ok")
    assert len(messages) == 1 and "test" in messages[0]["title"]
    click("Edit")
    assert form.locator("input[name=url]").input_value() == ""
    form.locator("input[name=name]").fill("Store operations")
    authorize("Save changes")
    page.wait_for_selector('.route-card h3:text("Store operations")')
    click("Disable")
    authorize("Disable")
    page.wait_for_selector('.route-card .tag:text("Disabled")')
    click("Enable")
    authorize("Enable")
    page.wait_for_selector('.route-card .tag:text("Enabled")')
    mobile()
    page.locator("button[data-v=alerts]").click()
    click("+ Add rule")
    preset = form.locator("#rule-preset")
    preset.select_option("weak")
    assert form.locator("input[name=name]").input_value() == "Weak Wi-Fi"
    assert form.locator("select[name=kind]").input_value() == "wifi.rssi"
    assert form.locator("input[name=value]").input_value() == "-80"
    assert form.locator("input[name=targets]").is_checked()
    form.locator("select[name=site]").select_option("North")
    form.locator("select[name=node]").select_option("pi-a")
    preset.select_option("outage")
    assert form.locator("select[name=node]").input_value() == ""
    assert form.locator("select[name=min_nodes]").input_value() == "2"
    form.locator("input[name=name]").fill("Store network")
    preset.select_option("loss")
    assert form.locator("input[name=name]").input_value() == "Store network"
    assert form.locator("select[name=minutes]").input_value() == "5"
    assert form.locator("select[name=site]").input_value() == "North"
    mobile()
    form.locator(".rule-advanced summary").click()
    form.locator("select[name=label]").select_option("wan")
    form.locator("select[name=kind]").select_option(label="Custom pattern…")
    form.locator("input[name=kind]").fill("ping.*")
    assert form.locator("select[name=label]").input_value() == ""
    form.locator("select[name=min_nodes]").select_option("2")
    form.locator("select[name=comparison]").select_option(">")
    form.locator("input[name=value]").fill("15")
    form.locator("select[name=schedule]").select_option("business")
    assert form.locator("select[name=timezone]").input_value()
    form.locator("select[name=schedule]").select_option("custom")
    assert form.locator("input[name=days]:checked").count() == 5
    assert form.locator("input[name=start]").input_value() == "09:00"
    form.locator("select[name=schedule]").select_option("always")
    form.locator("select[name=schedule]").select_option("custom")
    assert form.locator("input[name=days]:checked").count() == 7
    assert form.locator("select[name=min_severity]").input_value() == "2"
    assert form.locator("input[name=enabled]").is_checked()
    page.evaluate("window.refresh()")
    assert form.locator("select[name=site]").input_value() == "North"
    authorize("Preview 7 days")
    page.wait_for_selector(".rule-preview tbody tr")
    assert page.locator(".rule-preview tbody tr").count() == 2
    assert form.locator("input[name=operator]").input_value() == ""
    assert len(messages) == 1
    mobile()
    authorize("Create rule")
    page.wait_for_selector(".rule-row")
    hub._alert_pass(time.time())
    assert len(messages) == 2 and "2 related signals" in messages[1]["body"]
    page.evaluate("window.refresh()")
    assert "Store operations" in page.locator("#alerts table").inner_text()
    mobile()
    click("Edit")
    assert form.locator("select[name=comparison]").input_value() == ">"
    assert form.locator("[name=kind]").input_value() == "ping.*"
    assert form.locator("select[name=min_nodes]").input_value() == "2"
    assert form.locator("input[name=value]").input_value() == "15"
    assert form.locator("input[name=targets]").is_checked()
    click("Cancel")
    click("Delete")
    authorize("Delete")
    page.wait_for_selector(".rule-row", state="detached")
    page.locator("button[data-v=integrations]").click()
    page.wait_for_selector(".delivery-history tbody tr:nth-child(2)")
    click("Delete")
    authorize("Delete")
    page.wait_for_selector(".route-card", state="detached")
    assert not errors, errors


def main():
    config.HUB_CACHE_TTL_S = 0
    config.OPERATOR_TOKEN = "test-only"
    config.NOTIFY_URL = ""
    config.ALERT_MUTE = []
    config.PUBLIC_URL = ""
    with (tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server,
          ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver):
        recipient = f"http://127.0.0.1:{receiver.server_port}"
        config.NOTIFY_PRIVATE_ORIGINS = {recipient}
        config.HUB_DB = str(Path(td) / "hub.db")
        hub._conn = db = core.connect(config.HUB_DB, check_same_thread=False)
        schema.init_hub(db)
        hub._ro_conn = core.connect_ro(config.HUB_DB)
        now = time.time()
        for node in ("pi-a", "pi-b"):
            schema.insert(db, "heartbeats", [dict(ts=now - 5, site="North", signals=5)], node=node)
            schema.insert(db, "incidents", [dict(ts=now - 600, uid=node, transition="open", severity="error",
                          signal="ping.loss", entity="wan", worst_value=20, opened_ts=now - 600)], node=node)
        db.commit()
        for s in (server, receiver):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                check(browser.new_page(), f"http://127.0.0.1:{server.server_port}", recipient)
                browser.close()
        finally:
            server.shutdown()
            receiver.shutdown()
            hub._ro_conn.close()
            db.close()
    print("Notification dashboard check passed")


if __name__ == "__main__":
    main()
