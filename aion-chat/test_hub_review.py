"""家里的记忆 · 待确认（Hub 接口说明第 8 节）。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import memory_hub_bridge
from routes import hub_review

OWNER = "OWNER_SECRET_CANARY"
SHARED = "SHARED_SECRET_CANARY"


class Response:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


@pytest.fixture
def hub(monkeypatch):
    calls, answers = [], []
    monkeypatch.setenv("MEMORY_HUB_OWNER_SECRET", OWNER)
    monkeypatch.setattr(memory_hub_bridge, "load_config",
                        lambda: {"enabled": True, "url": "https://hub.example/mcp", "token": SHARED})
    monkeypatch.setattr(memory_hub_bridge, "_is_active", lambda cfg: True)

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, headers=None, **kwargs):
            calls.append({"method": method, "url": url, "headers": dict(headers or {}), **kwargs})
            return answers.pop(0)
    monkeypatch.setattr(hub_review.httpx, "AsyncClient", Client)
    app = FastAPI()
    app.include_router(hub_review.router)
    return TestClient(app), calls, answers


def test_summary_uses_the_shared_key(hub):
    client, calls, answers = hub
    answers.append(Response(200, {"waiting": 3, "review_after": 2, "oldest_at": "x", "extra": "no"}))
    assert client.get("/api/hub-review/summary").json() == {"waiting": 3, "review_after": 2, "oldest_at": "x"}
    assert calls[0]["url"] == "https://hub.example/api/proposals/summary"
    assert calls[0]["headers"]["Authorization"] == f"Bearer {SHARED}"


def test_list_uses_the_owner_key_and_never_returns_it(hub):
    client, calls, answers = hub
    answers.append(Response(200, {"total": 1, "page": 1, "items": [{
        "id": "p1", "content": "她喜欢芒果", "proposed_room": "living_room", "secret_field": "x",
        "conflict_targets": [{"id": "m1", "content": "她不喜欢芒果", "updated_at": "2026-11-07T01:00:00", "junk": 1}]}]}))
    response = client.get("/api/hub-review/list?status=review_after")
    assert calls[0]["headers"]["Authorization"] == f"Bearer {OWNER}"
    assert calls[0]["params"]["status"] == "review_after"
    body = response.json()
    assert "secret_field" not in body["items"][0] and "junk" not in body["items"][0]["conflict_targets"][0]
    assert OWNER not in response.text and SHARED not in response.text


def test_list_shows_names_not_hub_ids(hub, monkeypatch):
    client, _, answers = hub
    monkeypatch.setattr(hub_review, "_hub_names", lambda: {"jasper": "狗蛋"})
    answers.append(Response(200, {"total":1,"page":1,"items": [{"id": "p1", "content": "x", "proposer_ai_id": "Jasper"}]}))
    assert client.get("/api/hub-review/list").json()["items"][0]["who"] == "狗蛋"


def test_no_owner_key_means_no_review(hub, monkeypatch):
    client, calls, _ = hub
    monkeypatch.delenv("MEMORY_HUB_OWNER_SECRET")
    assert client.get("/api/hub-review/list").status_code == 503
    assert client.post("/api/hub-review/p1", json={"action": "seen"}).status_code == 503
    assert calls == []  # 不会退回用共用钥匙去审批


def test_each_button_sends_what_the_doc_says(hub):
    client, calls, answers = hub
    for state in ("approved","approved","approved","rejected","retired"):
        answers.append(Response(200, {"proposal_id":"p1","proposal_status":state,"id":"m1"}))
    client.post("/api/hub-review/p1", json={"action": "approve"})
    client.post("/api/hub-review/p1", json={"action": "approve", "content": " 她写的 "})
    client.post("/api/hub-review/p1", json={"action": "approve", "retire_ids": [{"id": "m1", "updated_at": "2026-11-07T01:00:00.123+00:00"}]})
    client.post("/api/hub-review/p1", json={"action": "reject"})
    client.post("/api/hub-review/p1", json={"action": "seen", "retire": True})
    bodies = [c["json"] for c in calls]
    assert bodies[0] == {"action": "approve"}
    assert bodies[1] == {"action": "approve", "content": "她写的"}
    assert bodies[2]["retire_ids"] == [{"id": "m1", "updated_at": "2026-11-07T01:00:00.123+00:00"}]  # 版本原样带
    assert bodies[3] == {"action": "reject", "reject_reason": ""}
    assert bodies[4] == {"action": "seen", "retire": True}
    assert all(c["headers"]["Authorization"] == f"Bearer {OWNER}" for c in calls)
    assert calls[0]["url"] == "https://hub.example/api/proposals/p1/review"


@pytest.mark.parametrize("status,data,expect_code,expect_text", [
    (409, {"detail": "busy"}, 409, "刷新"),                   # 不能当成已保存
    (200, {"error": "legacy_operator_only"}, 422, "服务器上处理"),  # 200 带 error 也是失败
    (200, {"error": "别的原因"}, 422, "没保存"),
    (503, {"detail": "x"}, 503, "再点一次"),
    (404, {"detail": "x"}, 404, "刷新"),
    (403, {"detail": "x"}, 502, "钥匙"),
    (400, {"detail": "retire_ids 不对"}, 400, "retire_ids 不对"),
    (200, ValueError("坏了"), 502, "看不懂"),
    (500, {}, 502, "不算保存"),
])
def test_return_codes(hub, status, data, expect_code, expect_text):
    client, _, answers = hub
    answers.append(Response(status, data))
    response = client.post("/api/hub-review/p1", json={"action": "seen"})
    assert response.status_code == expect_code and expect_text in response.json()["detail"]


def test_already_done_counts_as_success(hub):
    client, _, answers = hub
    answers.append(Response(200, {"already": True, "proposal_id":"p1", "proposal_status":"seen", "id":"m1"}))
    assert client.post("/api/hub-review/p1", json={"action": "seen"}).json()["already"] is True


def test_bad_input_never_reaches_the_hub(hub):
    client, calls, _ = hub
    assert client.post("/api/hub-review/p1", json={"action": "adopt_legacy"}).status_code == 422
    assert client.post("/api/hub-review/bad%20id", json={"action": "seen"}).status_code == 400
    assert client.post("/api/hub-review/p1", json={"action": "seen", "retire_ids": [{"id": "m"}]}).status_code == 422
    assert calls == []


def test_governance_counts_and_guidance_are_whitelisted(hub):
    client, calls, answers = hub
    counts = dict.fromkeys(hub_review._GOV_COUNTS, 1)
    answers.append(Response(200, {"waiting": 5, "review_after": 3, "governance": {
        "version": 1, "counts": {**counts, "unknown": 55}, "total": 8,
        "optional_evidence": 3, "operational_checks": 3, "unclassified_pending": 2,
        "routine_owner_required": 0, "secret": OWNER}}))
    out = client.get("/api/hub-review/summary").json()
    assert out["governance"]["counts"] == counts and "secret" not in out["governance"]
    answers.append(Response(200, {"total":1,"page":1,"items": [{"id":"p1","content":"test","review_guidance":{
        "version":1,"request_state":"deferred","actions":[{"id":"resume","label":"恢复查看","secret":OWNER},
        {"id":"bad","label":"bad"}],"decision_preference":{"revision":"a"*64,"deferred":True,
        "action":"resume","secret":OWNER}},"conflict_targets":[{"id":"m1","same_scope":True}]}]}))
    r = client.get("/api/hub-review/list")
    g = r.json()["items"][0]["review_guidance"]
    assert g["actions"] == [{"id":"resume","label":"恢复查看"}]
    assert g["decision_preference"]["revision"] == "a"*64
    assert OWNER not in r.text
    assert r.json()["items"][0]["conflict_targets"][0]["same_scope"] is True


@pytest.mark.parametrize("raw", [{"version":2}, {"version":1,"counts":{}}, None])
def test_incomplete_governance_remains_legacy(hub,raw):
    client, _, answers=hub
    answers.append(Response(200,{"waiting":4,"review_after":5,"governance":raw}))
    assert "governance" not in client.get("/api/hub-review/summary").json()


def test_preference_write_owner_key_and_no_leak(hub):
    client,calls,answers=hub
    answers.append(Response(200,{"status":"saved","deferred":True,"secret":OWNER}))
    r=client.post("/api/hub-review/p1/decision-preference",json={"action":"defer","expected_revision":"a"*64})
    assert r.json()=={"ok":True,"deferred":True}
    assert calls[-1]["url"]=="https://hub.example/api/proposals/p1/decision-preference"
    assert calls[-1]["headers"]["Authorization"]==f"Bearer {OWNER}"
    assert calls[-1]["json"]=={"action":"defer","expected_revision":"a"*64}


@pytest.mark.parametrize("code,data,expected",[(409,{},409),(404,{},503),(200,{"status":"saved"},502),
    (200,{"status":"saved","deferred":False},502),(200,{"error":"bad","status":"saved","deferred":True},502)])
def test_preference_cannot_report_false_success(hub,code,data,expected):
    client,_,answers=hub
    answers.append(Response(code,data))
    assert client.post("/api/hub-review/p1/decision-preference",
                       json={"action":"defer","expected_revision":"a"*64}).status_code==expected


def test_invalid_preference_does_not_reach_hub(hub):
    client,calls,_=hub
    assert client.post("/api/hub-review/p1/decision-preference",json={"action":"delete","expected_revision":"a"*64}).status_code==422
    assert client.post("/api/hub-review/p1/decision-preference",json={"action":"defer","expected_revision":"bad"}).status_code==422
    assert not calls


def test_owner_library_proxy_keeps_member_scope_and_no_key(hub,monkeypatch):
    client,calls,answers=hub
    monkeypatch.setattr(hub_review,"_hub_names",lambda:{"claude":"小克"})
    answers.append(Response(200,{"version":1,"view":"todos","page":1,"per_page":20,
        "total":1,"members":["claude"],"items":[{"id":"m1","member":"claude","content":"task","version":"a"*64,"secret":OWNER}]}))
    r=client.get("/api/hub-review/library?view=todos&actor=claude&query=task")
    assert r.status_code==200,r.text
    assert r.json()["items"][0]["who"]=="小克"
    assert OWNER not in r.text and SHARED not in r.text
    assert calls[-1]["headers"]["Authorization"]==f"Bearer {OWNER}"
    assert calls[-1]["params"]["actor"]=="claude"


def test_old_hub_library_fails_honestly(hub):
    client,_,answers=hub
    answers.append(Response(404,{}))
    assert client.get("/api/hub-review/library?view=todos").status_code==503


def test_todo_complete_requires_matching_receipt(hub):
    client,calls,answers=hub
    body={"action":"complete","expected_version":"a"*64}
    answers.append(Response(200,{"status":"saved","item":{"id":"m1","version":"b"*64,"resolved":True,"resolution":"done"}}))
    r=client.post("/api/hub-review/todo/m1",json=body)
    assert r.status_code==200 and r.json()["ok"]
    assert calls[-1]["json"]==body
    assert calls[-1]["headers"]["Authorization"]==f"Bearer {OWNER}"
    answers.append(Response(200,{"status":"saved","item":{"id":"m2","version":"b"*64,"resolved":True,"resolution":"done"}}))
    assert client.post("/api/hub-review/todo/m1",json=body).status_code==502
    answers.append(Response(409,{}))
    assert client.post("/api/hub-review/todo/m1",json=body).status_code==409


def test_todo_complete_cannot_smuggle_edit(hub):
    client,calls,_=hub
    assert client.post("/api/hub-review/todo/m1",json={"action":"complete","expected_version":"a"*64,"content":"bad"}).status_code==400
    assert not calls


@pytest.mark.parametrize("receipt", [{}, {"already":True}, {"status":"ok"},
    {"id":"m","proposal_id":"p2","proposal_status":"approved"},
    {"id":"m","proposal_id":"p1","proposal_status":"seen"}])
def test_mismatched_review_receipt(hub,receipt):
    client, _, answers = hub
    answers.append(Response(200, receipt))
    assert client.post("/api/hub-review/p1",json={"action":"approve"}).status_code == 502


@pytest.mark.parametrize("path,data", [
    ("summary",{}), ("list",{"items":[],"owner_only":True,"total":1,"page":1}),
    ("list",{"items":[None],"total":1,"page":1}),
    ("library?view=todos",{"version":1,"view":"todos","members":["claude"],"total":1,
                          "page":1,"per_page":20,"items":[{}]})])
def test_bad_page_never_looks_empty(hub,path,data):
    client, _, answers = hub
    answers.append(Response(200, data))
    assert client.get("/api/hub-review/"+path).status_code == 502


def test_edit_requires_requested_value(hub):
    client, _, answers = hub
    body={"action":"edit","expected_version":"a"*64,"event_date":"2027-01-10"}
    for day,code in [("2027-01-09",502),("2027-01-10",200)]:
        answers.append(Response(200,{"status":"saved","item":{"id":"m1","version":"b"*64,"event_date":day}}))
        assert client.post("/api/hub-review/todo/m1",json=body).status_code == code

def test_keepsake_notice_reads_current_exact_item(hub):
    client,calls,answers=hub
    answers.append(Response(200,{"items":[{"id":"other","available":True,"content":"other private"},{"id":"k1","available":True,"content":"current","note":"current note","secret":"not exposed"}]}))
    r=client.get("/api/hub-review/keepsake/lucien/k1")
    assert r.status_code==200
    assert r.json()["item"]["content"]=="current"
    assert r.json()["item"]["note"]=="current note"
    assert "other private" not in r.text and "not exposed" not in r.text
    assert calls[-1]["json"]=={"actor":"lucien","scene":"private","action":"list"}
    assert calls[-1]["headers"]["Authorization"]==f"Bearer {OWNER}"
    answers.append(Response(200,{"items":[]}))
    assert client.get("/api/hub-review/keepsake/lucien/k1").status_code==404
    answers.append(Response(200,{"items":[{"id":"k1","available":False,"content":"old secret","note":"old note"}]}))
    r=client.get("/api/hub-review/keepsake/lucien/k1")
    assert r.json()["item"]["available"] is False
    assert "old secret" not in r.text and "old note" not in r.text
