"""Exercise the standalone timer helper without invoking host services."""

import fcntl
import hashlib
import ipaddress
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest

OLD = b"installed release"
NEW = b"new release"
BEFORE = hashlib.sha256(OLD).hexdigest()
AFTER = hashlib.sha256(NEW).hexdigest()
JOB = {"id": "b" * 32, "sha256": AFTER}
ACK = b'{"ok":true,"job":null}'
LEASE = json.dumps({"ok": True, "job": JOB}).encode()


@pytest.fixture
def helper(tmp_path):
    helper = ModuleType("test_helper")
    path = Path(__file__).parents[1] / "smokemon/static/update-node.py"
    exec(compile(path.read_bytes(), str(path), "exec"), vars(helper))
    for name in ("LOCK", "ENV", "AGENT", "BACKUP", "DB", "STATE"):
        setattr(helper, name, tmp_path / getattr(helper, name).name)
    helper.ENV.write_text(f"SMOKEMON_NODE=shop-1\nSMOKEMON_DB={helper.DB}\n"
                          "SMOKEMON_HUB_SECRET=private-key\nSMOKEMON_HUB_URL=http://127.0.0.1:8765/ingest\n")
    helper.AGENT.write_bytes(OLD)
    helper.systemctl = Mock(side_effect=lambda *cmd: b"smokemon-desk" if "User" in cmd else b"0")
    return helper


@pytest.fixture
def node(helper):
    helper.start_and_check = Mock()
    helper.trusted = Mock()
    return helper


def test_install_and_recheck(node):
    node.request = Mock(side_effect=[LEASE, NEW, ACK, ACK])
    initial = node.ENV.read_bytes()
    node.update()
    node.update()
    hub = node.settings()
    assert node.request.call_args_list == [
        call(hub, {"current": BEFORE}), call(hub),
        call(hub, {"current": AFTER, "id": JOB["id"], "result": "updated"}), call(hub, {"current": AFTER}),
    ]
    assert node.AGENT.read_bytes() == NEW
    assert node.AGENT.stat().st_mode & 0o777 == 0o755
    assert node.BACKUP.read_bytes() == OLD
    assert node.ENV.read_bytes() == initial
    assert node.STATE.stat().st_mode & 0o777 == 0o600
    assert b"private-key" not in node.STATE.read_bytes()
    node.start_and_check.assert_called_once_with("shop-1")


def test_bad_archive_and_replayed_failed_job_do_not_restart(node):
    node.request = Mock(side_effect=[LEASE, b"wrong", ACK, LEASE, ACK])
    node.update()
    node.update()
    assert node.AGENT.read_bytes() == OLD
    assert not node.BACKUP.exists()
    node.systemctl.assert_not_called()
    node.start_and_check.assert_not_called()
    assert node.request.call_args_list.count(call(node.settings())) == 1
    assert node.request.call_args.args[1] == {"current": BEFORE, "id": JOB["id"], "result": "failed"}


@pytest.mark.parametrize("reason", [OSError(), subprocess.TimeoutExpired("collector", 30), KeyboardInterrupt()])
def test_restore_including_power_loss_before_a_new_poll(node, reason):
    node.request = Mock(side_effect=[LEASE, NEW, ACK])
    node.start_and_check.side_effect = reason
    if isinstance(reason, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            node.update()
        assert node.AGENT.read_bytes() == NEW
        assert json.loads(node.STATE.read_bytes())["result"] is None
    node.update()
    assert node.AGENT.read_bytes() == OLD
    assert node.request.call_args.args[1] == {"current": BEFORE, "id": JOB["id"], "result": "rolled_back"}
    assert call("restart") in node.systemctl.call_args_list


def test_interrupted_result_resends_without_second_install(node):
    node.request = Mock(side_effect=[LEASE, NEW, ConnectionResetError, ACK])
    with pytest.raises(ConnectionResetError):
        node.update()
    assert node.AGENT.read_bytes() == NEW
    node.update()
    node.start_and_check.assert_called_once()
    assert node.request.call_args_list[2] == node.request.call_args_list[3]
    assert json.loads(node.STATE.read_bytes())["acked"]


def test_refuse_privileged_collector(node):
    node.request = Mock(side_effect=[LEASE, NEW, ACK])
    node.systemctl.side_effect = lambda *a: b"root"
    node.update()
    assert node.AGENT.read_bytes() == OLD
    node.start_and_check.assert_not_called()
    assert node.request.call_args.args[1]["result"] == "failed"


@pytest.mark.parametrize("job", [dict(JOB, url="http://other"), dict(JOB, id="bad"), dict(JOB, sha256="bad"), 1])
def test_reject_invalid_lease(node, job):
    node.request = Mock(return_value=json.dumps({"ok": True, "job": job}).encode())
    with pytest.raises(ValueError):
        node.update()
    assert node.request.call_count == 1
    node.start_and_check.assert_not_called()


@pytest.mark.parametrize("address", ["192.168.10.11", "localhost", "100.64.0.1@other", "example.org", "100.128.0.1"])
def test_only_literal_tailnet_or_loopback(node, address):
    node.ENV.write_text(node.ENV.read_text().replace("127.0.0.1", address))
    with pytest.raises(ValueError):
        node.settings()


def test_bound_socket_before_connect(node):
    # macOS does not define SO_BINDTODEVICE. Exercise the Linux call boundary.
    sock = Mock()
    sock.connect.side_effect = ConnectionError
    node.socket = SimpleNamespace(AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM,
                                  SOL_SOCKET=socket.SOL_SOCKET, SO_BINDTODEVICE=25, socket=Mock(return_value=sock))
    node.ENV.write_text(node.ENV.read_text().replace("127.0.0.1", "100.64.0.1"))
    with pytest.raises(ConnectionError):
        node.update()
    sock.assert_has_calls([call.setsockopt(socket.SOL_SOCKET, 25, b"tailscale0\0"), call.connect(("100.64.0.1", 8765))])
    sock.close.assert_called_once()


def test_http_paths_no_redirect_or_credential_in_download(node):
    captured = []

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            captured.append((self.path, self.headers.get("X-Smokemon-Key"),
                             json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(ACK)

        def do_GET(self):  # noqa: N802
            captured.append((self.path, self.headers.get("X-Smokemon-Key")))
            self.send_response(302)
            self.send_header("Location", "/other")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Server) as server:
        hub = ipaddress.IPv4Address("127.0.0.1"), server.server_port, "shop-1", "private-key"
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            assert node.poll(hub) is None
            with pytest.raises(ValueError):
                node.request(hub)
        finally:
            server.shutdown()
            worker.join()
    assert captured == [("/api/updates/poll", "private-key", {"node": "shop-1", "current": BEFORE}),
                        ("/install/smokemon.pyz", None)]


def test_health_check_under_collector_uid(helper):
    run = Mock()
    helper.pwd = SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_uid=999, pw_gid=998))
    helper.subprocess = SimpleNamespace(run=run)
    helper.start_and_check("shop-1")
    assert run.call_args.kwargs["user"] == 999
    assert run.call_args.kwargs["group"] == 998
    assert run.call_args.kwargs["extra_groups"] == []
    assert run.call_args.args[0][:3] == [sys.executable, "-I", "-c"]


@pytest.mark.parametrize(("uid", "mode"), [(1001, 0o100644), (0, 0o100660), (0, 0o120777)])
def test_require_trusted_files(helper, uid, mode):
    helper.ENV = Mock()
    helper.ENV.lstat.return_value = SimpleNamespace(st_uid=uid, st_mode=mode)
    with pytest.raises(ValueError):
        helper.settings()
    helper.ENV.read_text.assert_not_called()


def test_check_requires_heartbeat_from_new_process(node):
    start = time.time()
    with closing(sqlite3.connect(node.DB)) as db:
        db.execute("CREATE TABLE heartbeats(id INTEGER PRIMARY KEY,ts,agent_uptime_s,node)")
        db.execute("INSERT INTO heartbeats VALUES(1,?,100,'shop-1')", (start + 1,))
        db.commit()
        code = node.CHECK.replace("+ 60", "+ 0.2").replace("time.sleep(1)", "time.sleep(0.01)").replace("time.sleep(2)", "pass")
        command = [sys.executable, "-I", "-c", code, node.DB.as_uri() + "?mode=ro", "shop-1", str(start)]
        assert subprocess.call(command, timeout=5) == 1
        db.execute("INSERT INTO heartbeats VALUES(2,?,1,'shop-1')", (start + 1,))
        db.commit()
        assert subprocess.call(command, timeout=5) == 0


def test_honor_installer_lock(node):
    node.request = Mock()
    node.os = SimpleNamespace(umask=Mock())
    with node.LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        node.main()
    node.request.assert_not_called()
