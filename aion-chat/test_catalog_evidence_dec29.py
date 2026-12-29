import asyncio,json,tempfile,pathlib,sys,types,time,importlib
import codex_models as c
import relay_models as r

def test_native_snapshot():
    old=(c._TRUSTED,c._LIST_META,c._LAST_FAILURE,c._trusted_copy_path,c._read_cache)
    with tempfile.TemporaryDirectory() as td:
        p=pathlib.Path(td)/"trusted.json"
        try:
            c._TRUSTED=None;c._LIST_META=None;c._LAST_FAILURE=False
            c._trusted_copy_path=lambda:p
            c._read_cache=lambda:[{"id":"stale","name":"Stale","vision":False}]
            assert c.current_catalog()[0]["id"]=="stale"
            assert c.catalog_state()["status"]=="cached"
            rows,cursor,count=c._parse_page({"data":[{"id":"option","model":"gpt-test","displayName":"Test","hidden":False,"inputModalities":["text","image"]},{"id":"hidden","model":"gpt-hidden","displayName":"Hidden","hidden":True}],"nextCursor":"more"})
            assert rows==[{"id":"gpt-test","name":"Test","vision":True}] and cursor=="more" and count==2
            assert c._parse_page({"data":[],"nextCursor":None})==([],None,0)
            for bad in ({"data":[{}]},{"data":[],"nextCursor":False}):
                try:c._parse_page(bad);assert False
                except RuntimeError:pass
            c._TRUSTED=rows;c._LIST_META={"source":"model_list","checked_at":int(time.time())}
            c._save_copy(rows,meta=c._LIST_META)
            assert c.catalog_evidence("stale")["status"]=="not_listed"
            assert c.catalog_evidence("gpt-test")["status"]=="listed"
            c._TRUSTED=None;c._LIST_META=None
            assert c.current_catalog()==rows and c.catalog_state()["source"]=="model_list"
            c._mark_refresh_failure()
            assert c.catalog_evidence("gpt-test")["status"]=="stale" and c.current_catalog()==rows
            c._TRUSTED=None;c._LIST_META=None
            assert c.current_catalog()==rows and c.catalog_state()["refresh_failed"]
        finally:
            c._TRUSTED,c._LIST_META,c._LAST_FAILURE,c._trusted_copy_path,c._read_cache=old

def test_relay_observation_is_credential_bound():
    url=r.models_url("https://example.test/v1")
    r._DIRECTORY_OBSERVATIONS.clear()
    assert r.catalog_evidence(str(url).removesuffix("/models"),"key1","old")["status"]=="unknown"
    r._observe(url,"key1",r._complete_directory({"data":[{"id":"new"}]}))
    assert r.catalog_evidence("https://example.test/v1","key1","new")["status"]=="listed"
    assert r.catalog_evidence("https://example.test/v1","key1","old")["status"]=="not_listed"
    assert r.catalog_evidence("https://example.test/v1","key2","old")["status"]=="unknown"
    assert r.catalog_evidence("https://else.test/v1","key1","old")["status"]=="unknown"
    assert r._complete_directory({"data":[]})==set()
    assert r._complete_directory({"data":[{"id":"new"}],"has_more":True}) is None
    assert r._complete_directory({"data":[{"id":"new"},{}]}) is None
    r._observe(url,"key1",None)
    assert r.catalog_evidence("https://example.test/v1","key1","old")["status"]=="stale"
    r._observe(url,"key1",set())
    assert r.catalog_evidence("https://example.test/v1","key1","new")["status"]=="not_listed"
    assert "key1" not in repr(r._DIRECTORY_OBSERVATIONS)
    r._DIRECTORY_OBSERVATIONS.clear()
def test_actual_refresh_consumes_all_pages_and_failure_keeps_previous():
    old=(c._TRUSTED,c._LIST_META,c._LAST_FAILURE,c._trusted_copy_path,c._read_cache,c.sync_models,asyncio.create_subprocess_exec)
    old_provider=sys.modules.get("ai_providers")
    class Proc:
        def __init__(self,fail=False):
            self.returncode=None;self.stdin=self.stdout=self;self.lines=[];self.requests=[];self.fail=fail
        def write(self,raw):
            msg=json.loads(raw);self.requests.append(msg)
            if msg.get("id")==1: result={}
            elif msg.get("id")==2:
                result={"data":[{"id":"opt-a","model":"gpt-a","displayName":"A","hidden":False}],"nextCursor":"page2"}
            elif msg.get("id")==3:
                if self.fail:
                    self.lines.append(json.dumps({"id":3,"error":{"code":-1}}).encode()+b"\n");return
                result={"data":[{"id":"opt-b","model":"gpt-b","displayName":"B","hidden":False}],"nextCursor":None}
            else:return
            self.lines.append(json.dumps({"id":msg["id"],"result":result}).encode()+b"\n")
        async def drain(self):pass
        async def readline(self):return self.lines.pop(0) if self.lines else b""
        def close(self):self.returncode=0
        async def wait(self):self.returncode=0;return 0
    with tempfile.TemporaryDirectory() as td:
        try:
            c._TRUSTED=None;c._LIST_META=None;c._LAST_FAILURE=False
            c._trusted_copy_path=lambda:pathlib.Path(td)/"trusted.json"
            c._read_cache=lambda:[{"id":"old-cache","name":"Old","vision":False}]
            c.sync_models=lambda:[]
            sys.modules["ai_providers"]=types.SimpleNamespace(_CODEX_SCRIPT="fake",_build_codex_chat_environment=lambda **kw:{})
            first=Proc()
            async def spawn(*args,**kwargs):return first
            asyncio.create_subprocess_exec=spawn
            assert [m["id"] for m in asyncio.run(c.refresh())]==["gpt-a","gpt-b"]
            assert first.requests[-1]["params"]["cursor"]=="page2"
            assert c.catalog_evidence("old-cache")["status"]=="not_listed"
            second=Proc(fail=True)
            async def spawn2(*args,**kwargs):return second
            asyncio.create_subprocess_exec=spawn2
            try:asyncio.run(c.refresh());assert False
            except RuntimeError:pass
            assert [m["id"] for m in c.current_catalog()]==["gpt-a","gpt-b"]
            assert c.catalog_state()["status"]=="stale" and c.catalog_state()["refresh_failed"]
        finally:
            c._TRUSTED,c._LIST_META,c._LAST_FAILURE,c._trusted_copy_path,c._read_cache,c.sync_models,asyncio.create_subprocess_exec=old
            if old_provider is None:sys.modules.pop("ai_providers",None)
            else:sys.modules["ai_providers"]=old_provider

if __name__=="__main__":
    test_actual_refresh_consumes_all_pages_and_failure_keeps_previous()
    test_native_snapshot()
    test_relay_observation_is_credential_bound()
    print("catalog fixtures PASS")
