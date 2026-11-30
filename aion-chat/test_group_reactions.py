import asyncio
import json

import aiosqlite
import group_reactions as gr
from safe_live_stream import KnownCommandStreamFilter
from stream_safety import describe_failure


def test_protocol_is_optional_standalone_and_not_visible():
    clean, names = gr.extract("哈哈！\n[群点赞:小克]\n[群点赞：小克]\n[群点赞:狐狸]\n[群点赞:狗蛋]")
    assert clean == "哈哈！" and names == ["小克", "狐狸"]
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
        assert events[0]["attachments"]==[{"type":"reply_usage","calls":1},{"type":"group_likes","actors":["connor"]}]
        assert await gr.apply("[群点赞:狗蛋]\n[群点赞:狐狸]",**args)==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"allowed":False})==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"room_id":"p","messages":[{"id":"private","sender":"aion","room_id":"p"}]})==("",False)
        assert await gr.apply("[群点赞:小克]",**{**args,"speaker":"ai3"})==("",True)
        async with aiosqlite.connect(path) as db:
            rows=await (await db.execute("SELECT id,attachments FROM chatroom_messages")).fetchall()
        saved={k:json.loads(v) for k,v in rows}
        assert saved["m"][1]["actors"]==["connor","ai3"]
        assert saved["private"]==saved["other"]==saved["self"]==[]
    asyncio.run(scenario())


def test_media_errors_have_specific_reason():
    assert "媒体附件" in describe_failure("HTTP 500: get file data failed: media conversion requires ...")
    assert "线路那边出错" in describe_failure("HTTP 500: internal server error")
