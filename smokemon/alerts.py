"""Hub-side incident-alert delivery (delivery-only).

The hub tracks active sources here. delivery.py selects destinations and queues notifications.
Detection stays on the nodes. A lost observation never means that a fault recovered.
"""

import fnmatch
import time
from urllib.parse import quote

from . import analyze, config, hubapi, query, triage


def _key(a: dict) -> str:
    """Stable identity for an alert across passes: the incident uid.

    uid is the right key precisely because it is stable for the life of one occurrence and
    changes when a genuinely new occurrence begins -- which is what ALERT_RENOTIFY_S needs to
    measure against. Keying on node/kind/label instead would re-litigate hub-side the debounce
    and hysteresis the node already applied: a signal flapping across its threshold would reuse
    one key and read as a single long alert, and a real second occurrence would be silently
    suppressed by the previous one's cooldown."""
    return a["key"]


def _muted(key: str) -> bool:
    return any(fnmatch.fnmatch(key, pat) for pat in config.ALERT_MUTE)


def evaluate(conn, now: float | None = None, *, include_health=False, min_severity=None) -> dict[str, dict]:
    """uid -> alert for every currently-open incident, severity-gated (NOTIFY_MIN_SEVERITY).

    A projection of what the nodes already decided, so they do zero extra work. NB: mute is *not*
    applied here - muting suppresses paging only (see to_page), while every alert is still tracked
    so the dashboard can show its firing-since even when nothing is sent."""
    now = time.time() if now is None else now
    if min_severity is None:
        min_severity = config.NOTIFY_MIN_SEVERITY
    out = {
        _key(a): a
        for a in hubapi.open_incident_alerts(conn, now).values()
        if a["severity"] >= min_severity
    }
    if include_health:
        for node, row in hubapi._snapshot(conn, now).items():
            if row["liveness"] == "live" and row["coverage"] == "ok":
                continue
            lost = row["liveness"] != "live"
            severity = 4 if lost else 3
            if severity < min_severity:
                continue
            key = ("silent:" if lost else "coverage:") + node
            detail = (
                "No recent heartbeat. Check reachability and power."
                if lost
                else f"Missing checks: {', '.join(row['faults']) or 'signal registry'}. Run smoke doctor."
            )
            out[key] = {
                "key": key,
                "node": node,
                "site": row["site"],
                "kind": "contact" if lost else "coverage",
                "faults": row["faults"] if not lost else [],
                "label": row["site"] or "-",
                "severity": severity,
                "detail": detail,
                "since": (row["heartbeat"]["ts"] + hubapi.STALE_AFTER *
                          (row["heartbeat"].get("interval_s") or config.HEARTBEAT_INTERVAL))
                         if lost and row["heartbeat"] else now,
                "suppressed": bool(row["maintenance_until"]),
            }
    return out


def to_page(alerts: list[dict]) -> list[dict]:
    """Subset of an alert list that should actually be sent to the webhook: only when a notify
    URL is configured, and excluding muted keys. Mute and the missing-URL case suppress *paging*
    only - tracking (alert_state, the dashboard's firing-since) still covers every alert."""
    if not config.NOTIFY_URL:
        return []
    return [a for a in alerts if not _muted(a["key"]) and not a.get("suppressed")]


def load_state(conn, now=None) -> dict[str, dict]:
    """key -> tracked state for alerts currently recorded as firing.

    node/kind/label come back too because the key is now an opaque incident uid: a resolved
    alert has left `current`, so this row is the only place left to learn what it was about."""
    now = time.time() if now is None else now
    snapshot = hubapi._snapshot(conn, now)
    state = {}
    for key, node, kind, label, sev, detail, first, notified, recovered, final, changed, opened in conn.execute(
        "SELECT a.key,a.node,a.kind,a.label,a.severity,a.detail,a.first_ts,a.notified_ts,a.recovered_ts,c.state,c.last_ts,c.opened_ts "
        "FROM alert_state a LEFT JOIN smoke_current c ON a.key=c.uid AND a.node=c.node"
    ):
        row = snapshot.get(node, {})
        if key.startswith("silent:"):
            closed = row.get("liveness") == "live"
        elif key.startswith("coverage:"):
            closed = row.get("coverage") == "ok"
        else:
            closed = final == "closed" and changed <= now
        since = opened if opened is not None else first
        worst = threshold = None
        if closed and kind in ("contact", "coverage"):
            # A reconnect can upload hours of buffered heartbeats. Their sample
            # times say nothing about when the hub confirmed recovery.
            changed = recovered if recovered is not None else now
        elif closed and notified is not None:
            # A close may carry the clear threshold or omit the peak. Reuse the
            # incident reducer to recover the firing threshold and final peak.
            rows = query.load_incidents(conn, 0, now, node=node, uid=key)
            if rows:
                since = rows[0]["opened_ts"]
                worst, threshold = rows[0]["worst_value"], rows[0]["threshold"]
        state[key] = dict(
            node=node,
            kind=kind,
            label=(row.get("site") or "-") if kind in ("contact", "coverage") and row else label,
            severity=sev,
            detail=detail,
            first_ts=first,
            recovered_ts=recovered,
            notified_ts=notified,
            confirmed_closed=closed,
            since=since,
            duration_s=max(0, changed - since) if closed and changed is not None else None,
            worst_value=worst,
            threshold=threshold,
            site=row.get("site", ""),
            retired=(final == "expired" and changed <= now) or (final is None and kind not in ("coverage", "contact")),
            suppressed=bool(row.get("maintenance_until") or notified is None or triage.acknowledged(conn, key)),
        )
    return state


def plan(current: dict[str, dict], state: dict[str, dict], now: float) -> tuple[list[dict], list[dict]]:
    """Pure decision step. Returns (firing_to_page, resolved):
    firing_to_page - brand-new alerts, or still-firing ones past the re-notify cooldown
                     (notified_ts None means an earlier send failed -> retry now)
    resolved       - a confirmed recovery. Lost coverage leaves the alert pending."""
    firing = []
    for k, a in current.items():
        prev = state.get(k)
        if prev is None or prev["notified_ts"] is None or now - prev["notified_ts"] >= config.ALERT_RENOTIFY_S:
            firing.append(a)
    resolved = [{"key": k, **state[k]} for k in state if k not in current and state[k].get("confirmed_closed", False)]
    return firing, resolved


def firing_groups(firing):
    # Keep delivery state per source UID. Group only what gets sent, after mute/ack.
    candidates = [
        dict(
            a,
            uid=a["key"],
            signal=a["kind"],
            entity=a.get("label", ""),
            state="ongoing",
            opened_ts=a.get("opened_ts", 0),
        )
        for a in firing
        if "opened_ts" in a
    ]
    groups = analyze.problems(candidates)
    singles = [a for a in firing if "opened_ts" not in a]
    contacts = {}
    for a in singles:
        if a["kind"] == "contact" and a.get("site"):
            contacts.setdefault(a["site"], []).append(a)
        else:
            groups.append(dict(root=a, members=[a], nodes=[a["node"]]))
    for members in contacts.values():
        groups.append(dict(root=members[0], members=members, nodes=sorted(a["node"] for a in members)))
    return groups


def _link(a):
    if not config.PUBLIC_URL:
        return ""
    if a["kind"] in ("contact", "coverage"):
        return f"{config.PUBLIC_URL}/#node={quote(a['node'], safe='')}"
    return f"{config.PUBLIC_URL}/#incident={quote(a['key'], safe='')}"


def _firing_line(group):
    a = group["root"]
    nodes = group["nodes"]
    who = ", ".join(nodes[:25])
    if len(nodes) > 25:
        who += f" and {len(nodes) - 25} more"
    if a.get("site"):
        who = f"{a['site']} · {who}"
    count = len(group["members"])
    if count > 1:
        who += f" ({count} related signals)"
    line = f"[FIRING s{a['severity']}] {who} · {a['detail']}"
    url = _link(a) or (a["key"] if "opened_ts" in a else "")
    return line + (f" · {url}" if url else "")


def _resolved_line(a):
    line = f"[RESOLVED] {a.get('node', '?')} {a.get('kind', '?')}/{a.get('label', '')}"
    if a.get("duration_s") is not None:
        line += f" after {analyze._dur(a['duration_s'])}"
    url = _link(a)
    return line + (f" · {url}" if url else "")


def render(firing: list[dict], resolved: list[dict]) -> tuple[str | None, str | None]:
    """Summarise the pass after routing, grouping only sources visible to this destination."""
    groups = firing_groups(firing)
    lines = [_firing_line(g) for g in groups]
    if config.ALERT_NOTIFY_RESOLVED:
        lines.extend(_resolved_line(a) for a in sorted(resolved, key=lambda a: a["key"]))
    if not lines:
        return None, None
    if firing:
        worst = max(firing, key=lambda a: a["severity"])
        severity = ("", "Info", "Warning", "Error", "Critical")[worst["severity"]]
        what = {"contact": "Lost contact", "coverage": "Missing checks"}.get(worst["kind"], worst["kind"])
        if worst.get("path_issue") in analyze.PATH_FINDINGS:
            what = analyze.PATH_FINDINGS[worst["path_issue"]][0]
        where = worst.get("site") or worst["node"]
        title = f"{severity} · {where} · {what}"
        if len(groups) > 1:
            title += f" (+{len(groups) - 1} more)"
    else:
        title = f"smokemon: {len(resolved)} alert(s) resolved"
    return title, "\n".join(lines)


def persist(conn, current: dict[str, dict], resolved: list[dict], notified_keys: set, now: float, *, commit=True) -> None:
    """Upsert firing keys, stamp notified_ts on the ones we just paged, drop resolved keys.
    The caller holds the hub write lock; this does no network I/O."""
    for k, a in current.items():
        row = conn.execute("SELECT notified_ts FROM alert_state WHERE key=?", (k,)).fetchone()
        notified = now if k in notified_keys else (row[0] if row else None)
        # Contact can already have been stale for some time at the first pass.
        first = a.get("since", now) if a["kind"] == "contact" else now
        if row is None:
            conn.execute(
                "INSERT INTO alert_state "
                "(key, node, kind, label, severity, detail, first_ts, notified_ts) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (k, a["node"], a["kind"], a.get("label", ""), a["severity"], a["detail"], first, notified),
            )
        else:
            # A changing elapsed duration is rendered from fresh observations.
            # Avoid generating WAL every minute for an unchanged long outage.
            conn.execute(
                "UPDATE alert_state SET severity=?, detail=?, notified_ts=?, "
                "first_ts=CASE WHEN recovered_ts IS NULL THEN first_ts ELSE ? END, recovered_ts=NULL "
                "WHERE key=? AND (severity IS NOT ? OR notified_ts IS NOT ? OR recovered_ts IS NOT NULL)",
                (a["severity"], a["detail"], notified, first, k, a["severity"], notified),
            )
    for a in resolved:
        conn.execute("DELETE FROM alert_state WHERE key=?", (a["key"],))
    if commit:
        conn.commit()
