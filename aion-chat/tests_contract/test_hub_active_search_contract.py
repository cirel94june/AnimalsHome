"""Pinned Home adapter + real Hub ASGI routes/SQLite; no production network.

Run in Hub checkout:
  V02_OWNER_FRONTEND=/path/to/Home pytest /path/to/this_file
"""
import asyncio
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

frontend = os.environ.get("V02_OWNER_FRONTEND")
if not frontend:
    pytest.skip("requires pinned Home and Hub checkouts", allow_module_level=True)
sys.path.insert(0, str(Path.cwd()))
sys.path.insert(0, str(Path.cwd() / "tests"))

import httpx
import active_raw_lookup
import database
from test_review_after import _client, OWNER, SHARED
from test_todo_autoclose import db_env, _todo
from test_v02_evidence_lookup import held, QUOTE
from test_review_queue_plan import _snapshot


def load(name, path, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def joint(db_env, tmp_path, monkeypatch):
    app = _client(monkeypatch).app
    root = Path(frontend) / "aion-chat"
    import config
    monkeypatch.setattr(config, "DATA_DIR", tmp_path, raising=False)
    load("conversation_hygiene", root / "conversation_hygiene.py", monkeypatch)
    bridge = load("memory_hub_bridge", root / "memory_hub_bridge.py", monkeypatch)
    adapter = load("home_active_search", root / "hub_active_search.py", monkeypatch)
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", OWNER["Authorization"].split(" ", 1)[1])
    monkeypatch.setenv("MEMORY_HUB_TOKEN", SHARED["Authorization"].split(" ", 1)[1])
    monkeypatch.setenv("MEMORY_HUB_URL", "http://hub.test/mcp")
    monkeypatch.setenv("MEMORY_HUB_ENABLED", "1")
    monkeypatch.setattr(bridge, "_DEFAULT_CONFIG", {**bridge._DEFAULT_CONFIG, "actors":
        {"aion":"claude", "connor":"lucien", "seat3":"jasper"}})
    def client(timeout):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), timeout=timeout)
    monkeypatch.setattr(bridge, "_http_client", client)
    vault = tmp_path / "raw-synthetic.db"
    with sqlite3.connect(vault) as c:
        c.execute("CREATE TABLE raw_events(id INTEGER PRIMARY KEY, ai_id TEXT, platform TEXT, chat_id TEXT, thread_id TEXT, chat_type TEXT, user_text TEXT, ai_text TEXT, created_at TEXT)")
        c.executemany("INSERT INTO raw_events VALUES(?,?,?,?,?,?,?,?,?)", [
            (1,"lucien","telegram","l1","","private","寻宝 私聊本人","狐狸回答","2026-12-08T01:00:00+00:00"),
            (2,"jasper","telegram","j1","","private","寻宝 私聊他人","狗蛋回答","2026-12-08T01:01:00+00:00"),
            (3,"lucien","aionshome-group","family","","private_group","寻宝 家庭原文","群内回应","2026-12-08T01:02:00+00:00"),
            (4,"lucien","aionshome-group","other","","private_group","寻宝 另一个群","群外回应","2026-12-08T01:03:00+00:00"),
            (5,"lucien","aionshome-group","family","other","private_group","寻宝 另一个主题","主题回应","2026-12-08T01:04:00+00:00"),
            (6,"lucien","telegram","family","","public_group","寻宝 公开群","公开回应","2026-12-08T01:05:00+00:00"),
        ])
    monkeypatch.setattr(active_raw_lookup.raw_vault, "DB_PATH", vault)
    return adapter, vault


def search(joint, actor="connor", scene="private", room="l1", **kw):
    request = SimpleNamespace(**{"query":"寻宝", "history":False, "include_detail":False,
        "source_id":"", "date_text":"", "range_text":"", "mode":"relevant", **kw})
    return asyncio.run(joint[0].hub_search_context(actor, [request], "还记得吗？", scene=scene, chat_id=room))


def test_cross_client_original_fallback_and_no_writes(joint):
    before = _snapshot(), joint[1].read_bytes()
    private = search(joint)
    assert "私聊本人" in private and "狐狸回答" in private and "raw:1" in private
    for hidden in ("私聊他人","家庭原文","另一个群","公开群"):
        assert hidden not in private
    family = search(joint, scene="private_group", room="family")
    assert "家庭原文" in family and "raw:3" in family
    for hidden in ("私聊本人","私聊他人","另一个群","另一个主题","公开群"):
        assert hidden not in family
    assert "私聊他人" in search(joint, actor="seat3", room="j1")
    assert "私聊他人" not in search(joint, source_id="raw:2")
    assert "私聊本人" not in search(joint, scene="private_group", room="family", source_id="raw:1")
    assert "家庭原文" in search(joint, scene="private_group", room="family", source_id="raw:3")
    assert (_snapshot(), joint[1].read_bytes()) == before


def test_formal_scope_and_optional_conflict_evidence(joint, monkeypatch):
    _todo("synthetic-private","寻宝 本人正式记忆",info_type="fact",layer="private",owner_ai="lucien")
    _todo("synthetic-other","寻宝 他人正式记忆",info_type="fact",layer="private",owner_ai="jasper")
    _todo("synthetic-group","寻宝 家庭正式记忆",info_type="fact")
    _todo("synthetic-done","寻宝 完成的待办",resolved=1)
    got = search(joint)
    assert "本人正式记忆" in got and "家庭正式记忆" in got
    assert "他人正式记忆" not in got and "完成的待办" not in got
    family = search(joint, scene="private_group", room="family")
    assert "家庭正式记忆" in family and "本人正式记忆" not in family
    assert "已结束/完成" in search(joint, history=True)
    assert held(monkeypatch)["status"] == "evidence_held"
    evidence = search(joint, actor="aion", query="synthetic")
    assert QUOTE in evidence and "未厘清的原话证据，不是已确认事实" in evidence
    assert OWNER["Authorization"] not in evidence


def test_real_owner_auth_rejection_does_not_leak_or_fallback(joint, monkeypatch):
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", SHARED["Authorization"].split(" ", 1)[1])
    result = search(joint)
    assert joint[0].UNAVAILABLE in result and "私聊本人" not in result
    monkeypatch.delenv("MEMORY_HUB_OWNER_SECRET")
    assert search(joint) == joint[0].UNAVAILABLE
