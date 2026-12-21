"""Standalone node worker. The controller supplies run(request) on SSH stdin."""

import fcntl
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path("/")
ROOT_UID = 0
OLD_UNITS = (
    "smokemon-shipper.timer", "smokemon-prune.timer", "smokemon-iperf.timer",
    "smokemon.service", "smokemon-collect-fast.service", "smokemon-collect-slow.service",
    "smokemon-shipper.service", "smokemon-prune.service", "smokemon-iperf.service",
    "smokemon-iperf-server.service",
)
DESK_UNITS = ("smokemon-update.timer", "smokemon-update.service", "smokemon-desk.service")
UNIT = "etc/systemd/system/"
OLD_ENV = "etc/smokemon.env"
DESK_ENV = "etc/smokemon-desk.env"
NEW_ENV = "etc/smokemon-node.env"
STATE = "var/lib/smokemon-migration"
DESK_FILES = (
    "usr/local/lib/smokemon-desk.pyz", "usr/local/lib/smokemon-desk.previous.pyz",
    "usr/local/bin/smoke-desk", "var/lib/smokemon-desk", "etc/.smokemon-desk.pending",
    "var/lib/smokemon-update/job.json", "usr/local/lib/smokemon-update.py",
    *(UNIT + u for u in DESK_UNITS), DESK_ENV,
)
LEGACY_FILES = (
    *("var/lib/smokemon/" + db + ext for db in ("node.db", "node.db.old-v0")
      for ext in ("", "-wal", "-shm", "-journal")),
    "etc/smokemon.sha", "usr/local/lib/smokemon.pyz", "usr/local/bin/smoke",
    *(UNIT + u for u in OLD_UNITS), OLD_ENV,
)


class Blocked(Exception):
    """Fixed public messages only. Never return file contents or child process output."""


def _check(ok, reason):
    if not ok:
        raise Blocked(reason)


def _path(name):
    p = ROOT / name
    # In particular the service user controls the SQLite directory.
    _check(p.resolve() == p and not p.is_symlink(), "unexpected symlink")
    return p


def _admin_file(name):
    p = _path(name)
    if p.exists():
        st = p.stat()
        _check(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o022,
               "untrusted configuration")
    return p


def _check_env(file, node, hub, directory):
    values = {}
    for line in _admin_file(file).read_text().splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k.startswith("SMOKEMON_"):
            _check(k not in values, "duplicate configuration")
            values[k] = v.strip()
    _check(values.get("SMOKEMON_NODE") == node, "configured node mismatch")
    _check(values.get("SMOKEMON_DB") == "/var/lib/" + directory + "/node.db", "nonstandard database")
    urls = [values.get("SMOKEMON_HUB_URL", ""), *values.get("SMOKEMON_HUB_URLS", "").split(";")]
    urls = {s.strip().rstrip("/").removesuffix("/ingest") for s in urls if s.strip()}
    _check(urls == {hub}, "hub mismatch or multiple destinations")
    _check(not values.get("SMOKEMON_HUB_BIND"), "hub configuration detected")
    return values


def _hub_address(url):
    _check(re.fullmatch(r"http://[0-9.]+:[0-9]{1,5}", url), "expected direct Tailscale hub")
    dest = urlsplit(url)
    _check(dest.port and ipaddress.IPv4Address(dest.hostname) in ipaddress.IPv4Network("100.64.0.0/10"),
           "invalid hub address")
    return dest.hostname, dest.port


def _ip(*args):
    return json.loads(subprocess.check_output(["ip", "-j", "-4", *args], stderr=subprocess.DEVNULL, timeout=5))


def _network(req, result):
    host, port = _hub_address(req["hub"])
    desk, _ = _hub_address(req["test_hub"])
    _check(host != desk and req["ip"] not in (host, desk), "hub host excluded")
    _check(ipaddress.IPv4Address(req["ip"]) in ipaddress.IPv4Network("100.64.0.0/10"), "invalid peer IP")
    local = _ip("addr", "show", "dev", "tailscale0")
    _check(any(a.get("local") == req["ip"] for r in local for a in r["addr_info"]), "Tailscale identity mismatch")
    route = _ip("route", "get", host)
    _check(route and route[0].get("dev") == "tailscale0", "hub route is not via tailscale0")
    iface = _ip("route", "get", "1.1.1.1")[0]["dev"]
    result["wifi"] = iface.startswith("wl") or (ROOT / "sys/class/net" / iface / "wireless").is_dir()
    if req.get("phase", "probe") != "retire":
        result["tcp"] = False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
            conn.settimeout(4)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0\0")
            _check(conn.connect_ex((host, port)) == 0, "hub TCP unavailable")
        result["tcp"] = True


def _systemctl(*args):
    return subprocess.run(["systemctl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, timeout=60).returncode == 0


def _active(unit):
    return _systemctl("is-active", "--quiet", unit)


def _check_role(test):
    unit = "smokemon-hub.service"
    _check(not _path("etc/openwrt_release").exists() and not _path("etc/smokemon-hub.env").exists()
           and not _active(unit) and not _systemctl("is-enabled", "--quiet", unit), "hub or router excluded")
    if _path(UNIT + unit).exists() or _path("var/lib/smokemon/hub.db").exists():
        # A lab collector may still have the disabled unit and DB of a previous hub.
        # They are outside the retirement file list and must remain untouched.
        _check(test, "hub files detected")
        raw = subprocess.check_output(["systemctl", "show", "-p", "ActiveState,UnitFileState", unit],
                                      text=True, stderr=subprocess.DEVNULL, timeout=5)
        _check({"ActiveState=inactive", "UnitFileState=disabled"} <= set(raw.splitlines()), "hub not disabled")


def _stop(units):
    for unit in units:
        if _path(UNIT + unit).exists() or _active(unit):
            _check(_systemctl("disable", "--now", unit) and not _active(unit), "could not retire " + unit)


def _retire(state, identity, legacy, test):
    # The receipt binds retries to this host and these destinations. Keep each
    # environment file until last so an interrupted cleanup can revalidate it.
    state.mkdir(mode=0o700, exist_ok=True)
    intent = state / "intent"
    if not intent.exists():
        tmp = state / "intent.new"
        tmp.write_text(identity)
        tmp.replace(intent)
    if test:
        _stop(DESK_UNITS)
        archive = state / "desk"
        archive.mkdir(mode=0o700, exist_ok=True)
        for name in DESK_FILES:
            p = _path(name)
            if p.exists():
                dest = archive / p.name
                _check(not dest.exists(), "desk archive conflict")
                p.rename(dest)
    if legacy:
        _stop(OLD_UNITS)
        for name in LEGACY_FILES:
            _path(name).unlink(missing_ok=True)
    _check(_systemctl("daemon-reload"), "unit reload failed")
    (state / "retired").touch(mode=0o600)


def _install(req):
    # No key or invitation on the command line, in a file or in output.
    script, code = req["installer"], req["code"]
    _check(("\nHUB = '" + req["hub"] + "'\n") in script
           and "'/usr/local/lib/smokemon-update.py':" in script, "installer destination or updater mismatch")
    _check(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", code), "invalid enrollment code")
    read, write = os.pipe()
    try:
        with os.fdopen(write, "wb") as stream:
            stream.write(code.encode())
        done = subprocess.run(
            ["/bin/bash", "-s", "--", "--node", req["node"], "--site", req["site"],
             "--code-file", "/dev/fd/" + str(read)],
            input=script.encode(), pass_fds=(read,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300,
        )
        _check(done.returncode == 0, "installer failed, retry registration")
    finally:
        os.close(read)


def _migrate(req):
    phase, node = req.get("phase", "probe"), req["node"]
    state = _path(STATE)
    if state.exists():
        st = state.stat()
        _check(state.is_dir() and st.st_uid == os.geteuid() and not st.st_mode & 0o077, "unsafe migration state")
    identity = json.dumps({k: req[k] for k in ("node", "ip", "hub", "test_hub", "legacy", "test")}, sort_keys=True)
    intent = _admin_file(STATE + "/intent")
    if intent.exists():
        _check(intent.read_text() == identity, "different migration in progress")
    retired = intent.exists() and _admin_file(STATE + "/retired").exists()
    legacy = _path(OLD_ENV).exists()
    test = _path(DESK_ENV).exists()
    if legacy:
        _check_env(OLD_ENV, node, req["hub"], "smokemon")
        pyz = _path("usr/local/lib/smokemon.pyz")
        if pyz.exists():
            with zipfile.ZipFile(pyz) as package:
                source = package.read("smokemon/__init__.py")
            _check(re.search(rb"""(?m)^__version__\s*=\s*['"]0\.(16|17|18)\.\d+['"]""", source),
                   "unsupported legacy release")
    if test:
        _check(req["test"], "unexpected desk installation")
        _check_env(DESK_ENV, node, req["test_hub"], "smokemon-desk")
    current = _path(NEW_ENV).exists()
    if current:
        _check_env(NEW_ENV, node, req["hub"], "smokemon-node")
        _check(not legacy and not test, "mixed production installation")
        if _active("smokemon-node.service") and _active("smokemon-update.timer"):
            return "current"
        _check(retired, "incomplete unmanaged production installation")
    if retired:
        _check(not legacy and not test, "old service returned after retirement")
        if phase == "install":
            _install(req)
            return "installed"
        return "retired"

    _check(phase != "install", "retirement required")
    _check(not _path("etc/.smokemon-node.pending").exists() and not _path("var/lib/smokemon-node/node.db").exists()
           and not _path(UNIT + "smokemon-node.service").exists(), "unfinished production installation")
    _check(legacy or not req["legacy"] or intent.exists(), "missing legacy configuration")
    _check(test or not req["test"] or intent.exists(), "missing desk configuration")
    for managed, files in ((test, DESK_FILES), (legacy, LEGACY_FILES)):
        for name in files:
            p = _path(name)
            _check(managed or not p.exists(), "unmanaged node or updater files")
            if p.exists() and name != "var/lib/smokemon-desk":
                _check(p.is_file(), "unexpected installation files")
    if phase == "probe":
        return "ready"
    _retire(state, identity, legacy, test)
    return "retired"


def run(request):
    """Default to inspection only. Never propagate local command output or credentials."""
    result = {"status": "blocked", "reason": "", "wifi": False, "python": ".".join(map(str, sys.version_info[:3]))}
    try:
        _check(sys.version_info >= (3, 10), "requires Python 3.10+")
        _check(os.geteuid() == ROOT_UID and (ROOT / "run/systemd/system").is_dir(), "requires root and systemd")
        _check(request.get("phase", "probe") in ("probe", "retire", "install"), "unknown phase")
        _check(type(request["legacy"]) is bool and type(request["test"]) is bool
               and (request["legacy"] or request["test"]), "unselected host")
        node = request["node"]
        _check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", node)
               and node in (socket.gethostname(), socket.gethostname().split(".")[0]), "hostname mismatch")
        site = request.get("site", "")
        _check(len(site) <= 80 and site == site.strip() and (not site or site.isprintable())
               and not any(c in site for c in "'\"\\"), "invalid site")
        result["legacy_found"] = _path(OLD_ENV).exists()
        _check_role(request["test"])
        _network(request, result)
        if request.get("phase", "probe") == "probe":
            result["status"] = _migrate(request)
        else:
            with _path("run/smokemon-migration.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result["status"] = _migrate(request)
    except Blocked as error:
        result["reason"] = str(error)
    except Exception as error:
        result["reason"] = "node check failed (" + type(error).__name__ + ")"
    return result
