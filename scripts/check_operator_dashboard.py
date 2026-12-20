"""Exercise token management and maintenance on an isolated loopback hub in Chrome.

uv run --no-project --python 3.12 --with playwright python scripts/check_operator_dashboard.py
"""

import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smokemon import config, core, hub, schema  # noqa: E402


def check(browser, base):
    context = browser.new_context()
    context.set_default_timeout(5000)
    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
    errors = []
    context.on("weberror", lambda _: errors.append("page error"))
    context.on("request", lambda r: errors.append("secret in URL") if "smo1_" in r.url else None)
    # Keep all generated values in the disposable browser context. Never touch the system clipboard.
    context.add_init_script("""
        window.copies = [];
        document.execCommand = cmd => {
            if (cmd !== 'copy') return false;
            const el = document.activeElement;
            copies.push(el.value.slice(el.selectionStart, el.selectionEnd));
            return true;
        };
        Object.defineProperty(navigator, 'clipboard', {configurable: true, value: undefined});
    """)
    page = context.new_page()
    page.clock.install()
    page.goto(base + "/?refresh=600#integrations")
    assert not page.evaluate("window.isSecureContext")
    manage = page.locator("#manage-operator")
    dialog = page.locator("#operator-dialog")
    endpoint = base + "/api/operator-token"
    add_integration = page.get_by_role("button", name="+ Add integration")

    def status(active, allowed=True):
        # Both views must agree, and no response may let an operator retrieve the secret again.
        assert page.evaluate("""async ([active, allowed]) => {
            for (const url of ['/api/overview', '/api/integrations']) {
                const data = await (await fetch(url)).json();
                if (data.can_operate !== active || data.can_manage_operator !== allowed ||
                    data.operator_device !== allowed || JSON.stringify(data).includes('smo1_')) return false;
                if (allowed && !Number.isInteger(data.operator_revision)) return false;
            }
            return true;
        }""", [active, allowed])

    def confirm(action):
        manage.click()
        assert page.evaluate("!document.querySelector('#operator-token')?.value")
        if action != "create":
            page.locator("#operator-" + action).click()
        with page.expect_response(endpoint) as response:
            page.locator("#operator-confirm").click()
        r = response.value
        assert r.status == 200 and "no-store" in r.headers["cache-control"]
        assert r.request.post_data_json["action"] == action
        expect(page.locator("#operator-done")).to_be_visible()

    def copy_and_close(index, *, expire=False):
        page.evaluate("refresh()")
        field = page.locator("#operator-token").element_handle()
        page.locator("#operator-copy").click()
        expect(page.locator("#operator-copy-status")).to_contain_text("copied")
        assert page.evaluate("""i => copies.length === i + 1 && copies[i].startsWith('smo1_') &&
            copies[i] === document.querySelector('#operator-token').value && copies[i] !== copies[i - 1]""", index)
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
        if expire:
            page.clock.fast_forward(61000)
        else:
            page.locator("#operator-done").click()
        expect(dialog).to_be_hidden()
        assert field.evaluate("el => el.value === ''")
        assert page.evaluate("""() => !document.querySelector('#operator-token')?.value &&
            ![document.body.textContent, JSON.stringify(localStorage), JSON.stringify(sessionStorage)]
                .some(s => s.includes('smo1_'))""")

    def maintenance(index, expected):
        form = page.locator('#selected-node form[data-target="node"]')
        field = form.locator("input[name=token]")
        field.evaluate("(el, i) => { el.value = copies[i]; }", index)
        with page.expect_response(base + "/api/actions") as response:
            form.get_by_role("button", name="Save").click()
        assert response.value.status == expected
        assert field.evaluate("el => !el.value")

    status(False)
    expect(add_integration).to_be_hidden()
    confirm("create")
    copy_and_close(0, expire=True)
    status(True)
    expect(add_integration).to_be_visible()
    page.evaluate("location.hash = 'node=till-a'")
    page.get_by_text("Maintenance windows", exact=True).click()
    maintenance(0, 200)

    # A second admin's confirmation dialog belongs to the old revision.
    stale = context.new_page()
    stale.goto(base + "/?refresh=600#alerts")
    stale.locator("#manage-operator").click()
    stale.locator("#operator-disable").click()
    page.locator("button[data-v=integrations]").click()
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 375, "height": 810})
    page.evaluate("""void Object.defineProperty(navigator, 'clipboard',
        {value: {writeText: async value => { copies.push(value); }}})""")
    confirm("replace")
    copy_and_close(1)
    with stale.expect_response(endpoint) as conflict:
        stale.locator("#operator-confirm").click()
    assert conflict.value.status == 409
    expect(stale.locator("#operator-error")).to_be_visible()
    stale.close()
    page.evaluate("location.hash = 'node=till-a'")
    page.get_by_text("Maintenance windows", exact=True).click()
    maintenance(0, 401)
    maintenance(1, 200)

    # Keep the same hub and browser while taking away management rights.
    config.OPERATOR_ADMINS = {"100.64.0.2"}
    page.locator("button[data-v=integrations]").click()
    page.evaluate("refresh()")
    status(True, allowed=False)
    expect(manage).to_be_hidden()
    expect(add_integration).to_be_hidden()
    assert page.evaluate("""async () => (await fetch('/api/operator-token', {
        method: 'POST', headers: {'Content-Type':'application/json', 'X-Smokemon-Action':'operator-token'},
        body: JSON.stringify({action:'disable', revision:2})
    })).status""") == 403

    config.OPERATOR_ADMINS = {"127.0.0.1"}
    page.evaluate("refresh()")
    confirm("disable")
    assert page.evaluate("!document.querySelector('#operator-token')?.value")
    expect(page.locator("#operator-token")).to_be_hidden()
    page.locator("#operator-done").click()
    status(False)
    expect(add_integration).to_be_hidden()
    assert page.evaluate("""async () => (await fetch('/api/actions', {
        method: 'POST', headers: {'Content-Type':'application/json', Authorization:'Bearer ' + copies[1]},
        body: JSON.stringify({action:'maintenance', node:'till-a', minutes:5})
    })).status""") == 403
    assert not errors, errors
    context.close()


def run_loopback(check_dashboard):
    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        # A .test name mapped to loopback exercises the private HTTP path without a secure-context exemption.
        config.PUBLIC_URL = f"http://hub.test:{server.server_port}"
        config.WEB_INVITE_ORIGINS = {config.PUBLIC_URL}
        config.OPERATOR_ADMINS = {"127.0.0.1"}
        config.OPERATOR_DIRECT = set()
        config.OPERATOR_TOKEN = ""
        config.NOTIFY_URL = ""
        config.HUB_DB = str(Path(td) / "hub.db")
        hub._conn = core.connect(config.HUB_DB, check_same_thread=False)
        schema.init_hub(hub._conn)
        schema.insert_one(hub._conn, "heartbeats", dict(ts=time.time(), signals=12), node="till-a")
        hub._conn.commit()
        hub._ro_conn = core.connect_ro(config.HUB_DB)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                args = ["--no-proxy-server", "--host-resolver-rules=MAP hub.test 127.0.0.1, MAP * ~NOTFOUND"]
                chrome = pw.chromium.launch(channel="chrome", headless=True, args=args)
                check_dashboard(chrome, config.PUBLIC_URL)
                chrome.close()
        finally:
            server.shutdown()
            hub._ro_conn.close()
            hub._conn.close()


if __name__ == "__main__":
    run_loopback(check)
    print("Operator dashboard check passed")
