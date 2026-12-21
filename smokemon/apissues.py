"""Correlate simultaneous local incidents on one routed Wi-Fi access point."""

import json
import re
from collections import defaultdict

from . import evidence

_SIGNALS = {"wifi.unstable", "wifi.rssi", "ping.loss", "ping.loss_run"}
_WINDOW = 120


def _opening(row):
    # A reopened incident retains its first opened_ts and uid. Only the
    # current episode's AP, path and simultaneous measurements belong to it.
    for event in reversed(row.get("transitions", ())):
        if event["transition"] in ("open", "reopen"):
            return event["ts"]
    return row.get("opened_ts")


def _observations(conn, candidates):
    # Bound SQL variables on older SQLite builds. Each arm uses the uid+ts
    # or node+ts index, including when a long history has been retained.
    for offset in range(0, len(candidates), 200):
        batch = candidates[offset:offset + 200]
        args = [(n, row["node"], row["uid"], start) for n, (row, start, _) in enumerate(batch)]
        sql = f"""
            WITH wanted(n,node,uid,start) AS (VALUES {','.join(['(?,?,?,?)'] * len(batch))})
            SELECT w.n, SUBSTR(i.diagnostics_json,1,8193), i.ping_iface, i.ping_gateway,
                   h.ts, h.interval_s, h.ping_iface, h.ping_gateway, SUBSTR(h.wifi_json,1,16385)
            FROM wanted w CROSS JOIN incidents i
            LEFT JOIN heartbeats h ON h.id=(
              SELECT id FROM heartbeats WHERE node=w.node AND ts<=w.start
              ORDER BY ts DESC,id DESC LIMIT 1
            ) AND h.generation=i.generation
            WHERE i.node=w.node AND i.uid=w.uid AND i.ts=w.start AND i.transition IN ('open','reopen')
              AND (i.signal IN ('wifi.unstable','wifi.rssi') OR (
                i.signal IN ('ping.loss','ping.loss_run') AND i.value BETWEEN 5 AND 100
                AND i.ping_iface<>'' AND i.ping_gateway<>'' AND i.entity<>''
                AND NOT EXISTS (
                  SELECT 1 FROM incident_samples f WHERE f.node=w.node AND f.uid=w.uid
                  AND f.ts=w.start AND f.phase='context' AND f.value=1
                  AND f.signal IN ('ping.gateway_filtered','ping.gateway_unverified')
                )
                AND EXISTS (
                  SELECT 1 FROM incident_samples s WHERE s.node=w.node AND s.uid=w.uid
                  AND s.ts=w.start AND s.phase='context' AND s.value BETWEEN 5 AND 100
                  AND ((i.entity=i.ping_gateway AND s.signal='ping.loss' AND s.entity<>i.ping_gateway)
                    OR (i.entity<>i.ping_gateway AND s.signal='ping.gateway_loss' AND s.entity=i.ping_gateway))
                )
              ))
        """
        for n, *observed in conn.execute(sql, [v for item in args for v in item]):
            yield batch[n], observed


def _radio(start, observed):
    raw, iface, gateway, ts, interval, route, hop, heartbeat = observed
    fresh = (ts is not None and type(interval) in (float, int)
             and 0 <= start - ts <= min(330, interval + 15))
    if raw is not None:
        # A snapshot without an active radio can't be rescued by an older
        # association. The node records radio evidence only on its active path.
        net = evidence.normalize(raw).get("network", {})
        if not net.get("iface") or (iface and iface != net["iface"]):
            return None
        radio = net.get("wifi", {})
        if fresh and route == net["iface"]:
            gateway = gateway or hop
    else:
        if not fresh or not route or (iface and iface != route) or (gateway and gateway != hop):
            return None
        if not isinstance(heartbeat, str) or len(heartbeat) > 16384:
            return None
        try:
            radio = json.loads(heartbeat)
        except (ValueError, RecursionError):
            return None
        if not isinstance(radio, dict) or radio.get("active") is not True or radio.get("iface") != route:
            return None
        gateway = hop
    # The legacy ten-digit 'ap' field is local to one machine.
    key = radio.get("ap_group")
    if radio.get("state") == "connected" and isinstance(key, str) and re.fullmatch(r"AP-[A-F0-9]{20}", key):
        return key, gateway
    return None


def _mark(group, key):
    nodes = sorted({row["node"] for row in group})
    if len(nodes) >= 2 and any(row["signal"] != "wifi.rssi" for row in group):
        for row in group:
            row.update(ap_issue=key, ap_nodes=nodes)


def annotate(conn, rows, now):
    """Mark related incidents in place. Never add unaffected clients of the same radio."""
    candidates = []
    sites = defaultdict(set)
    for row in rows:
        row.pop("ap_issue", None)
        row.pop("ap_nodes", None)
        site = row.get("site")
        if (row["signal"] not in _SIGNALS or row["state"] not in ("ongoing", "closed")
                or not isinstance(site, str) or site.strip().lower() in ("", "-", "unknown", "unassigned")):
            continue
        start = _opening(row)
        end = row.get("ended_ts") if row["state"] == "closed" else now
        if start is None or end is None or not start <= end <= now:
            continue
        sites[site, row["state"]].add(row["node"])
        candidates.append((row, start, end))
    candidates = [item for item in candidates if len(sites[item[0]["site"], item[0]["state"]]) >= 2]
    if not candidates:
        return
    # Read-only tools can inspect databases from before either projection.
    for table, field in (("incidents", "diagnostics_json"), ("heartbeats", "wifi_json")):
        columns = {c[1] for c in conn.execute(f"PRAGMA table_info({table})")}
        if not {"generation", "ping_iface", "ping_gateway", field}.issubset(columns):
            return
    radios = defaultdict(list)
    for (row, start, end), measured in _observations(conn, candidates):
        match = _radio(start, measured)
        if match:
            key, gateway = match
            radios[row["site"], row["state"], key, gateway].append((start, end, row))
    for (_, _, key, _), items in radios.items():
        # Anchor the window to the first start. Chained, non-overlapping
        # failures must never turn into a single long site outage.
        group = []
        limit = None
        for start, end, row in sorted(items, key=lambda x: (x[0], x[2]["uid"])):
            if group and start > limit:
                _mark(group, key)
                group = []
            if not group:
                limit = start + _WINDOW
            group.append(row)
            limit = min(limit, end)
        _mark(group, key)
