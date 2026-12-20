#!/usr/bin/python3 -I
"""Restricted login shell for the OpenWrt SSH key, never execute a client command."""

import hashlib
import os
import re
import signal
import socket
import stat
import sys
import zipfile

ARCHIVE = "/usr/local/lib/smokemon-hub.pyz"


def package(reply):
    """Only serve the two fixed scripts from the root-installed hub archive."""
    m = re.fullmatch(rb"JOB ([a-f0-9]{32}) ([a-f0-9]{64})\n", reply)
    if not m:
        raise ValueError("invalid job")
    with os.fdopen(os.open(ARCHIVE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ValueError("unsafe archive")
        with zipfile.ZipFile(f) as z:
            parts = []
            for name in ("sender.sh", "probe.uc"):
                with z.open("smokemon/static/openwrt/" + name) as member:
                    data = member.read(32769)
                if len(data) > 32768 or not data.endswith(b"\n") or b"\0" in data:
                    raise ValueError("bad script")
                parts.append(data)
    payload = b"".join(parts)
    if hashlib.sha256(payload).hexdigest().encode() != m[2]:
        raise ValueError("job does not match installed release")
    # No archive extraction on the router. The header tells it where to split the scripts.
    return reply.rstrip() + b" %d\n" % parts[0].count(b"\n") + payload


def main():
    if sys.argv[1:] != ["-c", "submit"] or os.environ.get("SSH_ORIGINAL_COMMAND") != "submit":
        return 1
    signal.alarm(9)
    line = sys.stdin.buffer.readline(4097)
    if len(line) > 4096 or not line.endswith(b"\n"):
        return 1
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect("/run/smokemon-openwrt/submit.sock")
        sock.sendall(line)
        sock.shutdown(socket.SHUT_WR)
        with sock.makefile("rb") as stream:
            reply = stream.readline(128)
    if reply == b"OK\n":
        print("OK")
    elif line.startswith(b"UPDATE "):
        sys.stdout.buffer.write(package(reply))
    else:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        sys.exit(1)
