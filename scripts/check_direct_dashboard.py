"""Verify device-authorized operator actions on private HTTP, entirely on loopback.

uv run --no-project --python 3.12 --with playwright python scripts/check_direct_dashboard.py
"""

import sys
import time
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.check_operator_dashboard import run_loopback  # noqa: E402
from smokemon import config, hub, schema  # noqa: E402


def exercise(page, base, recipient, active):
    errors = []
    page.on("pageerror", lambda _: errors.append("page error"))
    page.set_default_timeout(5000)
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
    if active:
        page.emulate_media(color_scheme="dark")
        page.set_viewport_size({"width": 375, "height": 810})
    page.goto(base + "/?refresh=600#integrations")
    assert not page.evaluate("window.isSecureContext")
    if active:
        # Keep the optional API credential in a closure until we test fallback after revocation.
        assert page.evaluate("""async () => {
            const r = await fetch('/api/operator-token', {
                method:'POST', headers:{'Content-Type':'application/json', 'X-Smokemon-Action':'operator-token'},
                body:JSON.stringify({action:'create', revision:0})
            });
            const {token} = await r.json();
            window.fillTestField = el => { el.value = token; };
            await refresh();
            return r.ok && Boolean(token);
        }""")
    editor = page.locator(".route-editor")
    card = page.locator(".route-card")
    rule = page.locator(".rule-row")

    def status(direct):
        assert page.evaluate("""async ([direct, active]) => {
            for (const path of ['/api/overview', '/api/integrations']) {
                const data = await (await fetch(path)).json();
                if (data.operator_token_active !== active || data.operator_direct !== direct ||
                    data.can_operate !== (direct || active)) return false;
            }
            return true;
        }""", [direct, active])

    def post(scope, button, endpoint, action, *, denied=False):
        assert not page.locator(".route-editor [name=operator], form[data-target] [name=token]").count()
        with page.expect_response(lambda r: r.request.method == "POST" and r.url == base + "/api/" + endpoint) as sent:
            scope.get_by_role("button", name=button, exact=True).click()
        r = sent.value
        headers = r.request.all_headers()
        assert headers["x-smokemon-action"] == "operator" and "authorization" not in headers
        data = r.request.post_data_json
        assert data["action"] == action and "operator" not in data and "token" not in data
        if denied:
            assert r.status == 403
        else:
            assert r.ok, (endpoint, action, r.status)
        return data

    def change(row, endpoint, label, action):
        row.get_by_role("button", name=label, exact=True).click()
        post(editor, label, endpoint, action)
        expect(editor).to_be_hidden()

    status(True)
    page.locator("#manage-operator").click()
    expect(page.locator("#operator-replace" if active else "#operator-confirm")).to_be_visible()
    page.locator("#operator-cancel").click()
    add = page.get_by_role("button", name="+ Add integration")
    add.click()
    editor.locator("[name=name]").fill("Store team")
    editor.locator("[name=kind]").select_option("generic")
    editor.locator("[name=url]").fill(recipient + "/fixture")
    post(editor, "Create integration", "integrations", "save")
    expect(card).to_contain_text("Store team")
    change(card, "integrations", "Send test", "test")
    expect(page.locator(".delivery-history .tag.ok")).to_be_visible()
    card.get_by_role("button", name="Edit").click()
    editor.locator("[name=name]").fill("Store operations")
    post(editor, "Save changes", "integrations", "save")
    expect(card).to_contain_text("Store operations")
    change(card, "integrations", "Disable", "enabled")
    change(card, "integrations", "Enable", "enabled")

    page.locator("button[data-v=alerts]").click()
    page.get_by_role("button", name="+ Add rule").click()
    editor.locator("#rule-preset").select_option("offline")
    expect(editor.locator("[name=name]")).to_have_value("Node offline")
    expect(editor.locator("[name=targets]")).to_be_checked()
    page.evaluate("refresh()")
    draft = post(editor, "Preview 7 days", "alert-rules", "preview")
    assert draft["kind"] == "contact" and draft["min_severity"] == 4 and draft["min_nodes"] == 1
    expect(page.locator(".rule-preview tbody tr")).to_contain_text("till-b")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    post(editor, "Create rule", "alert-rules", "save")
    expect(rule).to_contain_text("Node offline")
    rule.get_by_role("button", name="Edit").click()
    editor.locator("[name=name]").fill("Check connection")
    post(editor, "Save changes", "alert-rules", "save")
    expect(rule).to_contain_text("Check connection")
    change(rule, "alert-rules", "Disable", "enabled")
    change(rule, "alert-rules", "Enable", "enabled")
    change(rule, "alert-rules", "Delete", "delete")
    expect(rule).to_have_count(0)
    page.locator("button[data-v=integrations]").click()
    change(card, "integrations", "Delete", "delete")
    expect(card).to_have_count(0)

    page.evaluate("location.hash = 'incident=sample'")
    incident = page.locator("#incident-action")
    for action in ("ack", "unack", "comment", "cause"):
        incident.locator("summary").click()
        incident.locator("[name=action]").select_option(action)
        note = f"Sample {active} {action}"
        incident.locator("[name=note]").fill(note)
        post(incident, "Save", "actions", action)
        expect(page.locator("#incident-notes")).to_contain_text(note)
    page.keyboard.press("Escape")
    expect(page.locator("#detail")).to_be_hidden()
    page.evaluate("location.hash = 'node=till-a'")
    node = page.locator("#selected-node")
    node.locator("summary").click()
    post(node, "Save", "actions", "maintenance")
    expect(node.locator(".windows li")).to_have_count(1)
    node.locator("summary").click()
    post(node, "Cancel", "actions", "maintenance_cancel")
    expect(node.locator(".windows li")).to_have_count(0)

    # A stale form must not keep the privileges of a device removed from the allowlist.
    config.OPERATOR_DIRECT = set()
    post(node, "Save", "actions", "maintenance", denied=True)
    page.evaluate("refresh()")
    status(False)
    if active:
        token = node.locator("input[name=token]")
        expect(token).to_be_visible()
        token.evaluate("el => window.fillTestField(el)")
        with page.expect_response(base + "/api/actions") as fallback:
            node.get_by_role("button", name="Save").click()
        assert fallback.value.ok and fallback.value.request.header_value("X-Smokemon-Action") is None
        assert token.evaluate("el => !el.value")
        expect(node.locator(".windows li")).to_have_count(1)
    else:
        expect(node.locator("form[data-target]")).to_have_count(0)
    page.locator("button[data-v=integrations]").click()
    page.wait_for_selector("#integrations")
    if active:
        add.click()
        expect(editor.locator("input[name=operator]")).to_be_visible()
    else:
        expect(add).to_be_hidden()
    assert not errors, errors


def check(browser, base):
    recipient = base.replace("hub.test", "127.0.0.1")
    config.NOTIFY_PRIVATE_ORIGINS = {recipient}
    now = time.time()
    with hub._conn:
        schema.insert_one(hub._conn, "heartbeats", dict(ts=now - 3600, interval_s=300, signals=12), node="till-b")
        schema.insert_one(hub._conn, "incidents", dict(ts=now - 60, opened_ts=now - 60, uid="sample",
                          transition="open", severity="error", signal="ping.loss", entity="wan"), node="till-a")
    for active in (False, True):
        config.OPERATOR_DIRECT = {"127.0.0.1"}
        with patch.object(hub.delivery, "send", return_value=("Simulated delivery", None)) as delivery:
            page = browser.new_page()
            exercise(page, base, recipient, active)
            page.close()
            delivery.assert_called_once()
            assert delivery.call_args.args[1] == "test"


if __name__ == "__main__":
    run_loopback(check)
    print("Direct operator dashboard check passed")
