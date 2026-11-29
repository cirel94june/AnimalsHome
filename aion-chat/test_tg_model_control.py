import asyncio
import json

import pytest
from fastapi import HTTPException, Request

import tg_group


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_group, "DB_PATH", tmp_path / "tg.db")


def test_model_selection_persists_and_only_matching_bot_gets_it():
    assert len(tg_group.model_control_list()) == 3
    assert tg_group.model_control_poll("aion", {"primary":["model-a"],"backup":["model-b"]}, -1)["route"] == "default"
    tg_group.model_control_poll("connor", {"primary":["other"]}, 0)
    chosen = tg_group.model_control_set("aion", "backup", "provider/model-new", 0)
    assert chosen["revision"] == 1 and chosen["applied_revision"] == -1
    assert tg_group.model_control_poll("connor", {"primary":["other"]}, 0) == {"route":"default","model":"","revision":0}
    assert tg_group.model_control_poll("aion", {"primary":["model-a"],"backup":["model-b"]}, 0) == {
        "route":"backup","model":"provider/model-new","revision":1}
    assert tg_group.model_control_list()[0]["applied_revision"] == -1
    tg_group.model_control_poll("aion", {"backup":["model-b"]}, 1)
    assert tg_group.model_control_list()[0]["applied_revision"] == 1
    assert tg_group.model_control_set("aion","backup","provider/model-new",1)["revision"] == 1
    reset = tg_group.model_control_set("aion","default","",1)
    assert reset["revision"] == 2 and reset["applied_revision"] == -1
    assert tg_group.model_control_poll("aion", {"primary":["model-a"]}, 1)["route"] == "default"


def test_invalid_unconnected_and_stale_requests_do_not_change_selection():
    with pytest.raises(HTTPException) as e:
        tg_group.model_control_set("aion", "primary", "model-a", 0)
    assert e.value.status_code == 409
    tg_group.model_control_poll("aion", {"primary":["model-a"]}, 0)
    for actor, route, model, rev in [
        ("aion","backup","model-b",0), ("aion","primary","bad\nmodel",0),
        ("ai4","primary","model-a",0), ("aion","primary","model-a",True),
        ("aion","primary","model-a",2), ("aion","primary",[],0),
    ]:
        with pytest.raises(HTTPException):
            tg_group.model_control_set(actor, route, model, rev)
    assert tg_group.model_control_list()[0]["route"] == "default"
    with pytest.raises(HTTPException):
        tg_group.model_control_poll("aion", {"primary":["a"],"url":["secret"]}, 0)
    assert tg_group.model_control_list()[0]["inventory"] == {"primary":["model-a"]}


def test_bot_poll_auth_uses_existing_actor_key(monkeypatch):
    def request(auth, body):
        payload=json.dumps(body).encode()
        async def receive():
            return {"type":"http.request","body":payload,"more_body":False}
        return Request({"type":"http","headers":[(b"authorization",auth.encode()),(b"content-type",b"application/json")]}, receive)
    monkeypatch.setenv("AIONSHOME_OUTING_KEY_AION", "a"*32)
    body={"inventory":{"primary":["model-a"]},"applied_revision":0,"actor":"connor"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(tg_group.api_bot_model_control(request("Bearer wrong",body)))
    assert e.value.status_code == 401
    asyncio.run(tg_group.api_bot_model_control(request("Bearer "+"a"*32,body)))
    rows=tg_group.model_control_list()
    assert rows[0]["seen_at"]>0 and rows[1]["seen_at"]==0
