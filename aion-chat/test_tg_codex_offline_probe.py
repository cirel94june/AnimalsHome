"""Offline probe input contract and non-disclosing results."""
import importlib.util
import io
from pathlib import Path
from unittest.mock import patch
import json
import pytest

PATH=Path(__file__).parent/"ops/tg-codex-runtime/offline_probe.py"
spec=importlib.util.spec_from_file_location("offline_probe",PATH)
probe=importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

class Input:
    def __init__(self,data):
        self.buffer=io.BytesIO(data)

@pytest.mark.parametrize("argv,data,code",[
    (["fixture","shell"],probe.REQUEST,2),
    (["fixture","app-server","--stdio"],b"run something\n",3),
    (["fixture","app-server","--stdio"],b"",3),
])
def test_probe_rejects_unexpected_arguments_and_commands(argv,data,code):
    with patch.object(probe.sys,"argv",argv),patch.object(probe.sys,"stdin",Input(data)),patch.object(probe,"checks",side_effect=AssertionError):
        assert probe.main()==code

@pytest.mark.parametrize("ok",[True,False])
def test_probe_boolean_report_and_exit_code(ok,capsys):
    with patch.object(probe.sys,"argv",["fixture","app-server","--stdio"]),patch.object(probe.sys,"stdin",Input(probe.REQUEST)),patch.object(probe,"checks",return_value={"fixture_check":ok}):
        assert probe.main()==(0 if ok else 5)
    assert json.loads(capsys.readouterr().out)=={"offline_fixture":True,"checks":{"fixture_check":ok}}

def load(name):
    file=PATH.parent/name
    spec=importlib.util.spec_from_file_location(file.stem,file)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_separate_pilot_bundle_is_pinned_and_non_overwriting(tmp_path):
    builder=load("build_offline_pilot.py")
    target=tmp_path/"new"
    manifest=builder.build(target)
    assert len(manifest)==5
    import hashlib
    for name,digest in manifest.items():
        assert hashlib.sha256((target/name).read_bytes()).hexdigest()==digest
    runner=(target/"runner.py").read_text()
    assert 'INSTALL="/opt/animalshome-tg-codex-pilot"' in runner
    assert 'BINARY=INSTALL+"/bin/offline-probe"' in runner
    service=(target/"animalshome-tg-codex-pilot-runner.service").read_text()
    for line in ("DynamicUser=yes","PrivateNetwork=yes","RestrictAddressFamilies=AF_UNIX",
                 "KillMode=control-group","StateDirectory=animalshome-tg-codex-pilot"):
        assert line in service.splitlines()
    sock=(target/"animalshome-tg-codex-pilot-runner.socket").read_text()
    assert "ListenStream=/run/animalshome-tg-codex-pilot.sock" in sock
    assert "TemporaryFileSystem=/run:rw,mode=0700,nodev,nosuid,noexec,size=16M" in service.splitlines()
    assert "InaccessiblePaths=-/srv -/etc/aionshome.env -/etc/animalshome-runtime.env" in service.splitlines()
    with pytest.raises(FileExistsError):builder.build(target)


def test_offline_client_accepts_only_boolean_fixture_report():
    client=load("offline_client.py")
    value={"offline_fixture":True,"checks":{key:True for key in client.KEYS}}
    assert client.validate(value)
    value["checks"]["other"]="secret"
    assert not client.validate(value)
    del value["checks"]["other"]
    value["checks"]["non_root"]=1
    assert not client.validate(value)
