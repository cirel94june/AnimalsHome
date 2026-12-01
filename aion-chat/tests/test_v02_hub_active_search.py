import asyncio
import sys
import pytest
from datetime import datetime,timezone
from types import SimpleNamespace
import hub_active_search as h


def test_private_hub_routing(monkeypatch):
    monkeypatch.setattr(h, "verified_identity", lambda actor, cfg: "lucien")
    sent=[]
    async def post(base,headers,endpoint,body):
        sent.append((endpoint,body))
        if endpoint.endswith("active-lookup"):
            return [{"id":"m1","content":"old","status":"archived","date_basis":"recorded_at","created_at":"2026-11-29","resolved":True,"resolution":"done"}]
        return [{"id":3,"user_text":"source","ai_text":"reply","created_at":"2026-11-29"}]
    monkeypatch.setattr(h.bridge,"load_config",lambda:{})
    monkeypatch.setattr(h.bridge,"source_ai_for",lambda actor,cfg:"lucien")
    monkeypatch.setattr(h.bridge,"_is_active",lambda cfg:True)
    monkeypatch.setattr(h.bridge,"_owner_rest",lambda cfg:("http://localhost",{}))
    monkeypatch.setattr(h,"_post",post)
    req=SimpleNamespace(query="搬家",range_text="",date_text="今天",mode="relevant",source_id="",history=False,include_detail=True)
    def result(mid,actor,content,ts,score,labels,direct,**kw):
        return SimpleNamespace(memory_id=mid,hit_reasons=labels)
    session=h.LookupSession("ai3")
    rows=asyncio.run(h.search("ai3",[req],result,datetime(2026,11,29,17,tzinfo=timezone.utc),session=session))
    assert [r.memory_id for r in rows]==["hub:m1","hubraw:3"]
    assert "已关闭:done" in rows[0].hit_reasons
    assert all(b["actor"]=="lucien" and b["scene"]=="private" and b["date_from"]=="2026-11-30" for _,b in sent)
    assert sent[0][1]["include_history"]
    req.source_id="hubraw:3"
    asyncio.run(h.search("ai3",[req],result,session=session))
    assert sent[-1][1]["open_id"]==3
    req.source_id="hubraw:999"
    with pytest.raises(ValueError,match="not returned"):
        asyncio.run(h.search("ai3",[req],result,session=session))
    monkeypatch.setattr(h,"verified_identity",lambda actor,cfg:"jasper")
    with pytest.raises(RuntimeError,match="identity changed"):
        asyncio.run(h.search("ai3",[req],result,session=session))
    monkeypatch.setattr(h,"verified_identity",lambda actor,cfg:"lucien")
    req.source_id="chatroom:secret"
    try:
        asyncio.run(h.search("ai3",[req],result))
    except ValueError:
        pass
    else:
        raise AssertionError("non-Hub raw ID accepted")


def test_verified_identity_refuses_disabled_duplicate_and_stale_mapping(monkeypatch):
    aliases={"gpt":"lucien","cloudy":"claude","gemini":"jasper"}
    def canonical(value):
        s=str(value or "").strip().lower()
        return aliases.get(s,s)
    roster=[{"id":"connor","enabled":True,"memory_hub":"lucien"},
            {"id":"ai3","enabled":True,"memory_hub":"jasper"}]
    monkeypatch.setitem(sys.modules,"actors",SimpleNamespace(
        list_actors=lambda include_disabled=True:roster,_hub_identity=canonical))
    monkeypatch.setattr(h.bridge,"source_ai_for",lambda actor,cfg:cfg.get("actors",{}).get(actor,"gpt"))
    assert h.verified_identity("connor",{})=="lucien"
    for cfg in ({"actors":{"connor":"jasper"}},{"actors":{"connor":"gpt","ai3":"lucien"}}):
        with pytest.raises(RuntimeError):
            h.verified_identity("connor",cfg)
    roster[1].update(memory_hub="gpt",enabled=False)
    with pytest.raises(RuntimeError):
        h.verified_identity("connor",{})
    roster[1]["memory_hub"]="jasper"
    roster[0]["enabled"]=False
    with pytest.raises(RuntimeError):
        h.verified_identity("connor",{})
    with pytest.raises(RuntimeError):
        h.verified_identity("missing",{})


def test_current_lookup_does_not_mix_closed_or_archived_and_has_shared_budget(monkeypatch):
    monkeypatch.setattr(h,"verified_identity",lambda actor,cfg:"lucien")
    monkeypatch.setattr(h.bridge,"load_config",lambda:{})
    monkeypatch.setattr(h.bridge,"_is_active",lambda cfg:True)
    monkeypatch.setattr(h.bridge,"_owner_rest",lambda cfg:("http://localhost",{}))
    sent=[]
    async def post(base,headers,endpoint,body):
        sent.append(body)
        return [{"id":"active","status":"active","content":"current"},
                {"id":"old","status":"archived","content":"old"},
                {"id":"done","status":"active","resolved":True,"content":"completed"}]
    monkeypatch.setattr(h,"_post",post)
    def result(mid,*args,**kw):
        return SimpleNamespace(memory_id=mid)
    req=SimpleNamespace(query="topic",range_text="",date_text="",mode="relevant",source_id="",history=False,include_detail=False)
    session=h.LookupSession("ai3")
    for _ in range(h.MAX_HTTP_REQUESTS):
        rows=asyncio.run(h.search("ai3",[req],result,session=session))
        assert [r.memory_id for r in rows]==["hub:active"]
    assert all(not b["include_history"] for b in sent)
    with pytest.raises(RuntimeError,match="budget exhausted"):
        asyncio.run(h.search("ai3",[req],result,session=session))
    assert len(sent)==h.MAX_HTTP_REQUESTS
