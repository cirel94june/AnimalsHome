#!/usr/bin/env bash
# Approved one-time installation of Jasper local-only native service, default OFF.
# Installs only new dedicated files. Starts socket temporarily for status/peer test;
# never enables the mode, calls a model, or restarts Home/Hub.
set -euo pipefail
umask 077
fail(){ echo "STOP: $*" >&2; exit 1; }
[[ $(id -u) == 0 ]] || fail 'Existing administrator required'
src=/srv/animalshome-studio/tasks/agy-native-pilot-dec28.684MUm0P/local-agent-candidate
dest=/opt/jasper-agy/runtime
service=jasper-agy-agent.service
socket=jasper-agy-agent.socket
home=/var/lib/jasper-agy
[[ $(id -u jasper-agy) == 988 && $(id -g jasper-agy) == 980 && $(id -Gn jasper-agy) == jasper-agy ]] || fail 'Dedicated user changed'
[[ $(id -u aionshome) == 999 && $(id -g aionshome) == 988 ]] || fail 'Home user changed'
[[ $(getent passwd jasper-agy | cut -d: -f6-7) == "$home:/usr/sbin/nologin" ]] || fail 'Jasper home/shell changed'
for p in "$home" "$home/workspace"; do
  [[ -d "$p" && ! -L "$p" && $(stat -c '%u:%g:%a' "$p") == 988:980:700 ]] || fail "Unexpected home permission: $p"
done
for p in /opt/jasper-agy /opt/jasper-agy/bin /opt/jasper-agy/bin/agy; do
  [[ ! -L "$p" && $(stat -c '%u:%g:%a' "$p") == 0:0:755 ]] || fail "Unexpected binary permission: $p"
done
printf '%s  %s\n' 043f28fec0cb2dcf11e48e3789bef1c3588ed820a852bb0f02ddcd666132c9b9 /opt/jasper-agy/bin/agy | sha256sum -c -
[[ $(readlink -f /opt/aionshome) == /srv/* ]] || fail 'Home target changed'
[[ $(readlink -f /opt/memory-hub) == /var/lib/hub-fixed-release/* ]] || fail 'Hub target changed'
for p in "$dest" /etc/systemd/system/"$service" /etc/systemd/system/"$socket" /run/jasper-agy-agent.sock; do
  [[ ! -e "$p" && ! -L "$p" ]] || fail "Already exists: $p; do not overwrite"
done
for u in "$service" "$socket"; do
  [[ $(systemctl show "$u" -p LoadState --value 2>/dev/null || true) == not-found ]] || fail "Existing unit: $u"
done
systemctl is-active aionshome memory-hub
df -h /srv; du -sh "$src"
tmp=$(mktemp -d /var/tmp/jasper-local-install.XXXXXXXX)
started=0
cleanup(){
  rc=$?
  if (( started )); then
    systemctl stop "$socket" "$service" || { echo 'STOP: dedicated test units need manual stop'; rc=1; }
  fi
  rm -f -- "$tmp/pilot.py" "$tmp/owner_session.py" "$tmp/local_agent.py" "$tmp/jasper-agy-agent.service.in" "$tmp/jasper-agy-agent.socket" "$tmp/jasper-agy-agent.service"
  rmdir -- "$tmp" || true
  exit "$rc"
}
trap cleanup EXIT
for f in pilot.py owner_session.py local_agent.py jasper-agy-agent.service.in jasper-agy-agent.socket; do
  [[ -f "$src/$f" && ! -L "$src/$f" ]] || fail "Invalid staged file: $f"
  install -m 0600 "$src/$f" "$tmp/$f"
done
(cd "$tmp" && sha256sum -c <<'HASHES'
35e682b75216d8b5d1e1984f911697f25788eda13a71a2c03571862597149f6e  pilot.py
c60bd7f08b9fa16df631e7131cacd0ebc717d119fd907cd074dd71a370e30433  owner_session.py
ce7e72728a76913d3e29ef7ad25d9886363f4fec53f42dfee492dc8c51acbfb5  local_agent.py
820b6e5d706375db7fb258cf831cbfa6846ec3b0b4e06a9e2ee5e7b8e040ad64  jasper-agy-agent.service.in
56d2289206c40259183abc2c63330c324d0ed1a1d396d6801db3fee2979e8986  jasper-agy-agent.socket
HASHES
)
# Derive only the host interface addresses to deny direct access to host IPs.
host_ips=$(ip -j address show | python3 -c 'import json,sys,ipaddress; print(" ".join(str(ipaddress.ip_network(a["local"],strict=False)) for i in json.load(sys.stdin) for a in i.get("addr_info",[]) if "local" in a))')
[[ -n "$host_ips" ]] || fail 'No host IP prefixes'
python3 - "$tmp" "$host_ips" <<'PY'
import pathlib,sys,ipaddress,ast
p=pathlib.Path(sys.argv[1])
for n in ("pilot.py","owner_session.py","local_agent.py"):
    ast.parse((p/n).read_text())
ips=" ".join(str(ipaddress.ip_network(x)) for x in sys.argv[2].split())
s=(p/"jasper-agy-agent.service.in").read_text()
assert s.count("@HOST_IPS@")==1
(p/"jasper-agy-agent.service").write_text(s.replace("@HOST_IPS@",ips))
PY
install -d -o root -g root -m 0755 "$dest"
for f in pilot.py owner_session.py local_agent.py; do
  install -o root -g root -m 0644 "$tmp/$f" "$dest/$f"
done
install -o root -g root -m 0644 "$tmp/$service" "/etc/systemd/system/$service"
install -o root -g root -m 0644 "$tmp/$socket" "/etc/systemd/system/$socket"
systemd-analyze verify "/etc/systemd/system/$service" "/etc/systemd/system/$socket"
systemctl daemon-reload
# Run only a no-model status request from Home's uid, then stop both units.
started=1
systemctl start "$socket"
[[ $(stat -c '%u:%g:%a' /run/jasper-agy-agent.sock) == 0:988:660 ]] || fail 'Socket owner/permissions'
host_run=$(stat -c %d /run)
runuser -u aionshome -- /usr/bin/python3 - "$host_run" <<'PY'
import json,socket,sys
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(20)
    s.connect("/run/jasper-agy-agent.sock")
    s.sendall(b'{"op":"status"}\n')
    result=json.loads(s.makefile("rb").readline())
    assert result["ok"] and result["state"]=="disabled" and not result["busy"] and result["run_device"]!=int(sys.argv[1])
print("LOCAL_HOME_STATUS_PASS")
PY
# Root has filesystem privilege but is NOT the authorized kernel peer.
python3 - <<'PY'
import json,socket
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(5)
    s.connect("/run/jasper-agy-agent.sock")
    try: s.sendall(b'{"op":"status"}\n')
    except BrokenPipeError: pass
    result=json.loads(s.makefile("rb").readline())
    assert result=={"ok":False,"error":"peer_denied"}
print("LOCAL_PEER_DENIAL_PASS")
PY
# The AGY account itself cannot open the host socket by filesystem permissions.
runuser -u jasper-agy -- /usr/bin/python3 - <<'PY'
import socket
with socket.socket(socket.AF_UNIX) as s:
    try: s.connect("/run/jasper-agy-agent.sock")
    except PermissionError: print("LOCAL_SOCKET_MODE_PASS")
    else: raise SystemExit("unexpected socket access")
PY
systemctl stop "$socket" "$service"
started=0
[[ $(systemctl is-active "$socket" || true) == inactive && $(systemctl is-active "$service" || true) == inactive ]] || fail 'Dedicated units are not inactive'
[[ $(systemctl is-enabled "$socket" 2>/dev/null || true) == disabled ]] || fail 'Socket not disabled'
[[ ! -e /run/jasper-agy-agent.sock ]] || fail 'Socket remains'
systemctl is-active aionshome memory-hub
echo LOCAL_AGENT_INSTALLED_DEFAULT_OFF_PASS
echo 'No model was invoked. Home/TG configuration was not changed.'
