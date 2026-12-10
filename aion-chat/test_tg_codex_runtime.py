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
