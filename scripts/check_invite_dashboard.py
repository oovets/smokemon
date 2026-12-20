"""Run a private HTTP invitation flow entirely on loopback with Chrome.

uv run --no-project --python 3.12 --with playwright python scripts/check_invite_dashboard.py
"""

import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, enroll, hub, schema  # noqa: E402


def check(page, base):
    errors = []
    page.set_default_timeout(5000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(base + "/?refresh=600")
    page.wait_for_selector("#summary .stat")
    assert not page.locator("[data-invite]:visible").count()
    config.WEB_INVITE_ORIGINS = {base}
    page.evaluate("refresh()")
    page.get_by_role("button", name="Add nodes").click()
    form = page.locator("#invite-form")
    assert form.locator("[name=uses]").input_value() == "10"
    assert form.locator("[name=minutes]").input_value() == "60"
    form.locator("[name=uses]").fill("3")
    form.locator("[name=site]").fill("Field <lab>")
    page.evaluate("refresh()")
    page.locator("#invite-generate").click()
    page.wait_for_selector("#invite-code")
    page.evaluate("refresh()")
    summary = page.locator("#invite-summary").inner_text()
    assert "Field <lab>" in summary and "3 nodes" in summary and "Expires" in summary
    code = page.locator("#invite-code").input_value()
    command = page.locator("#invite-command").input_value()
    assert code and code not in command and command == enroll.install_command(config.PUBLIC_URL)
    assert code not in page.url
    # Exercise HTTP fallback without writing to the operator's clipboard.
    assert not page.evaluate("isSecureContext")
    page.evaluate("""document.addEventListener("copy", e => {
        e.preventDefault();
        const field = document.activeElement;
        window.copied = field.value.slice(field.selectionStart, field.selectionEnd);
    })""")
    for button, expected in (("Copy command", command), ("Copy code", code)):
        page.get_by_role("button", name=button).click()
        assert page.evaluate("window.copied") == expected
        assert "copied" in page.locator("#invite-copy-status").inner_text()
    page.evaluate("document.execCommand = () => false")
    page.get_by_role("button", name="Copy code").click()
    assert "selected" in page.locator("#invite-copy-status").inner_text()
    assert page.evaluate("document.activeElement.selectionEnd") == len(code)
    page.keyboard.press("Escape")
    page.wait_for_function("!document.querySelector('#invite-code').value")
    page.set_viewport_size({"width": 375, "height": 720})
    page.get_by_role("button", name="Sites & nodes").click()
    page.locator("#v-fleet [data-invite]").click()
    form.locator("[name=site]").fill('invalid"')
    page.locator("#invite-generate").click()
    page.wait_for_selector("#invite-error")
    form.locator("[name=site]").fill("West")
    page.locator("#invite-generate").click()
    page.wait_for_selector("#invite-result")
    assert page.locator("#invite-code").input_value() != code
    for target in ("html", "#invite", "#invite-command", "#invite-code"):
        assert page.locator(target).evaluate("e => e.scrollWidth <= e.clientWidth"), target
    page.locator("#invite-done").click()
    page.wait_for_function("!document.querySelector('#invite-code').value")
    assert not errors, errors


def main():
    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        config.HUB_SECRET = "test-only"
        config.WEB_INVITE_ORIGINS = set()
        config.PUBLIC_URL = "http://100.64.0.1:8765"
        archive = Path(td) / "fixture.pyz"
        archive.write_bytes(b"fixture")
        config.ENROLL_ARCHIVE = str(archive)
        db_path = str(Path(td) / "hub.db")
        hub._conn = core.connect(db_path, check_same_thread=False)
        schema.init_hub(hub._conn)
        hub._ro_conn = core.connect_ro(db_path)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                args = ["--host-resolver-rules=MAP smoke.test 127.0.0.1", "--no-proxy-server"]
                chrome = pw.chromium.launch(channel="chrome", headless=True, args=args)
                # wait_for_function() evaluates its string with eval(), which the dashboard's
                # Content-Security-Policy forbids; bypass it for the test driver only.
                check(chrome.new_page(bypass_csp=True), f"http://smoke.test:{server.server_port}")
                chrome.close()
            assert hub._conn.execute("SELECT COUNT(*) FROM node_invites").fetchone()[0] == 2
        finally:
            server.shutdown()
            hub._ro_conn.close()
            hub._conn.close()
    print("Invitation dashboard check passed")


if __name__ == "__main__":
    main()
