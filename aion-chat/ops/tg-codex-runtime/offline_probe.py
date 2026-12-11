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
import stat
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


def private_run():
    # The old probe only checked EACCES. Also require /run itself to be
    # a root-owned, non-accessible tmpfs, not a merely permission-denied
    # host directory. mountinfo contains only metadata; never list /run.
    info=os.stat("/run")
    if info.st_uid!=0 or stat.S_IMODE(info.st_mode)!=0o700:
        return False
    mounts=[line.split(" - ",1) for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    matches=[(a,b) for a,b in mounts if a.split()[4]=="/run"]
    if len(matches)!=1:
        return False
    a,b=matches[0]
    flags=set(a.split()[5].split(","))
    return b.split()[0]=="tmpfs" and {"nodev","nosuid","noexec"}<=flags and denied_directory("/run")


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
        "run_hidden":private_run(),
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
