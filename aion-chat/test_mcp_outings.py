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

import actors
import config
import mcp_client
import mcp_outings

POSTS: list[str] = []
SEEN_HEADERS: list[str] = []


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def forum():
    hub = FastMCP("fake-forum", stateless_http=True)

    @hub.tool()
    def read_posts() -> str:
        """看看论坛最新的帖子"""
        return "1. 今天的晚霞好看吗\n2. 有人在玩新出的解谜游戏吗"

    @hub.tool()
    def reply(post_id: int, text: str) -> str:
        """回复一个帖子"""
        POSTS.append(f"{post_id}:{text}")
        return "回复成功"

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


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_client, "MCP_SERVERS_PATH", tmp_path / "mcp_servers.json")
    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": []}), encoding="utf-8")
    monkeypatch.setattr(actors, "ACTORS_PATH", tmp_path / "actors.json")
    monkeypatch.setattr(actors, "load_worldbook", lambda: {"ai_name": "小克"})
    monkeypatch.setattr(actors, "_connor_name", lambda: "Lucien")
    monkeypatch.setattr(mcp_outings, "load_worldbook", lambda: {"user_name": "Ceci"})
    monkeypatch.setitem(config.MODELS, "relay-gemini", {"provider": "custom_openai", "model": "g",
                                                        "base_url": "https://relay.example/v1", "api_key": "k"})
    monkeypatch.setitem(config.MODELS, "Codex-test", {"provider": "codex_cli", "model": "gpt"})
    actors._save_raw({"seats": {"ai3": {"model": "relay-gemini", "persona_sections": {"identity_core": "Jasper 的人设"}},
                                "connor": {"model": "Codex-test"}}})
    POSTS.clear()
    return tmp_path


def test_save_list_update_delete_and_headers_never_returned(env):
    t = mcp_outings.save_tool({"name": "小论坛", "url": "https://forum.example/mcp", "description": "大家聊天的地方",
                               "autonomy": True, "actors": ["ai3"], "headers": "Authorization: Bearer secret-token"})
    assert t["header_names"] == ["Authorization"] and "secret-token" not in json.dumps(mcp_outings.list_tools())
    with pytest.raises(ValueError, match="同名"):
        mcp_outings.save_tool({"name": "小论坛", "url": "https://x.example/mcp"})
    # 编辑时 headers=None 表示不改
    mcp_outings.save_tool({"name": "论坛", "url": "https://forum.example/mcp", "headers": None, "autonomy": False},
                          original_name="小论坛")
    raw = json.loads(mcp_client.MCP_SERVERS_PATH.read_text(encoding="utf-8"))["servers"]
    assert raw[0]["name"] == "论坛" and raw[0]["headers"] == {"Authorization": "Bearer secret-token"}
    assert mcp_outings.delete_tool("论坛") and not mcp_outings.list_tools()


@pytest.mark.parametrize("bad, message", [
    ({"name": "", "url": "https://a.example"}, "名字"),
    ({"name": "a", "url": "ftp://a"}, "http"),
    ({"name": "a", "url": "https://a.example", "type": "stdio"}, "类型"),
    ({"name": "a", "url": "https://a.example", "headers": "没有冒号"}, "名字: 值"),
])
def test_bad_input(env, bad, message):
    with pytest.raises(ValueError, match=message):
        mcp_outings.save_tool(bad)


def test_places_respect_enabled_autonomy_and_actor_list(env):
    mcp_outings.save_tool({"name": "论坛", "url": "https://a.example/mcp", "autonomy": True})
    mcp_outings.save_tool({"name": "游戏", "url": "https://b.example/mcp", "autonomy": True, "actors": ["connor"]})
    mcp_outings.save_tool({"name": "关着的", "url": "https://c.example/mcp", "autonomy": True, "enabled": False})
    mcp_outings.save_tool({"name": "只能手动", "url": "https://d.example/mcp", "autonomy": False})
    assert [p["name"] for p in mcp_outings.places_for("ai3")] == ["论坛"]
    assert [p["name"] for p in mcp_outings.places_for("connor")] == ["论坛", "游戏"]
    assert [p["name"] for p in mcp_outings.places_for("ai3", autonomy_only=False)] == ["论坛", "只能手动"]


def test_tool_model_needs_api_line(env):
    assert mcp_outings.tool_model_for("ai3") == "relay-gemini"
    assert mcp_outings.tool_model_for("connor") == "Codex-test"  # Codex 走文字协议
    assert mcp_outings.tool_model_for("aion") == ""  # 没选模型


def test_outing_runs_tools_over_real_connection_and_reports(env, forum):
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "description": "大家聊天的地方", "autonomy": True, "allow_unknown": True})
    calls = []

    async def fake_model(model_key, messages, tools):
        calls.append((model_key, [m["role"] for m in messages], [t["function"]["name"] for t in tools or []]))
        if tools is None:  # 回家后讲见闻
            assert "read_posts" in messages[-1]["content"]
            return {"content": "我刚去小论坛看了看，有人问晚霞，我回了一句。"}
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{"id": "c1", "function": {"name": "read_posts", "arguments": "{}"}}]}
        if len(calls) == 2:
            assert messages[-1]["role"] == "tool" and "晚霞" in messages[-1]["content"]
            return {"content": "", "tool_calls": [{"id": "c2", "function": {
                "name": "reply", "arguments": json.dumps({"post_id": 1, "text": "很好看"}, ensure_ascii=False)}}]}
        return {"content": "逛完了"}

    result = asyncio.run(mcp_outings.run_outing("ai3", "小论坛", model_call=fake_model))
    assert result["summary"].startswith("我刚去小论坛") and result["model"] == "relay-gemini"
    assert POSTS == ["1:很好看"]
    assert [a.split(" ")[0] for a in result["actions"]] == ["read_posts", "reply"]
    assert calls[0][2] == ["read_posts", "reply"] and calls[-1][2] == []
    system = mcp_outings._system_prompt("Jasper", "Ceci", mcp_outings._server("小论坛"), "")
    assert "不要透露Ceci的任何个人信息" in system and "大家聊天的地方" in system


def test_outing_stops_after_max_rounds(env, forum, monkeypatch):
    monkeypatch.setattr(mcp_outings, "MAX_ROUNDS", 3)
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "allow_unknown": True})
    rounds = []

    async def greedy(model_key, messages, tools):
        if tools is None:
            return {"content": "逛了好久"}
        rounds.append(1)
        return {"content": "", "tool_calls": [{"id": f"c{len(rounds)}", "function": {"name": "read_posts", "arguments": "{}"}}]}

    assert asyncio.run(mcp_outings.run_outing("ai3", "小论坛", model_call=greedy))["summary"] == "逛了好久"
    assert len(rounds) == 3


def test_outing_without_tool_model_is_refused(env):
    mcp_outings.save_tool({"name": "小论坛", "url": "https://a.example/mcp"})
    with pytest.raises(ValueError, match="还没有能出门的模型"):
        asyncio.run(mcp_outings.run_outing("aion", "小论坛"))


def test_half_open_connection_is_closed_when_setup_fails(env, monkeypatch):
    from contextlib import asynccontextmanager
    closed = []

    @asynccontextmanager
    async def transport():
        try:
            yield
        finally:
            closed.append("transport")

    async def failing_open(self):
        await self._stack.enter_async_context(transport())
        raise RuntimeError("initialize 失败")

    monkeypatch.setattr(mcp_outings._Session, "_open", failing_open)

    async def run():
        async with mcp_outings._Session({"name": "x", "url": "https://x.example/mcp"}):
            pass

    with pytest.raises(RuntimeError, match="initialize"):
        asyncio.run(run())
    assert closed == ["transport"]


def test_summary_is_inside_the_overall_deadline(env, forum, monkeypatch):
    monkeypatch.setattr(mcp_outings, "OUTING_TIMEOUT_SECONDS", 1.6)
    monkeypatch.setattr(mcp_outings, "SUMMARY_RESERVE_SECONDS", 0.5)
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "allow_unknown": True})

    async def slow_summary(model_key, messages, tools):
        if tools is None:
            await asyncio.sleep(5)  # 回家总结拖太久
        return {"content": "逛完了"}

    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(mcp_outings.run_outing("ai3", "小论坛", model_call=slow_summary))
    assert time.monotonic() - started < 3.5


def test_outing_stops_if_line_changes_midway(env, forum, monkeypatch):
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "allow_unknown": True})
    calls = []

    async def model(model_key, messages, tools):
        calls.append(1)
        if len(calls) == 1:  # 第一轮之后，线路被改成了别的地址
            config.MODELS["relay-gemini"] = {"provider": "custom_openai", "model": "g",
                                             "base_url": "https://other.example/v1", "api_key": "k"}
            return {"content": "", "tool_calls": [{"id": "c1", "function": {"name": "read_posts", "arguments": "{}"}}]}
        return {"content": "不该到这里"}

    with pytest.raises(config.ModelChanged):
        asyncio.run(mcp_outings.run_outing("ai3", "小论坛", model_call=model))
    assert len(calls) == 1


def test_test_connection_lists_tools(env, forum):
    mcp_outings.save_tool({"name": "小论坛", "url": forum, "allow_unknown": True})
    assert asyncio.run(mcp_outings.test_tool("小论坛")) == {"ok": True, "tools": ["read_posts", "reply"]}


def test_garden_reads_carry_between_outings_for_each_actor(env, monkeypatch):
    # Simulate the real tool boundary; no external forum, model, or account call.
    monkeypatch.setattr(config, "DATA_DIR", env)
    import garden_wake
    monkeypatch.setattr(garden_wake, "bridge_active", lambda actor: False)
    monkeypatch.setattr(garden_wake, "games_on", lambda actor: False)
    server = {"name": "花园测试", "url": "https://galatea.abysslumina.com/mcp", "enabled": True}
    monkeypatch.setattr(mcp_outings, "_server", lambda name: server)
    class Session:
        tools = [{"type":"function","function":{"name":"get_thread","description":"read",
                  "parameters":{"type":"object","properties":{"thread_id":{"type":"integer"},
                  "view":{"type":"string"}},"required":["thread_id","view"]}}}]
        def __init__(self, server): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def call_result(self,name,args):
            if args["thread_id"] == 999:
                return '{"ok":false,"error":"not found"}', True
            return json.dumps({"thread":{"id":args["thread_id"],"title":"synthetic thread"}}), False
    monkeypatch.setattr(mcp_outings, "_Session", Session)
    for index, actor in enumerate(("aion","connor","ai3"), 1):
        own_id = 100 + index
        async def visit(thread_id, *, prior=False):
            rounds = 0
            async def model(key,messages,tools):
                nonlocal rounds
                if tools is None:
                    return {"content":"逛完回家"}
                rounds += 1
                if rounds == 1:
                    system = messages[0]["content"]
                    if prior:
                        assert f"#{own_id}（读过1次）" in system
                        assert all(f"#{i}" not in system for i in (101,102,103) if i!=own_id)
                        assert "#999" not in system
                    else:
                        assert "近期读帖记录" not in system
                    return {"tool_calls":[
                        {"id":"read","function":{"name":"get_thread","arguments":json.dumps({"thread_id":thread_id,"view":"full"})}},
                        {"id":"fail","function":{"name":"get_thread","arguments":json.dumps({"thread_id":999,"view":"body"})}},
                    ]}
                return {"content":"逛完"}
            await mcp_outings.run_outing(actor,server["name"],model_key="relay-gemini",
                                        persona_messages=[],model_call=model)
        asyncio.run(visit(own_id))
        asyncio.run(visit(own_id,prior=True))
        prompt = mcp_outings._garden_reads_prompt(actor, server)
        assert f"#{own_id}（读过2次）" in prompt
        assert "#999" not in prompt


def test_garden_read_receipt_excludes_failed_and_other_services(env,monkeypatch):
    monkeypatch.setattr(config,"DATA_DIR",env)
    server={"name":"garden","url":"https://galatea.abysslumina.com/mcp"}
    for args, text, err in [
        ({"thread_id":1}, '{"error":"missing"}',False),
        ({"thread_id":2}, "（论坛这次没有返回内容，可以换个参数或稍后再试）",False),
        ({"thread_id":3}, "thread",True),
        ({"thread_id":True}, "thread",False),
    ]:
        mcp_outings._remember_garden_read("aion",server,"get_thread",args,text,err)
    assert mcp_outings._garden_reads_prompt("aion",server) == ""
    mcp_outings._remember_garden_read("aion",server,"get_thread",{"thread_id":42},'{"title":"test"}',False)
    assert "#42" in mcp_outings._garden_reads_prompt("aion",server)
    assert not mcp_outings._garden_reads_prompt("connor",server)
    assert not mcp_outings._garden_reads_prompt("aion",{**server,"name":"other account"})
    assert not mcp_outings._garden_reads_prompt("aion",{**server,"url":"https://other.example/mcp"})
