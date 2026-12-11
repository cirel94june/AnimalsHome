"""Only temporary profiles and harmless subprocesses; no real SDK."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tg_codex_lease import Lease, Refused


@pytest.fixture
def profile(tmp_path):
    p = tmp_path / "profile"
    p.mkdir(mode=0o700)
    f = p / "sdk.lease"
    f.write_bytes(b"idle\n")
    f.chmod(0o600)
    return p


def child(profile, action):
    root = str(Path(__file__).resolve().parent)
    code = """import os,sys
sys.path.insert(0,sys.argv[1])
from tg_codex_lease import Lease,Refused
try:
    g=Lease(sys.argv[2]).acquire()
except Refused as e:
    print(str(e),flush=True)
    sys.exit(2)
if sys.argv[3]=='crash':
    os._exit(0)
g.confirm_clean()
g.close()
"""
    return subprocess.run([sys.executable, "-c", code, root, str(profile), action],
                          capture_output=True, text=True, timeout=10)


def test_cross_process_exclusion_and_clean_reuse(profile):
    a = Lease(profile).acquire()
    assert (profile / "sdk.lease").read_bytes() == b"active\n"
    try:
        r = child(profile, "normal")
        assert r.returncode == 2 and r.stdout.strip() == "runtime_busy"
        a.confirm_clean()
    finally:
        a.close()
    assert child(profile, "normal").returncode == 0


def test_worker_crash_persists_block_across_restart(profile):
    assert child(profile, "crash").returncode == 0
    with pytest.raises(Refused, match="cleanup_unconfirmed"):
        Lease(profile).acquire()
    assert (profile / "sdk.lease").read_bytes() == b"active\n"


@pytest.mark.parametrize("state", [b"", b"unknown", b"idle\nextra", b"active\n"])
def test_malformed_or_active_state_refused(profile, state):
    (profile / "sdk.lease").write_bytes(state)
    with pytest.raises(Refused, match="cleanup_unconfirmed"):
        Lease(profile).acquire()


def test_missing_lease_never_created(profile):
    f = profile / "sdk.lease"
    f.unlink()
    with pytest.raises(Refused, match="unavailable"):
        Lease(profile).acquire()
    assert not f.exists()


def test_symlink_and_permissive_file_refused(profile):
    f = profile / "sdk.lease"
    f.chmod(0o644)
    with pytest.raises(Refused, match="identity"):
        Lease(profile).acquire()
    f.unlink()
    other = profile / "other"
    other.write_bytes(b"idle\n")
    other.chmod(0o600)
    f.symlink_to(other)
    with pytest.raises(Refused):
        Lease(profile).acquire()
    assert other.read_bytes() == b"idle\n"


def test_replaced_file_cannot_be_cleared_by_old_holder(profile):
    a = Lease(profile).acquire()
    f = profile / "sdk.lease"
    f.rename(profile / "old")
    f.write_bytes(b"active\n")
    f.chmod(0o600)
    try:
        with pytest.raises(Refused, match="identity"):
            a.confirm_clean()
    finally:
        a.close()
    assert f.read_bytes() == b"active\n"


def test_directory_permission_rejected(profile):
    profile.chmod(0o755)
    with pytest.raises(Refused, match="directory"):
        Lease(profile).acquire()
