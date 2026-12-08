"""Service/account separation: no real models, connections or credentials."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import capabilities
import mcp_outings as outings
import mcp_service_catalog as catalog
from routes import mcp_tools, playground
from test_mcp_outings import env  # noqa: F401


@pytest.fixture
def services(env, monkeypatch):
    for name, url, owners, auto in (
        ("4399","https://toy.cedarstar.org/mcp",[],True),
        ("account-a","https://toy.cedarstar.org/secret-a",["aion"],False),
        ("account-b","https://toy.cedarstar.org/secret-b",["connor"],True),
        ("account-c","https://toy.cedarstar.org/secret-c",["ai3"],True),
        ("forum-a","https://aisay.top/mcp/a",["aion"],False),
        ("forum-b","https://aisay.top/mcp/b",["connor"],False),
        ("garden-c","https://galatea.abysslumina.com/mcp/c",["ai3"],False),
    ):
        outings.save_tool({"name":name,"url":url,"actors":owners,"autonomy":auto,
                           "headers":"Authorization: Bearer synthetic-secret"})
    monkeypatch.setattr(outings,"tool_model_for",lambda a:"test")
    monkeypatch.setattr(mcp_tools,"_actors_info",lambda:[{"id":a,"name":a,"tool_model":"test"} for a in ("aion","connor","ai3")])
    monkeypatch.setattr(mcp_tools,"_out_now",set())
    monkeypatch.setattr(mcp_tools,"_active_places",{})
    monkeypatch.setattr(mcp_tools,"_running",set())
    import config
    monkeypatch.setattr(config,"DATA_DIR",env)
    app=FastAPI()
    app.include_router(mcp_tools.router)
    return TestClient(app)


@pytest.mark.parametrize("actor,connection",[("aion","account-a"),("connor","account-b"),("ai3","account-c")])
def test_same_service_routes_to_own_account_and_prompt(services,monkeypatch,actor,connection):
    assert outings.resolve_service(actor,"4399")[0]["name"]==connection
    assert outings.resolve_service(actor,connection)[0]["name"]==connection
    for other in ("account-a","account-b","account-c"):
        if other!=connection:
            assert outings.resolve_service(actor,other)[0] is None
    prompt=capabilities.format_ability_block([capabilities.mcp_chat_ability_text("用户",actor)])
    assert prompt.count("- 4399：专属")==1
    assert all(n not in prompt for n in ("account-a","account-b","account-c","secret-a","synthetic-secret"))
    monkeypatch.setattr(mcp_tools,"start_outing",Mock(return_value=True))
    assert "去「4399」" in mcp_tools._begin_outing(actor,"4399","看游戏")
    mcp_tools.start_outing.assert_called_once_with(actor,connection,"看游戏","chat","")
    mcp_tools.start_outing.reset_mock()
    assert services.post("/api/mcp-services/4399/outing",json={"actor":actor,"purpose":"玩"}).json()=={"started":True}
    mcp_tools.start_outing.assert_called_once_with(actor,connection,"玩","page")


def test_disabled_and_ambiguous_never_fall_back_to_shared(services,monkeypatch):
    old=outings._server("account-a")
    outings.save_tool({**old,"enabled":False,"headers":None},original_name="account-a")
    assert outings.resolve_service("aion","4399")== (None,"disabled")
    assert all(p["name"]!="4399" for p in outings.service_places_for("aion"))
    monkeypatch.setattr(mcp_tools,"start_outing",Mock())
    assert services.post("/api/mcp-services/4399/outing",json={"actor":"aion"}).status_code==400
    mcp_tools.start_outing.assert_not_called()
    outings.save_tool({**old,"headers":None},original_name="account-a")
    outings.save_tool({"name":"extra-a","url":"https://toy.cedarstar.org/extra","actors":["aion"]})
    assert outings.resolve_service("aion","4399")== (None,"ambiguous")
    assert services.post("/api/mcp-services/4399/outing",json={"actor":"aion"}).status_code==400
    mcp_tools.start_outing.assert_not_called()


def test_shared_only_if_no_dedicated_and_autonomy_is_unchanged(services):
    assert outings.resolve_service("ai4","4399")[0]["name"]=="4399"
    assert not any(p["name"]=="4399" for p in outings.places_for("aion"))
    assert [p["name"] for p in outings.places_for("connor")]==["account-b"]
    assert [p["name"] for p in outings.places_for("ai3")]==["account-c"]
    assert outings.resolve_service("ai3","AISay")== (None,"missing")
    assert services.post("/api/mcp-services/4399/outing",json={"actor":"ai4"}).status_code==400


def test_custom_group_and_auto_connection_names(env):
    a=outings.save_tool({"service_name":"自定义游戏","url":"https://example.invalid/a","actors":["aion"]})
    b=outings.save_tool({"service_name":"自定义游戏","url":"https://example.invalid/b","actors":["connor"]})
    assert a["name"]!=b["name"] and a["service_label"]==b["service_label"]=="自定义游戏"
    assert outings.resolve_service("aion","自定义游戏")[0]["name"]==a["name"]
    assert outings.resolve_service("connor","自定义游戏")[0]["name"]==b["name"]
    for name in ("extra-one","extra-two"):
        outings.save_tool({"name":name,"url":"https://example.invalid/mcp"})
    assert {"extra-one","extra-two"} <= {x["name"] for x in outings.service_places_for("aion")}
    known=outings.save_tool({"url":"https://toy.cedarstar.org/mcp","actors":["ai3"]})
    assert known["service_label"]=="4399" and known["name"]=="4399-ai3"
    with pytest.raises(ValueError,match="不匹配"):
        outings.save_tool({"service_name":"4399","url":"https://example.invalid/mcp","actors":["ai3"]})


def test_legacy_same_name_does_not_group_unrelated_host():
    rows=[{"name":"4399","url":"https://other.invalid/mcp","actors":[]},
          {"name":"personal","url":"https://toy.cedarstar.org/secret","actors":["ai3"]}]
    assert catalog.resolve(rows,"ai3","4399")[0]["name"]=="personal"
    assert catalog.resolve(rows,"aion","4399")== (None,"missing")
    assert catalog.resolve(rows,"aion","4399-独立连接")[0]["name"]=="4399"


def test_api_is_secret_free_read_only_and_reports_actual_activity(services,monkeypatch):
    from config import DATA_DIR
    db=sqlite3.connect(DATA_DIR/"mcp_trips.db")
    db.execute("CREATE TABLE trips(actor,place,finished_at,status)")
    db.executemany("INSERT INTO trips VALUES(?,?,?,?)",[
        ("ai3","account-c",1234,"ok"),("aion","account-b",1235,"ok"),
        ("connor","account-b",1236,"running"),("aion","unknown",1237,"ok")])
    db.commit();db.close()
    monkeypatch.setattr(mcp_tools,"_out_now",{"ai3"})
    monkeypatch.setattr(mcp_tools,"_active_places",{"ai3":"account-c"})
    raw=services.get("/api/mcp-services")
    assert raw.status_code==200
    assert all(s not in raw.text for s in ("secret","https://","account-a","account-c","Authorization"))
    d=raw.json();g=next(s for s in d["services"] if s["name"]=="4399")
    assert len(g["members"])==3
    assert next(a for a in g["members"] if a["id"]=="ai3")["playing_here"]
    assert d["recent"]==[{"actor":"ai3","service":"4399","at":1234,"status":"ok"}]


def test_busy_and_no_model_never_start(services,monkeypatch):
    monkeypatch.setattr(mcp_tools,"start_outing",Mock(return_value=False))
    assert services.post("/api/mcp-services/4399/outing",json={"actor":"ai3"}).status_code==409
    mcp_tools.start_outing.reset_mock()
    monkeypatch.setattr(outings,"tool_model_for",lambda a:"")
    assert services.post("/api/mcp-services/4399/outing",json={"actor":"ai3"}).status_code==400
    mcp_tools.start_outing.assert_not_called()


def test_execution_rechecks_actor_and_enabled_before_model(services,monkeypatch):
    model=AsyncMock()
    with pytest.raises(ValueError,match="无权访问"):
        asyncio.run(outings.run_outing("ai3","account-a",model_call=model))
    model.assert_not_called()


def test_legacy_explorer_does_not_run_dedicated_as_primary(services,monkeypatch):
    monkeypatch.setattr(playground.mcp_manager,"connect",AsyncMock())
    monkeypatch.setattr(playground,"_get_model_cfg",Mock())
    result=asyncio.run(playground.connect_server(playground.ServerRequest(server="account-b")))
    assert result["ok"] is False
    result=asyncio.run(playground.run_instruction(playground.RunRequest(server="account-b",instruction="玩")))
    assert result["ok"] is False
    playground.mcp_manager.connect.assert_not_called()
    playground._get_model_cfg.assert_not_called()
    assert playground._legacy_shared_connection("4399")
