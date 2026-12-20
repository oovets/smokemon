"""Operator credentials through a real loopback hub, independent of enrollment."""

import hashlib
import json
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import pytest
import test_enroll_http

from smokemon import config, hub

request_hub = test_enroll_http.request_hub
TOKEN = "/api/operator-token"
VIEWS = ("/api/overview", "/api/integrations")


@pytest.fixture
def api(request_hub, monkeypatch, seed):
    monkeypatch.setattr(config, "OPERATOR_ADMINS", {"127.0.0.1"})
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "")
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", "")
    monkeypatch.setattr(config, "NOTIFY_URL", "")
    monkeypatch.setattr(config, "HUB_CACHE_TTL_S", 60)
    monkeypatch.setattr(hub, "_resp_cache", OrderedDict())
    monkeypatch.setattr(hub, "_resp_cache_locks", {})
    monkeypatch.setattr(hub, "_settings_epoch", 0)
    seed.incident("till", "u1", opened_ts=time.time() - 10)
    return request_hub


def _headers():
    return {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "operator-token"}


def _state(api, active, *, device=True, managed=True, headers=None):
    revisions = []
    for path in VIEWS:
        status, raw, response = api(path, headers=headers, include_headers=True)
        assert status == 200 and response["Cache-Control"] == "no-store"
        data = json.loads(raw)
        assert data["can_operate"] is active
        assert data["operator_device"] is device
        assert data["can_manage_operator"] is managed
        if managed:
            assert type(data["operator_revision"]) is int
            revisions.append(data["operator_revision"])
        else:
            assert "operator_revision" not in data
    if managed:
        assert revisions[0] == revisions[1]
        return revisions[0]


def _change(api, action, revision):
    body = {"action": action, "revision": revision}
    status, raw, headers = api(TOKEN, body, _headers(), include_headers=True)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    data = json.loads(raw)
    if action == "disable":
        assert data == {"ok": True}
        return None
    assert data["ok"] and data["token"].startswith("smo1_")
    assert raw.count(data["token"].encode()) == 1
    return data["token"]


def _check_auth(api, token, expected):
    auth = {"Authorization": "Bearer " + token}
    for path, body in (("/api/actions", {"action": "ack", "uid": "u1"}),
                       ("/api/alert-rules", {"action": "preview"})):
        status, raw = api(path, body, auth)
        assert status == expected and token.encode() not in raw


def test_token_rotation_revokes_previous_access_and_never_redisplays_secrets(api, hub_db, hub_conn, capsys):
    initial = _state(api, False)
    first = _change(api, "create", initial)
    assert hub_conn.execute("SELECT digest FROM operator_access").fetchall() == [
        (hashlib.sha256(first.encode()).digest(),)
    ]
    current = _state(api, True)
    assert current != initial
    _check_auth(api, first, 200)
    _check_auth(api, config.HUB_SECRET, 401)
    target = {"action": "save", "name": "Office", "kind": "generic", "url": "https://example.invalid/test"}
    assert api("/api/integrations", target, {"Authorization": "Bearer " + first})[0] == 200

    second = _change(api, "replace", current)
    assert second != first
    _check_auth(api, first, 401)
    _check_auth(api, second, 200)
    for path in (*VIEWS, "/api/alerts", TOKEN):
        body = api(path)[1]
        assert first.encode() not in body and second.encode() not in body
    # Check the on-disk database and WAL, including bytes left by the old revision.
    for path in hub_db.parent.glob("hub.db*"):
        if path.is_file():
            contents = path.read_bytes()
            assert first.encode() not in contents and second.encode() not in contents
    _change(api, "disable", _state(api, True))
    assert hub_conn.execute("SELECT digest FROM operator_access").fetchall() == [(None,)]
    _check_auth(api, second, 403)
    assert _state(api, False) != initial
    logs = "".join(capsys.readouterr())
    assert all(value not in logs for value in (first, second, config.HUB_SECRET))


def test_token_management_requires_direct_admin_and_matching_host_origin_and_action(api, monkeypatch):
    body = {"action": "create", "revision": _state(api, False)}
    assert api(TOKEN)[0] == 404
    assert api(TOKEN + "?action=create", body, _headers())[0] == 404
    for extra in ({"Host": "example.invalid"}, {"Forwarded": "for=127.0.0.1"},
                  {"X-Real-IP": "127.0.0.1"}, {"X-Forwarded-For": "127.0.0.1"}):
        _state(api, False, device=False, managed=False, headers=extra)
        assert api(TOKEN, body, _headers() | extra)[0] == 403
    for headers in ({"Origin": config.PUBLIC_URL}, {"X-Smokemon-Action": "operator-token"},
                    _headers() | {"Origin": "null"}, _headers() | {"X-Smokemon-Action": "update"},
                    _headers() | {"origin": config.PUBLIC_URL}):
        assert api(TOKEN, body, headers)[0] == 403
    with monkeypatch.context() as disabled:
        disabled.setattr(config, "WEB_INVITE_ORIGINS", set())
        _state(api, False, device=False, managed=False)
        assert api(TOKEN, body, _headers())[0] == 403
    token = _change(api, "create", body["revision"])
    disable = {"action": "disable", "revision": _state(api, True)}
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"127.0.0.1"})
    monkeypatch.setattr(config, "OPERATOR_ADMINS", {"100.64.1.1"})
    _state(api, True, device=False, managed=False)
    _check_auth(api, token, 200)
    assert api(TOKEN, disable, _headers() | {"Authorization": "Bearer " + token})[0] == 403
    monkeypatch.setattr(config, "OPERATOR_ADMINS", set())
    _state(api, False, device=False, managed=False)
    assert api(TOKEN, disable, _headers())[0] == 403
    _check_auth(api, token, 403)


def test_environment_token_takes_precedence_and_prevents_dashboard_changes(api, monkeypatch):
    generated = _change(api, "create", _state(api, False))
    revision = _state(api, True)
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "environment-only")
    _state(api, True, managed=False)
    _check_auth(api, generated, 401)
    _check_auth(api, config.OPERATOR_TOKEN, 200)
    for action in ("disable", "replace", "create"):
        assert api(TOKEN, {"action": action, "revision": revision}, _headers())[0] == 403
    for path in VIEWS:
        assert config.OPERATOR_TOKEN.encode() not in api(path)[1]
    monkeypatch.setattr(config, "OPERATOR_ADMINS", set())
    _state(api, True, device=False, managed=False)
    _check_auth(api, config.OPERATOR_TOKEN, 200)


def test_invalid_requests_wrong_state_and_concurrent_rotation(api):
    initial = _state(api, False)
    create = {"action": "create", "revision": initial}
    assert api(TOKEN, create, _headers() | {"Content-Type": "text/plain"})[0] == 400
    assert api(TOKEN, create | {"token": "x" * 1024}, _headers())[0] == 413
    for bad in ([], {}, {"action": "create"}, create | {"action": "read"}, create | {"token": "injected"},
                create | {"revision": False}, create | {"revision": -1}, create | {"revision": str(initial)}):
        assert api(TOKEN, bad, _headers())[0] == 400
    for action in ("replace", "disable"):
        assert api(TOKEN, create | {"action": action}, _headers())[0] == 409
    first = _change(api, "create", initial)
    revision = _state(api, True)
    assert api(TOKEN, create | {"revision": revision}, _headers())[0] == 409
    assert api(TOKEN, create | {"action": "disable"}, _headers())[0] == 409
    _check_auth(api, first, 200)

    def replace(_):
        return api(TOKEN, {"action": "replace", "revision": revision}, _headers())

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = sorted(pool.map(replace, range(2)))
    assert [status for status, _ in replies] == [200, 409]
    assert "token" not in json.loads(replies[1][1])
    _check_auth(api, json.loads(replies[0][1])["token"], 200)
