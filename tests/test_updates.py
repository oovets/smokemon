"""An update always targets a known node and a specific immutable artifact."""

import time
from types import SimpleNamespace

import pytest

from smokemon import config, schema, updates

PEER = "127.0.0.1"
TARGETS = {"linux": "a" * 64, "openwrt": None}
OLD = "d" * 64


@pytest.fixture
def fleet(hub_conn, seed, monkeypatch):
    nodes = ["desk-" + str(i) for i in range(6)]
    for node in nodes:
        seed.heartbeat(node, time.time())
    monkeypatch.setattr(config, "UPDATE_LEGACY", {n + "=" + PEER for n in nodes})

    def poll(index, current=OLD, *, targets=TARGETS, peer=PEER, **extra):
        data = {"node": nodes[index], "current": current, **extra}
        return updates.poll(hub_conn, data, "shared", peer, "shared", targets)

    def state(index):
        return updates.overview(hub_conn, TARGETS, True)["nodes"][index]

    return SimpleNamespace(poll=poll, state=state, db=hub_conn, queue=lambda: updates.queue(hub_conn, TARGETS, PEER))


def test_queue_survives_offline_and_hub_restart(fleet):
    assert fleet.poll(0) is None
    with fleet.db:
        fleet.db.execute("UPDATE node_updates SET seen=0")
    assert not fleet.state(0)["online"]
    assert fleet.queue() == 1
    assert fleet.queue() == 0
    schema.init_hub(fleet.db)
    assert fleet.state(0)["state"] == "queued"
    assert fleet.poll(1) is None  # not enrolled in this batch
    job = fleet.poll(0)
    assert job["sha256"] == TARGETS["linux"] and fleet.state(0)["online"]
    assert fleet.poll(0, id=job["id"], result="rolled_back") is None
    assert fleet.state(0)["state"] == "rolled_back"
    assert fleet.poll(0) is None
    assert fleet.queue() == 2  # manual retry plus eligible new node
    next_job = fleet.poll(0)
    assert next_job["id"] != job["id"]
    assert fleet.poll(0, id=job["id"], result="failed") is None
    assert fleet.poll(0) == next_job
    assert fleet.state(0)["state"] == "updating"
    assert fleet.poll(0, TARGETS["linux"], id=next_job["id"], result="updated") is None
    assert fleet.state(0)["state"] == "updated"
    assert fleet.queue() == 0


def test_parallelism_cap_and_abandoned_lease(fleet):
    for i in range(6):
        assert fleet.poll(i) is None
    assert fleet.queue() == 6
    first = [fleet.poll(i) for i in range(6)]
    assert sum(bool(j) for j in first) == 3
    assert fleet.poll(0) == first[0]
    with fleet.db:
        fleet.db.execute("UPDATE node_updates SET started=0 WHERE node='desk-0'")
    assert fleet.state(0)["state"] == "queued"
    assert fleet.poll(3) and not fleet.poll(0)
    fleet.poll(1, id=first[1]["id"], result="failed")
    assert fleet.poll(0) == first[0]
    assert fleet.db.execute("SELECT COUNT(*) FROM node_updates").fetchone()[0] == 6


def test_never_redirect_queued_release_or_send_to_untrusted_peer(fleet):
    with pytest.raises(PermissionError):
        fleet.poll(0, peer="100.64.0.2")
    assert fleet.queue() == 0
    assert fleet.poll(0) is None
    assert fleet.queue() == 1
    assert fleet.poll(0, targets={**TARGETS, "linux": "c" * 64}) is None
    assert fleet.poll(0) is None
    assert fleet.state(0)["state"] == "ready"
    assert fleet.queue() == 1
    assert fleet.poll(0, current=TARGETS["linux"]) is None
    assert fleet.state(0)["state"] == "current"
