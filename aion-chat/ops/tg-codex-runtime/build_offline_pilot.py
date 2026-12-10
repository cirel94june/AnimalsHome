"""Build the separate, offline-only pilot bundle. No installation or sudo.

The production runner is never modified. The pilot has separate paths,
a DynamicUser, and an unmistakably named fake executable. No startup hook
or real account provisioning is included. Only build into a new directory.
"""
from pathlib import Path
import hashlib
import json
import sys

HERE=Path(__file__).resolve().parent
OLD="animalshome-tg-codex"
PILOT="animalshome-tg-codex-pilot"
FILES=("runner.py",OLD+"-runner.service",OLD+"-runner.socket")


def bundle():
    result={}
    for name in FILES:
        s=(HERE/name).read_text(encoding="utf-8").replace(OLD,PILOT)
        if name=="runner.py":
            old='BINARY=INSTALL+"/bin/codex"'
            if s.count(old)!=1:
                raise ValueError("unexpected launcher")
            s=s.replace(old,'BINARY=INSTALL+"/bin/offline-probe"')
        if name.endswith(".service"):
            old="Type=exec\n"
            if s.count(old)!=1:
                raise ValueError("unexpected unit")
            s=s.replace(old,old+"DynamicUser=yes\n")
        result[name.replace(OLD,PILOT)]=s.encode("utf-8")
    result["offline-probe"]=(HERE/"offline_probe.py").read_bytes()
    result["client.py"]=(HERE/"offline_client.py").read_bytes()
    return result


def build(destination):
    entries=bundle()
    root=Path(destination)
    root.mkdir(mode=0o700,parents=False,exist_ok=False)
    for name,data in entries.items():
        (root/name).write_bytes(data)
    manifest={name:hashlib.sha256(data).hexdigest() for name,data in sorted(entries.items())}
    (root/"manifest.json").write_text(json.dumps(manifest,sort_keys=True,indent=2)+"\n")
    return manifest


if __name__=="__main__":
    if len(sys.argv)!=2:
        sys.exit("usage: build_offline_pilot.py NEW_OUTPUT_DIRECTORY")
    build(sys.argv[1])
