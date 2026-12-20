"""Router update protocol, packaging, simulated flash and outage recovery."""

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from smokemon import config, openwrt

SOURCE = Path(__file__).resolve().parents[1] / "deploy/openwrt"
JOB = "a" * 32
OLD = (b"old sender\n", b"old probe\n")
NEW = (b"""#!/bin/sh
echo '{"boot_id":"sample"}'
""", b"new probe\n")


def digest(pair):
    return hashlib.sha256(b"".join(pair)).hexdigest()


def header(pair=NEW):
    return f"JOB {JOB} {digest(pair)}\n".encode()


def test_poll_is_separate_from_samples(monkeypatch, node_db):
    monkeypatch.setattr(config, "HUB_URL", "http://100.64.1.2:8765/ingest")
    monkeypatch.setattr(config, "HUB_SECRET", "fixture-key")
    calls = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("100.64.1.2", 8765, 2)

        def request(self, method, path, body, headers):
            assert method == "POST" and path == "/api/updates/poll"
            assert headers["X-Smokemon-Key"] == "fixture-key"
            calls.append(json.loads(body))

        def getresponse(self):
            job = None if "result" in calls[-1] else {"id": JOB, "sha256": digest(NEW)}
            return SimpleNamespace(status=200, read=lambda n: json.dumps({"ok": True, "job": job}).encode())

        def close(self):
            pass

    monkeypatch.setattr(openwrt.http.client, "HTTPConnection", Connection)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(f"UPDATE {digest(OLD)}\n".encode())
        assert openwrt.receive(b, node_db, None, accepted=time.monotonic()) is None
        assert a.recv(200) == header()
    assert openwrt.update_reply(f"UPDATE {digest(NEW)} {JOB} updated\n".encode()) == b"OK\n"
    principal = {"node": config.NODE, "kind": "openwrt"}
    assert calls == [dict(principal, current=digest(OLD)),
                     dict(principal, current=digest(NEW), id=JOB, result="updated")]
    assert not node_db.execute("SELECT id FROM heartbeats").fetchone()
    with pytest.raises(ValueError):
        openwrt.update_reply(f"UPDATE {digest(NEW)} {JOB} other\n".encode())
    for bad in ["http://example.org/ingest", "http://192.168.1.2/ingest", "http://127.0.0.1:8765/other"]:
        monkeypatch.setattr(config, "HUB_URL", bad)
        with pytest.raises(ValueError):
            openwrt.update_reply(f"UPDATE {digest(OLD)}\n".encode())
    assert len(calls) == 2


@pytest.fixture
def package(tmp_path):
    spec = importlib.util.spec_from_file_location("submit", SOURCE / "submit.py")
    submit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(submit)
    archive = tmp_path / "hub.pyz"
    submit.ARCHIVE = archive
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("smokemon/static/openwrt/sender.sh", NEW[0])
        z.writestr("smokemon/static/openwrt/probe.uc", NEW[1])
        z.writestr("other", "not for the router")
    archive.chmod(0o644)
    # A test runner need not be root. Preserve the real file permissions.
    submit.os = SimpleNamespace(**(vars(os) | {
        "fstat": lambda fd: SimpleNamespace(st_mode=os.fstat(fd).st_mode, st_uid=0)}))
    return submit


def test_restricted_package(package):
    assert package.package(header()) == header().rstrip() + b" 2\n" + b"".join(NEW)
    for line in (b"anything\n", header(OLD), header() + b"another\n"):
        with pytest.raises(ValueError):
            package.package(line)
    package.ARCHIVE.chmod(0o666)
    with pytest.raises(ValueError):
        package.package(header())


@pytest.fixture
def router(tmp_path, package):
    flash = tmp_path / "flash"
    flash.mkdir()
    for name, body in zip(("sender.sh", "probe.uc"), OLD, strict=True):
        (flash / name).write_bytes(body)

    def fake(name, body):
        script = tmp_path / name
        script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)

    fake("uci", "echo 192.0.2.1")
    fake("sync", ":")
    fake("sleep", ":")
    fake("service", 'echo "$1" >> "$TEST/restarts"')
    fake("jsonfilter", "grep boot_id")
    fake("sha256sum", """exec python3 -c 'import sys, hashlib; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'""")
    fake("ucode", """
shift 4
case "$1" in
    ucode) echo '{"boot_id":"sample"}' ;;
    dbclient)
        case "$*" in *StrictHostKeyChecking=yes*"smoke-openwrt@192.0.2.1 submit") ;; *) exit 1 ;; esac
        read -r line
        echo "$line" >> "$TEST/polls"
        case "$line" in
            "UPDATE "*' '*)
                [ -z "$DROP" ] || exit 1
                echo OK ;;
            *) cat "$TEST/payload" ;;
        esac ;;
    /bin/sh) "$@"; [ -z "$BROKEN" ] ;;
    *) exit 1 ;;
esac
""")
    script = (SOURCE / "update.sh").read_text().replace("/usr/lib/smokemon", '"$TEST/flash"')
    script = script.replace("/etc/init.d/smokemon", '"$TEST/service"')
    (tmp_path / "run.sh").write_text(script)
    payload = tmp_path / "payload"
    payload.write_bytes(package.package(header()))

    def run(**options):
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", TEST=str(tmp_path), **options)
        return subprocess.run(["/bin/sh", str(tmp_path / "run.sh"), "--once"], env=env, timeout=10).returncode

    def files():
        return (flash / "sender.sh").read_bytes(), (flash / "probe.uc").read_bytes()

    return SimpleNamespace(run=run, flash=flash, files=files, payload=payload, log=tmp_path / "restarts",
                           polls=tmp_path / "polls", state=flash / ".update-state")


def test_noop_or_corruption(router):
    router.payload.write_bytes(b"OK\n")
    modified = router.flash.stat().st_mtime_ns
    assert router.run() == 0
    assert modified == router.flash.stat().st_mtime_ns
    router.payload.write_bytes(header().rstrip() + b" 2\n" + b"".join(NEW) + b"tampered\n")
    assert router.run() == 0
    assert router.polls.read_text().endswith(f"UPDATE {digest(OLD)} {JOB} failed\n")
    assert router.files() == OLD and not router.log.exists()


def test_update_retries_lost_ack_without_second_restart(router):
    assert router.run(DROP="1") != 0
    assert router.files() == NEW and router.state.exists()
    assert router.run() == 0
    assert not router.state.exists()
    assert router.polls.read_text().splitlines() == [f"UPDATE {digest(OLD)}"] + [
        f"UPDATE {digest(NEW)} {JOB} updated"] * 2
    assert router.log.read_text().splitlines() == ["restart", "status"]


@pytest.mark.parametrize("crash", [False, True])
def test_bad_sample_or_interrupted_swap_restores_both(router, crash):
    if crash:
        (router.flash / ".previous").mkdir()
        for name, body in zip(("sender.sh", "probe.uc"), OLD, strict=True):
            (router.flash / ".previous" / name).write_bytes(body)
        (router.flash / "sender.sh").write_bytes(NEW[0])
        router.state.write_text(f"{JOB} pending\n")
    assert router.run(BROKEN="1") == 0
    assert router.files() == OLD and not router.state.exists()
    assert router.polls.read_text().endswith(f"UPDATE {digest(OLD)} {JOB} rolled_back\n")
    assert router.log.read_text().splitlines() == ["restart", "status"]
