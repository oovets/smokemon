"""One-click distribution of the hub's fixed installer archive.

The browser can enqueue a release by digest, never supply content, paths or
commands. Updaters initiate all transfers. Jobs survive disconnects, but a
queued job cannot follow a later replacement of the hub's archive.
"""

import hashlib
import hmac
import io
import re
import secrets
import time
import zipfile
from functools import lru_cache
from pathlib import Path

from . import __version__, config, enroll

_SHA = re.compile("[0-9a-f]{64}")
_JOB = re.compile("[0-9a-f]{32}")
_TERMINAL = ("updated", "failed", "rolled_back")
# Bound how many collectors restart at once. A missing reply cannot block
# the whole fleet indefinitely. The local updater also takes an exclusive lock.
_LEASE = 300
_PARALLEL = 3


@lru_cache(maxsize=2)
def _artifacts(path, signature):
    data = enroll.download(False)
    result = {"linux": hashlib.sha256(data).hexdigest(), "openwrt": None}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in ("__main__.py", "smokemon/__main__.py"):
            archive.getinfo(name)
        files = ["smokemon/static/openwrt/" + f for f in ("sender.sh", "probe.uc")]
        if all(f in archive.namelist() and 0 < archive.getinfo(f).file_size <= 32768 for f in files):
            result["openwrt"] = hashlib.sha256(b"".join(archive.read(f) for f in files)).hexdigest()
    return result


def artifacts():
    path = Path(config.ENROLL_ARCHIVE)
    st = path.stat()
    if st.st_mode & 0o022:
        raise ValueError("The installer archive must not be group or world writable")
    return _artifacts(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


def _roster(conn, targets, now):
    # The latest heartbeat identifies routers even before updater enrollment.
    # Updater contact is independent of telemetry and has its own freshness.
    rows = conn.execute("""
        SELECT n.node, h.ver, u.kind, u.current_sha, u.seen, u.target, u.state, u.started,
               c.node, c.revoked
        FROM smoke_nodes n
        LEFT JOIN heartbeats h ON h.id=(SELECT id FROM heartbeats WHERE node=n.node ORDER BY ts DESC,id DESC LIMIT 1)
        LEFT JOIN node_updates u ON u.node=n.node
        LEFT JOIN node_credentials c ON c.node=n.node
        ORDER BY n.node""")
    legacy = {s.partition("=")[0] for s in config.UPDATE_LEGACY if enroll.allowed_address(s.partition("=")[2])}
    for node, ver, kind, current, seen, wanted, state, started, credential, revoked in rows:
        kind = kind or ("openwrt" if str(ver).startswith("openwrt/") else "linux")
        target = targets[kind]
        if not current or not target or revoked is not None or (not credential and node not in legacy):
            state = "unmanaged"
        elif current == target:
            state = "updated" if state == "updated" and wanted == target else "current"
        elif state == "updating" and started and now - started < _LEASE:
            pass  # The job already started, even if the hub just changed releases.
        elif wanted != target or state not in ("queued", "updating", "failed", "rolled_back"):
            state = "ready"
        elif state == "updating":
            state = "queued"  # lost lease, wait for the next poll
        yield dict(node=node, kind=kind, current=current, target=target, state=state,
                   online=seen is not None and now - seen <= 360, last_seen=seen)


def overview(conn, targets, can_update):
    return dict(enabled=True, can_update=can_update, release=targets["linux"], version=__version__,
                nodes=list(_roster(conn, targets, time.time())))


def queue(conn, targets, admin):
    now = time.time()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        jobs = [(secrets.token_hex(16), n["target"], now, admin, n["node"]) for n in _roster(conn, targets, now)
                if n["state"] in ("ready", "failed", "rolled_back")]
        conn.executemany("""UPDATE node_updates SET job=?, target=?, state='queued', started=NULL,
                            requested=?, requested_by=? WHERE node=?""", jobs)
    return len(jobs)


def _authorize(conn, node, key, peer, secret):
    # Enrolled credentials take precedence, including after revocation.
    if hmac.compare_digest(key.encode(), secret.encode()):
        if (f"{node}={peer}" not in config.UPDATE_LEGACY
                or conn.execute("SELECT 1 FROM node_credentials WHERE node=?", (node,)).fetchone()):
            raise PermissionError
    elif enroll.lookup(conn, key) != node:
        raise PermissionError


def poll(conn, body, key, peer, secret, targets):
    """Check in or ack one job. Called under the hub's single writer lock."""
    node, current = body.get("node"), body.get("current")
    kind = body.get("kind", "linux")
    job, result = body.get("id"), body.get("result")
    if (body.keys() - {"node", "current", "kind", "id", "result"}
            or not isinstance(node, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", node)
            or not isinstance(current, str) or not _SHA.fullmatch(current) or kind not in ("linux", "openwrt")
            or (("id" in body or "result" in body)
                and (not isinstance(job, str) or not _JOB.fullmatch(job) or result not in _TERMINAL))):
        raise ValueError
    now = time.time()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _authorize(conn, node, key, peer, secret)
        row = conn.execute("""SELECT h.ver, u.kind, u.job, u.target, u.state
            FROM heartbeats h LEFT JOIN node_updates u ON u.node=h.node
            WHERE h.node=? ORDER BY h.ts DESC,h.id DESC LIMIT 1""", (node,)).fetchone()
        if not row or (row[1] and row[1] != kind) or str(row[0]).startswith("openwrt/") != (kind == "openwrt"):
            raise PermissionError
        _, _, active, wanted, state = row
        if result:
            # Lost ack or a superseded id must never overwrite a later job.
            if job != active or state != "updating":
                return None
            if (result == "updated") != (current == wanted):
                raise ValueError
            conn.execute("UPDATE node_updates SET state=?, current_sha=?, seen=? WHERE node=?",
                         (result, current, now, node))
            return None

        conn.execute("""INSERT INTO node_updates(node,kind,current_sha,seen) VALUES(?,?,?,?)
                        ON CONFLICT(node) DO UPDATE SET current_sha=excluded.current_sha, seen=excluded.seen""",
                     (node, kind, current, now))
        if not active or state not in ("queued", "updating"):
            return None
        if current == wanted or wanted != targets[kind]:
            # Already on target, or the approved artifact is no longer served.
            conn.execute("UPDATE node_updates SET job=NULL,state=NULL,target=NULL WHERE node=?", (node,))
            return None
        busy = conn.execute("""SELECT count(*) FROM node_updates
                             WHERE state='updating' AND started>? AND node<>?""", (now - _LEASE, node)).fetchone()[0]
        if busy >= _PARALLEL:
            return None
        conn.execute("UPDATE node_updates SET started=?, state='updating' WHERE node=?", (now, node))
        return {"id": active, "sha256": wanted}
