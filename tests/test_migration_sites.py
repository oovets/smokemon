"""Site labels come only from the Customers registry and unique floor-plan memberships."""

import json
import subprocess

import pytest

from scripts import migration_sites as sites


def test_smokehub_lookup_is_read_only_and_returns_only_names(tmp_path, monkeypatch):
    monkeypatch.setattr(sites.Path, "home", lambda: tmp_path)
    registry = {
        "addresses": {
            "n1": {"store": "  Åre butik ", "address": "Private A"},
            "n2": {"address": "Private B"},
            "n3": {"store": "Åre butik"},
        }
    }

    def nomad(cmd, *, timeout, stderr):
        assert cmd == ["nomad", "var", "get", "-out=json", "customers/config"]
        assert timeout > 0 and stderr == subprocess.DEVNULL
        return json.dumps({"Items": {"json": json.dumps(registry)}}).encode()

    monkeypatch.setattr(sites.subprocess, "check_output", nomad)
    root = tmp_path / "stadium-edge-v2" / "scripts"
    manual = {"n1": ("Åre butik", "customers/config"), "n3": ("Åre butik", "customers/config")}
    assert sites.load_sites() == manual
    assert not list(tmp_path.iterdir())
    geo = root / "floor_configs" / "georef.json"
    geo.parent.mkdir(parents=True)
    geo.write_text(
        json.dumps(
            {
                "frames": {
                    "floor1": {"name": "Åre butik", "plans": {"p1": {}}},
                    "floor2": {"name": "Östra", "plans": {"p2": {}}},
                }
            }
        )
    )
    plans = root / "store_days" / "sites"
    plans.mkdir(parents=True)
    (plans / "p1.json").write_text(
        json.dumps(
            {
                "cameras": ["n1", "n2", "n4"],
                "anchors": ["n4", "n5"],
                "entrance": {"cameras": ["n6"]},
                "adress": {"neighbour_anchors": ["nearby"]},
            }
        )
    )
    (plans / "other.json").write_text(json.dumps({"site": "p2", "anchors": ["n5", "n4-other"]}))
    expected = {
        **manual,
        "n4": ("Åre butik", "site profile"),
        "n6": ("Åre butik", "site profile"),
        "n4-other": ("Östra", "site profile"),
    }
    files = set(tmp_path.rglob("*"))
    assert sites.load_sites() == expected
    assert set(tmp_path.rglob("*")) == files


def test_ambiguous_stores_and_hostname_aliases_remain_unassigned():
    registry = {
        "n1": {"store": "Gym", "address": "A"},
        "n2": {"store": "GYM", "address": "B"},
        "n3": {"store": "Mixed"},
        "n4": {"store": "Old"},
        "n5": {"store": "Private Road 7", "address": "Private road 7"},
    }
    profiles = [("n6", "Gym", None), ("N3", "Mixed", None), ("n4", "New", None)]
    assert sites._resolve(registry, profiles) == {}


@pytest.mark.parametrize("bad", [None, "", "   ", "a" * 81, "line\nbreak", 'bad"name', "a\\b", "=cmd", "A\x00B"])
def test_bad_names_never_become_labels(bad):
    assert sites._resolve({"n1": {"store": bad}}, [("n2", bad, None), ("invalid host", "City", None)]) == {}


def test_duplicate_registry_json_and_failed_reads_do_not_expose_values(monkeypatch):
    def duplicate(*args, **kwargs):
        return json.dumps({"Items": {"json": '{"addresses":{"n":{},"n":{"store":"hidden"}}}'}}).encode()

    def denied(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["nomad"], stderr=b"hidden")

    for read in (duplicate, denied):
        monkeypatch.setattr(sites.subprocess, "check_output", read)
        with pytest.raises(RuntimeError, match="Customers registry") as exc:
            sites.load_sites()
        assert "hidden" not in str(exc.value)
