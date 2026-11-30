import asyncio
from datetime import datetime,timezone
from types import SimpleNamespace
import hub_active_search as h


def test_private_hub_routing(monkeypatch):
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
    rows=asyncio.run(h.search("ai3",[req],result,datetime(2026,11,29,17,tzinfo=timezone.utc)))
    assert [r.memory_id for r in rows]==["hub:m1","hubraw:3"]
    assert "已关闭:done" in rows[0].hit_reasons
    assert all(b["actor"]=="lucien" and b["scene"]=="private" and b["date_from"]=="2026-11-30" for _,b in sent)
    assert sent[0][1]["include_history"]
    req.source_id="hubraw:3"
    asyncio.run(h.search("ai3",[req],result))
    assert sent[-1][1]["open_id"]==3
    req.source_id="chatroom:secret"
    try:
        asyncio.run(h.search("ai3",[req],result))
    except ValueError:
        pass
    else:
        raise AssertionError("non-Hub raw ID accepted")
