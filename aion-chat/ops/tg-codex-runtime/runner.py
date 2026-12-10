"""One socket-activated process. Install as administrator-owned immutable code.

The included service is OFFLINE ONLY; this script never selects commands
from the request, forwards host credentials, or invokes a shell.
"""
import os
import pwd
import socket
import struct
import sys

READY=b"TG_CODEX_RUNNER_V1\n"
INSTALL="/opt/animalshome-tg-codex"
STATE="/var/lib/animalshome-tg-codex"
BINARY=INSTALL+"/bin/codex"
WORKSPACE=INSTALL+"/workspace"


def main():
    if os.environ.get("LISTEN_PID")!=str(os.getpid()) or os.environ.get("LISTEN_FDS")!="1":
        return 2
    listener=socket.socket(fileno=3)
    if listener.family!=socket.AF_UNIX or listener.getsockopt(socket.SOL_SOCKET,socket.SO_ACCEPTCONN)!=1:
        return 2
    listener.settimeout(8)
    conn,_=listener.accept()
    listener.close()
    with conn:
        raw=conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize("3i"))
        _,uid,_=struct.unpack("3i",raw)
        if uid!=pwd.getpwnam("aionshome").pw_uid:
            return 3
        conn.settimeout(None)
        os.chdir(WORKSPACE)
        # Exact fixed executable and isolated profile. No inherited PATH,
        # proxy, OPENAI_API_KEY, MCP, or household credential environment.
        env={"PATH":"/usr/bin:/bin","HOME":STATE,"CODEX_HOME":STATE+"/profile",
             "LANG":"C.UTF-8","TMPDIR":"/tmp"}
        conn.sendall(READY)
        os.dup2(conn.fileno(),0)
        os.dup2(conn.fileno(),1)
        os.execve(BINARY,[BINARY,"app-server","--stdio"],env)
    return 4


if __name__=="__main__":
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError):
        sys.exit(5)
