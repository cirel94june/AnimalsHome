"""Use synthetic login metadata and fake root attestation; no real secrets."""
import hashlib,json
from pathlib import Path
import pytest
import tg_codex_bootstrap as b
import tg_codex_binding as binding
import tg_codex_gateway as gateway

def doc(account="fixture-account"):
    return {"auth_mode":"chatgpt","tokens":{"account_id":account,"access_token":"synthetic"}}

@pytest.fixture
def installed(tmp_path,monkeypatch):
    files={}
    for name in ("binary","runner","hosts","service","socket"):
        f=tmp_path/name;f.write_text("fixture "+name)
        files[name]=f
    mpath=tmp_path/"home.json"
    secret=bytes.fromhex("a"*64)
    m={"version":1,"scope_secret":secret.hex(),"account_binding":binding.account_binding(secret,doc(),doc()),"hashes":{name:hashlib.sha256(f.read_bytes()).hexdigest() for name,f in files.items()},"verified":True}
    mpath.write_text(json.dumps(m))
    monkeypatch.setattr(b,"MANIFEST",mpath)
    monkeypatch.setattr(b,"FILES",files)
    monkeypatch.setattr(b,"_protected",lambda p,**kw:Path(p).stat())
    monkeypatch.setattr(b,"_canonical",doc)
    monkeypatch.setattr(gateway,"_installation",None)
    monkeypatch.delenv("AIONSHOME_TG_CODEX_ENABLE",raising=False)
    return mpath,m,files

def test_configure_prepares_but_does_not_enable(installed):
    assert b.configure()
    assert gateway.get_context().account_binding==installed[1]["account_binding"]
    assert not gateway.ready("connor")
    assert not gateway.ready("aion")

def test_missing_and_changed_account_refuse(installed,monkeypatch):
    assert b.configure()
    monkeypatch.setattr(b,"_canonical",lambda:doc("another-account"))
    with pytest.raises(Exception,match="身份"):
        gateway.get_context()
    assert not b.configure()
    assert gateway._installation is None

def test_changed_file_or_manifest_refuses(installed):
    mpath,m,files=installed
    assert b.configure()
    files["runner"].write_text("different file")
    with pytest.raises(Exception,match="身份"):
        gateway.get_context()
    assert not b.configure()
    assert gateway._installation is None
    files["runner"].write_text("fixture runner")
    m["verified"]=False
    mpath.write_text(json.dumps(m))
    assert not b.configure()

def test_no_manifest_keeps_normal_startup(installed):
    installed[0].unlink()
    assert not b.configure()
    assert gateway._installation is None
