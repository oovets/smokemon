"""Operator API, credentials, data boundaries and per-provider payloads."""

import json
import socket
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from smokemon import config, core, hub, integrations, outbound, routing


@pytest.fixture
def api(seed, hub_db, monkeypatch):
    monkeypatch.setattr(config, "NOTIFY_URL", "")
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "operator")
    monkeypatch.setattr(config, "NOTIFY_PRIVATE_ORIGINS", set())
    monkeypatch.setattr(hub, "_conn", seed.conn)
    monkeypatch.setattr(hub, "_ro_conn", core.connect_ro(str(hub_db)))
    monkeypatch.setattr(outbound, "_post", lambda req: 204)
    with ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as s:
        threading.Thread(target=s.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True).start()

        def run(payload=None, url="/api/integrations", token="operator", content_type="application/json"):
            client = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
            headers = {"Authorization": "Bearer " + token, "Content-Type": content_type}
            client.request("GET" if payload is None else "POST", url, json.dumps(payload) if payload else b"", headers)
            reply = client.getresponse()
            data = json.loads(reply.read())
            client.close()
            return reply.status, data

        try:
            yield run
        finally:
            s.shutdown()
            hub._ro_conn.close()


ENDPOINT = dict(action="save", name="Slack channel", kind="slack",
                url="https://hooks.slack.com/services/very/private/secret")


@pytest.mark.parametrize("route", ["/api/integrations", "/api/alert-rules"])
def test_operator_required(api, route, monkeypatch):
    for action in ("save", "enabled", "delete", "test", "preview"):
        assert api(dict(action=action), route, token="wrong")[0] == 401
    assert api(ENDPOINT, route, content_type="text/plain")[0] == 400
    assert api(dict(body="x" * 17000), route)[0] == 413
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "")
    assert api(ENDPOINT, route)[0] == 403
    assert not api()[1]["can_operate"]


def test_manage_test_preview_delete(api, seed, hub_db, monkeypatch):
    now = time.time()
    seed.heartbeat("pi-1", now - 60, site="North")
    seed.incident("pi-1", "u1", opened_ts=now - 100)
    assert api()[1]["observed"] == {"ping.loss": ["1.1.1.1"]}
    code, data = api(ENDPOINT)
    assert code == 200 and data["ok"]
    i = data["id"]
    folder = hub_db.with_name("hub.db.secrets")
    [path] = folder.iterdir()
    assert folder.stat().st_mode & 0o777 == 0o700 and path.stat().st_mode & 0o777 == 0o600
    assert "private/secret" in path.read_text()
    assert "private/secret" not in repr(list(seed.conn.iterdump()))
    assert "private/secret" not in repr(api()[1])
    assert api(ENDPOINT)[0] == 400
    assert api(dict(action="test", id=i))[1]["ok"]
    assert api()[1]["integrations"][0]["last_success"]
    assert api(dict(action="enabled", id=i, enabled=False))[1]["ok"]
    assert not api()[1]["integrations"][0]["enabled"]
    assert api(dict(ENDPOINT, id=i, url="", name="renamed"))[0] == 200
    assert path.is_file()
    assert api(dict(ENDPOINT, id=i, url=ENDPOINT["url"] + "2"))[0] == 200
    assert not path.exists()
    assert api()[1]["integrations"][0]["last_success"] is None
    rule = dict(name="Wi-Fi", action="save", node="pi-*", targets=[i])
    rules = "/api/alert-rules"
    result = api(dict(rule, action="preview"), rules)[1]
    assert result["count"] == 1 and result["matches"][0]["key"] == "u1"
    assert not api()[1]["rules"] and len(api()[1]["history"]) == 1
    j = api(rule, rules)[1]["id"]
    assert api(dict(rule, id=j, site="South"), rules)[0] == 200
    assert api(dict(action="enabled", id=j, enabled=False), rules)[0] == 200
    [r] = api()[1]["rules"]
    assert r["site"] == "South" and not r["enabled"]
    assert api(dict(action="delete", id=i))[0] == 400
    assert api(dict(action="delete", id=j), rules)[0] == 200
    assert api(dict(action="delete", id=i))[0] == 200
    assert not list(folder.iterdir()) and not api()[1]["integrations"]
    assert len(api()[1]["history"]) == 1


def test_never_echo_provider_failures(api, seed, monkeypatch, capsys):
    i = api(ENDPOINT)[1]["id"]

    def fail(request):
        assert not seed.conn.in_transaction and not hub._ro_conn.in_transaction
        raise OSError("sensitive provider info " + request.full_url)

    monkeypatch.setattr(outbound, "_post", fail)
    code, result = api(dict(action="test", id=i))
    assert code == 200 and not result["ok"] and result["error"] == "Connection failed"
    view = api()[1]
    assert view["integrations"][0]["error"] == "Connection failed"
    assert view["history"][0]["error"] == "Connection failed"
    assert "private/secret" not in repr(view) + repr(capsys.readouterr()) + repr(result)


@pytest.mark.parametrize("url", ["http://localhost:9000/private", "ftp://test.com/private", "file:///private",
                                  "https://foo:password@example.org/", "https://foo:99999/",
                                  "https://a.org/\nprivate", "https:///private", "https://example.com/#private",
                                  "https://a.org/ö", "https://a.org/has space"])
def test_invalid_destination(url, hub_conn):
    with pytest.raises(routing.Invalid):
        integrations.change_target(hub_conn, dict(ENDPOINT, kind="generic", url=url))


def test_address_policy_including_dns_and_no_redirects(monkeypatch):
    target = dict(id=1, kind="generic", url="https://example.org/hook")
    monkeypatch.setattr(config, "NOTIFY_PRIVATE_ORIGINS", set())
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("127.0.0.1", 443))])
    assert "blocked" in outbound.deliver(target, "title", "body", "test")
    assert "blocked" in outbound.deliver(dict(target, url="http://example.org/"), "title", "body", "test")
    monkeypatch.setattr(outbound, "_post", lambda req: 302)
    assert outbound.deliver(target, "title", "body", "test") == "HTTP 302"


@pytest.mark.parametrize("kind, options", [
    ("slack", {"url": ENDPOINT["url"]}), ("teams", {"url": "https://example.org/workflows?code=secret"}),
    ("generic", {"url": "https://example.org/generic"}), ("ntfy", {"url": "https://example.org/topic"}),
    ("discord", {"url": "https://discord.com/api/webhooks/secret"}),
    ("telegram", {"token": "1234:very-private", "chat": "-1234"}),
    ("pagerduty", {"token": "a" * 32}), ("email", {"address": "test@example.org"}),
])
def test_provider(hub_conn, kind, options, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_URL", "https://monitor.example")
    i = integrations.change_target(hub_conn, dict(name="ops", kind=kind, action="save", **options))
    view = integrations.view(hub_conn)
    assert not any(value in repr(view) for value in options.values())
    target = integrations.destination(hub_conn, view["integrations"][0])
    body = "Alert <!channel> · https://monitor.example/#incident=uid"
    if kind == "email":
        sent = []
        monkeypatch.setattr(config, "SMTP_HOST", "relay.example")
        monkeypatch.setattr(config, "SMTP_FROM", "alerts@example.org")
        monkeypatch.setattr(outbound, "_email", lambda *args: sent.append(args))
        assert not outbound.deliver(target, "Alert", body, "firing")
        assert sent == [("test@example.org", "Alert", body)]
        return
    alert = dict(key="uid", node="pi", severity=4)
    request = outbound.request(target, "Alert", body, "firing", alert)
    assert request.get_method() == "POST"
    if kind == "ntfy":
        assert request.data.decode() == body and request.headers["Title"] == "Alert"
        return
    data = json.loads(request.data)
    if kind == "telegram":
        assert data["chat_id"] == "-1234" and request.full_url.endswith("/sendMessage")
    elif kind == "pagerduty":
        assert data["event_action"] == "trigger" and data["payload"]["severity"] == "critical"
        end = json.loads(outbound.request(target, "End", body, "resolved", alert).data)
        assert end["event_action"] == "resolve" and end["dedup_key"] == data["dedup_key"]
        test = json.loads(outbound.request(target, "Test", body, "test").data)
        assert test["event_action"] == "resolve" and test["dedup_key"] != data["dedup_key"]
    elif kind == "teams":
        assert data["attachments"][0]["content"]["type"] == "AdaptiveCard"
    elif kind == "slack":
        assert [b["type"] for b in data["blocks"]] == ["header", "section", "context"]
        assert "Open incident" in repr(data["blocks"]) and "<!channel>" not in data["text"]
        assert not data["unfurl_links"]
    elif kind == "discord":
        assert data["allowed_mentions"]["parse"] == []
    else:
        assert data["source"] == "smokemon"
    assert i == target["id"]


def test_bounded_history_and_latest_success(hub_conn):
    t = dict(id=5, name="ops", kind="generic")
    with hub_conn:
        integrations.record(hub_conn, t, "test", "Test", 0, "", 1)
        for i in range(1100):
            integrations.record(hub_conn, t, "firing", "Alert", 1, "HTTP 503", i + 2)
    assert hub_conn.execute("SELECT count(*) FROM alert_history").fetchone()[0] == 1000
    assert hub_conn.execute("SELECT ts FROM alert_success").fetchone()[0] == 1
    assert len(integrations.view(hub_conn)["history"]) == 100


def test_replacing_credentials_during_test_does_not_confirm_the_new_recipient(hub_conn):
    i = integrations.change_target(hub_conn, ENDPOINT)
    original = integrations.destination(hub_conn, integrations.directory(hub_conn)[i])
    integrations.change_target(hub_conn, dict(ENDPOINT, id=i, url=ENDPOINT["url"] + "2"))
    integrations.record(hub_conn, original, "test", "Test", 0, "", 42)
    assert integrations.view(hub_conn)["integrations"][0]["last_success"] is None
