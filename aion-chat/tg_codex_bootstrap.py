"""Load the one administrator-provisioned private TG runtime.

No provisioning, token copying, or remote inputs. A missing or changed
manifest leaves SDK dispatch closed without disrupting ordinary Home chat.
The runner verifies its own separate login against the same binding.
"""
import hashlib
import json
import os
from pathlib import Path
import stat

import tg_codex_binding as binding
import tg_codex_gateway as gateway
import tg_codex_grants as grants
import tg_codex_lease as leases
import tg_codex_runtime as runtime
import tg_codex_supervisor as supervision
import tg_shared_library as library

MANIFEST=Path("/etc/animalshome-tg-codex/home.json")
INSTALL=Path("/opt/animalshome-tg-codex")
LEASE=Path("/var/lib/animalshome-tg-codex-lease")
FILES={
    "binary":INSTALL/"bin/codex",
    "runner":INSTALL/"runner.py",
    "hosts":INSTALL/"hosts",
    "service":Path("/etc/systemd/system/animalshome-tg-codex-runner.service"),
    "socket":Path("/etc/systemd/system/animalshome-tg-codex-runner.socket"),
}


def _protected(path, *, private=False):
    # These are deliberately fixed root-managed paths. The administrator
    # is responsible for their parent directories and effective unit policy.
    path=Path(path)
    s=path.lstat()
    if (not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1
            or s.st_mode&0o022 or (private and stat.S_IMODE(s.st_mode)!=0o640)):
        raise ValueError("untrusted_runtime_file")
    for parent in path.parents:
        ps=parent.lstat()
        if not stat.S_ISDIR(ps.st_mode) or ps.st_uid!=0 or ps.st_mode&0o022:
            raise ValueError("untrusted_runtime_parent")
    return s


def _manifest():
    s=_protected(MANIFEST,private=True)
    if s.st_size>4096:
        raise ValueError("runtime_manifest_size")
    raw=MANIFEST.read_bytes()
    m=json.loads(raw)
    if not isinstance(m,dict) or set(m)!={"version","scope_secret","account_binding","hashes","verified"} or m["version"]!=1 or m["verified"] is not True:
        raise ValueError("runtime_manifest_invalid")
    if not isinstance(m["hashes"],dict) or set(m["hashes"])!=set(FILES):
        raise ValueError("runtime_manifest_invalid")
    if any(not isinstance(x,str) or not grants.HEX.fullmatch(x) for x in (m["scope_secret"],m["account_binding"],*m["hashes"].values())):
        raise ValueError("runtime_manifest_invalid")
    return m,raw


def _canonical():
    path=Path(os.environ.get("CODEX_HOME") or (Path.home()/".codex"))/"auth.json"
    # Read only local metadata already used by the Home companion. Never
    # send the credential document, identity, or binding key over HTTP.
    if path.stat().st_size>256*1024:
        raise ValueError("canonical_login_unavailable")
    doc=json.loads(path.read_bytes())
    return doc


def configure():
    gateway._installation=None
    if not MANIFEST.exists():
        return False
    try:
        m,raw=_manifest()
        secret=bytes.fromhex(m["scope_secret"])
        identities={}
        for name,path in FILES.items():
            s=_protected(path)
            with path.open("rb") as f:
                if hashlib.file_digest(f,"sha256").hexdigest()!=m["hashes"][name]:
                    raise ValueError("runtime_file_changed")
            identities[name]=(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
        revision=hashlib.sha256(json.dumps(m["hashes"],sort_keys=True,separators=(",",":")).encode()).hexdigest()

        def current():
            again,current_raw=_manifest()
            if current_raw!=raw:
                raise ValueError("runtime_manifest_changed")
            for name,path in FILES.items():
                s=_protected(path)
                if (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)!=identities[name]:
                    raise ValueError("runtime_file_changed")
            doc=_canonical()
            if binding.account_binding(secret,doc,doc)!=m["account_binding"]:
                raise ValueError("canonical_login_changed")
            return grants.Context(m["account_binding"],revision)

        def online():
            # Root attestation must be created only after actual egress,
            # account matching, tool restrictions and teardown acceptance.
            # Socket metadata is also checked immediately before each call.
            current()
            s=Path(runtime.SOCKET).lstat()
            return stat.S_ISSOCK(s.st_mode) and s.st_uid==os.geteuid() and stat.S_IMODE(s.st_mode)==0o600

        current()
        gateway._installation=gateway.Installation(current,secret,supervision.Supervisor(runtime.Backend(),leases.Lease(LEASE)),online)
        return True
    except (OSError,ValueError,TypeError,KeyError,library.Refused):
        return False
