"""Hardware overview from the last heartbeat and the inventory as of the selected time."""

import time

from . import hubapi
from .probes import hardware


def _reading(value, low=0, high=100):
    if type(value) in (float, int) and low <= value <= high:
        return value
    return None


def overview(conn, now=None, replay=False):
    now = time.time() if now is None else now
    snapshot = hubapi._snapshot(conn, now, replay=replay)
    inventory = {}
    # Use the same time bound as the heartbeat, including during replay. Loading
    # today's device model would leak board swaps into older snapshots.
    for node, key, value, _ in hubapi._rows(conn, """
        SELECT node,key,substr(value,1,120),MAX(ts) FROM device_facts
        WHERE key IN ('model','arch','cpu_count','mem_total_mb','os','kernel','l4t') AND ts<=?
        GROUP BY node,key""", (now,)):
        if isinstance(value, str) and value.isprintable():
            inventory.setdefault(node, {})[key] = value

    nodes = []
    for node, state in snapshot.items():
        h = state["heartbeat"] or {}
        sensors = hardware.normalize(h.get("hardware_json"))
        if "throttle_bits" not in sensors:
            sensors.update(hardware.normalize({"throttle_bits": h.get("throttle_bits")}))
        temperatures = [_reading(h.get("temp_c"), -60, 200), sensors.get("cpu_temp_c"), sensors.get("gpu_temp_c")]
        temperatures.extend(t["temp_c"] for t in sensors.get("temperatures", ()))
        hottest = max((t for t in temperatures if t is not None), default=None)
        nodes.append({
            "node": node, "site": state["site"], "liveness": state["liveness"], "ts": h.get("ts"),
            "inventory": inventory.get(node, {}), "sensors": sensors, "hottest_c": hottest,
            "cpu_pct": _reading(h.get("cpu_pct")), "mem_used_pct": _reading(h.get("mem_used_pct")),
        })
    nodes.sort(key=lambda r: (r["liveness"] != "live", r["hottest_c"] is None, -(r["hottest_c"] or 0), r["node"]))
    return {"now": now, "nodes": nodes}
