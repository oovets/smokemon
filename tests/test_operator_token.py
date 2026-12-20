"""Operator credentials and direct access through a loopback hub, independent of enrollment."""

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
ACK = {"action": "ack", "uid": "u1"}
TARGET = {"action": "save", "name": "Office", "kind": "generic", "url": "https://example.invalid/test"}


@pytest.fixture
def api(request_hub, monkeypatch, seed):
    monkeypatch.setattr(config, "OPERATOR_ADMINS", {"127.0.0.1"})
    monkeypatch.setattr(config, "OPERATOR_DIRECT", set())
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


def _state(api, active, *, device=True, managed=True, direct=False, headers=None):
    revisions = []
    for path in VIEWS:
        status, raw, response = api(path, headers=headers, include_headers=True)
        assert status == 200 and response["Cache-Control"] == "no-store"
        data = json.loads(raw)
        assert data["operator_token_active"] is active
        assert data["operator_direct"] is direct
        assert data["can_operate"] is (active or direct)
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
    for path, body in (("/api/actions", ACK), ("/api/alert-rules", {"action": "preview"})):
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
    assert api("/api/integrations", TARGET, {"Authorization": "Bearer " + first})[0] == 200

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


@pytest.fixture
def direct(api, monkeypatch):
    monkeypatch.setattr(config, "OPERATOR_DIRECT", {"127.0.0.1"})
    return {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "operator"}


def test_direct_actions_without_token_leave_credentials_untouched(api, direct, hub_conn):
    revision = _state(api, False, direct=True)
    assert api("/api/actions", ACK, direct)[0] == 200
    status, raw = api("/api/integrations", TARGET, direct)
    assert status == 200
    rule = {"name": "Office issues", "targets": [json.loads(raw)["id"]]}
    assert api("/api/alert-rules", rule | {"action": "preview"}, direct)[0] == 200
    assert api("/api/alert-rules", rule | {"action": "save"}, direct)[0] == 200
    assert json.loads(api("/api/integrations")[1])["rules"][0]["name"] == rule["name"]
    assert api(TOKEN, {"action": "create", "revision": revision}, direct)[0] == 403
    assert _state(api, False, direct=True) == revision
    assert not hub_conn.execute("SELECT 1 FROM operator_access").fetchone()


def test_direct_access_requires_both_device_lists_and_private_origin_on_every_request(api, direct, monkeypatch):
    _state(api, False, direct=True)
    for key, value in (("OPERATOR_ADMINS", set()), ("OPERATOR_ADMINS", {"100.64.1.1"}),
                       ("OPERATOR_DIRECT", set()), ("OPERATOR_DIRECT", {"100.64.1.1"}),
                       ("WEB_INVITE_ORIGINS", set())):
        with monkeypatch.context() as disabled:
            disabled.setattr(config, key, value)
            admin = key == "OPERATOR_DIRECT"
            _state(api, False, device=admin, managed=admin)
            assert api("/api/actions", ACK, direct)[0] == 403
    for extra in ({"Host": "example.invalid"}, {"Forwarded": "for=127.0.0.1"},
                  {"Via": "1.1 proxy"}, {"X-Forwarded-Proto": "http"},
                  {"X-Real-IP": "127.0.0.1"}, {"X-Forwarded-For": "127.0.0.1"}):
        _state(api, False, device=False, managed=False, headers=extra)
        assert api("/api/actions", ACK, direct | extra)[0] == 403
    _state(api, False, direct=True)


@pytest.mark.parametrize(("path", "payload"), [
    ("/api/actions", ACK), ("/api/integrations", TARGET), ("/api/alert-rules", {"action": "preview"}),
])
def test_direct_requests_are_explicit_and_never_fall_back_to_bearer(api, direct, monkeypatch, path, payload):
    alias = "http://alias:8765"
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {alias, config.PUBLIC_URL})
    assert api(path, payload, {"Origin": config.PUBLIC_URL})[0] == 403
    assert api(path + "?other", payload, direct)[0] in (403, 404)
    assert api(path, payload, direct | {"Content-Type": "text/plain"})[0] == 400
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "environment-only")
    _state(api, True, direct=True, managed=False)
    host = config.PUBLIC_URL.removeprefix("http://")
    auth = {"Authorization": "Bearer " + config.OPERATOR_TOKEN}
    for headers in ({"X-Smokemon-Action": "operator"}, direct | {"Origin": "null"},
                    direct | {"Origin": alias}, direct | {"origin": config.PUBLIC_URL},
                    direct | {"Host": host, "host": host}, direct | {"Forwarded": "for=127.0.0.1"},
                    direct | {"Sec-Fetch-Site": "cross-site"}, direct | {"Sec-Fetch-Site": "same-site"},
                    direct | {"Host": "alias:8765"}, direct | {"X-Smokemon-Action": "operator-token"},
                    direct | {"x-smokemon-action": "operator"}, direct | {"Authorization": ""},
                    direct | auth, direct | auth | {"X-Smokemon-Action": "wrong"}):
        assert api(path, payload, headers)[0] == 403
    assert api(path, payload, direct | {"Sec-Fetch-Site": "same-origin"})[0] == 200


def test_direct_access_does_not_change_rotation_or_bearer_validation(api, direct):
    token = _change(api, "create", _state(api, False, direct=True))
    revision = _state(api, True, direct=True)
    assert api("/api/actions", ACK, direct)[0] == 200
    assert _state(api, True, direct=True) == revision
    _check_auth(api, token, 200)
    _check_auth(api, "wrong", 401)
    replacement = _change(api, "replace", revision)
    _check_auth(api, token, 401)
    _check_auth(api, replacement, 200)
    _change(api, "disable", _state(api, True, direct=True))
    _state(api, False, direct=True)
    _check_auth(api, replacement, 403)
    assert api("/api/actions", ACK, direct)[0] == 200
