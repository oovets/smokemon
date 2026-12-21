"""Incident persistence: uid identity, append-only transitions, and the transaction boundary.

`incidents` is a transition LOG, not a mutable row. That is forced by the shipper: gather()
walks each table with a strict monotonic rowid cursor and the hub inserts with INSERT OR
IGNORE. An UPDATE to an already-shipped row changes no rowid, so the hub would never see it --
the incident would close on the node and stay open forever on the hub. Expressing the
lifecycle as separate rows sharing a `uid` also buys replay, idempotence, readable history and
correct handling of late arrival, so the constraint and the right design agree.

Child rows key on the node-generated `uid`, never on a local rowid. The hub only remaps ids
for one legacy table; a rowid foreign key would be meaningless there and would recreate the
ping_rtts bug where redelivered children are silently dropped. With a uid, a sample that
arrives before its parent is an unjoined-but-valid row that completes when the parent lands.
"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from typing import NamedTuple

from . import baseline, config, core, detect, events, evidence, schema, signals

SCHEMA_VERSION = 1
_ping_path: tuple = ()


def set_ping_path(iface: str | None, gateway: str | None, timeout_ms: int | None, late_ms: int | None) -> None:
    """Set the path for the next observations on this node's single scheduler thread."""
    global _ping_path
    _ping_path = (iface, gateway, timeout_ms, late_ms)

_DDL = """
CREATE TABLE IF NOT EXISTS incident_state (
  key         TEXT PRIMARY KEY,
  uid         TEXT NOT NULL,
  signal      TEXT NOT NULL,
  entity      TEXT NOT NULL DEFAULT '',
  rule_hash   TEXT NOT NULL DEFAULT '',
  state       TEXT NOT NULL,
  opened_ts   REAL,
  changed_ts  REAL,
  closed_wall REAL,
  last_ts     REAL,
  worst_value REAL,
  n_written   INTEGER NOT NULL DEFAULT 0,
  next_step_s REAL NOT NULL DEFAULT 0,
  last_kept   REAL);
"""


def ensure_table(conn) -> None:
    """Node-local. Deliberately NOT in schema._BODY -- membership there is the ship switch,
    and this is mutable working state the hub must never receive (log_cursors precedent)."""
    conn.execute(_DDL)


def mint_uid(key: str, opened_wall: float) -> str:
    """Identity of one OCCURRENCE. The node name is inside `key`, so this is globally unique
    without the hub needing to compound it."""
    return hashlib.sha1(f"{key}|{opened_wall:.3f}".encode()).hexdigest()[:16]


class _Stored(NamedTuple):
    uid: str
    state: str
    opened_ts: float
    changed_ts: float
    closed_wall: float | None
    worst_value: float | None
    n_written: int
    next_step_s: float
    last_kept: float | None
    last_ts: float | None


def _row(conn, key: str) -> _Stored | None:
    row = conn.execute(
        "SELECT uid, state, opened_ts, changed_ts, closed_wall, worst_value, "
        "n_written, next_step_s, last_kept, last_ts FROM incident_state WHERE key=?", (key,)).fetchone()
    return _Stored(*row) if row else None


def _upsert(conn, key: str, **cols) -> None:
    """Write a complete state row. Used when an incident opens, which is the only moment we
    hold values for every NOT NULL column."""
    names = ",".join(cols)
    place = ",".join("?" * len(cols))
    sets = ",".join(f"{c}=excluded.{c}" for c in cols)
    conn.execute(f"INSERT INTO incident_state (key,{names}) VALUES (?,{place}) "
                 f"ON CONFLICT(key) DO UPDATE SET {sets}",
                 (key, *cols.values()))


def _update(conn, key: str, **cols) -> None:
    """Patch selected columns of an existing state row.

    Deliberately not an upsert: an INSERT ... ON CONFLICT still has to satisfy NOT NULL on the
    insert path even when the row already exists, so a partial upsert fails on uid/signal/state.
    A missing row here means the incident was never opened, and silently inserting a half-built
    one would be worse than doing nothing."""
    sets = ",".join(f"{c}=?" for c in cols)
    conn.execute(f"UPDATE incident_state SET {sets} WHERE key=?", (*cols.values(), key))


def open_count(conn) -> int:
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM incident_state WHERE state IN ('open','closing')").fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def active_uid(conn) -> str | None:
    """Newest currently-open uid, for stamping evidence. None when nothing is open -- a
    governor shed still captures a log excerpt, just unlinked."""
    try:
        row = conn.execute(
            "SELECT uid FROM incident_state WHERE state IN ('open','closing') "
            "ORDER BY changed_ts DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def load_open(conn, now_mono: float | None = None, now_wall: float | None = None) -> int:
    """Rehydrate detect's state machines from disk. Returns how many were restored.

    This is why incident_state is a table and not an in-memory set: a still-broken condition
    must RESUME its incident rather than open a second one, so the hub sees one incident
    spanning the restart. events.py's in-memory _active set cannot do that, which is exactly
    why detect.py is a separate path rather than an extension of it."""
    ensure_table(conn)
    now_mono = time.monotonic() if now_mono is None else now_mono
    now_wall = time.time() if now_wall is None else now_wall
    try:
        rows = conn.execute(
            "SELECT key, signal, entity, state, opened_ts, changed_ts, worst_value "
            "FROM incident_state WHERE state IN ('open','closing','cooldown','stale')").fetchall()
    except sqlite3.OperationalError:
        return 0
    for key, signal, entity, state, opened, changed, worst in rows:
        detect.restore(key, signal, entity or "", state, changed or now_wall,
                       opened or changed or now_wall, worst, now_mono, now_wall)
    return len(rows)


# ---------- decimation ----------

def _keep_during(n_written: int, wall: float, last_kept: float | None,
                 next_step: float) -> tuple[bool, float]:
    """Should this DURING sample be persisted, and what is the next step size?

    Head samples go in at native cadence so the shape right after the trigger is intact; after
    that an exponential ladder keeps coverage of a long incident without letting row count
    grow with duration. A three-day outage and a three-minute one cost nearly the same."""
    if n_written >= config.INCIDENT_DURING_MAX:
        return (False, next_step)
    if n_written < config.INCIDENT_DURING_HEAD:
        return (True, config.INCIDENT_DURING_STEP0)
    if last_kept is None or wall - last_kept >= next_step:
        return (True, min(next_step * config.INCIDENT_DURING_GROWTH,
                          config.INCIDENT_DURING_STEP_MAX))
    return (False, next_step)


# ---------- applying detector actions ----------

def _transition(conn, *, uid, transition, act, worst=None, opened_ts=None,
                duration_s=None, n_samples=None, capture=False) -> None:
    rule = act.rule
    schema.insert(conn, "incidents", [{
        "ts": act.wall, "uid": uid, "transition": transition,
        "signal": act.signal, "entity": act.entity, "kind": rule.kind,
        "rule": rule.signal, "rule_hash": detect.rule_hash(rule),
        "detector_version": detect.DETECTOR_VERSION, "schema_version": SCHEMA_VERSION,
        "severity": rule.severity if transition in ("open", "reopen", "update", "persistent") else "info",
        "value": act.value, "threshold": act.threshold, "baseline": act.center,
        "baseline_mad": act.mad, "z": act.z,
        "peak_mode": rule.peak_mode, "worst_value": worst,
        "comparison_direction": rule.direction,
        "opened_ts": opened_ts, "duration_s": duration_s, "n_samples": n_samples,
        "detail": act.detail,
        "diagnostics_json": evidence.capture(act, transition) if capture else None,
        **dict(zip(schema.PING_PATH, act.ping_path)),
    }])


def _samples(conn, uid: str, act, pairs, phase: str) -> None:
    if not pairs:
        return
    schema.insert(conn, "incident_samples", [
        {"ts": ts, "uid": uid, "phase": phase, "signal": act.signal,
         "entity": act.entity, "value": val} for ts, val in pairs])


def _worst(prev: _Stored | None, act) -> float | None:
    # A flap may reuse a uid. Keep its extremum even though the detector starts
    # a new run without knowing whether this occurrence is a reopen.
    value = act.worst if act.worst is not None else act.value
    if not prev or prev.worst_value is None:
        return value
    if value is None:
        return prev.worst_value
    if act.rule.peak_mode == "max_abs_z":
        return value
    choose = min if act.rule.peak_mode == "min" else max
    return choose(prev.worst_value, value)


def _apply_open(conn, act, local) -> None:
    prev = _row(conn, act.key)
    if prev and not (prev.closed_wall is not None and
                     0 <= act.wall - prev.closed_wall <= config.INCIDENT_REOPEN_WINDOW_S):
        prev = None
    uid = prev.uid if prev else mint_uid(act.key, act.wall)
    opened_ts = prev.opened_ts if prev else act.wall
    transition = "reopen" if prev else "open"
    worst = _worst(prev, act)
    budget = prev.last_kept is not None if prev else open_count(conn) < config.INCIDENT_MAX_OPEN
    _transition(conn, uid=uid, transition=transition, act=act,
                worst=worst, opened_ts=opened_ts, capture=budget and local)
    if act.rule.dynamic or act.rule.trip_z is not None:
        baseline.checkpoint(conn, act.signal, act.entity)

    # Degrade evidence, never detection. A NULL last_kept marks a storm-shed
    # incident for its entire life, including samples, recovery and reopens.
    written = prev.n_written if prev else 0
    if budget:
        if not prev:
            _samples(conn, uid, act, act.pre, "pre")
            if act.context:
                schema.insert(conn, "incident_samples", [
                    {"ts": act.wall, "uid": uid, "phase": "context", "signal": signal,
                     "entity": entity, "value": val} for signal, entity, val in act.context])
        onset = (act.onset or ((act.wall, act.value),))[:max(0, config.INCIDENT_DURING_MAX - written)]
        _samples(conn, uid, act, onset, "during")
        written += len(onset)
    _upsert(conn, act.key, uid=uid, signal=act.signal, entity=act.entity,
            rule_hash=detect.rule_hash(act.rule), state=detect.OPEN,
            opened_ts=opened_ts, changed_ts=act.wall, closed_wall=None, last_ts=act.wall,
            worst_value=worst, n_written=written, next_step_s=config.INCIDENT_DURING_STEP0,
            last_kept=act.wall if budget else None)
    events.record(conn, act.signal.split(".")[0], act.rule.severity,
                  f"incident-{transition}", act.detail, uid=uid, ts=act.wall)


# A new extreme goes out immediately on first change, then on the evidence
# ladder or at most once per 15 min between ladder steps. The latest running
# extreme always accompanies a close, stale or persistent transition.
_PEAK_INTERVAL = 900.0


def _apply_sample(conn, act, prev: _Stored) -> bool:
    keep, step = _keep_during(prev.n_written, act.wall, prev.last_kept, prev.next_step_s)
    keep = keep and prev.last_kept is not None
    worst = _worst(prev, act)
    changed = worst != prev.worst_value
    publish = changed and (keep or prev.last_ts is None or prev.last_ts == prev.changed_ts
                           or act.wall - prev.last_ts >= _PEAK_INTERVAL or act.wall < prev.last_ts)
    if not keep and not publish:
        return False
    if keep:
        _samples(conn, prev.uid, act, [(act.wall, act.value)], "during")
    if publish:
        _transition(conn, uid=prev.uid, transition="update", act=act,
                    worst=worst, opened_ts=prev.opened_ts)
    _update(conn, act.key, last_ts=act.wall if publish else prev.last_ts,
            worst_value=worst, n_written=prev.n_written + int(keep),
            next_step_s=step if keep else prev.next_step_s,
            last_kept=act.wall if keep else prev.last_kept)
    return True


# The local state and the shipped transition have different purposes. A
# persistent fault still needs to close, and a missing signal may come back.
_TRANSITIONS = {
    "close": ("close", detect.COOLDOWN),
    # A reclassified echo timeout must not make a subsequent real outage
    # reopen this UID immediately, bypassing normal outage confirmation.
    "reclassify": ("close", detect.OK),
    "stale": ("stale", detect.STALE),
    "expire": ("expired", detect.OK),
    "persist": ("persistent", detect.OPEN),
    "resume": ("reopen", detect.OPEN),
}


def _apply_transition(conn, act, prev: _Stored, local) -> None:
    transition, state = _TRANSITIONS[act.op]
    worst = _worst(prev, act)
    duration = max(0.0, act.wall - prev.opened_ts) if state != detect.OPEN else None
    _transition(conn, uid=prev.uid, transition=transition, act=act, worst=worst,
                opened_ts=prev.opened_ts, duration_s=duration, n_samples=prev.n_written,
                capture=local and prev.last_kept is not None)
    if transition == "close" and prev.last_kept is not None and not conn.execute(
            "SELECT 1 FROM incident_samples WHERE uid=? AND phase='post' LIMIT 1", (prev.uid,)).fetchone():
        _samples(conn, prev.uid, act, act.post, "post")
    if act.op == "expire":
        baseline.forget_stored(conn, act.signal, act.entity)
    _update(conn, act.key, state=state, changed_ts=act.wall, last_ts=act.wall,
            closed_wall=act.wall if state == detect.COOLDOWN else None, worst_value=worst)
    severity = act.rule.severity if act.op == "resume" else "info"
    events.record(conn, act.signal.split(".")[0], severity, f"incident-{transition}",
                  act.detail or "", uid=prev.uid, ts=act.wall)


def apply(conn, actions, *, local=True) -> int:
    """Commit transitions, state, events and evidence together. Return persisted count.

    A transient DB failure defers each transition at its own signal. The detector
    offers it again at the next observation or sweep, including for a silent probe.
    """
    if not actions:
        return 0
    if config.DETECT_DRYRUN:
        for act in actions:
            if act.op != "sample":
                core.log(f"dryrun: {act.op} {act.signal}"
                         f"{'/' + act.entity if act.entity else ''} -- {act.detail}")
        return 0
    n = 0
    try:
        ensure_table(conn)
        for act in actions:
            if act.op == "open":
                _apply_open(conn, act, local)
            else:
                prev = _row(conn, act.key)
                if prev is None:
                    raise sqlite3.OperationalError(f"missing incident state for {act.key}")
                if act.op == "sample":
                    if not _apply_sample(conn, act, prev):
                        continue
                else:
                    _apply_transition(conn, act, prev, local)
            n += 1
        if n:
            conn.commit()
    except sqlite3.OperationalError as exc:
        detect.defer(actions)
        signals.report_probe("incidents", "database unavailable")
        core.log(f"incidents: could not persist ({exc}); retrying transitions")
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return 0
    except Exception:
        conn.rollback()
        raise
    detect.acknowledge(actions)
    if n:
        signals.report_probe("incidents", None)
    return n


def evaluate(conn, signal: str, entity: str = "", value: float | None = None,
             wall: float | None = None, *, context=(), local=True, gateway_icmp=None) -> int:
    """Convenience for probes: feed a sample and persist whatever it triggers."""
    actions = detect.evaluate(signal, entity, value, wall, context=context, gateway_icmp=gateway_icmp)
    if actions and signal.startswith("ping.") and _ping_path:
        actions = [a if a.ping_path else a._replace(ping_path=_ping_path) for a in actions]
    return apply(conn, actions, local=local)
