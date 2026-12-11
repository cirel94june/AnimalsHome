"""Real local Unix stream + synthetic manager state, never actual Codex."""
import asyncio
import json
from pathlib import Path
import pytest
import tg_codex_runtime as r
import tg_codex_supervisor as sup
from tg_codex_lease import Lease
import tg_codex_transport as t
from test_tg_codex_transport import plan, events


def make_lease(tmp_path):
    p=tmp_path/"profile"
    p.mkdir(mode=0o700)
    f=p/"sdk.lease"
    f.write_bytes(b"idle\n")
    f.chmod(0o600)
    return Lease(p),f


class Manager:
    def __init__(self):
        self.current=r.UnitState("inactive",0,"","")
        self.done=asyncio.Event()
        self.requests=[]
    async def state(self):
        return self.current
    @staticmethod
    def empty(s):
        return s.active=="inactive" and s.main_pid==0


def test_real_local_stream_protocol_and_cleanup(tmp_path):
    lease,marker=make_lease(tmp_path)
    async def scenario():
        m=Manager()
        async def handler(reader,writer):
            m.current=r.UnitState("active",123,"group","invocation-a")
            try:
                writer.write(r.READY)
                await writer.drain()
                rows=events()
                for method,index in [("initialize",0),("initialized",None),("thread/start",1),("turn/start",2)]:
                    item=json.loads(await reader.readline())
                    m.requests.append(item["method"])
                    assert item["method"]==method
                    if index is not None:
                        writer.write(json.dumps(rows[index]).encode()+b"\n")
                        await writer.drain()
                for item in rows[3:]:
                    writer.write(json.dumps(item).encode()+b"\n")
                await writer.drain()
                assert await reader.read()==b""
            finally:
                writer.close()
                await writer.wait_closed()
                m.current=r.UnitState("inactive",0,"","")
                m.done.set()
        path=str(tmp_path/"s")
        server=await asyncio.start_unix_server(handler,path)
        try:
            async def connect():
                return await asyncio.open_unix_connection(path,limit=r.LIMIT)
            b=r.Backend(_connect=connect,_state=m.state,_empty=m.empty)
            s=sup.Supervisor(b,lease)
            result=await t.execute(plan(),model="gpt-fixture",cwd="/isolated",
                isolated_process=lambda:s.process(lambda:True),
                check_runtime=lambda:True,authorize_turn=lambda:True)
            assert result.text=="Hello!"
            assert m.done.is_set() and marker.read_bytes()==b"idle\n"
            assert m.requests==["initialize","initialized","thread/start","turn/start"]
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(scenario())


@pytest.mark.parametrize("kind",["wrong_handshake","no_handshake","connect_failure"])
def test_uncertain_activation_never_releases_persistent_lease(tmp_path,kind):
    lease,marker=make_lease(tmp_path)
    async def scenario():
        m=Manager()
        async def handler(reader,writer):
            if kind=="wrong_handshake":
                writer.write(b"!"*len(r.READY))
                await writer.drain()
            writer.close()
            await writer.wait_closed()
        path=str(tmp_path/"s")
        server=await asyncio.start_unix_server(handler,path)
        try:
            async def connect():
                if kind=="connect_failure":
                    raise OSError("fixture")
                return await asyncio.open_unix_connection(path,limit=r.LIMIT)
            s=sup.Supervisor(r.Backend(_connect=connect,_state=m.state,_empty=m.empty),lease)
            with pytest.raises(sup.Refused,match="cleanup"):
                async with s.process(lambda:True):
                    pytest.fail("unconfirmed")
            assert s.poisoned and marker.read_bytes()==b"active\n"
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(scenario())


def test_new_invocation_never_counts_as_cleanup(tmp_path):
    lease,marker=make_lease(tmp_path)
    async def scenario():
        m=Manager()
        async def handler(reader,writer):
            m.current=r.UnitState("active",123,"group","invocation-a")
            writer.write(r.READY)
            await writer.drain()
            await reader.read()
            m.current=r.UnitState("inactive",0,"","invocation-b")
            writer.close()
            await writer.wait_closed()
            m.done.set()
        path=str(tmp_path/"s")
        server=await asyncio.start_unix_server(handler,path)
        try:
            async def connect():
                return await asyncio.open_unix_connection(path,limit=r.LIMIT)
            s=sup.Supervisor(r.Backend(_connect=connect,_state=m.state,_empty=m.empty),lease)
            with pytest.raises(sup.Refused,match="cleanup"):
                async with s.process(lambda:True):
                    pass
            assert s.poisoned and marker.read_bytes()==b"active\n"
            await asyncio.wait_for(m.done.wait(),1)
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(scenario())


def test_existing_unit_refuses_without_connect(tmp_path):
    lease,marker=make_lease(tmp_path)
    async def scenario():
        m=Manager()
        m.current=r.UnitState("active",123,"group","invocation-a")
        async def connect():
            pytest.fail("unexpected connect")
        s=sup.Supervisor(r.Backend(_connect=connect,_state=m.state,_empty=m.empty),lease)
        with pytest.raises(sup.Refused,match="cleanup"):
            async with s.process(lambda:True):
                pytest.fail("busy")
        assert marker.read_bytes()==b"active\n"
    asyncio.run(scenario())


def test_unit_state_not_stopped_or_wrong_group_never_empty():
    assert not r.empty_group(r.UnitState("active",123,"","a"))
    assert not r.empty_group(r.UnitState("failed",123,"","a"))
    assert not r.empty_group(r.UnitState("inactive",0,"/other","a"))

# Exercise the launcher itself with a real inherited listening FD and a
# harmless executable. Only the test process substitutes installation paths.
def test_launcher_peer_and_fixed_exec_environment(tmp_path):
    import os
    import socket
    import subprocess
    import sys
    runner=Path(__file__).resolve().parent/"ops/tg-codex-runtime/runner.py"
    fake=tmp_path/"fixture-sdk"
    fake.write_text("#!/usr/bin/python3\nimport os,sys,json\nprint(json.dumps({'argv':sys.argv[1:],'env':dict(os.environ),'cwd':os.getcwd()}),flush=True)\n")
    fake.chmod(0o700)
    script="""import importlib.util,os,pwd,sys,types
spec=importlib.util.spec_from_file_location('runner',sys.argv[1])
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
fd=int(sys.argv[2])
if fd!=3:os.dup2(fd,3)
os.environ['LISTEN_PID']=str(os.getpid())
os.environ['LISTEN_FDS']='1'
r.BINARY=sys.argv[3]
r.STATE=r.WORKSPACE=sys.argv[4]
r.pwd.getpwnam=lambda _: types.SimpleNamespace(pw_uid=os.getuid()+int(sys.argv[5]))
r.verify_account=lambda:True
sys.exit(r.main())
"""
    for mismatch in (0,1):
        path=str(tmp_path/("launch-"+str(mismatch)))
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            listener.bind(path)
            listener.listen(1)
            proc=subprocess.Popen([sys.executable,"-c",script,str(runner),str(listener.fileno()),str(fake),str(tmp_path),str(mismatch)],
                pass_fds=(listener.fileno(),),env={"PATH":"/usr/bin:/bin","UNRELATED_FIXTURE":"do-not-inherit"},
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                    client.settimeout(4)
                    client.connect(path)
                    with client.makefile("rb") as reader:
                        first=reader.readline()
                        if mismatch:
                            assert first==b""
                            assert proc.wait(timeout=4)==3
                        else:
                            assert first==r.READY
                            payload=json.loads(reader.readline())
                            assert payload["argv"][-2:]==["app-server","--stdio"]
                            overrides=payload["argv"][:-2]
                            assert overrides[::2]==["-c"]*(len(overrides)//2)
                            assert 'forced_login_method="chatgpt"' in overrides[1::2]
                            assert 'features.shell_tool=false' in overrides[1::2]
                            assert 'features.plugins=false' in overrides[1::2]
                            assert 'features.apps=false' in overrides[1::2]
                            assert 'web_search="disabled"' in overrides[1::2]
                            assert payload["cwd"]==str(tmp_path)
                            assert payload["env"]["CODEX_HOME"]==str(tmp_path/"profile")
                            assert "UNRELATED_FIXTURE" not in payload["env"]
                            assert proc.wait(timeout=4)==0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()


def test_launcher_rejects_missing_activation():
    import importlib.util
    from unittest.mock import patch
    runner=Path(__file__).resolve().parent/"ops/tg-codex-runtime/runner.py"
    spec=importlib.util.spec_from_file_location("tg_runner_fixture",runner)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with patch.dict("os.environ",{},clear=True):
        assert module.main()==2
