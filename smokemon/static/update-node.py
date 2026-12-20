"""Root-owned systemd timer helper for a single smokemon-desk installation.

Only the unprivileged collector runs the downloaded archive. A new archive
cannot replace this helper, the unit, or the enrollment configuration.
"""

import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import pwd
import re
import socket
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

SERVICE = "smokemon-desk"
LOCK = Path("/run/smokemon-desk-install.lock")
ENV = Path("/etc/smokemon-desk.env")
DB = Path("/var/lib/smokemon-desk/node.db")
AGENT = Path("/usr/local/lib/smokemon-desk.pyz")
BACKUP = Path("/usr/local/lib/smokemon-desk.previous.pyz")
STATE = Path("/var/lib/smokemon-update/job.json")
LIMIT = 8 * 1024 * 1024
ERRORS = (OSError, ValueError, KeyError, http.client.HTTPException, subprocess.SubprocessError, RecursionError)


def trusted(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022:
        raise ValueError("Check file ownership and mode")


def settings():
    trusted(ENV)
    env = dict(s.split("=", 1) for s in ENV.read_text().splitlines() if "=" in s and not s.startswith("#"))
    node, key = env["SMOKEMON_NODE"], env["SMOKEMON_HUB_SECRET"]
    url = re.fullmatch(r"http://([0-9.]+)(?::([0-9]{1,5}))?/ingest", env["SMOKEMON_HUB_URL"])
    if (not url or env.get("SMOKEMON_HUB_URLS") or env.get("SMOKEMON_HUB_SECRETS")
            or env["SMOKEMON_DB"] != str(DB) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", node)
            or key in ("", "changeme") or not key.isascii() or not key.isprintable()):
        raise ValueError("Invalid node configuration")
    host = ipaddress.IPv4Address(url[1])
    port = int(url[2] or 80)
    if not (host.is_loopback or host in ipaddress.IPv4Network("100.64.0.0/10")) or not 1 <= port <= 65535:
        raise ValueError("Invalid hub address")
    return host, port, node, key


def request(hub, payload=None):
    host, port, node, key = hub
    with closing(http.client.HTTPConnection(str(host), port, timeout=20)) as conn:
        # Pin the actual socket, even if the Tailscale route disappears mid-update.
        conn.auto_open = False
        conn.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        conn.sock.settimeout(20)
        if not host.is_loopback:
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0\0")
        conn.sock.connect((str(host), port))
        if payload is None:
            conn.request("GET", "/install/smokemon.pyz")
        else:
            body = json.dumps(dict(payload, node=node)).encode()
            conn.request("POST", "/api/updates/poll", body,
                         {"Content-Type": "application/json", "X-Smokemon-Key": key})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("Hub rejected request")
        limit = LIMIT if payload is None else 4096
        data = response.read(limit + 1)
        if not 0 < len(data) <= limit:
            raise ValueError("Invalid response size")
        return data


def digest(path):
    trusted(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def poll(hub, **result):
    reply = json.loads(request(hub, dict(result, current=digest(AGENT))))
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise ValueError("Missing acknowledgement")
    job = reply["job"]
    if job is None:
        return None
    if (result or not isinstance(job, dict) or job.keys() != {"id", "sha256"}
            or not isinstance(job["id"], str) or not re.fullmatch("[a-f0-9]{32}", job["id"])
            or not isinstance(job["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", job["sha256"])):
        raise ValueError("Invalid update job")
    return job


def sync_dir(path):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def replace(path, data, mode):
    # Private directories, single writer under the installer lock. Reclaim a
    # staging file even after power loss, without opening a stale symlink.
    temp = path.with_name("." + path.name + ".new")
    temp.unlink(missing_ok=True)
    try:
        with temp.open("xb") as out:
            out.write(data)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(temp, path)
        sync_dir(path)
    finally:
        temp.unlink(missing_ok=True)


def save(state):
    replace(STATE, json.dumps(state).encode(), 0o600)


def systemctl(*args):
    return subprocess.check_output(["/usr/bin/systemctl", *args, SERVICE + ".service"], timeout=35).strip()


# Use a separate process with the collector's privileges for its writable DB.
# No hub connection is needed to verify startup during a Wi-Fi interruption.
CHECK = """
import contextlib, sqlite3, sys, time
uri, node, start = sys.argv[1:]
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    try:
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            row = db.execute("SELECT ts,agent_uptime_s FROM heartbeats WHERE node=? ORDER BY id DESC LIMIT 1",
                             (node,)).fetchone()
        if row and row[0] >= float(start) and row[0] - row[1] >= float(start) - 0.1:
            time.sleep(2)
            sys.exit(0)
    except sqlite3.Error:
        pass
    time.sleep(1)
sys.exit(1)
"""


def start_and_check(node):
    user = pwd.getpwnam(SERVICE)
    if not user.pw_uid or not user.pw_gid:
        raise ValueError("Invalid service account")
    since = time.time()
    systemctl("restart")
    subprocess.run([sys.executable, "-I", "-c", CHECK, DB.as_uri() + "?mode=ro", node, str(since)],
                   user=user.pw_uid, group=user.pw_gid, extra_groups=[], timeout=70, check=True)
    systemctl("is-active", "--quiet")
    if systemctl("show", "-p", "NRestarts", "--value") != b"0":
        raise ValueError("Collector restarted during verification")


def recover(state):
    # The journal precedes the swap. Restore with rename even on a full disk.
    if digest(AGENT) == state["target"]:
        if digest(BACKUP) != state["previous"]:
            raise ValueError("Invalid rollback archive")
        os.replace(BACKUP, AGENT)
        sync_dir(AGENT)
    if digest(AGENT) != state["previous"]:
        raise ValueError("Archive changed outside the updater")
    systemctl("reset-failed")
    systemctl("restart")
    systemctl("is-active", "--quiet")
    state["result"] = "rolled_back"
    save(state)


def install(hub, job):
    state = dict(id=job["id"], target=job["sha256"], previous=digest(AGENT), result="failed")
    save(state)
    if state["previous"] == state["target"]:
        state["result"] = "updated"
        save(state)
        return state
    try:
        data = request(hub)
        if hashlib.sha256(data).hexdigest() != state["target"]:
            raise ValueError("Checksum mismatch")
        if systemctl("show", "-p", "User", "--value") != SERVICE.encode():
            raise ValueError("Incorrect service account")
        systemctl("is-active", "--quiet")
        BACKUP.unlink(missing_ok=True)
        os.link(AGENT, BACKUP)
        sync_dir(BACKUP)
        state["result"] = None
        save(state)
        replace(AGENT, data, 0o755)
        start_and_check(hub[2])
        state["result"] = "updated"
        save(state)
    except ERRORS as error:
        print(f"Update failed ({type(error).__name__})", file=sys.stderr)
        if state["result"] != "failed":
            recover(state)
    return state


def update():
    state = json.loads(STATE.read_bytes()) if STATE.exists() else {}
    if state and state["result"] is None:
        recover(state)
    hub = settings()
    if not state or state.get("acked"):
        job = poll(hub)
        if not job:
            return
        if job["id"] != state.get("id"):
            state = install(hub, job)
    # A lost reply resends the result on the next timer tick, without
    # restarting a second time or retrying a failed job automatically.
    poll(hub, id=state["id"], result=state["result"])
    state["acked"] = True
    save(state)


def main():
    os.umask(0o077)
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A newly enabled timer may fire while enrollment is finishing.
            return
        update()


if __name__ == "__main__":
    try:
        main()
    except ERRORS as error:
        sys.exit(f"Smokemon update check failed ({type(error).__name__})")
