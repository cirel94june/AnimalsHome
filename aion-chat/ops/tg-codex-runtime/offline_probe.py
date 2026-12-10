#!/usr/bin/python3
"""Harmless OFFLINE executable for the first systemd runner acceptance.

This is not Codex. No account data, inference, network connection or tools.
Return boolean isolation checks only. The administrator must independently
check the unit's effective configuration and entire cgroup after exit.
"""
import errno
import json
import os
from pathlib import Path
import socket
import sys
import tempfile

REQUEST=b"TG_CODEX_OFFLINE_PROBE_V1\n"


def denied_directory(path):
    try:
        # Only check whether a directory can be opened; never read entries.
        fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
    except OSError as exc:
        return exc.errno in (errno.EACCES,errno.EPERM,errno.ENOENT)
    os.close(fd)
    return False


def denied_socket(family):
    try:
        s=socket.socket(family,socket.SOCK_STREAM)
    except OSError as exc:
        return exc.errno in (errno.EACCES,errno.EPERM,errno.EAFNOSUPPORT,errno.EPROTONOSUPPORT)
    s.close()
    return False


def writable(path):
    try:
        with tempfile.TemporaryFile(dir=path):
            pass
    except OSError:
        return False
    return True


def checks():
    status=Path("/proc/self/status").read_text()
    fields=dict(line.split(":",1) for line in status.splitlines() if ":" in line)
    return {
        "non_root":os.geteuid()!=0,
        "no_new_privileges":fields.get("NoNewPrivs","").strip()=="1",
        "no_effective_caps":fields.get("CapEff","").strip()=="0000000000000000",
        "ipv4_socket_denied":denied_socket(socket.AF_INET),
        "ipv6_socket_denied":denied_socket(socket.AF_INET6),
        "srv_hidden":denied_directory("/srv"),
        "run_hidden":denied_directory("/run"),
        "workspace_read_only":not writable(os.getcwd()),
        "isolated_home_writable":writable(os.environ["HOME"]),
        "clean_environment":set(os.environ)=={"PATH","HOME","CODEX_HOME","LANG","TMPDIR"},
    }


def main():
    if sys.argv[1:]!=["app-server","--stdio"]:
        return 2
    # Fixed request only; never parse an arbitrary action or path.
    if sys.stdin.buffer.readline(len(REQUEST)+1)!=REQUEST:
        return 3
    try:
        results=checks()
    except (OSError,ValueError,KeyError):
        return 4
    print(json.dumps({"offline_fixture":True,"checks":results},sort_keys=True),flush=True)
    return 0 if all(results.values()) else 5


if __name__=="__main__":
    sys.exit(main())
