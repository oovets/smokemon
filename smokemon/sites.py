"""Site assignments local to the hub. NULL follows the node, '' leaves it unassigned."""

import time


class Conflict(Exception):
    """A different editor saved a change after the form was opened."""


def assignments(conn, at=None):
    """Latest revision per node, or the one in force at a replay timestamp."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='node_sites'").fetchone():
        return {}  # read-only access to a pre-upgrade database
    before = "" if at is None else "AND changed_at<=?"
    rows = conn.execute(f"""
        SELECT n.node,s.site,s.revision FROM smoke_nodes n
        JOIN node_sites s ON s.node=n.node AND s.revision=(
            SELECT revision FROM node_sites WHERE node=n.node {before} ORDER BY revision DESC LIMIT 1)
        """, () if at is None else (at,))
    return {node: (site, revision) for node, site, revision in rows}


def _changes(payload):
    if not isinstance(payload, dict) or payload.keys() != {"changes"}:
        raise ValueError
    rows = payload["changes"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise ValueError
    changes = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"node", "site", "revision"}:
            raise ValueError
        node, site, revision = row["node"], row["site"], row["revision"]
        if (not isinstance(node, str) or not 1 <= len(node) <= 255 or not node.isprintable()
                or node in changes or type(revision) is not int or revision < 0):
            raise ValueError
        if site is not None:
            if not isinstance(site, str) or not site.isprintable() or len(site) > 80:
                raise ValueError
            site = site.strip()
        changes[node] = (site, revision)
    return changes


def save(conn, payload, *, history_s, now=None):
    """Save the whole form atomically. Keep a revision even when restoring the reported site."""
    changes = _changes(payload)
    now = time.time() if now is None else now
    count = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for node, (site, expected) in changes.items():
            if not conn.execute("SELECT 1 FROM smoke_nodes WHERE node=?", (node,)).fetchone():
                raise KeyError(node)
            current, revision = conn.execute(
                "SELECT site,revision FROM node_sites WHERE node=? ORDER BY revision DESC LIMIT 1", (node,)
            ).fetchone() or (None, 0)
            if expected != revision:
                raise Conflict
            if site == current:
                continue
            conn.execute("INSERT INTO node_sites(node,revision,changed_at,site) VALUES (?,?,?,?)",
                         (node, revision + 1, now, site))
            # Keep the last assignment before the replay window as its starting value.
            conn.execute("""DELETE FROM node_sites WHERE node=? AND revision<(
                SELECT revision FROM node_sites WHERE node=? AND changed_at<?
                ORDER BY revision DESC LIMIT 1)""", (node, node, int(now - history_s)))
            count += 1
    return count
