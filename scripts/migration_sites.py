"""Read-only production site lookup. Only exact hostnames and named stores leave this module."""

import json
import re
import subprocess
from collections import defaultdict
from pathlib import Path


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate key in site inventory")
    return data


def _registry():
    # This variable is the Customers registry. Never request the job variables.
    raw = subprocess.check_output(
        ["nomad", "var", "get", "-out=json", "customers/config"], timeout=15, stderr=subprocess.DEVNULL
    )
    document = json.loads(raw, object_pairs_hook=_unique)["Items"]["json"]
    return json.loads(document, object_pairs_hook=_unique)["addresses"]


def _profiles(root):
    # Match the control plane's georeferenced plans, excluding neighbouring
    # anchors, inferred wireless locations and positions based on IP.
    geo = root / "floor_configs" / "georef.json"
    if not geo.exists():
        return
    frames = json.loads(geo.read_text(encoding="utf-8"), object_pairs_hook=_unique)["frames"]
    plans = defaultdict(list)
    for frame in frames.values():
        for plan in frame.get("plans") or ():
            plans[plan].append(frame)
    for path in sorted((root / "store_days" / "sites").glob("*.json")):
        profile = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        for frame in plans[profile.get("site") or path.stem]:
            entrance = profile.get("entrance") or {}
            for group in (profile.get("anchors"), profile.get("cameras"), entrance.get("cameras")):
                if isinstance(group, list):
                    for host in group:
                        yield host, frame.get("name"), frame.get("address")


def _resolve(registry, profiles):
    candidates = defaultdict(dict)
    locations = defaultdict(set)
    spellings = defaultdict(set)
    blocked = set()

    def add(host, name, address, source):
        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}", host):
            return
        spellings[host.lower()].add(host)
        # A supplied address with no usable store name must never become
        # the label or silently fall back to a potentially stale plan.
        if not isinstance(name, str) or not name.isprintable():
            blocked.add(host)
            return
        name = name.strip()
        if not name or len(name) > 80 or not name[0].isalnum() or '"' in name or "\\" in name:
            blocked.add(host)
            return
        if address:
            location = " ".join(address.casefold().split())
            if location:
                locations[name.casefold()].add(location)
                if location in " ".join(name.casefold().split()):
                    blocked.add(host)
        candidates[host].setdefault(name, source)

    for host, row in registry.items():
        if row.get("store") or row.get("address"):
            add(host, row.get("store"), row.get("address"), "customers/config")
    for host, name, address in profiles:
        add(host, name, address, "site profile")

    result = {}
    for host, names in candidates.items():
        if host in blocked or len(spellings[host.lower()]) != 1 or len(names) != 1:
            continue
        name, source = next(iter(names.items()))
        if len(locations[name.casefold()]) <= 1:
            result[host] = (name, source)
    return result


def load_sites() -> dict[str, tuple[str, str]]:
    """Return unique (site, source) pairs, excluding conflicting names or physical locations."""
    try:
        return _resolve(_registry(), _profiles(Path.home() / "stadium-edge-v2" / "scripts"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        raise RuntimeError("Could not read the Customers registry or site profiles") from None
