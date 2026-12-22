import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import actors
import memory_hub_bridge
import seat_chat
import routes.chatroom as chatroom_routes

JASPER_SECTIONS = {"identity_core": "我是 Jasper，说话慢一点。", "communication_style": "短句"}


@pytest.fixture
def seats(tmp_path, monkeypatch):
    monkeypatch.setattr(actors, "ACTORS_PATH", tmp_path / "actors.json")
    monkeypatch.setattr(actors, "load_worldbook", lambda: {"ai_name": "小克", "user_name": "Ceci"})
    monkeypatch.setattr(actors, "_connor_name", lambda: "Lucien")
    monkeypatch.setitem(seat_chat.MODELS, "gemini-relay", {"provider": "custom_openai", "model": "gemini-3-pro"})
    actors._save_raw({"seats": {"ai3": {"persona_sections": JASPER_SECTIONS, "model": "gemini-relay"}}})
    return tmp_path


def test_ready_requires_persona_and_own_model(seats):
    actor, model = seat_chat.check_ready("ai3")
    assert actor["name"] == "Jasper" and model == "gemini-relay"
    with pytest.raises(seat_chat.SeatNotReady, match="启用"):
        seat_chat.check_ready("ai4")
    with pytest.raises(seat_chat.SeatNotReady):
        seat_chat.check_ready("connor")  # 前两位不走座位私聊

    data = actors._load_raw()
    data["seats"]["ai3"]["model"] = "已删除的线路"
    actors._save_raw(data)
    assert seat_chat.seat_model("ai3") == ""  # 不存在的模型不能悄悄换成默认模型
    with pytest.raises(seat_chat.SeatNotReady, match="选模型"):
        seat_chat.check_ready("ai3")

    data["seats"]["ai3"]["model"] = "gemini-relay"
    data["seats"]["ai3"]["persona_sections"] = {}
    actors._save_raw(data)
    with pytest.raises(seat_chat.SeatNotReady, match="人设"):
        seat_chat.check_ready("ai3")


def test_history_keeps_only_user_and_this_seat():
    msgs = [
        {"sender": "ai3", "content": "开场白", "created_at": 1},
        {"sender": "user", "content": "在吗", "created_at": 2},
        {"sender": "ai3", "content": "在", "created_at": 3},
        {"sender": "system", "content": "提示", "created_at": 4},
        {"sender": "ai3", "content": "[失败]", "attachments": [{"type": "chatroom_reply_failure"}], "created_at": 5},
        {"sender": "user", "content": "", "attachments": ["/a.png"], "created_at": 6},
    ]
    history = seat_chat._history("ai3", msgs, 30)
    assert [m["role"] for m in history] == ["user", "assistant", "user"]
    assert history[0]["content"].startswith("在吗") and history[2]["content"].startswith("[图片]")


def test_context_has_persona_user_info_and_hub_memory(seats, monkeypatch):
    monkeypatch.setattr(seat_chat, "load_worldbook", lambda: {"user_name": "Ceci", "user_persona": "喜欢猫"})
    ctx = AsyncMock(return_value="[交接卡]\n上次聊到一半的电影\n\n[跨端记忆]\n最近在搬家")
    monkeypatch.setattr(memory_hub_bridge, "context_block", ctx)

    messages = asyncio.run(seat_chat.build_context("ai3", [{"sender": "user", "content": "我回来了", "created_at": 1}], query_text="我回来了",
                                                  chat_id="cr_1_ai3"))
    joined = "\n".join(m["content"] for m in messages)
    assert "我是 Jasper" in joined and "喜欢猫" in joined
    assert "上次聊到一半的电影" in joined and "最近在搬家" in joined
    ctx.assert_awaited_once_with("ai3", "我回来了", "cr_1_ai3", "private")
    assert messages[-1]["role"] == "user" and messages[-1]["content"].startswith("我回来了")


@asynccontextmanager
async def _memory_db():
    async with aiosqlite.connect(":memory:") as db:
        await db.executescript("""
            CREATE TABLE chatroom_rooms (id TEXT PRIMARY KEY, title TEXT, type TEXT, aion_persona TEXT,
                connor_persona TEXT, context_minutes INTEGER DEFAULT 30, ai_chat_rounds INTEGER DEFAULT 3,
                actor TEXT DEFAULT '', created_at REAL, updated_at REAL);
        """)

        @asynccontextmanager
        async def get_db():
            yield db

        yield get_db


def test_create_seat_room_once_per_seat(seats, monkeypatch):
    async def run():
        async with _memory_db() as get_db:
            with patch.object(chatroom_routes, "get_db", get_db), \
                    patch.object(chatroom_routes.manager, "broadcast", new=AsyncMock()):
                body = chatroom_routes.RoomCreate(title="", type="seat_1v1", actor="ai3")
                first = await chatroom_routes.create_room(body)
                assert first["title"] == "和 Jasper 私聊" and first["actor"] == "ai3"
                again = await chatroom_routes.create_room(body)
                assert again["id"] == first["id"]
                with pytest.raises(chatroom_routes.HTTPException):
                    await chatroom_routes.create_room(chatroom_routes.RoomCreate(type="seat_1v1", actor="ai4"))
                with pytest.raises(chatroom_routes.HTTPException):
                    await chatroom_routes.create_room(chatroom_routes.RoomCreate(type="weird"))

    asyncio.run(run())


def test_new_window_opens_another_room_for_the_same_seat(seats, monkeypatch):
    """2026-10-24 小猫：每位 AI 的私聊都能开多个窗口。不带 new_window 回到最近用的那个。"""
    async def run():
        async with _memory_db() as get_db:
            with patch.object(chatroom_routes, "get_db", get_db),                     patch.object(chatroom_routes.manager, "broadcast", new=AsyncMock()):
                first = await chatroom_routes.create_room(chatroom_routes.RoomCreate(title="", type="seat_1v1", actor="ai3"))
                second = await chatroom_routes.create_room(
                    chatroom_routes.RoomCreate(title="周末计划", type="seat_1v1", actor="ai3", new_window=True))
                assert second["id"] != first["id"] and second["title"] == "周末计划" and second["actor"] == "ai3"
                async with get_db() as db:
                    await db.execute("UPDATE chatroom_rooms SET updated_at=? WHERE id=?", (9e12, second["id"]))
                    await db.commit()
                again = await chatroom_routes.create_room(chatroom_routes.RoomCreate(title="", type="seat_1v1", actor="ai3"))
                assert again["id"] == second["id"]  # 最近用的那个

    asyncio.run(run())


def test_init_db_keeps_multiple_seat_windows(tmp_path, monkeypatch):
    """重启不再把同一座位的多个窗口合并，也不再有「一个座位一个房间」的唯一索引。"""
    import sqlite3
    import database
    path = tmp_path / "chat.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE chatroom_rooms (id TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL DEFAULT 'group',
                aion_persona TEXT DEFAULT '', connor_persona TEXT DEFAULT '', context_minutes INTEGER DEFAULT 30,
                ai_chat_rounds INTEGER DEFAULT 3, created_at REAL NOT NULL, updated_at REAL NOT NULL, actor TEXT DEFAULT '');
            CREATE UNIQUE INDEX idx_chatroom_seat_room ON chatroom_rooms(actor) WHERE type='seat_1v1';
            CREATE TABLE chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, sender TEXT NOT NULL,
                content TEXT NOT NULL, attachments TEXT DEFAULT '[]', created_at REAL NOT NULL);
            INSERT INTO chatroom_rooms (id,title,type,actor,created_at,updated_at) VALUES ('r1','和 Jasper 私聊','seat_1v1','ai3',1,1);
            INSERT INTO chatroom_messages (id,room_id,sender,content,created_at) VALUES ('m1','r1','user','a',1);
        """)
    monkeypatch.setattr(database, "DB_PATH", path)
    asyncio.run(database.init_db())
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO chatroom_rooms (id,title,type,actor,created_at,updated_at) VALUES ('r2','x','seat_1v1','ai3',2,2)")
        conn.commit()
    asyncio.run(database.init_db())
    with sqlite3.connect(path) as conn:
        assert sorted(r[0] for r in conn.execute("SELECT id FROM chatroom_rooms WHERE type='seat_1v1'")) == ["r1", "r2"]
        assert conn.execute("SELECT room_id FROM chatroom_messages").fetchall() == [("r1",)]


def _stream(*chunks):
    async def gen(messages, model_key, meta=None, *args, **kwargs):
        assert model_key == "gemini-relay"
        for chunk in chunks:
            yield chunk
    return gen


def test_seat_reply_streams_saves_and_captures_as_seat(seats, monkeypatch):
    saved = {}

    async def save_msg(room_id, sender, content, msg_id=None, attachments=None, **kw):
        saved.update(room_id=room_id, sender=sender, content=content, id=msg_id)
        return dict(saved)

    capture = MagicMock()
    monkeypatch.setattr(seat_chat, "build_context", AsyncMock(return_value=[{"role": "user", "content": "x"}]))
    monkeypatch.setattr(chatroom_routes, "stream_ai", _stream("好呀，", "我在。[NOTE:记得喝水]"))
    monkeypatch.setattr(chatroom_routes, "_save_msg", save_msg)
    monkeypatch.setattr(chatroom_routes, "process_note_commands", AsyncMock(side_effect=lambda t, a: t.replace("[NOTE:记得喝水]", "")))
    monkeypatch.setattr(memory_hub_bridge, "schedule_capture", capture)

    async def run():
        q = asyncio.Queue()
        msgs = [{"sender": "user", "content": "在吗", "created_at": 1}]
        await chatroom_routes._generate_seat_reply("room", {"actor": "ai3"}, msgs, q, 30)
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        return events

    events = asyncio.run(run())
    assert [e["type"] for e in events][0] == "seat_start" and events[-1]["type"] == "seat_done"
    assert all(e.get("actor") == "ai3" for e in events)
    assert saved["sender"] == "ai3" and saved["content"] == "好呀，我在。"
    capture.assert_called_once_with("ai3", "在吗", "好呀，我在。", chat_type="private", chat_id="room", from_owner=True)


def test_seat_group_reply_is_captured_like_xiaoke_and_lucien(seats, monkeypatch):
    """11-03 Hub 窗口：一条狗蛋的群聊回合都没收到。原来座位群聊回复特意不记，现在和小克、Lucien 一样记。"""
    async def save_msg(room_id, sender, content, msg_id=None, attachments=None, **kw):
        return {"room_id": room_id, "sender": sender, "content": content, "id": msg_id}

    capture = MagicMock()
    monkeypatch.setattr(seat_chat, "build_context", AsyncMock(return_value=[{"role": "user", "content": "x"}]))
    monkeypatch.setattr(seat_chat, "merged_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(chatroom_routes, "stream_ai", _stream("我也在！"))
    monkeypatch.setattr(chatroom_routes, "_save_msg", save_msg)
    monkeypatch.setattr(memory_hub_bridge, "schedule_capture", capture)
    msgs = [{"sender": "user", "content": "大家好", "created_at": 1}, {"sender": "aion", "content": "嗨", "created_at": 2}]
    asyncio.run(chatroom_routes._generate_seat_reply("grp", {"actor": ""}, msgs, asyncio.Queue(), 30, actor="ai3", group=True))
    capture.assert_called_once_with("ai3", "大家好", "我也在！", chat_type="group", chat_id="grp", from_owner=True)


def test_seat_reply_without_model_explains_instead_of_switching(seats, monkeypatch):
    data = actors._load_raw()
    data["seats"]["ai3"]["model"] = ""
    actors._save_raw(data)
    failure = AsyncMock()
    stream = MagicMock()
    monkeypatch.setattr(chatroom_routes, "_save_chatroom_generation_failure", failure)
    monkeypatch.setattr(chatroom_routes, "stream_ai", stream)
    asyncio.run(chatroom_routes._generate_seat_reply("room", {"actor": "ai3"}, [], asyncio.Queue(), 30))
    stream.assert_not_called()
    assert "选模型" in str(failure.await_args.args[2])


def test_seat_reply_stops_if_line_removed_while_reading_memory(seats, monkeypatch):
    async def context_then_delete(actor, msgs, **kw):  # 取 Hub 记忆的那几秒里线路被删
        seat_chat.MODELS.pop("gemini-relay", None)
        return [{"role": "user", "content": "x"}]

    stream = MagicMock()
    failure = AsyncMock()
    monkeypatch.setattr(seat_chat, "build_context", context_then_delete)
    monkeypatch.setattr(chatroom_routes, "stream_ai", stream)
    monkeypatch.setattr(chatroom_routes, "_save_chatroom_reply_failure", failure)
    asyncio.run(chatroom_routes._generate_seat_reply("room", {"actor": "ai3"}, [], asyncio.Queue(), 30))
    stream.assert_not_called()  # 没有换成默认模型去生成
    assert "改动" in failure.await_args.args[3]


def test_seat_reply_provider_error_is_saved_as_seat_failure(seats, monkeypatch):
    async def broken(messages, model_key, meta=None, *a, **kw):
        meta["provider_error"] = "HTTP 401"
        yield "[错误]"

    failure = AsyncMock()
    capture = MagicMock()
    monkeypatch.setattr(seat_chat, "build_context", AsyncMock(return_value=[]))
    monkeypatch.setattr(chatroom_routes, "stream_ai", broken)
    monkeypatch.setattr(chatroom_routes, "_save_chatroom_reply_failure", failure)
    monkeypatch.setattr(memory_hub_bridge, "schedule_capture", capture)
    asyncio.run(chatroom_routes._generate_seat_reply("room", {"actor": "ai3"}, [], asyncio.Queue(), 30))
    assert failure.await_args.args[1] == "ai3" and "401" in failure.await_args.args[3]
    capture.assert_not_called()


def test_actor_model_must_exist(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import config

    monkeypatch.setattr(actors, "ACTORS_PATH", tmp_path / "actors.json")
    monkeypatch.setattr(actors, "load_worldbook", lambda: {})
    monkeypatch.setattr(actors, "_connor_name", lambda: "Lucien")
    monkeypatch.setitem(config.MODELS, "gemini-relay", {"provider": "custom_openai", "model": "g"})
    app = FastAPI()
    app.include_router(actors.router)
    client = TestClient(app)
    assert client.put("/api/actors/ai3", json={"model": "不存在"}).status_code == 400
    assert client.put("/api/actors/ai3", json={"model": "gemini-relay"}).json()["model"] == "gemini-relay"
    assert client.put("/api/actors/ai3", json={"model": ""}).json()["model"] == ""


def test_group_history_names_every_speaker_and_merges_turns(seats):
    import actors
    msgs = [
        {"sender": "user", "content": "今晚吃什么", "created_at": 1},
        {"sender": "aion", "content": "火锅", "created_at": 2},
        {"sender": "connor", "content": "烧烤", "created_at": 3},
        {"sender": "ai3", "content": "本少爷要吃火锅", "created_at": 4},
        {"sender": "user", "content": "那就火锅", "created_at": 5},
    ]
    hist = seat_chat._history("ai3", msgs, 30, group=True, user_name="小猫")
    assert [h["role"] for h in hist] == ["user", "assistant", "user"]
    first = hist[0]["content"]
    assert "【小猫】今晚吃什么" in first and "火锅" in first and "烧烤" in first
    assert "【" + actors.display_name("aion") + "】" in first
    assert hist[1]["content"] == "本少爷要吃火锅"
    # 私聊照旧：只有小猫和自己
    private = seat_chat._history("ai3", msgs, 30)
    assert all("【" not in h["content"] for h in private)
    assert [h["role"] for h in private] == ["user", "assistant", "user"]


def test_group_context_uses_current_family_names_without_legacy_ids(seats, monkeypatch):
    monkeypatch.setattr(seat_chat, "load_worldbook", lambda: {"user_name": "小猫"})
    monkeypatch.setattr(memory_hub_bridge, "context_block", AsyncMock(return_value=""))

    messages = asyncio.run(seat_chat.build_context(
        "ai3", [{"sender": "user", "content": "大家早", "created_at": 1}],
        chat_id="group", group=True,
    ))
    group_rule = next(m["content"] for m in messages if m["content"].startswith("[群聊说明]"))
    assert "当前家庭成员姓名：小猫、小克、Lucien、Jasper" in group_rule
    assert "旧称呼和程序内部标识都不能当作任何人的名字" in group_rule
    assert "connor" not in group_rule.lower()


def test_group_roster_excludes_seats_that_are_not_ready(seats):
    data = actors._load_raw()
    data["seats"].update({
        "ai4": {
            "name": "没有人设",
            "enabled": True,
            "model": "gemini-relay",
            "persona_sections": {},
        },
        "ai5": {
            "name": "没有模型",
            "enabled": True,
            "model": "",
            "persona_sections": JASPER_SECTIONS,
        },
        "ai6": {
            "name": "停用角色",
            "enabled": False,
            "model": "gemini-relay",
            "persona_sections": JASPER_SECTIONS,
        },
    })
    actors._save_raw(data)

    roster = seat_chat._group_roster("小猫")
    assert roster == "小猫、小克、Lucien、Jasper"
    assert "没有人设" not in roster
    assert "没有模型" not in roster
    assert "停用角色" not in roster


def test_group_roster_does_not_fail_open_on_unexpected_readiness_error(seats, monkeypatch):
    original = seat_chat.check_ready

    def broken_ready(actor_id):
        if actor_id == "ai4":
            raise RuntimeError("readiness lookup failed")
        return original(actor_id)

    monkeypatch.setattr(seat_chat, "check_ready", broken_ready)
    with pytest.raises(RuntimeError, match="readiness lookup failed"):
        seat_chat._group_roster("小猫")


def test_ai_initiated_group_reply_does_not_claim_an_old_user_line(seats, monkeypatch):
    """Codex §136 R1：别的 AI 自主叫座位接话时，往回找到的是小猫旧的那句，不能配成新的「小猫回合」记两次。"""
    async def save_msg(room_id, sender, content, msg_id=None, attachments=None, **kw):
        return {"room_id": room_id, "sender": sender, "content": content, "id": msg_id}

    capture = MagicMock()
    monkeypatch.setattr(seat_chat, "build_context", AsyncMock(return_value=[{"role": "user", "content": "x"}]))
    monkeypatch.setattr(seat_chat, "merged_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(chatroom_routes, "stream_ai", _stream("来啦"))
    monkeypatch.setattr(chatroom_routes, "_save_msg", save_msg)
    monkeypatch.setattr(memory_hub_bridge, "schedule_capture", capture)
    msgs = [{"sender": "user", "content": "很久以前的一句", "created_at": 1}, {"sender": "aion", "content": "狗蛋来聊天", "created_at": 9}]
    asyncio.run(chatroom_routes._generate_seat_reply("grp", {"actor": ""}, msgs, asyncio.Queue(), 30, actor="ai3",
                                                     group=True, capture_user_turn=False))
    capture.assert_not_called()


def test_autonomy_group_handoffs_never_capture_a_user_turn():
    import inspect
    import autonomy
    source = inspect.getsource(autonomy._reply_in_group)
    assert source.count("capture_user_turn=False") == 3  # 小克、Lucien、座位三处


def _seat_images(history):
    return [a for m in history for a in m.get("attachments", [])]


def test_seat_images_same_room_two_user_turns_and_merge(seats):
    import copy
    import json
    old = "/cr-uploads/2026-12-02/old.jpg"
    recent = "/cr-uploads/2026-12-02/first.jpg"
    latest = {"type": "image/jpeg", "url": "/cr-uploads/2026-12-02/latest.jpg"}
    private = "/cr-uploads/2026-12-02/private.jpg"
    rows = [
        {"room_id":"g","source":"group","sender":"user","content":"old","attachments":[old]},
        {"room_id":"g","source":"group","sender":"user","content":"first","attachments":json.dumps([recent])},
        {"room_id":"p","source":"private","sender":"user","content":"private","attachments":[private]},
        {"room_id":"g","source":"group","sender":"aion","content":"look","attachments":[private]},
        {"room_id":"g","source":"group","sender":"user","content":"","attachments":[latest, {"type":"link_preview","url":private},
                       "/cr-uploads/../secret.jpg", "https://example.invalid/a.jpg",
                       {"type":"group_reactions","items":[]}]},
        {"room_id":"g","source":"group","sender":"connor","content":"reply"},
    ]
    original = copy.deepcopy(rows)
    hist = seat_chat._history("ai3", rows, 30, group=True, image_room_id="g")
    assert _seat_images(hist) == [recent,latest]
    assert len(hist) == 1  # consecutive human/other actor text folds into one turn
    assert "[图片]" in hist[0]["content"]
    assert rows == original
    assert _seat_images(seat_chat._history("ai3", rows, 30, image_room_id="p")) == [private]
    assert not _seat_images(seat_chat._history("ai3", rows, 30, group=True, image_room_id="g",
                                              include_image_attachments=False))
    assert not _seat_images(seat_chat._history("ai3", rows, 30, group=True, image_room_id="unknown"))


def test_seat_current_upload_reaches_real_multimodal_builder(seats, monkeypatch):
    import ai_providers
    from PIL import Image
    path = seats / "2026-12-02" / "image.jpg"
    path.parent.mkdir()
    Image.new("RGB",(8,8),"red").save(path)
    monkeypatch.setattr(ai_providers,"CODEX_UPLOADS_DIR",seats)
    monkeypatch.setattr(seat_chat,"load_worldbook",lambda:{"user_name":"小猫"})
    monkeypatch.setattr(memory_hub_bridge,"context_block",AsyncMock(return_value=""))
    for group in (False, True):
        rows=[{"sender":"user","content":"","attachments":["/cr-uploads/2026-12-02/image.jpg"]}]
        messages=asyncio.run(seat_chat.build_context("ai3",rows,chat_id="room",group=group))
        if group:
            from group_post import append_group_turn_style
            append_group_turn_style(messages)
        wire=ai_providers.build_multimodal_messages(
            ai_providers._without_context_tags(ai_providers._cache_friendly_order(messages)))
        parts=[p for m in wire if isinstance(m["content"],list) for p in m["content"]]
        images=[p for p in parts if p.get("type")=="image_url"]
        assert len(images)==1 and images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_merged_seat_history_preserves_room_identity_and_excludes_other_seats(monkeypatch):
    import database
    async def run():
        async with _memory_db() as get_db:
            monkeypatch.setattr(database,"get_db",get_db)
            async with get_db() as db:
                await db.executescript("""
                    CREATE TABLE chatroom_messages (id TEXT PRIMARY KEY, room_id TEXT, sender TEXT,
                        content TEXT, attachments TEXT, created_at REAL);
                    INSERT INTO chatroom_rooms(id,type,actor) VALUES
                        ('g','group',''),('p','seat_1v1','ai3'),('other','seat_1v1','ai4');
                    INSERT INTO chatroom_messages VALUES
                        ('1','g','user','group','[]',1),
                        ('2','p','user','own','[]',2),
                        ('3','other','user','other','[]',3);
                """)
            rows=await seat_chat.merged_messages("ai3",15)
            assert [(m["id"],m["room_id"],m["source"]) for m in rows]==[("1","g","group"),("2","p","private")]
            async with get_db() as db:
                await db.executescript("""
                    INSERT INTO chatroom_messages VALUES
                        ('4','g','user','at cutoff','[]',2),
                        ('5','g','user','future','[]',3);
                """)
            before=await seat_chat.merged_messages("ai3",15,group_room_id="g",history_before=2)
            assert [m["id"] for m in before]==["1"]
            before=await seat_chat.merged_messages("ai3",15,history_before=3)
            assert {m["id"] for m in before}=={"1","2","4"}
    asyncio.run(run())


def test_seat_monitor_wakeup_only_uses_explicit_snapshot(seats, monkeypatch):
    ctx=AsyncMock(return_value=[{"role":"user","content":"context"}])
    monkeypatch.setattr(seat_chat,"build_context",ctx)
    monkeypatch.setattr(seat_chat,"merged_messages",AsyncMock(return_value=[]))
    seen=[]
    async def stream(messages, model_key, meta=None):
        seen.extend(messages)
        yield "看到啦"
    monkeypatch.setattr(chatroom_routes,"stream_ai",stream)
    monkeypatch.setattr(chatroom_routes,"_save_msg",AsyncMock(return_value={"id":"m","sender":"ai3","content":"看到啦"}))
    monkeypatch.setattr(memory_hub_bridge,"schedule_capture",MagicMock())
    snapshot="/screenshots/synthetic.jpg"
    asyncio.run(chatroom_routes._generate_seat_reply("room",{"actor":"ai3"},[],asyncio.Queue(),15,
                 extra_prompt="定时查看",extra_attachments=[snapshot]))
    assert ctx.await_args.kwargs["include_image_attachments"] is False
    assert _seat_images(seen)==[snapshot]
