"""Install and ship through the real loopback hub, with no external requests."""

import hashlib
import json
import runpy
import secrets
import shlex
import sqlite3
import subprocess
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from smokemon import config, core, enroll, hub, schema, ship

ARCHIVE = b"PK\x03\x04test archive\x00\xff"


def _key():
    return "smn1_" + secrets.token_hex(32)


@pytest.fixture
def request_hub(hub_conn, hub_db, tmp_path, monkeypatch):
    archive = tmp_path / "smokemon.pyz"
    archive.write_bytes(ARCHIVE)
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "HUB_SECRET", secrets.token_hex(32))
    monkeypatch.setattr(config, "HUB_CACHE_TTL_S", 0)
    monkeypatch.setattr(config, "INVITE_ADMINS", None)
    monkeypatch.setattr(hub, "_conn", hub_conn)
    monkeypatch.setattr(hub, "_last_prune", 0)
    monkeypatch.setattr(hub, "_ingest_events", deque())
    with closing(core.connect_ro(str(hub_db))) as ro, ThreadingHTTPServer(("127.0.0.1", 0), hub.Handler) as server:
        monkeypatch.setattr(hub, "_ro_conn", ro)
        monkeypatch.setattr(config, "PUBLIC_URL", f"http://127.0.0.1:{server.server_port}")

        def send(path, payload=None, headers=None, *, include_headers=False):
            with closing(HTTPConnection(*server.server_address, timeout=5)) as client:
                body = json.dumps(payload).encode() if payload is not None else None
                options = {"Content-Type": "application/json", **(headers or {})}
                client.request("POST" if body else "GET", path, body, options)
                response = client.getresponse()
                result = response.status, response.read()
                return (*result, response.headers) if include_headers else result

        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield send
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(("setting", "value"), [
    ("ENROLL_ARCHIVE", ""), ("PUBLIC_URL", "http://example.invalid"), ("HUB_SECRET", "changeme"),
])
def test_installation_requires_explicit_private_hub_configuration(request_hub, monkeypatch, setting, value):
    monkeypatch.setattr(config, setting, value)
    assert request_hub("/install")[0] == 404
    assert request_hub("/install/smokemon.pyz")[0] == 404
    assert request_hub("/api/enroll", {"node": "pi", "key": _key(), "code": ""})[0] == 404


def test_invalid_enrollment_bodies_are_rejected_without_echoing_credentials(request_hub):
    key = _key()
    for data, expected in (([key], 400), ({"node": "pi", "key": key, "code": "x" * 2048}, 413)):
        status, reply = request_hub("/api/enroll", data)
        assert status == expected and key.encode() not in reply


def test_installer_pins_configured_hub_and_archive_without_leaking_credentials(request_hub, hub_conn):
    code = enroll.issue(hub_conn, uses=2, minutes=30, site="lab")
    key = _key()
    status, reply = request_hub("/api/enroll", {"node": "pi", "key": key, "code": code})
    assert status == 200 and json.loads(reply)["site"] == "lab"
    status, script = request_hub("/install", headers={"Host": "other.invalid"})
    assert status == 200 and config.PUBLIC_URL.encode() in script and b"other.invalid" not in script
    assert b"User=smokemon-node" in script and b"EnvironmentFile=/etc/smokemon-node.env" in script
    assert request_hub("/install/smokemon.pyz") == (200, ARCHIVE)
    assert hashlib.sha256(ARCHIVE).hexdigest().encode() in script
    subprocess.run(["bash", "-n"], input=script, check=True, timeout=5)
    for secret in (config.HUB_SECRET, key, code):
        assert secret.encode() not in script + reply


def test_only_successful_new_registrations_consume_the_batch(request_hub, hub_conn, seed):
    seed.heartbeat("existing", time.time())
    code = enroll.issue(hub_conn, uses=2, minutes=30, site="lab")
    first = {"node": "pi-1", "key": _key(), "code": code}

    def register(**changes):
        return request_hub("/api/enroll", first | changes)[0]

    assert register(code="") == 401
    assert register(code=secrets.token_hex(16)) == 401
    assert register(node="bad\nname") == 400
    assert register(key="not-a-node-key") == 400
    assert register(node="EXISTING") == 409
    assert register() == 200
    assert register(code="") == 200
    assert register(key=_key()) == 409
    assert register(node="PI-1", key=_key()) == 409
    assert register(node="pi-2") == 403
    assert register(node="pi-2", key=_key()) == 200
    assert register(node="pi-3", key=_key()) == 401
    assert register(code="") == 200


def test_expiry_blocks_new_nodes_but_not_confirmation_of_a_previous_claim(request_hub, hub_conn):
    code = enroll.issue(hub_conn, uses=2, minutes=1)
    first = {"node": "pi", "key": _key(), "code": code}
    assert request_hub("/api/enroll", first)[0] == 200
    with hub_conn:
        hub_conn.execute("UPDATE node_invites SET expires=0")
    assert request_hub("/api/enroll", {"node": "other", "key": _key(), "code": code})[0] == 401
    assert request_hub("/api/enroll", first | {"code": ""})[0] == 200


def test_parallel_installers_cannot_claim_the_same_last_place(request_hub, hub_conn):
    code = enroll.issue(hub_conn, uses=1, minutes=30, site="lab")
    start = threading.Barrier(2)

    def register(name):
        start.wait(timeout=5)
        return request_hub("/api/enroll", {"node": name, "key": _key(), "code": code})[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(register, ("pi-1", "pi-2"))) == [200, 401]


def test_node_key_is_scoped_to_the_batch_header_and_every_row(request_hub, hub_conn):
    code = enroll.issue(hub_conn, uses=2, minutes=30, site="lab")
    key = _key()
    assert request_hub("/api/enroll", {"node": "pi", "key": key, "code": code})[0] == 200

    def post(secret, node, last_row):
        tables = {
            "device_facts": {"columns": ["id", "ts", "key", "node"], "rows": [[1, 200, "model", node]]},
            "heartbeats": {"columns": ["id", "ts", "node"], "rows": [[1, 200, node], [2, 300, last_row]]},
        }
        return request_hub("/ingest", {"node": node, "tables": tables}, {"X-Smokemon-Key": secret})[0]

    assert post(code, "pi", "pi") == 401
    assert post(key, "other", "other") in (401, 403)
    assert post(key, "pi", "other") in (400, 401, 403)
    for table in ("device_facts", "heartbeats", "ingest_log"):
        assert hub_conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    assert post(config.HUB_SECRET, "legacy", "legacy") == 200
    assert post(key, "pi", "pi") == 200


def test_ap_key_only_in_opted_in_scoped_acks(request_hub, hub_conn):
    code = enroll.issue(hub_conn, uses=4)
    keys = {}

    def post(node, key, headers=None, site="shop"):
        tables = {"heartbeats": {"columns": ["id", "node", "ts", "site"], "rows": [[1, node, 500, site]]}}
        return request_hub("/ingest", {"node": node, "tables": tables},
                           {"X-Smokemon-Key": key, **(headers or {})}, include_headers=True)

    opt = {"X-Smokemon-AP-Group": "1"}
    for node, site in (("pi", "shop"), ("till", "shop"), ("elsewhere", "south"), ("new", "")):
        key = _key()
        assert request_hub("/api/enroll", {"node": node, "key": key, "code": code})[0] == 200
        assert "ap_group_key" not in json.loads(post(node, key, site=site)[1])
        status, body, headers = post(node, key, opt, site)
        assert status == 200 and "no-store" in headers["Cache-Control"]
        keys[node] = json.loads(body)["ap_group_key"]
        assert key.encode() not in body and config.HUB_SECRET.encode() not in body
    assert keys["pi"] and keys["pi"] == keys["till"] != keys["elsewhere"] and keys["new"] is None
    assert post("till", key, opt)[0] == 403
    assert "ap_group_key" not in json.loads(post("legacy", config.HUB_SECRET, opt)[1])
    hub_conn.execute("INSERT INTO node_sites(node, revision, changed_at, site) VALUES ('new',1,501,'shop')")
    hub_conn.commit()
    assert json.loads(post("new", key, opt)[1])["ap_group_key"] == keys["pi"]
    assert keys["pi"].encode() not in request_hub("/api/fleet")[1]


def test_shipper_acknowledgement_and_revocation(request_hub, hub_conn, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(config, "NODE", "pi")
    code = enroll.issue(hub_conn, uses=1, minutes=30, site="lab")
    key = _key()
    assert request_hub("/api/enroll", {"node": "pi", "key": key, "code": code})[0] == 200
    url = config.PUBLIC_URL + "/ingest"
    with closing(sqlite3.connect(":memory:")) as node:
        schema.init_node(node)
        ship.init_state(node)
        heartbeat = {"ts": time.time(), "interval_s": 300, "site": "lab", "signals": 5}
        schema.insert_one(node, "heartbeats", heartbeat, node="pi")
        node.commit()
        assert ship.drain(node, [(url, key)]) == 1
        status, body = request_hub("/api/fleet")
        assert status == 200 and key.encode() not in body
        row, = json.loads(body)["fleet"]
        assert row["node"] == "pi" and row["liveness"] == "live"
        assert enroll.revoke(hub_conn, "pi")
        assert request_hub("/api/enroll", {"node": "pi", "key": key, "code": ""})[0] == 403
        schema.insert_one(node, "heartbeats", heartbeat, node="pi")
        node.commit()
        assert ship.drain(node, [(url, key)]) == 0
        assert ship._last(node, config.hub_dest(url), "heartbeats") == 1
        assert hub_conn.execute("SELECT COUNT(*) FROM heartbeats").fetchone() == (1,)


def test_web_invites_require_explicit_private_origin_and_json_post(request_hub, hub_conn, monkeypatch):
    url = config.PUBLIC_URL
    headers = {"Origin": url, "X-Smokemon-Action": "invite"}
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", frozenset())
    assert not json.loads(request_hub("/api/overview")[1])["can_invite"]
    assert request_hub("/api/invites", {}, headers)[0] == 404

    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {url, "http://alias:8765"})
    assert json.loads(request_hub("/api/overview")[1])["can_invite"]
    assert request_hub("/api/invites")[0] == 404
    assert request_hub("/api/invites?uses=10", {}, headers)[0] == 404
    assert request_hub("/api/invites", {}, {"Origin": url})[0] == 403
    assert request_hub("/api/invites", {}, {"X-Smokemon-Action": "invite"})[0] == 403
    for changes in ({"Origin": "null"}, {"Origin": "http://alias:8765"}, {"Origin": "https://other.invalid"},
                    {"Content-Type": "text/plain"}, {"X-Smokemon-Action": "other"}):
        assert request_hub("/api/invites", {}, headers | changes)[0] == 403
    forged = {"Host": "other.invalid", "Origin": "http://other.invalid"}
    assert not json.loads(request_hub("/api/overview", headers=forged)[1])["can_invite"]
    assert request_hub("/api/invites", {}, headers | forged)[0] == 404
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", "")
    assert not json.loads(request_hub("/api/overview")[1])["can_invite"]
    assert request_hub("/api/invites", {}, headers)[0] == 404
    assert hub_conn.execute("SELECT COUNT(*) FROM node_invites").fetchone()[0] == 0


def test_web_invite_allowlist_distinguishes_unset_and_empty(monkeypatch):
    monkeypatch.delenv("SMOKEMON_INVITE_ADMINS", raising=False)
    assert runpy.run_path(config.__file__)["INVITE_ADMINS"] is None
    monkeypatch.setenv("SMOKEMON_INVITE_ADMINS", " , ")
    assert runpy.run_path(config.__file__)["INVITE_ADMINS"] == frozenset()
    monkeypatch.setenv("SMOKEMON_INVITE_ADMINS", "100.64.1.1, 100.64.1.2")
    assert runpy.run_path(config.__file__)["INVITE_ADMINS"] == {"100.64.1.1", "100.64.1.2"}


def test_invite_admin_is_direct_and_independent_of_updates_and_enrollment(request_hub, hub_conn, monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(config, "HUB_CACHE_TTL_S", 60)
    monkeypatch.setattr(hub, "_resp_cache", OrderedDict())
    monkeypatch.setattr(hub, "_resp_cache_locks", {})
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    monkeypatch.setattr(config, "INVITE_ADMINS", {"127.0.0.1"})
    action = {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "invite"}
    allowed = json.loads(request_hub("/api/overview")[1])
    assert allowed["can_invite"] and not allowed["can_edit_sites"]
    for extra in ({"Forwarded": "for=127.0.0.1"}, {"X-Real-IP": "127.0.0.1"}, {"Via": "proxy"},
                  {"X-Forwarded-For": "127.0.0.1"}, {"X-Forwarded-Proto": "http"}):
        assert not json.loads(request_hub("/api/overview", headers=extra)[1])["can_invite"]
        assert request_hub("/api/invites", {}, action | extra)[0] == 403
    for extra in ({"Sec-Fetch-Site": "cross-site"}, {"origin": config.PUBLIC_URL}, {"Origin": "null"}):
        assert request_hub("/api/invites", {}, action | extra)[0] == 403
    assert request_hub("/api/invites", {}, action | {"Transfer-Encoding": "chunked"})[0] == 400
    assert not hub_conn.execute("SELECT 1 FROM node_invites").fetchall()
    status, data = request_hub("/api/invites", {"uses": 1}, action)
    assert status == 200
    code = shlex.split(json.loads(data)["command"])[2]
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"127.0.0.1"})
    for admins in ({"100.64.1.1"}, set()):
        monkeypatch.setattr(config, "INVITE_ADMINS", admins)
        denied = json.loads(request_hub("/api/overview")[1])
        assert not denied["can_invite"] and denied["can_edit_sites"]
        assert request_hub("/api/invites", {}, action)[0] == 403
    assert hub_conn.execute("SELECT COUNT(*) FROM node_invites").fetchone()[0] == 1
    assert request_hub("/install")[0] == 200
    assert request_hub("/api/enroll", {"node": "pi", "key": _key(), "code": code})[0] == 200


def test_web_invite_embeds_one_grant_enrolls_and_is_never_cached(request_hub, hub_conn, monkeypatch):
    origin = "http://alias:8765"
    headers = {"Host": "alias:8765", "Origin": origin, "X-Smokemon-Action": "invite"}
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {origin})
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "")
    older = enroll.issue(hub_conn, uses=1)
    assert request_hub("/", headers=headers, include_headers=True)[2]["X-Frame-Options"] == "SAMEORIGIN"
    before = time.time()
    params = {"uses": 1, "minutes": 5, "site": "Södra kontoret"}
    status, raw, response = request_hub("/api/invites", params, headers, include_headers=True)
    data = json.loads(raw)
    assert response["Cache-Control"] == "no-store"
    assert status == 200 and data["ok"]
    assert params.items() <= data.items()
    assert before + 300 <= data["expires"] <= time.time() + 300
    code = shlex.split(data["command"])[2]
    assert data["command"] == enroll.unattended_command(config.PUBLIC_URL, code)
    assert "code" not in data and raw.count(code.encode()) == 1
    assert config.HUB_SECRET not in data["command"] and "--interface" not in data["command"]
    assert "alias" not in data["command"] and older.encode() not in raw
    for path in ("/", "/api/overview", "/install", "/api/fleet"):
        assert code.encode() not in request_hub(path, headers=headers)[1]
    claim = {"node": "laptop", "code": code, "key": _key()}
    status, reply = request_hub("/api/enroll", claim)
    assert status == 200 and json.loads(reply)["site"] == params["site"]
    next_node = {"node": "tablet", "code": code, "key": _key()}
    assert request_hub("/api/enroll", next_node)[0] == 401
    assert request_hub("/api/enroll", next_node | {"code": older})[0] == 200
    default = json.loads(request_hub("/api/invites", {}, headers)[1])
    assert default["uses"] == 10 and default["minutes"] == 60 and default["site"] == ""


def test_web_invite_validation_leaves_no_grant(request_hub, hub_conn, monkeypatch):
    headers = {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "invite"}
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    for invalid in ({"minutes": True}, {"minutes": 1441}, {"minutes": 1.5}, {"uses": 0}, {"uses": 101},
                    {"uses": "1"}, {"site": None}, {"site": "bad\nname"}, {"site": "a" * 81},
                    {"command": "ignored"}, ["invalid"]):
        assert request_hub("/api/invites", invalid, headers)[0] == 400
    assert request_hub("/api/invites", {"site": "a" * 2048}, headers)[0] == 413
    assert hub_conn.execute("SELECT COUNT(*) FROM node_invites").fetchone()[0] == 0


@pytest.fixture
def release(request_hub, monkeypatch):
    with zipfile.ZipFile(config.ENROLL_ARCHIVE, "w") as archive:
        archive.writestr("__main__.py", "")
        archive.writestr("smokemon/__main__.py", "")
        archive.writestr("smokemon/static/openwrt/probe.uc", b"probe\n")
        archive.writestr("smokemon/static/openwrt/sender.sh", b"sender\n")
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"127.0.0.1"})
    monkeypatch.setattr(config, "UPDATE_LEGACY", {"old=127.0.0.1", "router=127.0.0.1"})
    return hashlib.sha256(request_hub("/install/smokemon.pyz")[1]).hexdigest()


def test_update_control_requires_peer_origin_and_current_release(request_hub, release, monkeypatch):
    action = {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "update"}
    body = {"release": release}
    status, content, headers = request_hub("/api/updates", include_headers=True)
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert json.loads(content)["can_update"]
    assert request_hub("/api/updates", body)[0] == 403
    for bad in ({"Origin": "null"}, {"Host": "another"}, {"X-Smokemon-Action": "invite"},
                {"X-Forwarded-For": "127.0.0.1"}, {"Forwarded": "for=127.0.0.1"}):
        assert request_hub("/api/updates", body, action | bad)[0] == 403
    for bad in ([], {"url": "https://example.invalid"}, {"release": release, "command": ""}):
        assert request_hub("/api/updates", bad, action)[0] == 400
    assert request_hub("/api/updates", {"release": "0"*64}, action)[0] == 409
    assert request_hub("/api/updates", body, action | {"Content-Type": "text/plain"})[0] == 400
    assert request_hub("/api/updates", {"release": "a"*1024}, action)[0] == 413
    assert request_hub("/api/updates", body, action)[0] == 200
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"100.64.1.1"})
    assert not json.loads(request_hub("/api/updates")[1])["can_update"]
    assert request_hub("/api/updates", body, action)[0] == 403
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    assert json.loads(request_hub("/api/updates")[1]) == {"enabled": False}
    assert request_hub("/api/updates", body, action)[0] == 404
    assert request_hub("/api/updates/poll", {})[0] == 404


def test_update_private_jobs_legacy_enrolled_and_router(request_hub, release, seed, hub_conn):
    key = _key()
    code = enroll.issue(hub_conn)
    assert enroll.register(hub_conn, {"node": "pi", "key": key, "code": code})[0] == 200
    for node in ("pi", "old", "router", "other"):
        seed.heartbeat(node, time.time(), ver="openwrt/0.1" if node == "router" else "0.1")

    def poll(name="pi", secret=key, expected=200, **details):
        payload = {"node": name, "current": "a"*64} | details
        status, response = request_hub("/api/updates/poll", payload, {"X-Smokemon-Key": secret})
        assert status == expected
        assert key.encode() not in response and config.HUB_SECRET.encode() not in response
        return json.loads(response).get("job")

    assert request_hub("/api/updates/poll", {})[0] == 401
    poll("old", expected=403)
    poll(secret=config.HUB_SECRET, expected=403)
    poll("other", config.HUB_SECRET, expected=403)
    poll("router", config.HUB_SECRET, expected=403)
    poll(kind="openwrt", expected=403)
    poll(current="invalid", expected=400)
    poll(result="updated", expected=400)
    poll(url="https://example.invalid", expected=400)
    assert poll() is None
    assert poll("old", config.HUB_SECRET, current=release) is None
    assert poll("router", config.HUB_SECRET, kind="openwrt") is None
    args = "/api/updates", {"release": release}, {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "update"}
    assert json.loads(request_hub(*args)[1]) == {"ok": True, "queued": 2}
    assert json.loads(request_hub(*args)[1])["queued"] == 0
    job = poll()
    assert job["sha256"] == release and poll() == job
    assert poll("old", config.HUB_SECRET, current=release) is None
    assert poll("router", config.HUB_SECRET, kind="openwrt")["sha256"] == hashlib.sha256(b"sender\nprobe\n").hexdigest()
    assert job["id"].encode() not in request_hub("/api/updates")[1]
    poll(id=job["id"], result="updated", expected=400)
    assert poll(id=job["id"], result="updated", current=release) is None
    assert poll(id=job["id"], result="updated", current=release) is None
    states = {n["node"]:n["state"] for n in json.loads(request_hub("/api/updates")[1])["nodes"]}
    assert states == {"pi":"updated","old":"current","router":"updating","other":"unmanaged"}
    assert enroll.revoke(hub_conn, "pi")
    poll(expected=403)
    assert json.loads(request_hub(*args)[1])["queued"] == 0


def test_updater_bootstrap_never_contains_keys_or_changes_on_archive_rollout(request_hub, release, monkeypatch):
    script = request_hub("/install")[1]
    assert b"smokemon-update.timer" in script and b"smokemon-update.service" in script
    assert config.HUB_SECRET.encode() not in script
    subprocess.run(["bash", "-n"], input=script, check=True, timeout=5)
    source = script.split(b"<<'SMOKEMON_PY'\n", 1)[1].split(b"\nSMOKEMON_PY\n", 1)[0]
    ns = {"__name__": "installer"}
    exec(compile(source, "install-node.sh", "exec"), ns)
    assert len(ns["UPDATE_FILES"]) == 3
    compile(ns["UPDATE_FILES"]["/usr/local/lib/smokemon-update.py"], "helper", "exec")
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    assert b"UPDATE_FILES = {}" in request_hub("/install")[1]


def test_wifi_backfill_survives_failed_delivery_and_has_no_duplicates(request_hub, hub_conn, monkeypatch):
    """Field scenario: Wi-Fi is the only route and the hub is unreachable during the gap."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(config, "NODE", "till")
    key = _key()
    code = enroll.issue(hub_conn, uses=1, site="West")
    assert request_hub("/api/enroll", {"node": "till", "code": code, "key": key})[0] == 200
    url = config.PUBLIC_URL + "/ingest"
    now = time.time() - 3
    with closing(sqlite3.connect(":memory:")) as node:
        schema.init_node(node)
        ship.init_state(node)
        for i, state in enumerate(("disconnected", "connected")):
            ts = now - (1 - i) * 300
            summary = dict(active=True, state=state, iface="wlan0", disconnects=1-i, reconnects=i,
                           events=[{"ts": ts-10, "kind": "reconnect" if i else "disconnect", "gap_s": 300 if i else None}])
            if i:
                summary.update(rssi=-60, rssi_med=-60, weak=0, rssi_samples=1)
            schema.insert_one(node, "heartbeats", {"ts": ts, "interval_s": 300, "site": "West",
                              "ping_iface": "wlan0" if i else None, "wifi_json": json.dumps(summary)}, node="till")
            node.commit()
            if not i:
                with monkeypatch.context() as offline:
                    offline.setattr(ship, "_post_body", lambda *_: False)
                    assert ship.drain(node, [(url, key)]) == 0
                assert request_hub("/api/wifi?node=till")[0] == 404
        assert ship.drain(node, [(url, key)]) == 2
        assert ship.drain(node, [(url, key)]) == 0
    status, data = request_hub("/api/wifi")
    assert status == 200 and key.encode() not in data and code.encode() not in data
    assert json.loads(data)["sites"][0]["bad_pct"] == 50
    status, data = request_hub("/api/wifi?node=till&hours=99999")
    detail = json.loads(data)
    assert status == 200 and detail["now"] - detail["since"] == 720 * 3600
    assert detail["row"]["quality"] == "good"
    assert detail["events"][0]["gap_s"] == 300
    assert [e["kind"] for e in detail["events"]] == ["reconnect", "disconnect"]


def test_sites_have_separate_permissions_from_invites_and_refresh_cached_views(request_hub, seed, monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(config, "HUB_CACHE_TTL_S", 60)
    monkeypatch.setattr(hub, "_resp_cache", OrderedDict())
    monkeypatch.setattr(hub, "_resp_cache_locks", {})
    monkeypatch.setattr(hub, "_settings_epoch", 0)
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    monkeypatch.setattr(config, "OPERATOR_TOKEN", "")
    seed.heartbeat("till", time.time() - 150, site="Default")
    headers = {"Origin": config.PUBLIC_URL, "X-Smokemon-Action": "sites"}
    row = {"node": "till", "site": "Täby", "revision": 0}
    payload = {"changes": [row]}
    guest = json.loads(request_hub("/api/overview")[1])
    assert guest["can_invite"] and not guest["can_edit_sites"]
    assert request_hub("/api/sites", payload, headers)[0] == 403
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"127.0.0.1"})
    assert json.loads(request_hub("/api/overview")[1])["can_edit_sites"]
    at = int(time.time()) - 90
    assert not json.loads(request_hub(f"/api/overview?at={at}")[1])["can_edit_sites"]
    for bad in ({"Origin": "http://other"}, {"Host": "other"}, {"X-Smokemon-Action": "invite"},
                {"Forwarded": "for=127.0.0.1"}, {"X-Real-IP": "127.0.0.1"}, {"X-Forwarded-For": "127.0.0.1"}):
        assert request_hub("/api/sites", payload, headers | bad)[0] == 403
    assert request_hub("/api/sites?change", payload, headers)[0] == 404
    assert request_hub("/api/sites", payload, headers | {"Content-Type": "text/plain"})[0] == 400
    assert request_hub("/api/sites", {"changes": []}, headers)[0] == 400
    assert request_hub("/api/sites", {"changes": [row | {"node": "ghost"}]}, headers)[0] == 404
    assert hub._settings_epoch == 0

    def labels():
        return [json.loads(request_hub(path)[1])[key][0]["site"] for path, key in
                [("/api/overview", "fleet"), ("/api/fleet", "fleet"), ("/api/wifi", "nodes")]]

    assert labels() == ["Default"] * 3

    def save_during_read():
        status, body, response = request_hub("/api/sites", payload, headers, include_headers=True)
        assert status == 200 and json.loads(body) == {"ok": True, "changed": 1}
        assert response["Cache-Control"] == "no-store"
        return "old"

    assert hub._cached("in-flight", save_during_read) == "old"
    assert hub._cached("in-flight", lambda: "fresh") == "fresh"
    assert hub._settings_epoch == 1
    assert request_hub("/api/sites", payload, headers)[0] == 409
    assert labels() == ["Täby"] * 3
    monkeypatch.setattr(config, "UPDATE_ADMINS", set())
    assert not json.loads(request_hub("/api/overview")[1])["can_edit_sites"]
