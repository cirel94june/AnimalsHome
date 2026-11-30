import asyncio
import json

import aiosqlite
import group_reactions as gr
from safe_live_stream import KnownCommandStreamFilter
from stream_safety import describe_failure


def test_protocol_is_optional_standalone_and_not_visible():
    clean, names = gr.extract("哈哈！\n[群点赞:小克]\n[群点赞：小克]\n[群点赞:狐狸]\n[群点赞:狗蛋]")
    assert clean == "哈哈！" and names == [("小克","❤️"), ("狐狸","❤️")]
    assert gr.extract("引用 [群点赞:小克]")[1] == []
    assert gr.extract("```txt\n[群点赞:小克]\n```")[1] == []
    for f in (gr.ReactionStreamFilter(), KnownCommandStreamFilter()):
        text = "".join(f.feed(x) for x in ("哈", "[群", "点赞:", "小克", "]", "哈哈"))
        assert text == "哈哈哈"


def test_persistent_same_room_likes(tmp_path):
    path = tmp_path / "chat.db"
    async def scenario():
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY,type TEXT)")
            await db.execute("CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY,room_id TEXT,sender TEXT,content TEXT,attachments TEXT)")
            await db.executemany("INSERT INTO chatroom_rooms VALUES (?,?)",[("g","group"),("p","private"),("g2","group")])
            await db.executemany("INSERT INTO chatroom_messages VALUES (?,?,?,?,?)",[
                ("m","g","aion","hello",json.dumps([{"type":"reply_usage","calls":1}])),
                ("self","g","connor","me","[]"),("other","g2","ai3","elsewhere","[]"),
                ("bad","g","ai3","failed",json.dumps([{"type":"chatroom_reply_failure"}])),
                ("private","p","aion","private","[]")])
            await db.commit()
        msgs=[{"id":"m","sender":"aion","room_id":"g"},
              {"id":"self","sender":"connor","room_id":"g"},
              {"id":"other","sender":"ai3","room_id":"g2"},
              {"id":"bad","sender":"ai3","room_id":"g","attachments":[{"type":"chatroom_reply_failure"}]}]
        events=[]
        async def publish(m): events.append(m)
        args=dict(room_id="g",speaker="connor",messages=msgs,names={"aion":"小克","connor":"狐狸","ai3":"狗蛋"},
                  allowed=True,get_db=lambda:aiosqlite.connect(path),publish=publish)
        assert await gr.apply("[群点赞:小克]",**args)==("",True)
        assert await gr.apply("[群点赞:小克]",**args)==("",True)
        assert len(events)==1
        assert events[0]["attachments"]==[{"type":"reply_usage","calls":1},{"type":"group_reactions","items":[{"actor":"connor","emoji":"❤️"}]}]
        assert await gr.apply("[群点赞:狗蛋]\n[群点赞:狐狸]",**args)==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"allowed":False})==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"room_id":"p","messages":[{"id":"private","sender":"aion","room_id":"p"}]})==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"speaker":"ai3"})==("",True)
        async with aiosqlite.connect(path) as db:
            rows=await (await db.execute("SELECT id,attachments FROM chatroom_messages")).fetchall()
        saved={k:json.loads(v) for k,v in rows}
        assert gr.entries(saved["m"])=={"connor":"❤️","ai3":"❤️"}
        assert saved["private"]==saved["other"]==saved["self"]==[]
        assert await gr.apply("[群表情:#1|(>_<)]",**args)==("",True)
        assert await gr.apply("[群表情:#1|]",**args)==("",True)
        async def owner(emoji):
            return await gr.set_reaction(room_id="g",msg_id="m",speaker="user",emoji=emoji,
                get_db=args["get_db"],publish=publish)
        assert await owner("😂")
        assert await owner("ฅ^•ﻌ•^ฅ")
        assert gr.entries(events[-1]["attachments"])=={"ai3":"❤️","user":"ฅ^•ﻌ•^ฅ"}
        assert await owner("")
        assert gr.entries(events[-1]["attachments"])=={"ai3":"❤️"}
        assert "小克" in gr.prompt_context(msgs,"g",args["names"])
        assert "other" not in gr.prompt_context(msgs,"g",args["names"])
    asyncio.run(scenario())


def test_media_errors_have_specific_reason():
    assert "媒体附件" in describe_failure("HTTP 500: get file data failed: media conversion requires ...")
    assert "线路那边出错" in describe_failure("HTTP 500: internal server error")


def test_reaction_context_and_legacy():
    atts=[{"type":"group_likes","actors":["connor"]},{"type":"group_reactions","items":[{"actor":"ai3","emoji":"(¬_¬)"}]}]
    assert gr.entries(atts)=={"connor":"❤️","ai3":"(¬_¬)"}
    ctx=gr.prompt_context([{"id":"m","room_id":"g","sender":"aion","content":"hello","attachments":atts}], "g", {"aion":"小克","connor":"狐狸","ai3":"狗蛋"})
    assert "狐狸 ❤️" in ctx and "狗蛋 (¬_¬)" in ctx
    assert gr.extract("[群表情:#1|🐔]")[1]==[("#1","🐔")]
    assert gr.extract("[群表情:#1|]")[1]==[("#1","")]
    for f in (gr.ReactionStreamFilter(), KnownCommandStreamFilter()):
        assert "".join(f.feed(x) for x in ("哈","[群","表情:#1|","😂","]","哈"))=="哈哈"


def test_owner_route_cannot_impersonate_animal_and_parallel_updates(tmp_path,monkeypatch):
    import routes.chatroom as routes
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    path=tmp_path/"chat.db"
    async def setup():
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE chatroom_rooms(id TEXT PRIMARY KEY,type TEXT)")
            await db.execute("CREATE TABLE chatroom_messages(id TEXT PRIMARY KEY,room_id TEXT,sender TEXT,content TEXT,attachments TEXT)")
            await db.executemany("INSERT INTO chatroom_rooms VALUES (?,?)",[("g","group"),("p","private")])
            await db.executemany("INSERT INTO chatroom_messages VALUES (?,?,?,?,?)",[("m","g","aion","hi","[]"),("p","p","aion","private","[]")])
            await db.commit()
    asyncio.run(setup())
    monkeypatch.setattr(routes,"get_db",lambda:aiosqlite.connect(path))
    async def publish(*args): pass
    monkeypatch.setattr(routes,"broadcast_synced",publish)
    app=FastAPI()
    app.include_router(routes.router)
    client=TestClient(app)
    url="/api/chatroom/rooms/g/messages/m/reaction"
    result=client.put(url,json={"emoji":"(>_<)","actor":"connor"})
    assert result.status_code==200, result.text
    assert gr.entries(result.json()["message"]["attachments"])=={"user":"(>_<)"}
    assert client.put("/api/chatroom/rooms/p/messages/p/reaction",json={"emoji":"😂"}).status_code==404
    assert client.put(url,json={"emoji":"a"*41}).status_code==400
    async def parallel():
        async def cast(speaker,emoji):
            return await gr.set_reaction(room_id="g",msg_id="m",speaker=speaker,emoji=emoji,get_db=routes.get_db,publish=publish)
        assert all(await asyncio.gather(cast("connor","😂"),cast("ai3","🐔")))
    asyncio.run(parallel())
    result=client.put(url,json={"emoji":""})
    assert gr.entries(result.json()["message"]["attachments"])=={"connor":"😂","ai3":"🐔"}
