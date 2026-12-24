"""Hub read API: incidents, fleet liveness, evidence, and hub self-health.

Incident-first. The hub stores a transition log, not a time series, so nearly every view here
is a reduction over `incidents` joined to its evidence by `uid`. Trends are built only from sparse heartbeat summaries.

Two rules run through the whole module:

  * The absence of a close transition is NEVER read as "still broken". An open incident on a
    node whose heartbeat has gone stale means we do not know -- the node may have died mid
    incident and will never send its close. Those report as `unknown`, not `ongoing`.
  * Evidence is joined loosely. A sample or log excerpt whose parent incident has not arrived
    yet is held, not discarded: ship order is a latency optimisation, and correctness comes
    from uid being a content key rather than a foreign key.

Split out from hub.py so it can be unit-tested without a socket.
"""

from __future__ import annotations

import html
import re
import time
from functools import cache

from . import analyze, apissues, config, current, evidence, query, sites, triage

# Heartbeat multiples rather than absolute seconds: the node carries its own interval in the
# row, so a node deliberately running a slower heartbeat is not declared dead by a hub-side
# constant it has never heard of.
STALE_AFTER = 3.0
DEAD_AFTER = 12.0

_rank = analyze.severity_rank


def _rows(conn, sql, params=()):
    try:
        return conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001 -- table absent on a partially-built hub
        return []


def nodes(conn) -> list[str]:
    """Every node the hub has heard from. Incidents and events count too, not just heartbeats:
    a node that has only ever sent incidents is one whose heartbeat is broken, and hiding it
    would hide exactly the failure worth seeing."""
    if current.available(conn):
        return [r[0] for r in conn.execute("SELECT node FROM smoke_nodes ORDER BY node")]
    seen: set[str] = set()
    for table in ("heartbeats", "incidents", "ext_events"):
        seen |= {r[0] for r in _rows(conn, f"SELECT DISTINCT node FROM {table}") if r[0]}
    return sorted(seen)


# ---------- fleet liveness ----------

def _liveness(age_s: float | None, interval_s: float | None) -> str:
    if age_s is None:
        return "unknown"
    iv = interval_s or config.HEARTBEAT_INTERVAL
    if age_s > iv * DEAD_AFTER:
        return "dead"
    if age_s > iv * STALE_AFTER:
        return "stale"
    return "live"


def _selected(conn, since, now, node=None, scope="all", limit=None, min_severity=1, offset=0, *, summary=False):
    def terminal(i):
        return i["transitions"][-1]["transition"] in ("close", "expired")

    def relevant(i):
        if _rank(i["severity"]) < min_severity:
            return False
        if terminal(i):
            return scope != "active" and i["ended_ts"] >= since
        return scope != "history"

    def order(i):
        closed = terminal(i)
        stamp = i["ended_ts"] if closed else i["opened_ts"]
        return closed, -stamp, i["node"], i["uid"]

    if current.available(conn):
        # A historical CLI snapshot may predate a later close. One skewed
        # clock must never turn every live dashboard poll into a full replay.
        # Seek just the UIDs with a future final transition and reduce those
        # through 'now'. The regular projection excludes that disjoint set.
        # last_id points at exactly one row per (node,uid). DISTINCT would invite
        # a full scan of the UID index instead of a seek on the timestamp.
        future_sql = """SELECT i.node,i.uid FROM incidents i CROSS JOIN smoke_current c
            WHERE i.ts>? AND c.node=i.node AND c.uid=i.uid AND c.last_id=i.id"""
        params = [now]
        if node:
            future_sql += " AND i.node=?"
            params.append(node)
        future = conn.execute(future_sql + " LIMIT 1", params).fetchone()
        take = limit + offset if future and limit is not None else limit
        selected = current.selection(since, now, node, scope, take, min_severity, 0 if future else offset)
        rows = query.load_incidents(conn, 0, now, picked=selected, summary=summary)
        if future:
            previous = query.load_incidents(conn, 0, now, picked=(future_sql, params))
            rows.extend(i for i in previous if relevant(i))
        else:
            offset = 0
    else:
        # CLI on an older database without the live projection.
        rows = [i for i in query.load_incidents(conn, 0, now, node) if relevant(i)]
    rows.sort(key=order)
    return rows[offset : offset + limit if limit is not None else None]


def _snapshot(conn, now, replay=False):
    """Fetch one recent observation per node without a pass through its history.

    With `replay`, `now` is a moment in the past and only nodes that had sent something by
    then are included: the registry holds today's nodes, and one that joined later would
    otherwise read as an unknown gap at a time it did not exist yet."""
    hbs = {}
    if current.available(conn):
        cols = query._heartbeat_cols(conn)
        values = ",".join("h." + col for col in cols)
        for row in conn.execute(
            f"SELECT n.node,{values} FROM smoke_nodes n LEFT JOIN heartbeats h ON h.id=("
            "SELECT id FROM heartbeats WHERE node=n.node AND ts<=? ORDER BY ts DESC,id DESC LIMIT 1)",
            (now,),
        ):
            hbs[row[0]] = dict(zip(cols, row[1:])) if row[1] else None
    else:
        hbs = {n: query.latest_heartbeat(conn, n, now) for n in nodes(conn)}
    if replay:
        hbs = {node: hb for node, hb in hbs.items() if hb or _seen_by(conn, node, now)}
    assignments = sites.assignments(conn, now if replay else None)
    windows = triage.maintenance(conn, now)
    out = {}
    for node, hb in hbs.items():
        age = now - hb["ts"] if hb else None
        live = _liveness(age, (hb or {}).get("interval_s"))
        h = hb or {}
        drops = h.get("signal_drops_interval")
        if drops is None:
            drops = h.get("signal_drops") or 0
        faults = [p for p in (h.get("probe_faults") or "").split(",") if p]
        incomplete = bool(drops or faults or h.get("signals") == 0)
        reported = h.get("site") or ""
        override, revision = assignments.get(node, (None, 0))
        out[node] = {
            "node": node,
            "site": reported if override is None else override,
            "reported_site": reported,
            "site_override": override,
            "site_revision": revision,
            "liveness": live,
            "state": live if live != "live" else ("incomplete" if incomplete else "ok"),
            "age_s": round(age, 1) if hb else None,
            "heartbeat": hb,
            "open_incidents": 0,
            "unknown_incidents": 0,
            "worst_severity": 0,
            "open_trustworthy": live == "live" and not incomplete,
            "coverage": "unknown" if live != "live" else ("incomplete" if incomplete else "ok"),
            "dropped": drops,
            "faults": faults,
            "maintenance_until": windows.get(node),
        }
    return out


def _decorate(inc, snapshot):
    n = snapshot.get(inc["node"], {})
    last = inc["transitions"][-1]["transition"]
    hb = n.get("heartbeat") or {}
    if last not in ("expired", "close") and hb.get("generation", inc["generation"]) != inc["generation"]:
        inc["state"] = "unknown"
        inc["unknown_reason"] = "different installation"
    elif last in ("stale", "expired"):
        inc["state"] = "unknown"
        inc["unknown_reason"] = "probe silent" if last == "stale" else "rule expired"
    elif inc["state"] == "ongoing" and n.get("liveness") != "live":
        inc["state"] = "unknown"
        inc["unknown_reason"] = "node silent"
    inc["site"] = n.get("site", "")
    inc["severity_rank"] = _rank(inc["severity"])
    inc["unit"] = analyze.unit(inc["signal"], inc["entity"])
    inc["maintenance_until"] = n.get("maintenance_until")
    return inc


def _seen_by(conn, node, now):
    """Whether `node` had sent an incident transition or an event at or before `now`."""
    return any(conn.execute(f"SELECT 1 FROM {table} WHERE node=? AND ts<=? LIMIT 1", (node, now)).fetchone()
               for table in ("incidents", "ext_events"))


def _network_findings(conn, rows, snapshot, now):
    """Use indexed context batches. One path verdict serves the UI and notification routes."""
    candidates = [i for i in rows if i["signal"].startswith(("ping.loss", "wifi.")) and i["state"] != "unknown"]
    if not candidates:
        return
    apissues.annotate(conn, candidates, now)
    contexts = {(i["node"], i["uid"]): [] for i in candidates if i["signal"].startswith("ping.loss")}
    uids = [uid for _, uid in contexts]
    for pos in range(0, len(uids), 400):
        batch = uids[pos:pos + 400]
        marks = ",".join("?" for _ in batch)
        for node, uid, ts, signal, entity, value in conn.execute(
                f"SELECT node,uid,ts,signal,entity,value FROM incident_samples WHERE uid IN ({marks}) "
                "AND phase='context' AND ts<=?", [*batch, now]):
            if (node, uid) in contexts:
                contexts[node, uid].append(dict(ts=ts, signal=signal, entity=entity, value=value))
    for inc in candidates:
        if inc.get("ap_issue"):
            inc["ap_since"] = next((t["ts"] for t in reversed(inc["transitions"]) if t["transition"] == "reopen"),
                                   inc["opened_ts"])
        ctx = contexts.get((inc["node"], inc["uid"]), ())
        issue = analyze.path_issue(inc, ctx)
        if not issue and inc["signal"].startswith("ping.loss") and inc["state"] == "ongoing":
            # Only the initial opening carries context. A reopened incident
            # can still show current joint loss on a fresh matching path.
            h = snapshot.get(inc["node"], {}).get("heartbeat") or {}
            last = inc["transitions"][-1]
            if (last["ts"] <= h.get("ts", 0) <= now and now - h["ts"] <= (h.get("interval_s") or 300) + 60
                    and inc.get("ping_iface") and inc["ping_iface"] == h.get("ping_iface")
                    and inc.get("ping_gateway") and inc["ping_gateway"] == h.get("ping_gateway")
                    and h.get("ping_gateway_icmp") == "responsive"
                    and (h.get("ping_gateway_loss_pct") or 0) >= 5 and (h.get("ping_loss_pct") or 0) >= 5):
                issue = "local"
        if issue:
            inc["path_issue"] = issue
            inc["path_label"] = analyze.PATH_FINDINGS[issue][0]


def fleet(conn, now: float | None = None, replay: bool = False) -> list[dict]:
    now = time.time() if now is None else now
    snapshot = _snapshot(conn, now, replay)
    active = _selected(conn, 0, now, scope="active", summary=True)
    return _fleet(snapshot, active)


def _fleet(snapshot, active):
    """Decorate once for both the fleet counters and the grouped overview."""
    for inc in active:
        _decorate(inc, snapshot)
        row = snapshot.get(inc["node"])
        if not row:
            continue
        if inc["state"] == "unknown":
            row["unknown_incidents"] += 1
            if row["liveness"] == "live":
                row["open_trustworthy"] = False
            if row["state"] == "ok":
                row["state"] = "incomplete"
            if inc["unknown_reason"] != "node silent":
                continue
        row["open_incidents"] += 1
        row["worst_severity"] = max(row["worst_severity"], inc["severity_rank"])
        if row["liveness"] == "live":
            row["state"] = "critical" if row["worst_severity"] >= 4 else "degraded"
    order = {"dead": 0, "unknown": 1, "critical": 2, "degraded": 3, "stale": 4, "incomplete": 5, "ok": 6}
    return sorted(snapshot.values(), key=lambda r: (order[r["state"]], -r["open_incidents"], r["node"]))


def _enrich(conn, rows, snapshot, now, replay):
    _network_findings(conn, rows, snapshot, now)
    has_notes = triage.enabled(conn)
    for inc in rows:
        # In a replay, only acknowledgements made by then count.
        inc["acknowledged"] = has_notes and triage.acknowledged(conn, inc["uid"], until=now if replay else None)


def replay_marks(conn, now=None):
    """Same first page as the 24-hour feed. The slider only needs four fields."""
    now = time.time() if now is None else now
    since = now - 86400
    rows = _selected(conn, since, now, limit=201, summary=True)
    return {"incidents": [dict(node=i["node"], signal=i["signal"], opened_ts=i["opened_ts"],
                               severity_rank=_rank(i["severity"])) for i in rows[:200]]}


def incidents_feed(
    conn,
    hours: float = 24.0,
    node: str | None = None,
    min_severity: int = 1,
    limit: int = 200,
    now: float | None = None,
    scope: str = "all",
    offset: int = 0,
    replay: bool = False,
) -> dict:
    """Open and uncertain faults always survive the history cutoff and come first."""
    now = time.time() if now is None else now
    since = now - hours * 3600
    snapshot = _snapshot(conn, now, replay)
    rows = _selected(conn, since, now, node, scope, limit + 1, min_severity, offset)
    out = [_decorate(i, snapshot) for i in rows[:limit]]
    _enrich(conn, out, snapshot, now, replay)
    counts = {"total": len(out), "ongoing": 0, "unknown": 0, "closed": 0}
    for inc in out:
        counts[inc["state"]] += 1
    return {
        "since": since,
        "until": now,
        "incidents": out,
        "counts": counts,
        "truncated": len(rows) > limit,
        "offset": offset,
    }


def overview(conn, now=None, replay=False):
    """One actionable item per related disturbance, with all source IDs retained.

    `replay` marks `now` as a moment in the past (the dashboard's time travel): nodes, evidence
    and acknowledgements that arrived later are left out, so the view is what the hub had then."""
    now = time.time() if now is None else now
    snapshot = _snapshot(conn, now, replay)
    active = _selected(conn, 0, now, scope="active", summary=True)
    fleet_rows = _fleet(snapshot, active)
    # Counts include the entire fleet even when the problem list is truncated.
    items = active[:2000]
    _enrich(conn, items, snapshot, now, replay)
    groups = []
    for group in analyze.problems(items):
        root = group["root"]
        members = group["members"]
        samples = query.load_incident_samples(conn, root["uid"], root["node"])
        if replay:
            samples = [s for s in samples if s["ts"] <= now]
        context = [s for s in samples if s["phase"] == "context"]
        finding, step = analyze.diagnosis(root, context)
        if len(group["nodes"]) > 1 and root["state"] == "ongoing" and not root.get("path_issue"):
            finding = "Multiple nodes affected at this site"
            step = "Compare shared targets and check the site uplink before servicing individual nodes."
        groups.append(
            {
                "uid": root["uid"],
                "site": root["site"],
                "nodes": group["nodes"],
                "start": group["start"],
                "last_ts": max([root["transitions"][-1]["ts"], *(s["ts"] for s in samples)]),
                "unit": root["unit"],
                "worst_value": root["worst_value"],
                "finding": finding,
                "step": step,
                "path_issue": root.get("path_issue"),
                "ap_issue": root.get("ap_issue"),
                "state": root["state"],
                "severity": root["severity"],
                # Per symptom: enough to show which one started first and how far each went.
                "members": [{k: i.get(k) for k in ("node", "uid", "signal", "entity", "acknowledged", "opened_ts",
                                                   "severity", "state", "worst_value", "unit", "baseline")}
                            for i in members],
            }
        )
    # Bound this summary to a small index tail. Full per-node history is
    # available from Trends without reaggregating it on every overview poll.
    recurring = []
    if current.available(conn):
        recurring = [
            dict(node=n, signal=s, entity=e, count=count, last=t)
            for n, s, e, count, t in conn.execute(
                """
                SELECT r.node, i.signal, i.entity, count(*), max(r.last_ts)
                FROM (SELECT node,last_id,last_ts FROM smoke_current INDEXED BY smoke_history
                      WHERE state IN ('closed','expired') AND last_ts BETWEEN ? AND ?
                      ORDER BY last_ts DESC,node,uid LIMIT 200) r
                CROSS JOIN incidents i WHERE i.id=r.last_id AND i.transition='close'
                GROUP BY r.node,i.signal,i.entity HAVING count(*)>=2
                ORDER BY 4 DESC,5 DESC,r.node,i.signal,i.entity LIMIT 5
            """,
                (now - 7 * 86400, now),
            )
        ]
    return {
        "problems": groups,
        "fleet": fleet_rows,
        "orphan_samples": query.orphan_stats(conn, now)[0],
        "recurring": recurring,
        "truncated": len(active) > len(items),
        "until": now,
    }


def incident_detail(conn, uid: str, now: float | None = None, *, replay=False) -> dict | None:
    """One incident with the window captured around it.

    The samples are the whole point: baseline before the anomaly began, the onset, a decimated
    middle, and the recovery tail -- what an operator needs to judge it, and nothing about the
    hours of normal operation either side."""
    if not uid:
        return None
    now = time.time() if now is None else now
    found = query.load_incidents(conn, 0, now, uid=uid)
    if not found:
        return None
    snapshot = _snapshot(conn, now, replay=replay)
    inc = _decorate(found[0], snapshot)
    if inc["signal"].startswith(("ping.loss", "wifi.")):
        related = [inc]
        if inc.get("site") and inc["state"] != "unknown":
            # Include peers even when opening a single node or a deep link.
            start = inc["opened_ts"] - 120
            end = min(now, (inc["ended_ts"] or now) + 120)
            peers = (_selected(conn, 0, now, scope="active") if inc["state"] == "ongoing"
                     else query.load_incidents(conn, start, end))
            related.extend(_decorate(p, snapshot) for p in peers if p["node"] != inc["node"]
                           and snapshot.get(p["node"], {}).get("site") == inc["site"])
        _network_findings(conn, related, snapshot, now)
    inc["acknowledged"] = triage.acknowledged(conn, uid)
    inc["notes"] = triage.notes(conn, uid)
    samples = query.load_incident_samples(conn, uid, inc["node"])
    if replay:
        samples = [s for s in samples if s["ts"] <= now]
    phases: dict[str, list] = {"pre": [], "during": [], "post": []}
    for s in samples:
        phases.setdefault(s["phase"], []).append(s)
    logs = [
        {"ts": t, "source": s, "path": p, "reason": r, "bytes": b, "dropped": d, "excerpt": x}
        for (t, s, p, r, b, d, x) in _rows(
            conn,
            "SELECT ts,source,path,reason,bytes,dropped,excerpt FROM log_excerpts WHERE uid=? AND node=? AND ts<=? ORDER BY ts",
            (uid, inc["node"], now),
        )
    ]
    context = [p for p in phases.get("context", [])
               if p["signal"] not in ("ping.gateway_filtered", "ping.gateway_changed", "ping.gateway_unverified")]
    snapshots = evidence.detail(conn, inc["node"], uid, now)
    finding, step = analyze.diagnosis(inc, phases.get("context", ()), snapshots)
    events = [
        {"ts": t, "source": source, "event": event, "detail": text}
        for t, source, event, text in _rows(
            conn,
            "SELECT ts,source,event,detail FROM ext_events WHERE node=? AND uid=? AND ts<=? ORDER BY ts DESC LIMIT 50",
            (inc["node"], uid, now),
        )
    ]
    return {
        **inc,
        "samples": [s for s in samples if s["phase"] != "context"],
        "phases": phases,
        "evidence": logs,
        "diagnostics": snapshots,
        "context": context,
        "finding": finding,
        "step": step,
        "events": events,
    }


def incident_density(conn, hours: float = 168.0, now: float | None = None) -> dict:
    """Incidents per node per hour. Replaces the old loss heatmap.

    Empty cells indicate no recorded incident. Use heartbeat trends to check coverage."""
    now = time.time() if now is None else now
    since = now - hours * 3600
    hour0 = int(since // 3600) * 3600
    n = int((now - hour0) // 3600) + 1
    counts: dict[str, list] = {}
    worst: dict[str, list] = {}
    for inc in _selected(conn, since, now):
        row = counts.setdefault(inc["node"], [0] * n)
        wrow = worst.setdefault(inc["node"], [0] * n)
        # An incident occupies every hour it spanned, not only the one it opened in: a six-hour
        # outage rendered as a single cell reads as a blip.
        start = max(inc["opened_ts"], since)
        end = min(inc["ended_ts"] or now, now)
        for b in range(max(0, int((start - hour0) // 3600)),
                       min(n, int((end - hour0) // 3600) + 1)):
            row[b] += 1
            wrow[b] = max(wrow[b], _rank(inc["severity"]))
    return {"hour0": hour0, "buckets": n, "counts": counts, "worst": worst,
            "nodes": sorted(counts)}


def open_incident_alerts(conn, now: float | None = None) -> dict[str, dict]:
    """Currently-open incidents in the shape alerts.py wants, keyed by uid.

    A projection, not a second evaluation: the detector already did debounce, hysteresis,
    cooldown and dedup on the node. uid is also a better alert key than the old
    node/kind/label triple -- it is stable for the life of one occurrence and changes when a
    genuinely new occurrence begins, which is exactly what a re-notify cooldown needs.

    Incidents on nodes we cannot currently hear from are excluded: paging someone about a
    fault we are no longer receiving updates for produces an alert that can never clear."""
    now = time.time() if now is None else now
    snapshot = _snapshot(conn,now)
    out = {}
    active = [_decorate(i, snapshot) for i in _selected(conn, 0, now, scope="active")]
    _network_findings(conn, active, snapshot, now)
    for inc in active:
        if inc["state"] != "ongoing":
            continue
        where = f"{inc['signal']}/{inc['entity']}" if inc["entity"] else inc["signal"]
        detail = f"{where} for {analyze._dur(now - inc['opened_ts'])}"
        if inc["worst_value"] is not None:
            detail += f", worst {inc['worst_value']:g}{inc['unit']}"
        if inc.get("path_label"):
            detail = inc["path_label"] + " · " + detail
        out[inc["uid"]] = {"key": inc["uid"], "node": inc["node"], "kind": inc["signal"],
                           "label": inc["entity"] or "-", "severity": _rank(inc["severity"]),
                           "worst_value": inc["worst_value"], "threshold": inc["threshold"],
                           "detail": detail, "site":inc["site"], "opened_ts":inc["opened_ts"],
                           "suppressed":bool(inc["maintenance_until"] or triage.acknowledged(conn,inc["uid"])),
                           **{key: inc[key] for key in ("path_issue", "ap_issue", "ap_nodes", "ap_since") if key in inc}}
    return out


# ---------- evidence and events ----------

_QUIET_SQL = "('','info','debug','notice','trace')"


def events_log(conn, node=None, severity="elevated", hours: float = 24.0,
               limit: int = 200, now: float | None = None) -> dict:
    """ext_events plus captured log excerpts. Both are already sparse by design."""
    now = time.time() if now is None else now
    since = now - hours * 3600
    nf, npar = query._filt(node)
    # The severity predicate goes in SQL, never as a post-LIMIT filter in Python: filtering
    # after the limit meant that when the fleet was flapping hardest, the newest rows were all
    # recovery noise and the elevated view came back empty -- blank exactly when it mattered.
    sev_sql = ""
    if severity == "elevated":
        sev_sql = f" AND LOWER(COALESCE(severity,'')) NOT IN {_QUIET_SQL}"
    events = [{"ts": t, "node": n, "source": s, "severity": sv, "event": e,
               "detail": d, "rank": _rank(sv)}
              for (t, n, s, sv, e, d) in _rows(
                  conn, "SELECT ts,node,source,severity,event,detail FROM ext_events "
                        "WHERE ts>=?" + nf + sev_sql + " ORDER BY ts DESC LIMIT ?",
                  [since, *npar, limit])]
    excerpts = [{"ts": t, "node": n, "source": s, "path": p, "reason": r,
                 "bytes": b, "dropped": d, "uid": u}
                for (t, n, s, p, r, b, d, u) in _rows(
                    conn, "SELECT ts,node,source,path,reason,bytes,dropped,uid "
                          "FROM log_excerpts WHERE ts>=?" + nf + " ORDER BY ts DESC LIMIT ?",
                    [since, *npar, limit])]
    return {"since": since, "events": events, "excerpts": excerpts}


def inventory(conn, now: float | None = None) -> dict:
    """Current value of every delta-coded device fact, per node."""
    out: dict[str, dict] = {}
    for node, key, value, kind, ts in _rows(
            conn, "SELECT node,key,value,kind,MAX(ts) FROM device_facts "
                  "GROUP BY node,key ORDER BY node,key"):
        out.setdefault(node, {})[key] = {"value": value, "kind": kind, "ts": ts}
    return {"nodes": out}


# ---------- hub self-health ----------

def alerts_view(conn, now: float | None = None) -> dict:
    """What the hub's alert pass is doing, for the dashboard's Alerts tab.

    The destination is reported by kind and host only: the full SMOKEMON_NOTIFY_URL usually
    carries the secret (an ntfy topic, a webhook path), and every dashboard reader can see this.
    Rows are the alerts alert_state currently tracks; `status` says what happened to each:
    sent (notified_ts set), held (maintenance or acknowledged), muted (SMOKEMON_ALERT_MUTE),
    tracked (no destination configured), or unsent (the last send failed and is retried on the
    next pass)."""
    from urllib.parse import urlparse

    from . import alerts, integrations, notify, triage

    now = time.time() if now is None else now
    url = config.NOTIFY_URL
    targets = integrations.directory(conn)
    enabled = {i for i, t in targets.items() if t["enabled"]}
    managed = [r for r in integrations.rules(conn) if r["enabled"] and enabled.intersection(r["targets"])]
    deliveries = {}
    for key, i, sent, pending, failures, retry in conn.execute(
        "SELECT key,target,sent,pending,failures,retry_at FROM alert_delivery ORDER BY key,target"
    ):
        if i in enabled and (sent or pending):
            deliveries.setdefault(key, []).append(dict(name=targets[i]["name"], sent=sent, pending=pending,
                                                        failures=failures, retry_at=retry))
    snapshot = _snapshot(conn, now)
    rows = []
    for key, row in alerts.load_state(conn, now).items():
        node = snapshot.get(row["node"], {})
        held = bool(node.get("maintenance_until")) or triage.acknowledged(conn, key)
        muted = alerts._muted(key)
        receipts = deliveries.get(key, [])
        sent = any(d["sent"] for d in receipts)
        failed = any(d["failures"] for d in receipts)
        status = ("held" if held else "muted" if muted else "partial" if failed and sent else "unsent" if failed
                  else "scheduled" if any(d["pending"] == "scheduled" for d in receipts)
                  else "queued" if any(d["pending"] for d in receipts) else "sent" if sent
                  else "unsent" if url and row["severity"] >= config.NOTIFY_MIN_SEVERITY else "tracked")
        rows.append({"key": key, "node": row["node"], "kind": row["kind"], "label": row["label"],
                     "severity": row["severity"], "detail": row["detail"], "first_ts": row["first_ts"],
                     "notified_ts": row["notified_ts"], "status": status, "deliveries": receipts,
                     "maintenance_until": node.get("maintenance_until")})
    rows.sort(key=lambda r: (-(r["severity"] or 0), r["first_ts"] or 0))
    return {
        "tracking": bool(config.ALERT_TRACK or url or managed),
        "active_rules": len(managed),
        "destination": {"kind": (config.NOTIFY_KIND or notify.detect_kind(url)) if url else None,
                        "host": urlparse(url).hostname if url else None},
        "min_severity": config.NOTIFY_MIN_SEVERITY,
        "renotify_s": config.ALERT_RENOTIFY_S,
        "notify_resolved": config.ALERT_NOTIFY_RESOLVED,
        "eval_interval_s": config.ALERT_EVAL_INTERVAL,
        "mute": list(config.ALERT_MUTE),
        "windows": triage.windows(conn, now),
        "alerts": rows,
        "now": now,
    }


def hub_health(conn, now: float | None = None) -> dict:
    """What the hub knows about its own trustworthiness.

    orphan_samples is a first-class metric rather than a curiosity: samples outrunning their
    parent is normal and transient, but a count that stays high means incidents are being lost
    between the node and here, and every incident view is then quietly incomplete."""
    now = time.time() if now is None else now
    orphans, oldest = query.orphan_stats(conn, now)
    rows = {}
    for t in ("incidents", "incident_samples", "heartbeats", "ext_events", "log_excerpts"):
        got = _rows(conn, f"SELECT COUNT(*) FROM {t}")
        rows[t] = got[0][0] if got else None
    return {"orphan_samples": orphans, "oldest_orphan_s": oldest, "rows": rows, "now": now}


def ship_volume(conn, hours: float = 24.0, now: float | None = None) -> dict:
    """Per-node ingest volume from the hub's own per-POST accounting."""
    now = time.time() if now is None else now
    since = now - hours * 3600
    per = [{"node": n, "posts": p, "wire_bytes": w or 0, "raw_bytes": r or 0, "rows": rw or 0}
           for (n, p, w, r, rw) in _rows(
               conn, "SELECT node, COUNT(*), SUM(wire_bytes), SUM(raw_bytes), SUM(rows) "
                     "FROM ingest_log WHERE ts>=? GROUP BY node "
                     "ORDER BY SUM(wire_bytes) DESC", (since,))]
    total = sum(p["wire_bytes"] for p in per)
    return {"since": since, "hours": hours, "nodes": per, "wire_bytes": total,
            "per_day_bytes": round(total * 24.0 / hours) if hours else 0}


def ingest_rate(events, now: float | None = None, window_s: float = 900.0) -> dict:
    """Recent ingest throughput from the hub's in-memory ring (no table involved)."""
    now = time.time() if now is None else now
    recent = [e for e in events if now - e[0] <= window_s]
    if not recent:
        return {"posts": 0, "wire_bps": 0.0, "rows_per_s": 0.0, "window_s": window_s}
    span = max(1.0, now - recent[0][0])
    return {"posts": len(recent),
            "wire_bps": round(sum(e[1] for e in recent) / span, 1),
            "rows_per_s": round(sum(e[3] for e in recent) / span, 2),
            "window_s": window_s}


# ---------- prometheus ----------

def _metric(name, help_text, typ, samples) -> list[str]:
    if not samples:
        return []
    out = [f"# HELP {name} {help_text}", f"# TYPE {name} {typ}"]
    out += [f"{name}{{{labels}}} {value}" if labels else f"{name} {value}"
            for labels, value in samples]
    return out


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def prometheus(conn, now: float | None = None) -> str:
    """Exposition built from liveness and incidents.

    There are no per-signal gauges any more. The node no longer ships a time series, and
    synthesising one here from incident windows would export a chart made only of the bad
    moments -- worse than exporting nothing, because it would look complete."""
    now = time.time() if now is None else now
    live, openi, age = [], [], []
    for r in fleet(conn, now):
        lbl = f'node="{_esc(r["node"])}"'
        live.append((lbl, 1 if r["liveness"] == "live" else 0))
        openi.append((lbl, r["open_incidents"]))
        if r["age_s"] is not None:
            age.append((lbl, r["age_s"]))
    lines = _metric("smokemon_node_live", "1 when the node's heartbeat is fresh", "gauge", live)
    lines += _metric("smokemon_open_incidents", "Currently-open incidents", "gauge", openi)
    lines += _metric("smokemon_heartbeat_age_seconds", "Seconds since the last heartbeat",
                     "gauge", age)
    lines += _metric("smokemon_orphan_samples",
                     "Incident samples whose parent transition has not arrived yet", "gauge",
                     [("", query.orphan_stats(conn, now)[0])])
    return "\n".join(lines) + "\n"


# ---------- dashboard ----------

def dashboard_html(*, versioned: bool = False) -> str:
    """The dashboard is a static asset, not a string constant in this module.

    It used to be 1612 lines of embedded HTML/CSS/JS -- 59% of this file, with no syntax
    checking, no linting, and tests that could only assert substrings against it.

    Read through importlib.resources rather than Path(__file__): the agent ships as a zipapp,
    where __file__ points inside the archive and open() cannot follow it. The fallback below
    would then be served instead of the dashboard, and because it is also valid HTML that
    failure looks like a working page until you read the words."""
    try:
        from importlib import resources
        page = (resources.files("smokemon") / "static" / "dashboard.html").read_text("utf-8")
    except (OSError, KeyError, ModuleNotFoundError, AttributeError):
        return ("<!doctype html><meta charset=utf-8><title>smokemon</title>"
                "<p>dashboard.html is missing from this install.")
    if versioned:
        try:
            version, files = _dashboard_bundle()
        except (OSError, KeyError, ModuleNotFoundError, AttributeError):
            return page  # A partial install can still serve the legacy URLs.
        # A path prefix survives the modules' relative imports, including ../vendor/.
        page = re.sub(r'="/static/([^"]+)"',
                      lambda m: f'="/static/{version}/{m[1]}"' if m[1] in files else m[0], page)
    return page


# The page loads its own script and styles from /static/ and talks only to this hub, so nothing
# inline and nothing third-party is ever needed. Framing is left to X-Frame-Options, which the
# hub sets only when web invites are enabled, so this header does not change who may embed it.
DASHBOARD_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                 "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'")

_STATIC_TYPES = {".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".woff2": "font/woff2"}
# Lower-case path segments that start with a letter or digit, ending in a served extension.
# No segment can be "." or "..", and percent-escapes never match, so a request cannot leave
# smokemon/static/ or reach its other files (the node installer and unit file).
_STATIC_NAME = re.compile(r"(?:[a-z0-9][a-z0-9_-]*/){0,3}[a-z0-9][a-z0-9_.-]*\.(?:mjs|css|woff2)")


def static_asset(name: str) -> tuple[bytes, str] | None:
    """Bytes and content type of a dashboard module, stylesheet or font under smokemon/static/.

    `name` is the request path after /static/. Read through importlib.resources, like
    dashboard_html(), so it works from the zipapp too. None for anything that is not a
    .mjs, .css or .woff2 file inside static/."""
    if not _STATIC_NAME.fullmatch(name):
        return None
    try:
        from importlib import resources
        data = resources.files("smokemon").joinpath("static", *name.split("/")).read_bytes()
    except (OSError, KeyError, ModuleNotFoundError, AttributeError):
        return None
    return data, _STATIC_TYPES[name[name.rindex("."):]]


@cache
def _dashboard_bundle() -> tuple[str, dict[str, bytes]]:
    """Freeze the served code and its content version together for this hub process."""
    import hashlib
    from importlib import resources

    root = resources.files("smokemon") / "static"
    files = {}
    for folder in ("", "js", "vendor"):
        directory = root / folder if folder else root
        for item in directory.iterdir():
            path = f"{folder}/{item.name}" if folder else item.name
            if path.endswith((".mjs", ".css")) and _STATIC_NAME.fullmatch(path) and item.is_file():
                files[path] = item.read_bytes()
    digest = hashlib.sha256()
    for name, body in sorted(files.items()):
        digest.update(name.encode("ascii") + b"\0")
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return "v-" + digest.hexdigest()[:20], files


def dashboard_asset(name: str) -> tuple[bytes, str, bool] | None:
    """Only mark exact content-addressed paths immutable. Fonts retain their own TTL."""
    if name.startswith("v-") and "/" in name:
        version, _, path = name.partition("/")
        current_version, files = _dashboard_bundle()
        if version != current_version or path not in files:
            return None
        return files[path], _STATIC_TYPES[path[path.rindex("."):]], True
    asset = static_asset(name)
    return (*asset, False) if asset else None


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


# Favicon: the detector mark from the dashboard header on a paper tile, so the browser tab
# matches the page and /favicon.ico stops 404ing.
FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="32" height="32">'
    b'<rect width="24" height="24" rx="5" fill="#f1ede4"/>'
    b'<circle cx="12" cy="12" r="9" fill="none" stroke="#1a1915" stroke-width="2.2"/>'
    b'<circle cx="12" cy="12" r="3.2" fill="#e8461e"/></svg>'
)


def trends(conn, node, hours=168.0, now=None):
    """Serve the same bounded chart contract over recent and compacted measurements."""
    from . import kpi
    return kpi.trends(conn, node, hours, now)
