"""Hub-created operator credentials. Only the digest of a random token reaches disk."""

import hashlib
import hmac
import secrets

from . import config


class Conflict(Exception):
    """Another administrator has already changed operator access."""


class Denied(Exception):
    """An operator action was attempted without an active, matching credential."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _current(conn):
    return conn.execute("SELECT digest,revision FROM operator_access WHERE id=1").fetchone() or (None, 0)


def status(conn, device, direct=False):
    """Return only the capabilities for this request, outside shared dashboard caches."""
    digest, revision = _current(conn) if config.OPERATOR_ADMINS and not config.OPERATOR_TOKEN else (None, 0)
    manage = device and not config.OPERATOR_TOKEN
    active = bool(config.OPERATOR_TOKEN or digest)
    result = dict(can_operate=active or direct, operator_token_active=active,
                  operator_device=device, operator_direct=direct, can_manage_operator=manage)
    if manage:
        result["operator_revision"] = revision
    return result


def authorize(conn, headers):
    """Keep environment credentials authoritative and preserve the existing bearer API."""
    if config.OPERATOR_TOKEN:
        expected = hashlib.sha256(config.OPERATOR_TOKEN.encode()).digest()
    else:
        expected = _current(conn)[0] if config.OPERATOR_ADMINS else None
    if not expected:
        raise Denied(403, "Operator actions are disabled.")
    auth = headers.get_all("Authorization", [])
    if (len(auth) != 1 or not auth[0].startswith("Bearer ")
            or not hmac.compare_digest(hashlib.sha256(auth[0][7:].encode()).digest(), expected)):
        raise Denied(401, "Operator token rejected.")


def change(conn, payload):
    """An explicitly trusted device can recover a lost token, never retrieve an old one."""
    if config.OPERATOR_TOKEN or not config.OPERATOR_ADMINS:
        raise PermissionError
    if (not isinstance(payload, dict) or payload.keys() != {"action", "revision"}
            or payload["action"] not in ("create", "replace", "disable")
            or type(payload["revision"]) is not int or payload["revision"] < 0):
        raise ValueError
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        digest, revision = _current(conn)
        if revision != payload["revision"] or (payload["action"] == "create") != (digest is None):
            raise Conflict
        token = None if payload["action"] == "disable" else "smo1_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).digest() if token else None
        conn.execute("INSERT OR REPLACE INTO operator_access(id,digest,revision) VALUES(1,?,?)",
                     (digest, revision + 1))
    return token
