#!/usr/bin/python3 -I
"""Restricted login shell for the OpenWrt SSH key, never execute a client command."""

import os
import signal
import socket
import sys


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
            if stream.readline(4) != b"OK\n":
                return 1
    print("OK")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError:
        sys.exit(1)
