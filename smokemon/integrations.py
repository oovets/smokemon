"""Hub-only notification settings. The read API never fetches credentials."""

from __future__ import annotations

import json
import os
import re
import secrets
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from . import config, notify, routing
from .routing import Invalid

KINDS = ("slack", "teams", "discord", "ntfy", "telegram", "email", "generic", "pagerduty")


def install(conn):
    migrate = not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alert_delivery'").fetchone()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS integrations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            kind TEXT NOT NULL, host TEXT NOT NULL, ref TEXT NOT NULL, enabled INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS alert_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            settings TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS alert_delivery (
            key TEXT, target INTEGER, sent REAL, pending TEXT, failures INTEGER NOT NULL DEFAULT 0,
            retry_at REAL, rules TEXT NOT NULL, PRIMARY KEY(key,target)) WITHOUT ROWID;
        CREATE TRIGGER IF NOT EXISTS alert_cleanup AFTER DELETE ON alert_state BEGIN
            DELETE FROM alert_delivery WHERE key=OLD.key;
        END;
        CREATE TABLE IF NOT EXISTS alert_history (
            id INTEGER PRIMARY KEY, ts REAL, target INTEGER, name TEXT, kind TEXT, event TEXT,
            summary TEXT, count INTEGER, error TEXT);
        CREATE TABLE IF NOT EXISTS alert_success (target INTEGER PRIMARY KEY, ts REAL);
    """)
    if migrate:
        # Keep the pre-upgrade cooldown and outstanding recoveries of the environment route.
        with conn:
            conn.execute("INSERT INTO alert_delivery(key,target,sent,rules) "
                         "SELECT key,0,notified_ts,'[0]' FROM alert_state WHERE notified_ts IS NOT NULL")


def environment():
    if not config.NOTIFY_URL:
        return None
    return dict(id=0, name="Environment", kind=config.NOTIFY_KIND or notify.detect_kind(config.NOTIFY_URL),
                host=urlsplit(config.NOTIFY_URL).hostname, enabled=True)


def directory(conn):
    """IDs and public attributes only. ID 0 is the independent, pre-existing environment route."""
    targets = {i: dict(id=i, name=name, kind=kind, host=host, enabled=bool(enabled))
               for i, name, kind, host, enabled in conn.execute(
                   "SELECT id,name,kind,host,enabled FROM integrations ORDER BY name")}
    legacy = environment()
    if legacy:
        targets[0] = legacy
    return targets


def rules(conn):
    return [dict(id=i, **json.loads(settings)) for i, settings in
            conn.execute("SELECT id,settings FROM alert_rules ORDER BY name")]


def view(conn):
    from . import detect
    targets = directory(conn)
    successes = dict(conn.execute("SELECT target,ts FROM alert_success"))
    for i, t in targets.items():
        t["last_success"] = successes.get(i)
        row = conn.execute("SELECT ts,error FROM alert_history WHERE target=? ORDER BY id DESC LIMIT 1", (i,)).fetchone()
        t["last_attempt"], t["error"] = row or (None, "")
    fields = "ts,target,name,kind,event,summary,count,error"
    history = [dict(zip(fields.split(","), row)) for row in
               conn.execute(f"SELECT {fields} FROM alert_history ORDER BY id DESC LIMIT 100")]
    # Suggest actual measured targets without scanning the full incident log on each refresh.
    # Custom patterns remain available for checks that have never raised an incident.
    observed = {}
    for kind, entity in conn.execute("SELECT signal,entity FROM incidents ORDER BY id DESC LIMIT 512"):
        if isinstance(kind, str) and 0 < len(kind) <= 120 and kind.isprintable():
            choices = observed.setdefault(kind, set())
            if isinstance(entity, str) and 0 < len(entity) <= 120 and entity.isprintable():
                choices.add(entity)
    return dict(integrations=list(targets.values()), rules=rules(conn), history=history,
                observed={kind: sorted(choices) for kind, choices in observed.items()},
                kinds=KINDS, signals=["contact", "coverage", *sorted(detect.SIGNAL_KINDS), "app.*"],
                email_ready=bool(config.SMTP_HOST and config.SMTP_FROM))


def record(conn, target, event, summary, count, error, now):
    """Keep bounded metadata. Never store the payload, URL, exception text or remote response."""
    conn.execute("INSERT INTO alert_history(ts,target,name,kind,event,summary,count,error) VALUES(?,?,?,?,?,?,?,?)",
                 (now, target["id"], target["name"], target["kind"], event, summary[:160], count, error))
    conn.execute("DELETE FROM alert_history WHERE id <= (SELECT max(id)-1000 FROM alert_history)")
    if not error:
        # A test or delivery can finish after this endpoint has been rotated or deleted.
        if target.get("ref") and not conn.execute("SELECT 1 FROM integrations WHERE id=? AND ref=?",
                                                 (target["id"], target["ref"])).fetchone():
            return
        conn.execute("INSERT OR REPLACE INTO alert_success(target,ts) VALUES(?,?)", (target["id"], now))


def _secret_path(conn, ref):
    # The hub DB is also used by local read-only CLI users. Keep credentials outside it.
    if not re.fullmatch("[a-f0-9]{32}", ref):
        raise Invalid("Invalid credential reference.")
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        raise Invalid("Saving credentials requires a persistent hub database.")
    folder = Path(path + ".secrets")
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077 or folder.stat().st_uid != os.geteuid():
        raise Invalid("The hub credentials directory must be private and owned by the hub user.")
    return folder / ref


def destination(conn, target):
    if target["id"] == 0:
        return dict(target, url=config.NOTIFY_URL)
    row = conn.execute("SELECT ref FROM integrations WHERE id=?", (target["id"],)).fetchone()
    if not row:
        raise Invalid("Integration no longer exists.")
    return dict(target, ref=row[0], **json.loads(_secret_path(conn, row[0]).read_text("utf-8")))


def _credentials(kind, data):
    if kind == "telegram":
        token = routing.string(data.get("token"), 160, True)
        chat = routing.string(data.get("chat"), 100, True)
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+|@[a-zA-Z0-9_]+", chat):
            raise Invalid("Enter a Telegram bot token and numeric chat ID or @channel.")
        return "api.telegram.org", dict(url=f"https://api.telegram.org/bot{token}/sendMessage", chat=chat)
    if kind == "pagerduty":
        key = routing.string(data.get("token"), 32, True)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32}", key):
            raise Invalid("Enter a 32-character Events API integration key.")
        return "events.pagerduty.com", dict(url="https://events.pagerduty.com/v2/enqueue", routing_key=key)
    if kind == "email":
        address = routing.string(data.get("address"), 254, True)
        if not re.fullmatch(r"[a-zA-Z0-9_.+%-]+@[a-zA-Z0-9.-]+", address):
            raise Invalid("Enter one email address.")
        return "SMTP", dict(address=address)
    url = routing.string(data.get("url"), 4096, True)
    try:
        parts = urlsplit(url)
        if (not parts.hostname or parts.username is not None or parts.fragment or not url.isascii()
                or " " in url or "\\" in url or parts.port == 0 or "%" in parts.hostname):
            raise ValueError
        allowed = f"{parts.scheme}://{parts.netloc}".lower() in config.NOTIFY_PRIVATE_ORIGINS
        if parts.scheme != "https" and not (parts.scheme == "http" and allowed and kind in ("ntfy", "generic")):
            raise ValueError
    except ValueError:
        raise Invalid("Use an HTTPS webhook URL without a username, password or fragment.") from None
    if kind == "slack" and (parts.hostname not in ("hooks.slack.com", "hooks.slack-gov.com")
                            or not parts.path.startswith("/services/")):
        raise Invalid("Use the incoming webhook URL from Slack.")
    return parts.hostname, dict(url=url)


def _id(data):
    return routing.integer(data.get("id"), 1, 2**63 - 1)


def change_target(conn, data):
    action = data.get("action")
    i = _id(data) if "id" in data or action != "save" else None
    targets = directory(conn)
    if i and i not in targets:
        raise Invalid("Unknown integration.")
    old = conn.execute("SELECT ref FROM integrations WHERE id=?", (i,)).fetchone()
    if action == "enabled":
        with conn:
            conn.execute("UPDATE integrations SET enabled=? WHERE id=?", (routing.boolean(data.get("enabled")), i))
        return i
    if action == "delete":
        if any(i in rule["targets"] for rule in rules(conn)):
            raise Invalid("Remove this integration from its alert rules first.")
        with conn:
            conn.execute("DELETE FROM integrations WHERE id=?", (i,))
            conn.execute("DELETE FROM alert_delivery WHERE target=?", (i,))
            conn.execute("DELETE FROM alert_success WHERE target=?", (i,))
        with suppress(OSError, Invalid):
            _secret_path(conn, old[0]).unlink()
        return i
    if action != "save":
        raise Invalid("Unknown integration action.")
    if not i and len(targets.keys() - {0}) >= 64:
        raise Invalid("This hub supports up to 64 integrations.")
    name = routing.string(data.get("name"), 80, True)
    if name.lower() == "environment" or any(t["name"].lower() == name.lower() and j != i for j, t in targets.items()):
        raise Invalid("Choose a unique integration name.")
    kind = data.get("kind")
    if kind not in KINDS or (i and kind != targets[i]["kind"]):
        raise Invalid("Choose a valid integration type. Existing types cannot be changed.")
    enabled = routing.boolean(data.get("enabled", True))
    replace = not i or any(data.get(k) for k in ("url", "token", "chat", "address"))
    if replace:
        host, credentials = _credentials(kind, data)
        ref = secrets.token_hex(16)
        path = _secret_path(conn, ref)
    else:
        host, ref = targets[i]["host"], old[0]
    if replace:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        if replace:
            with os.fdopen(fd, "w") as f:
                json.dump(credentials, f)
                f.flush()
                os.fsync(f.fileno())
        with conn:
            if i:
                conn.execute("UPDATE integrations SET name=?,host=?,ref=?,enabled=? WHERE id=?",
                             (name, host, ref, enabled, i))
                if replace:
                    conn.execute("DELETE FROM alert_delivery WHERE target=?", (i,))
                    conn.execute("DELETE FROM alert_success WHERE target=?", (i,))
            else:
                i = conn.execute("INSERT INTO integrations(name,kind,host,ref,enabled) VALUES(?,?,?,?,?)",
                                 (name, kind, host, ref, enabled)).lastrowid
    except Exception:
        if replace:
            with suppress(OSError):
                path.unlink()
        raise
    if old and replace:
        with suppress(OSError):
            _secret_path(conn, old[0]).unlink()
    return i


def change_rule(conn, data):
    action = data.get("action")
    i = _id(data) if "id" in data or action != "save" else None
    entries = {r["id"]: r for r in rules(conn)}
    if i and i not in entries:
        raise Invalid("Unknown alert rule.")
    if action == "delete":
        with conn:
            conn.execute("DELETE FROM alert_rules WHERE id=?", (i,))
        return i
    if action == "enabled":
        data = dict(entries[i], enabled=routing.boolean(data.get("enabled")))
    elif action != "save":
        raise Invalid("Unknown rule action.")
    elif not i and len(entries) >= 128:
        raise Invalid("This hub supports up to 128 rules.")
    rule = routing.validate({k: v for k, v in data.items() if k not in ("id", "action")}, directory(conn))
    name = rule["name"]
    if any(r["name"].lower() == name.lower() and j != i for j, r in entries.items()):
        raise Invalid("Choose a unique rule name.")
    with conn:
        if i:
            conn.execute("UPDATE alert_rules SET name=?,settings=? WHERE id=?", (name, json.dumps(rule), i))
        else:
            i = conn.execute("INSERT INTO alert_rules(name,settings) VALUES(?,?)", (name, json.dumps(rule))).lastrowid
    return i
