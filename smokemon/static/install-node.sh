#!/usr/bin/env bash
# Keep all work inside a function. A truncated curl pipe cannot execute half an install.
smokemon_install() {
    set -euo pipefail
    export PATH=/usr/sbin:/usr/bin:/sbin:/bin
    if [[ $EUID != 0 || ! -d /run/systemd/system ]]; then
        echo 'Run with sudo bash on a Linux system using systemd.' >&2
        exit 1
    fi
    local missing=''
    [[ -x /usr/bin/python3 ]] || missing+=' python3'
    command -v fping >/dev/null || missing+=' fping'
    command -v ip >/dev/null || missing+=' iproute2'
    command -v iw >/dev/null || missing+=' iw'
    if [[ -n "$missing" && ! -f /etc/smokemon-node.env && ! -f /etc/smokemon-desk.env ]]; then
        command -v apt-get >/dev/null || { echo "Install these packages and retry:$missing" >&2; exit 1; }
        # Keep local configuration and leave unrelated service restarts to the
        # operator. Package tools do not need the dashboard's grant pipe.
        export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
        apt-get update -qq </dev/null 3<&-
        apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-confold $missing </dev/null 3<&-
    fi
    umask 077
    /usr/bin/python3 -IB - "$@" <<'SMOKEMON_PY'
import argparse
import fcntl
import getpass
import grp
import hashlib
import http.client
import json
import os
import pwd
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

HUB = '__HUB_URL__'
DIGEST = '__SHA256__'
UNIT = r"""__NODE_UNIT__"""
UPDATE_FILES = __UPDATE_FILES__


def service_name():
    # Older curl installations share the same updater. Keep the existing
    # account, key, journal and paths, including a half-finished registration.
    def present(name):
        return any(os.path.lexists(p) for p in (
            f"/etc/{name}.env", f"/etc/.{name}.pending", f"/etc/systemd/system/{name}.service",
            f"/usr/local/lib/{name}.pyz", f"/var/lib/{name}/node.db",
        ))

    if present("smokemon-desk"):
        if present("smokemon-node"):
            sys.exit("Found both node installations. Resolve the conflicting services before enrolling.")
        return "smokemon-desk"
    return "smokemon-node"


SERVICE = service_name()
LOCK = Path(f"/run/{SERVICE}-install.lock")
ENV = Path(f"/etc/{SERVICE}.env")
PENDING = Path(f"/etc/.{SERVICE}.pending")
AGENT = Path(f"/usr/local/lib/{SERVICE}.pyz")
CLI = Path("/usr/local/bin") / SERVICE.replace("smokemon-", "smoke-")
UNIT_PATH = Path(f"/etc/systemd/system/{SERVICE}.service")
DATA = Path(f"/var/lib/{SERVICE}")
DB = DATA / "node.db"
DEST = HUB + "/ingest"


def run(*cmd):
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)


def publish(path, data, mode, group=0):
    # Rename on the target filesystem, including for the private enrollment state.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fchown(out.fileno(), 0, group)
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)


def request(path, payload=None):
    # No HTTP proxies or redirects, including when credentials are submitted.
    url = urlsplit(HUB)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    with closing(connection(url.hostname, url.port, timeout=20)) as conn:
        if payload is None:
            conn.request("GET", path)
        else:
            conn.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, response.read(4096 if payload is not None else 8 * 1024 * 1024)


def check_site(site):
    if (not isinstance(site, str) or len(site) > 80 or site != site.strip()
            or (site and not site.isprintable()) or any(c in site for c in "'\"\\")):
        sys.exit("Invalid site. Use up to 80 printable characters without quotes or backslashes.")
    return site


def enroll(node, code_file):
    # Save the locally generated key before making the request. A lost response
    # or power failure must not cost another invitation or lose the node's key.
    if PENDING.exists():
        saved = json.loads(PENDING.read_bytes())
        if saved["hub"] != HUB:
            sys.exit(f"Another registration is in progress. Inspect {PENDING}.")
        key = saved["key"]
    else:
        key = "smn1_" + secrets.token_hex(32)
        publish(PENDING, json.dumps({"hub": HUB, "key": key}).encode(), 0o600)
    if not re.fullmatch(r"smn1_[a-f0-9]{64}", key):
        sys.exit(f"Invalid enrollment state. Inspect {PENDING}.")
    data = {"node": node, "key": key, "code": ""}
    status, result = request("/api/enroll", data)
    if status == 401:
        if code_file:
            code = code_file.read_text().strip()
        else:
            try:
                # stdin contains this script. Only prompt on a controlling terminal.
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    code = getpass.getpass("Smokemon installation code: ").strip()
            except (OSError, EOFError, getpass.GetPassWarning):
                sys.exit("Use an interactive terminal or --code-file /path/to/private-code.")
        if not code or not code.isascii() or len(code) > 128:
            sys.exit("Missing or invalid installation code.")
        status, result = request("/api/enroll", dict(data, code=code))
    if status == 409:
        sys.exit("That name is already in use. Retry with --node UNIQUE_NAME.")
    if status == 403:
        sys.exit("This installation key was revoked or belongs to another node. Check sudo smoke-invite --list on the hub.")
    if status == 401:
        sys.exit("Installation code rejected. Check its expiration and remaining uses on the hub.")
    if status != 200:
        sys.exit(f"Registration failed (HTTP {status}). Check the hub and retry.")
    reply = json.loads(result)
    if reply.get("ok") is not True:
        sys.exit("Registration was not confirmed by the hub.")
    return key, check_site(reply.get("site", ""))


def install(node, args):
    if not PENDING.exists() and any(p.exists() for p in (AGENT, CLI, UNIT_PATH, DB)):
        sys.exit(f"Found an existing installation without {ENV}. Check it before enrolling.")
    url = urlsplit(HUB)
    if url.scheme == "http" and url.hostname not in ("127.0.0.1", "::1", "localhost"):
        route = subprocess.check_output(["ip", "-j", "route", "get", url.hostname], timeout=5)
        if not any(r.get("dev") == "tailscale0" for r in json.loads(route)):
            sys.exit("Connect to Tailscale before installing. The hub route must use tailscale0.")
    print(f"Installing {node} from {HUB}", flush=True)
    status, archive = request("/install/smokemon.pyz")
    if status != 200 or hashlib.sha256(archive).hexdigest() != DIGEST:
        sys.exit("Download or checksum verification failed. Fetch the installer again.")
    key, site = enroll(node, args.code_file)
    if args.site is not None:
        site = args.site
    try:
        pwd.getpwnam(SERVICE)
    except KeyError:
        run("useradd", "--system", "--user-group", "--no-create-home", "--shell", "/usr/sbin/nologin", SERVICE)
    user = pwd.getpwnam(SERVICE)
    if not user.pw_uid or user.pw_gid != grp.getgrnam(SERVICE).gr_gid or not user.pw_shell.endswith(("/nologin", "/false")):
        sys.exit(f"Check existing system account {SERVICE} before installing.")
    run("install", "-d", "-o", SERVICE, "-g", SERVICE, "-m", "750", str(DATA))
    for directory in (AGENT.parent, CLI.parent):
        if not directory.exists():
            run("install", "-d", "-m", "755", str(directory))
    publish(AGENT, archive, 0o755)
    publish(CLI, f"""#!/bin/sh
export SMOKEMON_ENV_FILE={ENV}
export SMOKEMON_NODE={node}
export SMOKEMON_DB={DB}
export SMOKEMON_HUB_DB={DATA}/hub.db
exec /usr/bin/python3 -I {AGENT} cli "$@"
""".encode(), 0o755)
    publish(UNIT_PATH, UNIT.replace("smokemon-node", SERVICE).rstrip().encode() + b"\n", 0o644)
    publish(ENV, f"""SMOKEMON_NODE={node}
SMOKEMON_ENV_FILE={ENV}
SMOKEMON_DB={DB}
SMOKEMON_SITE={site}
SMOKEMON_TARGETS=1.1.1.1,gw
SMOKEMON_HUB_URL={DEST}
SMOKEMON_HUB_SECRET={key}
SMOKEMON_RETENTION_DAYS=14
""".encode(), 0o640, user.pw_gid)
    PENDING.unlink()
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", SERVICE)


def verify(node, since):
    # Read the service-owned SQLite DB with the service's own privileges.
    account = pwd.getpwnam(SERVICE)
    os.setgroups([])
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    dest = "h" + hashlib.sha1(DEST.encode()).hexdigest()[:12]  # config.hub_dest
    deadline = time.monotonic() + 80
    print(f"Waiting for {HUB} to acknowledge a heartbeat...", flush=True)
    while True:
        try:
            with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                row = db.execute(
                    "SELECT ts, interval_s FROM heartbeats JOIN ship_state ON last_id = id "
                    "WHERE node=? AND dest=? AND table_name='heartbeats'", (node, dest)
                ).fetchone()
            if row and row[0] >= since and -60 <= time.time() - row[0] <= (row[1] or 300) + 90:
                run("systemctl", "is-active", "--quiet", SERVICE)
                print(f"OK  {node} is reporting to {HUB}/#node={node}")
                return
        except sqlite3.Error:
            pass  # first startup may still be creating tables
        if time.monotonic() >= deadline:
            sys.exit(f"No recent confirmation from {HUB}. Check sudo -u {SERVICE} {CLI.name} doctor and journalctl -u {SERVICE}.")
        time.sleep(1)


def main():
    if sys.version_info < (3, 10):
        sys.exit("Python 3.10 or later is required.")
    parser = argparse.ArgumentParser(prog="smokemon-install", allow_abbrev=False)
    parser.add_argument("--node")
    parser.add_argument("--site")
    parser.add_argument("--code-file", type=Path)
    args = parser.parse_args()
    if args.site is not None:
        check_site(args.site)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        since = time.time()
        if ENV.exists():
            old = dict(line.split("=", 1) for line in ENV.read_text().splitlines() if "=" in line)
            node = old.get("SMOKEMON_NODE")
            if (not node or old.get("SMOKEMON_HUB_URL") != DEST or old.get("SMOKEMON_HUB_URLS")
                    or old.get("SMOKEMON_DB") != str(DB) or (args.node is not None and args.node != node)
                    or (args.site is not None and args.site != old.get("SMOKEMON_SITE", ""))):
                sys.exit(f"Existing settings in {ENV} differ. No changes made.")
            print(f"Keeping the existing configuration for {node}.")
            since = 0
            if subprocess.call(["systemctl", "is-active", "--quiet", SERVICE]) != 0:
                since = time.time()
                run("systemctl", "daemon-reload")
                run("systemctl", "enable", "--now", SERVICE)
        else:
            node = args.node if args.node is not None else socket.gethostname().split(".")[0]
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", node):
                sys.exit("Invalid hostname. Use --node UNIQUE_NAME.")
            install(node, args)
        if UPDATE_FILES:
            for dest, data in UPDATE_FILES.items():
                publish(Path(dest), data.replace(b"smokemon-node", SERVICE.encode()), 0o644)
            run("systemctl", "daemon-reload")
            run("systemctl", "enable", "--now", "smokemon-update.timer")
        verify(node, since)


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        sys.exit("Another installer is already running.")
    except (OSError, ValueError, KeyError, http.client.HTTPException, subprocess.SubprocessError) as error:
        sys.exit(f"Installation could not finish ({type(error).__name__}). Check hub connectivity and retry.")
SMOKEMON_PY
}
smokemon_install "$@" </dev/null
