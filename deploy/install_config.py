"""Generate the private systemd environment and the public CLI wrapper independently."""

import os
import secrets
import shlex
import socket
import sys
from pathlib import Path
from urllib.parse import urlsplit

from smokemon import config, ship


def generate(mode, path, data, agent, wrapper, default_bind, overrides):
    old = config._read_env_file(str(path))
    text = path.read_text() if path.exists() else "# smokemon service configuration\n"
    defaults = {"SMOKEMON_NODE": socket.gethostname()}
    if mode == "hub":
        defaults.update(SMOKEMON_HUB_DB=str(data / "hub.db"), SMOKEMON_HUB_BIND=default_bind,
                        SMOKEMON_HUB_PORT="8765")
        if not path.exists() and not any(data.glob("*hub*.db*")):
            defaults["SMOKEMON_HUB_RETENTION_DAYS"] = "90"
        if not (old.get("SMOKEMON_HUB_SECRET") or overrides.get("SMOKEMON_HUB_SECRET")):
            overrides["SMOKEMON_HUB_SECRET"] = secrets.token_hex(32)
    else:
        defaults.update(SMOKEMON_DB=str(data / "node.db"), SMOKEMON_TARGETS="1.1.1.1,gw")
    # Keep comments, unrelated settings, secrets, and custom paths intact on every upgrade.
    changes = {key: value for key, value in defaults.items() if key not in old}
    changes.update(overrides)
    merged = old | changes
    if mode == "node" and "SMOKEMON_HUB_URL" in changes:
        if merged.get("SMOKEMON_HUB_URLS"):
            raise SystemExit("SMOKEMON_HUB_URLS is configured. Edit the existing hub list directly.")
        url = merged["SMOKEMON_HUB_URL"]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            raise SystemExit("Expected an HTTP(S) hub URL without embedded credentials.")
        if not merged.get("SMOKEMON_HUB_SECRET"):
            raise SystemExit("A new hub URL needs --secret or --secret-file.")
        config.HUB_INSECURE = merged.get("SMOKEMON_HUB_INSECURE") == "1"
        allowed, reason = ship.hub_url_ok(url)
        if not allowed:
            raise SystemExit(reason)
    for value in changes.values():
        if not value.isprintable() or value != value.strip() or value.endswith("\\") or value.startswith(("'", '"')):
            raise SystemExit("Invalid installation option. Use a single plain-text line per setting.")
    lines = [line for line in text.splitlines() if line.partition("=")[0].strip() not in changes]
    lines.extend(f"{k}={v}" for k, v in changes.items())
    path.write_text("\n".join(lines) + "\n")

    # The wrapper may be read by everyone. Whitelist identifiers and storage policy.
    cli = {"SMOKEMON_DB": str(data / "node.db"), "SMOKEMON_HUB_DB": str(data / "hub.db"),
           "SMOKEMON_NODE": merged["SMOKEMON_NODE"]}
    for key in ("SMOKEMON_HUB_RETENTION_DAYS", "SMOKEMON_HUB_PRUNE_INTERVAL", "SMOKEMON_RETENTION_DAYS"):
        if key in merged:
            cli[key] = merged[key]
    exports = [f"export {key}={shlex.quote(merged.get(key, fallback))}" for key, fallback in cli.items()]
    wrapper.write_text("\n".join(["#!/bin/sh", *exports, f'exec {shlex.quote(agent)} cli "$@"', ""]))
    if mode == "hub":
        print(f"==> hub configuration: {merged['SMOKEMON_HUB_BIND']}:{merged['SMOKEMON_HUB_PORT']}")
    elif not (merged.get("SMOKEMON_HUB_URL") or merged.get("SMOKEMON_HUB_URLS")):
        print("==> no hub destination configured, running standalone")


if __name__ == "__main__":
    mode, original, staged, data, agent, wrapper, bind = sys.argv[1:]
    # Stage in a private directory on the same filesystem for atomic replacement by install.sh.
    source, target = Path(original), Path(staged)
    if source.exists():
        target.write_bytes(source.read_bytes())
    overrides = {k.removeprefix("SETUP_"): v for k, v in os.environ.items()
                 if k.startswith("SETUP_SMOKEMON_") and v}
    generate(mode, target, Path(data), agent, Path(wrapper), bind, overrides)
