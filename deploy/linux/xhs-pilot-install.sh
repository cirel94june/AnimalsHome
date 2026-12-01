#!/usr/bin/env bash
# Install only the dedicated Rednote pilot from a reviewed, root-owned stage.
# No production application restart, no Fly migration, no sudoers changes.
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
HERE="$(cd -- "$(dirname -- "$0")" && pwd -P)"
SRC="$(cd -- "$HERE/../.." && pwd -P)"
DST=/opt/animalshome-xhs-pilot
STATE=/var/lib/animalshome-xhs-pilot
UNITS=(animalshome-xhs-pilot.socket animalshome-xhs-pilot.service animalshome-xhs-egress.socket animalshome-xhs-egress@.service animalshome-xhs-pilot.slice)
MODULES=(xhs_https_relay.py xhs_web_reader.py xhs_reader_sessions.py xhs_login_lifecycle.py xhs_owner_pilot.py xhs_pilot_runtime.py xhs_pilot_service.py)
PY=/opt/animalshome-browser-pilot/venv/bin/python
BROWSER=/opt/animalshome-browser-pilot/browsers/chromium_headless_shell-1200/chrome-headless-shell-linux64/chrome-headless-shell
CONFIG=/opt/animalshome-browser-pilot/service/config.json
check() {
  test -x "$PY" && test -x "$BROWSER" && test -r "$CONFIG"
  getent group aionshome >/dev/null
  for f in "${MODULES[@]}"; do test -f "$SRC/aion-chat/$f" && test ! -L "$SRC/aion-chat/$f"; done
  for f in "${UNITS[@]}"; do test -f "$HERE/$f" && test ! -L "$HERE/$f"; done
  "$PY" -B - "$SRC/aion-chat" "${MODULES[@]}" <<'PY'
import sys,pathlib
for f in sys.argv[2:]:
    p=pathlib.Path(sys.argv[1])/f
    compile(p.read_bytes(),str(p),"exec")
from playwright.async_api import async_playwright
print("PASS: existing Chromium runtime and source syntax")
PY
}
case "${1-}" in
  --check) check; exit ;;
  --install|--rollback) [[ $(id -u) == 0 ]] || { echo 'Administrator required';exit 2; } ;;
  *) echo 'Usage: xhs-pilot-install.sh --check|--install|--rollback';exit 2 ;;
esac
if [[ "$1" == --rollback ]]; then
  systemctl disable --now animalshome-xhs-pilot.socket
  systemctl stop animalshome-xhs-pilot.service animalshome-xhs-egress.socket animalshome-xhs-pilot.slice
  echo 'Pilot stopped; profiles and code preserved; production untouched.'
  exit
fi
# Do not install from a SentinelX-writable checkout. Require a reviewed copy
# under /root with root-owned non-writable-by-others directories and files.
[[ "$SRC" == /root/* ]] || { echo 'Use a reviewed root-owned staging directory';exit 2; }
for d in "$SRC" "$SRC/aion-chat" "$SRC/deploy" "$HERE"; do
  [[ ! -L "$d" && $(stat -c %u "$d") == 0 ]] || exit 2
  [[ $(( 8#$(stat -c %a "$d") & 022 )) == 0 ]] || exit 2
done
for f in "$HERE/xhs-pilot-install.sh" "${MODULES[@]/#/$SRC/aion-chat/}" "${UNITS[@]/#/$HERE/}"; do
  [[ -f "$f" && ! -L "$f" && $(stat -c %u "$f") == 0 ]] || exit 2
  [[ $(( 8#$(stat -c %a "$f") & 022 )) == 0 ]] || exit 2
done
check
[[ ! -e "$DST" && ! -e "$STATE" ]] || { echo 'Existing pilot files/profile found; no replacement performed';exit 2; }
for f in "${UNITS[@]}"; do [[ ! -e /etc/systemd/system/"$f" ]] || exit 2; done
if getent passwd animalshome-xhs-pilot >/dev/null || getent group animalshome-xhs-pilot >/dev/null; then echo 'Existing pilot identity found';exit 2; fi
# If a later installation step fails, stop only this candidate's services;
# preserve artifacts for inspection. Never touch production or delete profiles.
trap 'rc=$?; systemctl disable --now animalshome-xhs-pilot.socket >/dev/null 2>&1 || true; systemctl stop animalshome-xhs-pilot.service animalshome-xhs-egress.socket animalshome-xhs-pilot.slice >/dev/null 2>&1 || true; echo "Pilot install failed; stopped candidate; inspect staged files before retry." >&2; exit "$rc"' ERR
# Only create a dedicated unprivileged user. No new privileged maintenance entry.
useradd --system --user-group --home-dir "$STATE" --shell /usr/sbin/nologin animalshome-xhs-pilot
install -d -o root -g root -m 0755 "$DST"
for f in "${MODULES[@]}"; do install -o root -g root -m 0644 "$SRC/aion-chat/$f" "$DST/$f"; done
"$PY" -B - "$CONFIG" "$DST/config.json" <<'PY'
import json,sys,os
from pathlib import Path
existing=json.loads(Path(sys.argv[1]).read_text())
hosts=["www.rednote.com","as.rednote.com","webapi.rednote.com","fe-platform-s10.rednotecdn.com","fe-s10.rednotecdn.com","fe-picasso-s10.rednotecdn.com","sns-avatar-qc.rednotecdn.com","sns-v8.rednotecdn.com","sns-web-i10.rednotecdn.com","pages.xiaohongshu.com"]
target=Path(sys.argv[2])
target.write_text(json.dumps({"hosts":hosts,"protected_ips":existing["protected_ips"]}))
os.chmod(target,0o644)
PY
for f in "${UNITS[@]}"; do install -o root -g root -m 0644 "$HERE/$f" /etc/systemd/system/"$f"; done
systemd-analyze verify "${UNITS[@]/#//etc/systemd/system/}"
systemctl daemon-reload
# Only socket activation. Starting this listener does not log in or browse.
systemctl enable --now animalshome-xhs-pilot.socket
# Root-only local status smoke test. Never request a login frame.
"$PY" -B - <<'PY'
import json,socket,struct
def read(s,n):
    b=b""
    while len(b)<n:
        x=s.recv(n-len(b))
        if not x:raise RuntimeError("short response")
        b+=x
    return b
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(15);s.connect("/run/animalshome-xhs-pilot.sock")
    b=b'{"operation":"status","payload":{}}';s.sendall(struct.pack("!I",len(b))+b)
    n=struct.unpack("!I",read(s,4))[0]
    assert 0<n<4096
    value=json.loads(read(s,n));assert value["ok"] and not value["result"]["confirmed"] and not value["result"]["running"]
    print("PASS: dedicated pilot socket and empty login state")
PY
echo 'Pilot installed; existing frontend, old Fly, and account data unchanged.'
