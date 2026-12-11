"""One socket-activated process. Install as administrator-owned immutable code.

The included service is OFFLINE ONLY; this script never selects commands
from the request, forwards host credentials, or invokes a shell.
"""
import os
import hashlib
import hmac
import json
import stat
import pwd
import socket
import struct
import sys

READY=b"TG_CODEX_RUNNER_V1\n"
INSTALL="/opt/animalshome-tg-codex"
STATE="/var/lib/animalshome-tg-codex"
BINARY=INSTALL+"/bin/codex"
WORKSPACE=INSTALL+"/workspace"
# Confirmed against the actual 0.177.1 CLI, before any inference.
# No request may override the companion runtime's provider or tools.
OVERRIDES=(
    'approval_policy="never"','sandbox_mode="read-only"',
    'features.shell_tool=false','features.plugins=false','features.apps=false',
    'features.multi_agent=false','features.multi_agent_v2=false',
    'features.image_generation=false','features.view_image=false',
    'features.remote_plugin=false','features.sleep_tool=false',
    'web_search="disabled"','forced_login_method="chatgpt"',
    'cli_auth_credentials_store="file"',
)


def command():
    args=[BINARY]
    for value in OVERRIDES:
        args.extend(("-c",value))
    return args+["app-server","--stdio"]



def verify_account():
    # Separate, administrator-owned binding file; never copy a Home token.
    # The runner can only read its own profile login.
    path="/etc/animalshome-tg-codex/runner.json"
    st=os.stat(path,follow_symlinks=False)
    if (st.st_uid!=0 or not stat.S_ISREG(st.st_mode) or st.st_nlink!=1
            or stat.S_IMODE(st.st_mode)!=0o640 or st.st_size>4096):
        return False
    with open(path,"rb") as f:
        m=json.load(f)
    if set(m)!={"version","scope_secret","account_binding"} or m["version"]!=1:
        return False
    secret=bytes.fromhex(m["scope_secret"])
    if len(secret)!=32 or len(m["account_binding"])!=64:
        return False
    auth=STATE+"/profile/auth.json"
    if os.stat(auth).st_size>256*1024:
        return False
    with open(auth,"rb") as f:
        doc=json.load(f)
    tokens=doc.get("tokens")
    if doc.get("auth_mode")!="chatgpt" or doc.get("OPENAI_API_KEY") or not isinstance(tokens,dict):
        return False
    account=tokens.get("account_id")
    access=tokens.get("access_token")
    if not isinstance(account,str) or not 0<len(account)<=256 or account.strip()!=account or not isinstance(access,str) or not access.strip():
        return False
    actual=hmac.new(secret,json.dumps(["tg-codex-subscription-v1",account],ensure_ascii=True,separators=(",",":")).encode(),hashlib.sha256).hexdigest()
    return hmac.compare_digest(actual,m["account_binding"])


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
        if not verify_account():
            return 6
        conn.settimeout(None)
        os.chdir(WORKSPACE)
        # Exact fixed executable and isolated profile. No inherited PATH,
        # proxy, OPENAI_API_KEY, MCP, or household credential environment.
        env={"PATH":"/usr/bin:/bin","HOME":STATE,"CODEX_HOME":STATE+"/profile",
             "LANG":"C.UTF-8","TMPDIR":"/tmp"}
        conn.sendall(READY)
        os.dup2(conn.fileno(),0)
        os.dup2(conn.fileno(),1)
        os.execve(BINARY,command(),env)
    return 4


if __name__=="__main__":
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError):
        sys.exit(5)
