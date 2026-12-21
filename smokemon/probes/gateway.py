"""Learn whether a first hop answers ICMP while it demonstrably forwards traffic."""

import ipaddress
import sqlite3
import time
from heapq import nsmallest

from .. import config, ping_path

MAX_PATHS = 16
LEARN_RUNS = 3
CHANGE_HOLD_S = 30 * 60
REFRESH_S = 6 * 3600


def _external(path, runs):
    """Only a complete public IPv4 check via this actual gateway is evidence.

    An explicit gateway override may point elsewhere. Recheck the kernel route
    after the burst to catch that and failover without sending another packet.
    """
    candidates = []
    unverified = False
    for target, run in runs:
        if target in (path.gateway, path.hop):
            continue
        try:
            address = ipaddress.IPv4Address(target)
        except ValueError:
            continue
        if address.is_global and not address.is_multicast:
            if run["sent"] == config.PING_COUNT:
                candidates.append((run["loss_pct"], target))
            elif run["sent"]:
                unverified = True
    # One failed destination cannot invalidate another destination's replies.
    # Bound route lookups independently of the size of the configured target list.
    for loss, target in nsmallest(2, candidates):
        if ping_path._route_get(target) == (path.iface, path.gateway):
            return loss, unverified
        unverified = True
    return None, unverified


class Gateway:
    """One current path in RAM. Only stable observations are checkpointed.

    Restart and path changes cancel unconfirmed holds. A learned profile never
    substitutes for a current WAN check. The small local table is never shipped.
    """

    def __init__(self):
        self.learned = None
        self.saved = None
        self.marker = None
        self.since = None
        self.last = None
        self.runs = 0

    def _load(self, conn, key, wall):
        conn.execute("""CREATE TABLE IF NOT EXISTS gateway_profile (
            node TEXT, iface TEXT, gateway TEXT, mode TEXT, seen REAL,
            PRIMARY KEY (node, iface, gateway))""")
        row = conn.execute("SELECT mode,seen FROM gateway_profile WHERE node=? AND iface=? AND gateway=?", key).fetchone()
        if row:
            self.learned, self.saved = row
        else:
            # On upgrade, preserve evidence that this router previously answered.
            # Historic aggregates alone never establish forwarding or filtering.
            prior = conn.execute("""SELECT 1 FROM heartbeats WHERE node=? AND ping_iface=? AND ping_gateway=?
                AND ts BETWEEN ? AND ? AND ping_gateway_loss_pct BETWEEN 0 AND 10 LIMIT 1""",
                                 (*key, wall - 86400, wall)).fetchone()
            self.learned = "responsive" if prior else None
            self.saved = 0

    def _remember(self, conn, key, wall, mode):
        if mode != self.learned or not self.saved or not 0 <= wall - self.saved < REFRESH_S:
            with conn:
                conn.execute("INSERT OR REPLACE INTO gateway_profile VALUES (?,?,?,?,?)", (*key, mode, wall))
                conn.execute("""DELETE FROM gateway_profile WHERE rowid NOT IN
                    (SELECT rowid FROM gateway_profile ORDER BY seen DESC, rowid DESC LIMIT ?)""", (MAX_PATHS,))
            self.learned, self.saved = mode, wall
        return mode

    def _reset(self):
        self.since = self.last = None
        self.runs = 0

    def observe(self, conn, path, runs, wall):
        self.marker = None
        gateway = next((r for target, r in runs if target == path.gateway), None)
        if not path.iface or not gateway or gateway["sent"] != config.PING_COUNT or not gateway["sent"]:
            self._reset()
            return None
        key = (config.NODE, path.iface, path.gateway)
        try:
            if self.saved is None:
                self._load(conn, key, wall)
            if gateway["recv"]:
                self._reset()
                return self._remember(conn, key, wall, "responsive")
            loss, unverified = _external(path, runs)
            # A context sample from another route (or a short result line)
            # must not be interpreted by the hub as proof of forwarding.
            if unverified:
                self.marker = "unverified"
            if loss is None or loss == 100:
                self._reset()
                # At a true WAN outage retain the earlier observation only as
                # incident context. No suppression without a current reply.
                if loss == 100 and not unverified and self.learned == "filtered":
                    self.marker = "filtered"
                return None
            # Once learned, partial WAN loss is still a WAN fault. A reply
            # proves forwarding, even while the WAN's own loss rules fire.
            if self.learned == "filtered":
                self.marker = "filtered"
                return self._remember(conn, key, wall, "filtered")
            changed = self.learned == "responsive"
            if changed:
                self.marker = "changed"
            if loss > 10:
                self._reset()
                return "changed" if changed else None
            mono = time.monotonic()
            if self.last is None or not 0 <= mono - self.last <= 2.5 * config.PING_INTERVAL:
                self.since, self.runs = mono, 0
            self.last = mono
            self.runs += 1
            if self.runs >= LEARN_RUNS and (not changed or mono - self.since >= CHANGE_HOLD_S):
                self.marker = "filtered"
                return self._remember(conn, key, wall, "filtered")
            return "changed" if changed else "learning"
        except sqlite3.Error:
            # A local profile failure must not stop detection or manufacture a clear.
            self.marker = None
            self._reset()
            return None
