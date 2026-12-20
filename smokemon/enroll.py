"""Opt-in node installation with CLI and optional private dashboard invitations.

Nodes generate and keep their own credentials. The hub stores only digests
of high-entropy grants and node keys. The enrollment endpoint returns no key.
"""

import argparse
import hashlib
import ipaddress
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from . import config

_NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_KEY = re.compile(r"smn1_[0-9a-f]{64}")
_TAILNET = ipaddress.IPv4Network("100.64.0.0/10")


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


def allowed_address(host: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(host)
        return addr.is_loopback or addr in _TAILNET
    except ValueError:
        return False


def enabled(url: str, archive: str) -> bool:
    # Never use the request's Host, forwarded host or query to build a root script.
    if not re.fullmatch(r"http://[0-9.]+(?::[0-9]{1,5})?", url):
        return False
    try:
        parts = urlsplit(url)
        path = Path(archive)
        return bool(allowed_address(parts.hostname) and parts.port != 0 and
                    path.is_absolute() and path.suffix == ".pyz" and path.is_file())
    except ValueError:
        return False


def download(script: bool) -> bytes:
    path = Path(config.ENROLL_ARCHIVE)
    if not enabled(config.PUBLIC_URL, config.ENROLL_ARCHIVE) or not 0 < path.stat().st_size <= 8 * 1024 * 1024:
        raise ValueError("Invalid installer configuration")
    with path.open("rb") as f:
        data = f.read(8 * 1024 * 1024 + 1)
    if not data or len(data) > 8 * 1024 * 1024:
        raise ValueError("Invalid installer archive")
    if not script:
        return data
    static = resources.files("smokemon") / "static"
    template = (static / "install-node.sh").read_text("utf-8")
    unit = (static / "node.service").read_text("utf-8").rstrip()
    return (template.replace("__HUB_URL__", config.PUBLIC_URL)
            .replace("__SHA256__", hashlib.sha256(data).hexdigest())
            .replace("__NODE_UNIT__", unit)).encode()


def install_command(url: str) -> str:
    """The URL comes from validated server settings, never request headers."""
    bind = "" if ipaddress.IPv4Address(urlsplit(url).hostname).is_loopback else " --interface tailscale0"
    return f"curl -qfsS --noproxy '*'{bind} {url}/install | sudo bash"


def issue_grant(conn, uses: int = 10, minutes: int = 60, site: str = "") -> tuple[str, float]:
    if type(uses) is not int or type(minutes) is not int or not 1 <= uses <= 100 or not 1 <= minutes <= 1440:
        raise ValueError("Choose 1–100 nodes and 1–1440 minutes.")
    if (not isinstance(site, str) or len(site) > 80 or not site.isprintable() or site != site.strip()
            or any(c in site for c in "\"'\\")):
        raise ValueError("Choose a single-line site name without quotes or backslashes.")
    code = secrets.token_urlsafe(16)
    now = time.time()
    expires = now + 60 * minutes
    with conn:
        conn.execute("DELETE FROM node_invites WHERE expires<=? OR remaining<=0", (now,))
        conn.execute("INSERT INTO node_invites VALUES(?,?,?,?)", (_digest(code), expires, uses, site))
    return code, expires


def issue(conn, uses: int = 10, minutes: int = 60, site: str = "") -> str:
    return issue_grant(conn, uses, minutes, site)[0]


def revoke(conn, node: str) -> bool:
    with conn:
        return bool(conn.execute("UPDATE node_credentials SET revoked=? WHERE node=? AND revoked IS NULL",
                                 (time.time(), node)).rowcount)


def lookup(conn, key: str) -> str | None:
    if not _KEY.fullmatch(key):
        return None
    row = conn.execute("SELECT node FROM node_credentials WHERE digest=? AND revoked IS NULL",
                       (_digest(key),)).fetchone()
    return row[0] if row else None


def register(conn, request: dict) -> tuple[int, dict]:
    """Serialize claims with other invites, registration retries, and legacy writes."""
    if not isinstance(request, dict):
        return 400, {"error": "invalid enrollment"}
    node, key, code = request.get("node"), request.get("key"), request.get("code", "")
    if (not all(isinstance(s, str) for s in (node, key, code))
            or not _NODE.fullmatch(node) or not _KEY.fullmatch(key)
            or not code.isascii() or len(code) > 128):
        return 400, {"error": "invalid enrollment"}
    digest = _digest(key)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute("SELECT node, site, revoked FROM node_credentials WHERE digest=?", (digest,)).fetchone()
        if claimed:
            if claimed[0] == node and claimed[2] is None:
                return 200, {"ok": True, "site": claimed[1]}
            return 403, {"error": "key unavailable"}
        grant = _digest(code)
        row = conn.execute("SELECT site FROM node_invites WHERE digest=? AND remaining>0 AND expires>?",
                           (grant, time.time())).fetchone()
        if not row:
            return 401, {"error": "enter a valid installation code"}
        if (conn.execute("SELECT 1 FROM node_credentials WHERE node=?", (node,)).fetchone()
                or conn.execute("SELECT 1 FROM smoke_nodes WHERE node=? COLLATE NOCASE", (node,)).fetchone()):
            return 409, {"error": "node name already in use"}
        conn.execute("UPDATE node_invites SET remaining=remaining-1 WHERE digest=?", (grant,))
        conn.execute("INSERT INTO node_credentials(node,digest,site,created) VALUES(?,?,?,?)",
                     (node, digest, row[0], time.time()))
        return 200, {"ok": True, "site": row[0]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage node installation codes locally on the Smokemon hub.")
    parser.add_argument("--uses", type=int, default=10, help="maximum number of new nodes (default 10)")
    parser.add_argument("--minutes", type=int, default=60, help="lifetime in minutes (default 60)")
    parser.add_argument("--site", default="", help="default site for the group")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--close", action="store_true", help="invalidate all outstanding installation codes")
    actions.add_argument("--revoke", metavar="NODE", help="disable an enrolled node's key and reserve its name")
    actions.add_argument("--list", action="store_true", help="show enrolled nodes and outstanding grants")
    args = parser.parse_args()
    env = config._read_env_file(config.ENV_FILE)
    url = env.get("SMOKEMON_PUBLIC_URL", config.PUBLIC_URL).rstrip("/")
    archive = env.get("SMOKEMON_ENROLL_ARCHIVE", config.ENROLL_ARCHIVE)
    db = Path(env.get("SMOKEMON_HUB_DB", config.HUB_DB))
    if not db.is_absolute() or not db.is_file():
        parser.error("Cannot find the hub database. Run this command as the hub service user.")
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=10)) as conn:
            if args.close:
                with conn:
                    conn.execute("DELETE FROM node_invites")
                print("All installation codes closed. Existing nodes keep reporting.")
            elif args.revoke:
                if not revoke(conn, args.revoke):
                    parser.error("No active enrollment under this name.")
                print(f"Disabled the node key for {args.revoke}.")
            elif args.list:
                for name, revoked in conn.execute("SELECT node, revoked FROM node_credentials ORDER BY node"):
                    print(name, "revoked" if revoked else "active")
                for expires, left in conn.execute("SELECT expires, remaining FROM node_invites "
                                                  "WHERE expires>? AND remaining>0 ORDER BY expires", (time.time(),)):
                    print(f"{left} slots until {datetime.fromtimestamp(expires).astimezone():%Y-%m-%d %H:%M:%S %Z}")
            else:
                if not enabled(url, archive) or env.get("SMOKEMON_HUB_SECRET", config.HUB_SECRET) in ("", "changeme"):
                    parser.error("Check SMOKEMON_PUBLIC_URL, SMOKEMON_ENROLL_ARCHIVE and the hub secret first.")
                code, expiry = issue_grant(conn, args.uses, args.minutes, args.site)
                print(f"Up to {args.uses} new Linux nodes until {datetime.fromtimestamp(expiry).astimezone():%Y-%m-%d %H:%M:%S %Z}")
                print(install_command(url))
                print(f"Paste this code at the hidden prompt\n{code}")
    except (ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return 0
