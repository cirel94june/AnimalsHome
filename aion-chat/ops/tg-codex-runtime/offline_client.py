"""Fixed offline pilot client; run as the existing aionshome UID.

No arbitrary payload, endpoint or credentials. Reports only check booleans.
No proof of systemd teardown is inferred from this response.
"""
import json
import os
import pwd
import socket
import sys

SOCKET="/run/animalshome-tg-codex-pilot.sock"
KEYS={"non_root","no_new_privileges","no_effective_caps","ipv4_socket_denied",
      "ipv6_socket_denied","srv_hidden","run_hidden","workspace_read_only",
      "isolated_home_writable","clean_environment"}


def validate(value):
    return (isinstance(value,dict) and set(value)=={"offline_fixture","checks"}
            and value["offline_fixture"] is True and isinstance(value["checks"],dict)
            and set(value["checks"])==KEYS and all(type(x) is bool for x in value["checks"].values()))


def main():
    if len(sys.argv)!=1 or os.geteuid()!=pwd.getpwnam("aionshome").pw_uid:
        return 2
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
            s.settimeout(12)
            s.connect(SOCKET)
            with s.makefile("rb") as stream:
                if stream.readline(64)!=b"TG_CODEX_RUNNER_V1\n":
                    return 3
                s.sendall(b"TG_CODEX_OFFLINE_PROBE_V1\n")
                raw=stream.readline(4097)
                if len(raw)>4096:
                    return 3
                value=json.loads(raw)
                if not validate(value):
                    return 3
                if stream.read(1)!=b"":
                    return 3
    except (OSError,ValueError):
        return 4
    print(json.dumps(value,sort_keys=True))
    return 0 if all(value["checks"].values()) else 5


if __name__=="__main__":
    sys.exit(main())
