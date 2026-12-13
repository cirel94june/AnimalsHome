import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import memory_hub_bridge as bridge


CALLS: list[tuple[str, dict]] = []
STORED: list[str] = []  # Hub 真正记下的（去重后）
STORED_IDS: set[tuple[str, str]] = set()
HUB_STATE: dict = {}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def fake_hub():
    hub = FastMCP("fake-memory-hub", stateless_http=True)

    @hub.tool()
    def context(source_ai: str = "claude", message: str = "", mode: str = "full", max_chars: int = 3000,
                chat_id: str = "", chat_type: str = "", include_objective: bool = True,
                platform: str = "", background: bool = False) -> str:
        args = {"source_ai": source_ai, "message": message, "mode": mode, "max_chars": max_chars}
        if chat_id:
            args["chat_id"] = chat_id
        if chat_type:
            args["chat_type"] = chat_type
        if not include_objective:
            args["include_objective"] = False
        if platform:
            args["platform"] = platform
        if background:
            args["background"] = True
        CALLS.append(("context", args))
        if message in ("slow", "很慢"):
            time.sleep(2)
        if mode == "handoff":
            return "（暂无交接卡）" if source_ai == "jasper" else f"【交接卡｜上一段在 telegram】{source_ai} 说到一半"
        return json.dumps({"text": f"【最近动态】{source_ai} 在 TG 上陪小猫聊了蜡烛", "metadata": {}}, ensure_ascii=False)

    @hub.tool()
    def capture(action: str = "log", source_ai: str = "claude", user_message: str = "",
                ai_response: str = "", platform: str = "mcp", chat_type: str = "", event_id: str = "",
                chat_id: str = "") -> str:
        args = {"action": action, "source_ai": source_ai, "user_message": user_message,
                "ai_response": ai_response, "platform": platform}
        if chat_type:
            args["chat_type"] = chat_type
        if chat_id:
            args["chat_id"] = chat_id
        CALLS.append(("capture", args))
        if HUB_STATE.get("raw_fail"):
            return json.dumps({"status": "error", "error": "raw_vault_write_failed"})
        if HUB_STATE.get("bad_ack"):
            return json.dumps({"status": "unexpected"})
        # 和真 Hub 一样：同一位 AI + 同一个 event_id 只记一次
        if event_id and (source_ai, event_id) in STORED_IDS:
            return json.dumps({"status": "duplicate", "raw_event_id": 1})
        if event_id:
            STORED_IDS.add((source_ai, event_id))
        STORED.append(user_message)
        if user_message == "很慢" and HUB_STATE.get("slow", True):
            time.sleep(2)
        return json.dumps({"status": "ok"})

    @hub.tool()
    def remember(content: str = "", room: str = "", category: str = "", importance: float = 0.5,
                 source_ai: str = "claude", event_date: str = "", force_create: bool = False,
                 client_request_id: str = "", subject_name: str = "", speaker_name: str = "") -> str:
        args = {"content": content, "source_ai": source_ai, "client_request_id": client_request_id,
                "importance": importance}
        for key, value in (("room", room), ("subject_name", subject_name), ("speaker_name", speaker_name)):
            if value:
                args[key] = value
        CALLS.append(("remember", args))
        if content == "拒收":
            return json.dumps({"status": "error", "error": "empty_content"})
        if client_request_id and (source_ai, client_request_id) in STORED_IDS:
            return json.dumps({"status": "queued", "duplicate": True})
        STORED_IDS.add((source_ai, client_request_id))
        STORED.append(content)
        return json.dumps({"status": "queued"})

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(hub.streamable_http_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "CONFIG_PATH", tmp_path / "memory_hub.json")
    monkeypatch.setattr(bridge, "_cooldown_until", {"read": 0.0, "write": 0.0})
    monkeypatch.setattr(bridge, "_consecutive_failures", {})
    monkeypatch.setattr(bridge, "last_read_status", {})
    monkeypatch.setattr(bridge, "OUTBOX_PATH", tmp_path / "outbox.db")
    monkeypatch.setattr(bridge, "_dropped", 0)
    for key in ("MEMORY_HUB_URL", "MEMORY_HUB_TOKEN", "MEMORY_HUB_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    CALLS.clear()
    STORED.clear()
    STORED_IDS.clear()
    HUB_STATE.clear()
    return tmp_path / "memory_hub.json"


def _write(path: Path, **cfg):
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def test_disabled_by_default_does_nothing():
    assert asyncio.run(bridge.context_block("aion", "你好")) == ""
    assert CALLS == []


def test_context_block_injects_hub_text_for_mapped_actor(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude", "connor": "lucien"})
    block = asyncio.run(bridge.context_block("connor", "今天怎么样"))
    assert "[跨端记忆]" in block  # 第一次聊也算新对话，前面还会附交接卡
    assert "lucien 在 TG 上陪小猫聊了蜡烛" in block
    assert ("context", {"source_ai": "lucien", "message": "今天怎么样", "mode": "incremental", "max_chars": 2500,
                        "chat_type": "private", "platform": "aionshome"}) in CALLS


def test_context_block_passes_chat_id_to_incremental_only(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude"})
    asyncio.run(bridge.context_block("aion", "后来呢", "conv_123"))
    modes = {c[1]["mode"]: c[1] for c in CALLS if c[0] == "context"}
    assert modes["incremental_receipt"]["chat_id"] == "conv_123"
    assert "chat_id" not in modes["handoff"]  # 交接卡跨对话读，不带对话编号


def test_handoff_block_reads_own_card_and_hides_empty(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude", "ai3": "jasper"})
    block = asyncio.run(bridge.handoff_block("aion"))
    assert block.startswith("[交接卡]") and "claude 说到一半" in block
    assert CALLS[-1] == ("context", {"source_ai": "claude", "message": "", "mode": "handoff", "max_chars": 1500,
                                     "chat_type": "private", "include_objective": False, "platform": "aionshome"})
    assert asyncio.run(bridge.handoff_block("ai3")) == ""


def test_handoff_only_at_start_of_a_new_session(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude"})
    first = asyncio.run(bridge.context_block("aion", "我回来了"))
    assert first.startswith("[交接卡]") and "[跨端记忆]" in first  # 从没聊过 → 新对话

    assert asyncio.run(bridge.capture_turn("aion", "我回来了", "欢迎回来"))
    CALLS.clear()
    second = asyncio.run(bridge.context_block("aion", "继续"))
    assert "[交接卡]" not in second and [c[1]["mode"] for c in CALLS] == ["incremental"]

    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 安静了 31 分钟
        conn.execute("UPDATE activity SET last_ts=last_ts-31*60")
    assert asyncio.run(bridge.context_block("aion", "又来了")).startswith("[交接卡]")


def test_new_session_rule():
    assert bridge.is_new_session(None)
    assert bridge.is_new_session(1000, now=1000 + 31 * 60)
    assert not bridge.is_new_session(1000, now=1000 + 5 * 60)


def test_activity_keeps_recent_private_turns_only(isolated_config, monkeypatch):
    monkeypatch.setattr(bridge, "RECENT_TURNS_KEEP", 2)
    for i in range(3):
        bridge._enqueue("aion", f"问{i}", f"答{i}", "private")
    bridge._enqueue("aion", "群里", "嗯", "group")
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        turns = conn.execute("SELECT user_message FROM recent_turns ORDER BY id").fetchall()
        last_ts, private_ts = conn.execute("SELECT last_ts, last_private_ts FROM activity").fetchone()
    assert turns == [("问1",), ("问2",)]
    assert last_ts >= private_ts > 0  # 群聊更新活跃时间，但不算私聊


def test_unmapped_actor_is_skipped(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude"})
    assert asyncio.run(bridge.context_block("connor", "hi")) == ""
    assert CALLS == []


def test_capture_turn_logs_with_platform_and_identity(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)
    ok = asyncio.run(bridge.capture_turn("aion", "我到家了", "欢迎回来", chat_type="group"))
    assert ok
    assert CALLS[-1] == ("capture", {"action": "log", "source_ai": "claude", "user_message": "我到家了",
                                     "ai_response": "欢迎回来", "platform": "aionshome-group",
                                     "chat_type": "private_group"})


def test_private_capture_says_it_is_private(fake_hub, isolated_config):
    """Hub #145：靠 chat_type 判断这轮回复算不算讲过梦，总是写明。"""
    _write(isolated_config, enabled=True, url=fake_hub)
    assert asyncio.run(bridge.capture_turn("aion", "我到家了", "欢迎回来"))
    assert CALLS[-1][1]["chat_type"] == "private" and CALLS[-1][1]["platform"] == "aionshome"


def test_schedule_capture_strips_tool_commands(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)

    async def run():
        bridge.schedule_capture("aion", "放首歌", "好呀[MUSIC:晴天]")
        await asyncio.gather(*list(bridge._background_tasks))

    asyncio.run(run())
    assert CALLS[-1][1]["ai_response"] == "好呀"


def test_unreachable_hub_fails_fast_and_cools_down(isolated_config):
    _write(isolated_config, enabled=True, url=f"http://127.0.0.1:{_free_port()}/mcp")
    started = time.monotonic()
    assert asyncio.run(bridge.context_block("aion", "hi")) == ""
    assert time.monotonic() - started < 7
    assert bridge._in_cooldown()
    assert asyncio.run(bridge.capture_turn("aion", "a", "b")) is False


def test_slow_hub_times_out_without_blocking_chat(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, context_timeout_seconds=0.5)
    started = time.monotonic()
    assert asyncio.run(bridge.context_block("aion", "slow")) == ""
    assert time.monotonic() - started < 1.5


def test_one_slow_read_does_not_pause_everyone(isolated_config):
    """11-01：群里几位同时取记忆，一次超时就让所有人 60 秒都取不到。现在连续两次才停 15 秒，成功一次就清零。"""
    cfg = {"failure_cooldown_seconds": 15.0}
    bridge._trip(cfg, TimeoutError(), "read")
    assert not bridge._in_cooldown()
    bridge._succeeded("read")
    bridge._trip(cfg, TimeoutError(), "read")
    assert not bridge._in_cooldown()
    bridge._trip(cfg, TimeoutError(), "read")
    assert bridge._in_cooldown()
    assert bridge._cooldown_until["read"] - time.monotonic() <= 15.0


def test_default_wait_fits_a_real_hub_call():
    assert bridge._DEFAULT_CONFIG["context_timeout_seconds"] >= 10
    assert bridge._DEFAULT_CONFIG["failure_cooldown_seconds"] <= 20


def test_syslog_sees_whether_hub_memory_arrived(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, context_timeout_seconds=4)
    block = asyncio.run(bridge.context_block("aion", "今天怎么样", "conv_1"))
    status = bridge.read_status("aion", "conv_1")
    assert status["status"] == "ok" and status["chars"] > 0 and block
    assert "content" not in status and "text" not in status  # 只有状态，没有记忆内容
    _write(isolated_config, enabled=True, url=fake_hub, context_timeout_seconds=0.5)
    asyncio.run(bridge.context_block("aion", "slow", "conv_2"))
    assert bridge.read_status("aion", "conv_2")["status"] == "timeout"
    assert bridge.read_status("aion", "conv_1")["status"] == "ok"  # 别的窗口不受影响
    assert bridge.read_status("connor", "conv_1") is None


def test_syslog_counts_the_handoff_card_too(fake_hub, isolated_config, monkeypatch):
    """Codex §122 L2：交接卡取到了、incremental 为空，原来显示成「没有相关 / 0 字」。"""
    _write(isolated_config, enabled=True, url=fake_hub, context_timeout_seconds=4)

    async def empty_incremental(cfg, actor, message, chat_id="", chat_type="private", **kw):
        bridge._note_read(actor, chat_id, "empty", started=time.monotonic())
        return ""

    monkeypatch.setattr(bridge, "_incremental_block", empty_incremental)
    block = asyncio.run(bridge.context_block("aion", "我回来了", "conv_9"))
    status = bridge.read_status("aion", "conv_9")
    assert block.startswith("[交接卡]")
    assert status["status"] == "ok" and status["chars"] == len(block) and status["handoff_chars"] == len(block)


def test_unwrap_text_handles_nested_result_payload():
    nested = json.dumps({"result": json.dumps({"text": "  记忆正文  ", "metadata": {}}, ensure_ascii=False)}, ensure_ascii=False)
    assert bridge._unwrap_text(nested) == "记忆正文"
    assert bridge._unwrap_text("纯文本") == "纯文本"


def test_env_overrides_config(isolated_config, monkeypatch):
    _write(isolated_config, enabled=False, url="")
    monkeypatch.setenv("MEMORY_HUB_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("MEMORY_HUB_ENABLED", "true")
    monkeypatch.setenv("MEMORY_HUB_TOKEN", "secret")
    cfg = bridge.load_config()
    assert cfg["enabled"] and cfg["url"] == "http://127.0.0.1:1/mcp"
    assert bridge._headers(cfg)["Authorization"] == "Bearer secret"


def _rows():
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        return conn.execute("SELECT user_message, state, attempts FROM outbox ORDER BY id").fetchall()


def test_capture_survives_hub_outage_and_is_resent_later(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=f"http://127.0.0.1:{_free_port()}/mcp")
    assert asyncio.run(bridge.capture_turn("aion", "我到家了", "欢迎回来")) is False
    assert _rows() == [("我到家了", "pending", 1)]
    assert asyncio.run(bridge.capture_turn("aion", "第二句", "嗯")) is False  # 冷却中：只落盘
    assert bridge.outbox_stats()["pending"] == 2
    # Hub 恢复、冷却结束、到了重试时间
    _write(isolated_config, enabled=True, url=fake_hub)
    bridge._cooldown_until["write"] = 0.0
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 测试里用换地址模拟「断线又恢复」，把记录指向恢复后的同一个 Hub
        conn.execute("UPDATE outbox SET next_at=0, hub=?", (bridge.hub_id(bridge.load_config()),))
    assert asyncio.run(bridge.drain_outbox()) == 2
    assert [c[1]["user_message"] for c in CALLS if c[0] == "capture"] == ["我到家了", "第二句"]
    assert _rows() == []


def test_raw_vault_failure_ack_keeps_outbox_pending_and_retries(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)
    HUB_STATE["raw_fail"] = True
    assert asyncio.run(bridge.capture_turn("aion", "原文暂时写不进去", "嗯")) is False
    assert _rows() == [("原文暂时写不进去", "pending", 1)]
    assert STORED == []

    HUB_STATE["raw_fail"] = False
    bridge._cooldown_until["write"] = 0.0
    _make_due()
    assert asyncio.run(bridge.drain_outbox()) == 1
    assert _rows() == []
    assert STORED == ["原文暂时写不进去"]


def test_unknown_capture_ack_is_not_treated_as_delivery(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)
    HUB_STATE["bad_ack"] = True
    assert asyncio.run(bridge.capture_turn("aion", "回执不认识", "嗯")) is False
    assert _rows() == [("回执不认识", "pending", 1)]
    assert STORED == []

    HUB_STATE["bad_ack"] = False
    bridge._cooldown_until["write"] = 0.0
    _make_due()
    assert asyncio.run(bridge.drain_outbox()) == 1
    assert _rows() == []
    assert STORED == ["回执不认识"]


def test_capture_that_may_have_arrived_is_resent_and_hub_dedupes(fake_hub, isolated_config):
    # 超时要长于握手（Windows 上本机握手可能超过 0.5s）、短于服务端的 2s 卡顿
    _write(isolated_config, enabled=True, url=fake_hub, capture_timeout_seconds=1.5)
    assert asyncio.run(bridge.capture_turn("aion", "很慢", "嗯")) is False
    assert _rows() == [("很慢", "pending", 1)]  # 带编号：不再卡在「不确定」
    time.sleep(2.2)  # 等第一次提交在 Hub 那边真正完成
    assert STORED == ["很慢"]

    bridge._cooldown_until["write"] = 0.0
    _make_due()
    HUB_STATE["slow"] = False
    assert asyncio.run(bridge.drain_outbox()) == 1  # Hub 回 duplicate，算送达
    assert _rows() == [] and STORED == ["很慢"]  # 只记了一次
    first, second = [c for c in CALLS if c[0] == "capture"][-2:]
    assert first[1]["user_message"] == second[1]["user_message"] == "很慢"


def test_each_turn_gets_its_own_event_id(isolated_config):
    bridge._enqueue("aion", "a", "b", "private")
    bridge._enqueue("aion", "a", "b", "private")  # 内容一样也是两轮
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        ids = [r[0] for r in conn.execute("SELECT event_id FROM outbox")]
    assert len(set(ids)) == 2 and all(i.startswith("aionshome-") for i in ids)


def test_legacy_row_without_event_id_is_not_resent(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, capture_timeout_seconds=1.5)
    bridge._enqueue("aion", "很慢", "嗯", "private")
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET event_id=''")  # 升级前入队的记录
    assert asyncio.run(bridge.drain_outbox()) == 0
    assert _rows() == [("很慢", "uncertain", 0)]
    bridge._cooldown_until["write"] = 0.0
    CALLS.clear()
    assert asyncio.run(bridge.drain_outbox()) == 0
    assert CALLS == [] and bridge.outbox_stats()["uncertain"] == 1


def test_restart_mid_send(isolated_config):
    _write(isolated_config, enabled=True, url="http://127.0.0.1:1/mcp")
    bridge._enqueue("aion", "有编号", "b", "private")
    bridge._enqueue("aion", "旧记录", "b", "private")
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET state='sending'")
        conn.execute("UPDATE outbox SET event_id='' WHERE user_message='旧记录'")
    bridge.recover_outbox()
    assert _rows() == [("有编号", "pending", 0), ("旧记录", "uncertain", 0)]


def test_old_database_gets_event_id_column(isolated_config):
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 升级前的表结构
        conn.execute(
            "CREATE TABLE outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, user_message TEXT NOT NULL,"
            " ai_response TEXT NOT NULL, chat_type TEXT NOT NULL, created_at REAL NOT NULL,"
            " attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,"
            " state TEXT NOT NULL DEFAULT 'pending', last_error TEXT NOT NULL DEFAULT '')"
        )
        conn.execute("INSERT INTO outbox (actor, user_message, ai_response, chat_type, created_at, state)"
                     " VALUES ('aion','旧','b','private',1,'uncertain')")
    bridge._enqueue("aion", "新", "b", "private")
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        rows = conn.execute("SELECT user_message, event_id FROM outbox ORDER BY id").fetchall()
    assert rows[0] == ("旧", "") and rows[1][1].startswith("aionshome-")


def test_queued_turn_keeps_the_identity_it_was_queued_with(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=f"http://127.0.0.1:{_free_port()}/mcp", actors={"ai3": "jasper"})
    assert asyncio.run(bridge.capture_turn("ai3", "Jasper 听到的话", "嗯")) is False  # Hub 断线，排队
    # 之后把 ai3 改绑成另一位，Hub 也恢复了
    _write(isolated_config, enabled=True, url=fake_hub, actors={"ai3": "someone_else"})
    bridge._cooldown_until["write"] = 0.0
    _make_due()
    asyncio.run(bridge.drain_outbox())
    assert _rows() == [("Jasper 听到的话", "held", 1)]  # 换了 Hub 地址：不发到新 Hub

    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 同一个 Hub 时：仍按入队时的身份发
        conn.execute("UPDATE outbox SET state='pending', hub=?", (bridge.hub_id(bridge.load_config()),))
    assert asyncio.run(bridge.drain_outbox()) == 1
    sent = [c[1] for c in CALLS if c[0] == "capture"][-1]
    assert sent["source_ai"] == "jasper" and sent["user_message"] == "Jasper 听到的话"


def test_hub_switch_during_a_drain_never_sends_to_the_wrong_hub(isolated_config, monkeypatch):
    hub_a, hub_b = "http://127.0.0.1:1/a/mcp", "http://127.0.0.1:1/b/mcp"
    _write(isolated_config, enabled=True, url=hub_a, actors={"aion": "claude"})
    bridge._enqueue("aion", "for hub A", "b", "private")
    sent = []

    async def fake_send(cfg, row, *, receipt=None):
        sent.append((cfg["url"], row["user_message"]))
        if len(sent) == 1:  # 发第一条的过程中：配置换成 Hub B，并且又来了一轮（记的是 B）
            _write(isolated_config, enabled=True, url=hub_b, actors={"aion": "claude"})
            bridge._enqueue("aion", "for hub B", "b", "private")
        return "ok", ""

    monkeypatch.setattr(bridge, "_send_capture", fake_send)
    asyncio.run(bridge.drain_outbox())
    assert sent == [(hub_a, "for hub A")]  # B 的那条没有被发到 A
    assert _rows() == [("for hub B", "pending", 0)]
    asyncio.run(bridge.drain_outbox())  # 下一批用新配置
    assert sent[-1] == (hub_b, "for hub B") and _rows() == []


def test_held_rows_go_back_when_their_hub_is_configured_again(isolated_config, monkeypatch):
    hub_a, hub_b = "http://127.0.0.1:1/a/mcp", "http://127.0.0.1:1/b/mcp"
    _write(isolated_config, enabled=True, url=hub_a, actors={"aion": "claude"})
    bridge._enqueue("aion", "A 的", "b", "private")
    sent = []

    async def fake_send(cfg, row, *, receipt=None):
        sent.append((cfg["url"], row["user_message"]))
        return "ok", ""

    monkeypatch.setattr(bridge, "_send_capture", fake_send)
    _write(isolated_config, enabled=True, url=hub_b, actors={"aion": "claude"})
    asyncio.run(bridge.drain_outbox())
    assert sent == [] and _rows() == [("A 的", "held", 0)]
    _write(isolated_config, enabled=True, url=hub_a, actors={"aion": "claude"})  # 又换回 A
    asyncio.run(bridge.drain_outbox())
    assert sent == [(hub_a, "A 的")] and _rows() == []


def test_hub_fingerprint_keeps_path_case_and_slashes():
    fp = lambda url: bridge.hub_id({"url": url})
    assert fp("HTTPS://Example.TEST/TenantA/mcp") == fp("https://example.test/TenantA/mcp")
    assert fp("https://example.test/TenantA/mcp") != fp("https://example.test/tenanta/mcp")
    assert fp("https://example.test/mcp?k=AbC") != fp("https://example.test/mcp?k=abc")
    assert fp("https://example.test/mcp/") != fp("https://example.test/mcp")


def test_hub_url_with_credentials_is_refused(isolated_config, monkeypatch):
    _write(isolated_config, enabled=True, url="https://Alice:Secret@hub.example/mcp")
    assert bridge._is_active(bridge.load_config()) is False
    assert asyncio.run(bridge.capture_turn("aion", "a", "b")) is False and CALLS == []
    # 即使到了指纹这一步，大小写不同的账号也不会被当成同一个
    assert bridge.hub_id({"url": "https://Alice:Secret@hub.example/mcp"}) != \
        bridge.hub_id({"url": "https://alice:secret@hub.example/mcp"})
    assert bridge.hub_id({"url": "https://HUB.example:8443/mcp"}) == bridge.hub_id({"url": "https://hub.example:8443/mcp"})


@pytest.mark.parametrize("url", ["https://example.test/mcp/", "https://example.test/TenantA/mcp",
                                 "https://example.test/mcp?key=AbC"])
@pytest.mark.parametrize("start_state", ["pending", "sending", "held"])
def test_old_fingerprint_rows_are_held_until_confirmed(isolated_config, monkeypatch, url, start_state):
    import sqlite3
    _write(isolated_config, enabled=True, url=url, actors={"aion": "claude"})
    bridge._enqueue("aion", "升级前的一句", "b", "private")
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 模拟 b78241e 写下的旧格式指纹
        conn.execute("UPDATE outbox SET hub=?, state=?", (bridge._legacy_hub_id_v1(url), start_state))
        (event_id,) = conn.execute("SELECT event_id FROM outbox").fetchone()
    sent = []

    async def fake_send(cfg, row, *, receipt=None):
        sent.append((row["source_ai"], row["event_id"], row["user_message"]))
        return "ok", ""

    monkeypatch.setattr(bridge, "_send_capture", fake_send)
    bridge.recover_outbox()
    for _ in range(3):
        asyncio.run(bridge.drain_outbox())
    assert sent == [] and _rows() == [("升级前的一句", "held", 0)]  # 不猜目标
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        (reason,) = conn.execute("SELECT last_error FROM outbox").fetchone()
    assert "rebind-legacy" in reason  # 给出可以操作的恢复办法

    with pytest.raises(ValueError):
        bridge.rebind_legacy_held("https://example.test/other")  # 不是当前地址：拒绝
    assert bridge.rebind_legacy_held(url) == 1
    asyncio.run(bridge.drain_outbox())
    assert sent == [("claude", event_id, "升级前的一句")] and _rows() == []  # 原身份、原编号


def test_legacy_rows_for_another_hub_stay_held(isolated_config, monkeypatch):
    import sqlite3
    _write(isolated_config, enabled=True, url="https://example.test/b/mcp", actors={"aion": "claude"})
    bridge._enqueue("aion", "属于 A 的", "b", "private")
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET hub=?", (bridge._legacy_hub_id_v1("https://example.test/a/mcp"),))
    assert bridge.rebind_legacy_held("https://example.test/b/mcp") == 0
    asyncio.run(bridge.drain_outbox())
    assert _rows() == [("属于 A 的", "held", 0)]


def test_legacy_row_without_identity_is_not_guessed(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)
    bridge._enqueue("aion", "旧", "b", "private")
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET source_ai='', platform='', hub=''")
    assert asyncio.run(bridge.drain_outbox()) == 0
    assert _rows() == [("旧", "uncertain", 0)] and not [c for c in CALLS if c[0] == "capture"]


def test_same_identity_is_sent_in_order(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude", "ai3": "jasper"})
    bridge._enqueue("aion", "第一句", "b", "private")
    bridge._enqueue("aion", "第二句", "b", "private")
    bridge._enqueue("ai3", "别人的", "b", "private")
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:  # 第一句在等重试
        conn.execute("UPDATE outbox SET next_at=? WHERE user_message='第一句'", (time.time() + 3600,))
    assert asyncio.run(bridge.drain_outbox()) == 1
    assert [c[1]["user_message"] for c in CALLS if c[0] == "capture"] == ["别人的"]  # 第二句不插队，别人不受影响
    _make_due()
    assert asyncio.run(bridge.drain_outbox()) == 2
    assert [c[1]["user_message"] for c in CALLS if c[0] == "capture"][-2:] == ["第一句", "第二句"]


def _make_due():
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET next_at=0")


def test_read_failure_does_not_block_writes(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub)
    bridge._cooldown_until["read"] = time.monotonic() + 60
    assert asyncio.run(bridge.context_block("aion", "hi")) == ""
    assert asyncio.run(bridge.capture_turn("aion", "我到家了", "欢迎回来")) is True


def test_outbox_is_bounded(isolated_config, monkeypatch):
    _write(isolated_config, enabled=True, url="http://127.0.0.1:1/mcp")
    monkeypatch.setattr(bridge, "OUTBOX_MAX", 2)
    assert bridge._enqueue("aion", "1", "x", "private") and bridge._enqueue("aion", "2", "x", "private")
    assert bridge._enqueue("aion", "3", "x", "private") is None
    assert bridge.outbox_stats() == {"pending": 2, "uncertain": 0, "held": 0, "dropped": 1}


def test_chatroom_reply_pairs_with_its_own_trigger_message():
    history = [
        {"sender": "user", "content": "第一句"},
        {"sender": "aion", "content": "回第一句"},
        {"sender": "user", "content": "第二句"},
        {"sender": "connor", "content": "Lucien 先回了"},
        {"sender": "system", "content": "提示"},
    ]
    assert bridge.paired_user_message(history, "aion") == "第二句"
    assert bridge.paired_user_message(history, "connor") == ""  # 已经回过，主动/后续消息不配对
    assert bridge.paired_user_message(history + [{"sender": "ai3", "content": "Jasper"}], "aion") == "第二句"
    assert bridge.paired_user_message(history[:2], "aion") == ""
    assert bridge.paired_user_message([{"sender": "user", "content": "", "attachments": ["/a.png"]}], "aion") == "[图片]"


def test_hub_id_keeps_ipv6_brackets_apart_from_port():
    with_port = bridge.hub_id({"url": "http://[2001:db8::1]:8080/mcp"})
    other_host = bridge.hub_id({"url": "http://[2001:db8::1:8080]/mcp"})
    assert with_port != other_host
    assert bridge.hub_id({"url": "http://[2001:DB8::1]:8080/mcp"}) == with_port


def test_continuity_chat_type_is_sent_and_groups_never_read_handoff(fake_hub, isolated_config):
    """Hub 跨端接续（memory-hub #85）：带上私聊 / 群聊；群聊即使是新一段也不读交接卡（交接卡写给一对一的自己）。"""
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude"})
    CALLS.clear()
    group = asyncio.run(bridge.context_block("aion", "大家好", "room_1", "private_group"))
    assert "[交接卡]" not in group and "[跨端记忆]" in group
    assert [c[1]["mode"] for c in CALLS] == ["incremental_receipt"] and CALLS[0][1]["chat_type"] == "private_group"
    CALLS.clear()
    private = asyncio.run(bridge.context_block("aion", "我回来了", "conv_1"))
    assert private.startswith("[交接卡]")
    modes = {c[1]["mode"]: c[1] for c in CALLS}
    assert modes["incremental_receipt"]["chat_type"] == "private"
    assert modes["handoff"]["chat_type"] == "private" and modes["handoff"]["include_objective"] is False
    CALLS.clear()
    asyncio.run(bridge.context_block("aion", "x", "conv_1", "weird"))  # 不认识的按私聊
    assert all(c[1]["chat_type"] == "private" for c in CALLS)


def test_chatrooms_tell_hub_which_rooms_are_groups(monkeypatch):
    import chatroom
    import inspect
    src = {name: inspect.getsource(getattr(chatroom, name)) for name in
           ("build_aion_group_context", "build_connor_group_context", "build_connor_1v1_context")}
    assert 'memory_hub_chat_type="private_group"' in src["build_aion_group_context"]
    assert 'memory_hub_chat_type="private_group"' in src["build_connor_group_context"]
    assert 'memory_hub_chat_type="private"' in src["build_connor_1v1_context"]


# ── AI 明确要记的事（Hub remember，2026-10-20 约定）──

def _remember(actor="ai3", items=None, key="cm_1_s"):
    async def run():
        queued = bridge.schedule_remember(actor, items or [], request_key=key)
        await asyncio.gather(*list(bridge._background_tasks))
        return queued
    return asyncio.run(run())


def _seat_hub(isolated_config, url):
    _write(isolated_config, enabled=True, url=url, actors={"ai3": "jasper", "aion": "claude"})


def test_remember_sends_one_fact_with_identity_and_fixed_request_id(fake_hub, isolated_config):
    _seat_hub(isolated_config, fake_hub)
    queued = _remember(items=[{"content": "小猫喜欢吃芒果", "room": "preferences", "speaker_name": "小猫",
                               "subject_name": "小猫", "importance": 0.75}])
    assert queued == ["小猫喜欢吃芒果"]
    assert CALLS[-1] == ("remember", {"content": "小猫喜欢吃芒果", "source_ai": "jasper",
                                      "client_request_id": "aionshome-mem-cm_1_s-0", "importance": 0.75,
                                      "room": "preferences", "subject_name": "小猫", "speaker_name": "小猫"})
    assert _rows() == []


def test_remember_never_targets_living_room_and_caps_length_and_importance(fake_hub, isolated_config):
    _seat_hub(isolated_config, fake_hub)
    _remember(items=[{"content": "长" * 300, "room": "living_room", "importance": 5}])
    args = CALLS[-1][1]
    assert "room" not in args and len(args["content"]) == 200 and args["importance"] == 0.8


def test_remember_dedupes_punctuation_variants_and_caps_per_reply(fake_hub, isolated_config):
    _seat_hub(isolated_config, fake_hub)
    queued = _remember(items=[{"content": c} for c in ("小猫喜欢芒果", "小猫喜欢芒果！", "一", "二", "三")])
    assert queued == ["小猫喜欢芒果", "一", "二"]
    assert _remember(items=[{"content": "小猫 喜欢芒果。"}], key="cm_2_s") == []  # 下一条回复里又记同一件事
    assert [c[1]["content"] for c in CALLS if c[0] == "remember"] == ["小猫喜欢芒果", "一", "二"]


def test_remember_survives_hub_outage_with_same_request_id(fake_hub, isolated_config):
    _seat_hub(isolated_config, f"http://127.0.0.1:{_free_port()}/mcp")
    assert _remember(items=[{"content": "小猫怕打雷"}]) == ["小猫怕打雷"]
    assert _rows() == [("", "pending", 1)]
    _seat_hub(isolated_config, fake_hub)
    bridge._cooldown_until["write"] = 0.0
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        conn.execute("UPDATE outbox SET next_at=0, hub=?", (bridge.hub_id(bridge.load_config()),))
    assert asyncio.run(bridge.drain_outbox()) == 1
    assert asyncio.run(bridge.drain_outbox()) == 0
    sent = [c[1] for c in CALLS if c[0] == "remember"]
    assert sent[-1]["client_request_id"] == "aionshome-mem-cm_1_s-0" and STORED == ["小猫怕打雷"]


def test_rejected_memory_is_parked_and_does_not_block_the_queue(fake_hub, isolated_config):
    _seat_hub(isolated_config, fake_hub)
    _remember(items=[{"content": "拒收"}])
    assert asyncio.run(bridge.capture_turn("ai3", "我到家了", "欢迎回来"))  # 同一身份后面的对话照常送达
    import sqlite3
    with sqlite3.connect(bridge.OUTBOX_PATH) as conn:
        assert conn.execute("SELECT kind, state, last_error FROM outbox").fetchall() == [
            ("remember", "uncertain", "Hub 拒收：empty_content")]


def test_remember_skipped_without_hub_identity_or_when_writes_off(fake_hub, isolated_config):
    _write(isolated_config, enabled=True, url=fake_hub, actors={"aion": "claude"})
    assert not bridge.can_remember("ai3") and _remember(items=[{"content": "x"}]) == []
    _write(isolated_config, enabled=True, url=fake_hub, actors={"ai3": "jasper"}, capture_enabled=False)
    assert _remember(items=[{"content": "x"}]) == [] and not CALLS


def test_remember_outcome_tells_duplicate_from_full_queue_and_unavailable(isolated_config, monkeypatch):
    _seat_hub(isolated_config, f"http://127.0.0.1:{_free_port()}/mcp")
    monkeypatch.setattr(bridge, "_kick_drain", lambda: None)
    outcome = {}
    assert bridge.schedule_remember("ai3", [{"content": "小猫怕打雷"}], request_key="a", outcome=outcome) == ["小猫怕打雷"]
    assert outcome == {"duplicate": 0, "failed": ""}
    assert bridge.schedule_remember("ai3", [{"content": "小猫怕打雷！"}], request_key="b", outcome=outcome) == []
    assert outcome == {"duplicate": 1, "failed": ""}  # 记过了：正常，不算失败
    monkeypatch.setattr(bridge, "OUTBOX_MAX", 1)  # 队列里已有上面那条，满了
    assert bridge.schedule_remember("ai3", [{"content": "小猫喜欢下雨"}], request_key="c", outcome=outcome) == []
    assert outcome["failed"] == "full"
    assert bridge.schedule_remember("ai4", [{"content": "x"}], request_key="d", outcome=outcome) == []
    assert outcome["failed"] == "unavailable"  # ai4 没有 Hub 身份


class _FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code, self.text = status_code, text


def _fake_httpx(monkeypatch, status_code, posts):
    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            posts.append((url, json, headers))
            # A successful transfer needs the Hub's storage acknowledgement.
            return _FakeResponse(status_code, '{"status":"buffered"}' if status_code == 200 else "")

    monkeypatch.setattr(bridge, "_http_client", FakeClient)  # 只换主人钥匙那条 REST，MCP 照常


def test_group_turn_from_xiaomao_goes_through_owner_rest(fake_hub, isolated_config, monkeypatch):
    """Hub #131：群里小猫说的那一轮走 REST + 主人钥匙 + sender_type=owner + chat_id，Hub 才认得出是她。"""
    _write(isolated_config, enabled=True, url=fake_hub, token="shared-token")
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", "owner-secret")
    posts = []
    _fake_httpx(monkeypatch, 200, posts)

    async def run():
        bridge.schedule_chatroom_capture("connor", "我今天去爬山了", "好厉害", "group", "cr_group1")
        await asyncio.gather(*list(bridge._background_tasks))
    asyncio.run(run())
    assert len(posts) == 1
    url, body, headers = posts[0]
    assert url == fake_hub[: -len("/mcp")] + "/api/capture/log"
    assert headers["Authorization"] == "Bearer owner-secret"
    assert body["sender_type"] == "owner" and body["chat_id"] == "cr_group1" and body["event_id"]
    assert body["platform"] == "aionshome-group" and body["chat_type"] == "private_group"
    assert body["ai_id"] == "lucien" and "sender_id" not in body
    assert not [c for c in CALLS if c[0] == "capture"]  # 没再走 MCP
    with closing_outbox() as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_private_turns_and_missing_owner_key_stay_on_mcp_with_chat_id(fake_hub, isolated_config, monkeypatch):
    _write(isolated_config, enabled=True, url=fake_hub)
    monkeypatch.delenv("MEMORY_HUB_OWNER_SECRET", raising=False)
    posts = []
    _fake_httpx(monkeypatch, 200, posts)

    async def run():
        bridge.schedule_chatroom_capture("connor", "在吗", "在", "group", "cr_group1")  # 没有主人钥匙
        await asyncio.gather(*list(bridge._background_tasks))
        bridge.schedule_chatroom_capture("connor", "晚安", "晚安", "connor_1v1", "cr_private")  # 私聊
        await asyncio.gather(*list(bridge._background_tasks))
    asyncio.run(run())
    assert posts == []
    captures = [c[1] for c in CALLS if c[0] == "capture"]
    assert [c.get("chat_id") for c in captures] == ["cr_group1", "cr_private"]
    assert all("sender_type" not in c for c in captures)


def test_rejected_owner_key_falls_back_to_shared_key(fake_hub, isolated_config, monkeypatch):
    _write(isolated_config, enabled=True, url=fake_hub)
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", "wrong")
    posts = []
    _fake_httpx(monkeypatch, 403, posts)

    async def run():
        bridge.schedule_chatroom_capture("aion", "我回来啦", "欢迎", "group", "cr_group1")
        await asyncio.gather(*list(bridge._background_tasks))
    asyncio.run(run())
    assert len(posts) == 1
    assert [c[1].get("chat_id") for c in CALLS if c[0] == "capture"] == ["cr_group1"]  # 照常记下，只是认不出是她


def closing_outbox():
    import sqlite3
    from contextlib import closing
    return closing(sqlite3.connect(bridge.OUTBOX_PATH))


def test_read_log_is_written_once_after_the_handoff_card_is_merged(fake_hub, isolated_config, monkeypatch, caplog):
    """Codex §128 L1：原来在交接卡合并前就记日志，交接卡取到了日志却写 empty 0字。"""
    import logging
    _write(isolated_config, enabled=True, url=fake_hub, context_timeout_seconds=4)

    async def empty_incremental(cfg, actor, message, chat_id="", chat_type="private", **kw):
        bridge._note_read(actor, chat_id, "empty", started=time.monotonic())
        return ""

    monkeypatch.setattr(bridge, "_incremental_block", empty_incremental)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        block = asyncio.run(bridge.context_block("aion", "我回来了", "conv_9"))
    lines = [r.getMessage() for r in caplog.records if "取记忆" in r.getMessage()]
    assert len(lines) == 1
    assert "aion/conv_9：ok" in lines[0] and f"{len(block)}字" in lines[0] and "含交接卡" in lines[0]
    assert "交接卡】" not in lines[0]  # 只有状态、字数，没有内容


def test_tool_only_replies_still_write_the_syslog():
    """Codex §128：只有搜记忆 / 巡逻指令、没有文字时提前返回，系统日志那条原来不发。"""
    from pathlib import Path
    source = (Path(__file__).resolve().parent / "routes" / "chatroom.py").read_text(encoding="utf-8")
    assert source.count("# 只有搜记忆 / 巡逻指令时也写系统日志") == 3


def _owner_row_after(monkeypatch, isolated_config, fake_hub, post, **cfg):
    """排一条群里小猫的回合，用给定的 post 行为补传一次，返回 outbox 里这条的 (state, next_at, last_error)。"""
    _write(isolated_config, enabled=True, url=fake_hub, **cfg)
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", "owner-secret")

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            return await post()

    monkeypatch.setattr(bridge, "_http_client", FakeClient)
    assert bridge._enqueue("connor", "我今天去爬山了", "好厉害", "group", chat_id="cr_g", from_owner=True)
    asyncio.run(bridge.drain_outbox())
    with closing_outbox() as conn:
        return conn.execute("SELECT state, next_at, last_error FROM outbox").fetchall()


@pytest.mark.parametrize("status", [302, 307])
def test_redirect_is_not_counted_as_delivered(fake_hub, isolated_config, monkeypatch, status):
    """Codex §129 M1：3xx 原来算送达、删掉记录，其实 Hub 没收到。"""
    async def post():
        return _FakeResponse(status)
    rows = _owner_row_after(monkeypatch, isolated_config, fake_hub, post)
    assert len(rows) == 1 and rows[0][0] == "pending" and rows[0][1] > time.time()
    assert "跳转" in rows[0][2]


@pytest.mark.parametrize("status", [408, 429, 503])
def test_rate_limit_and_timeouts_are_retried_not_parked(fake_hub, isolated_config, monkeypatch, status):
    """Codex §129 M2：429 原来当永久拒收停放，以后再也不重发。"""
    async def post():
        return _FakeResponse(status)
    rows = _owner_row_after(monkeypatch, isolated_config, fake_hub, post)
    assert len(rows) == 1 and rows[0][0] == "pending" and rows[0][1] > time.time()


def test_whole_request_has_one_deadline(fake_hub, isolated_config, monkeypatch):
    """Codex §129 M3：Hub 一点点慢慢回时没有总时限，会一直占着补传锁。"""
    async def post():
        await asyncio.sleep(5)  # 比总时限长得多
        return _FakeResponse(200)
    started = time.monotonic()
    rows = _owner_row_after(monkeypatch, isolated_config, fake_hub, post, capture_timeout_seconds=0.3)
    assert time.monotonic() - started < 3
    assert len(rows) == 1 and rows[0][0] == "pending"  # 不确定送到没有：保留，同一个 event_id 稍后重发
