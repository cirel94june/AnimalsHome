import asyncio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import model_market as market


@pytest.fixture(autouse=True)
def isolate_public_catalog_history(monkeypatch,tmp_path):
    monkeypatch.setattr(market.market_catalog_history,"DB",tmp_path/"public-history.sqlite3")


def test_provider_registry_is_fixed_https_and_only_verified_public_apis():
    assert len(market.PROVIDERS) == 21
    public = [p for p in market.PROVIDERS if p.get("pricing_api")]
    assert len(public) == 16
    assert sum(bool(p.get("monitor_type")) for p in market.PROVIDERS) == 11
    for provider in market.PROVIDERS:
        assert provider["base"].startswith("https://")
        assert provider["price_url"].startswith(("https://", "http://"))
        if provider.get("pricing_api"):
            assert provider["pricing_api"].startswith("https://")
            assert provider["pricing_api"].split("/")[2] == provider["base"].split("/")[2]


def test_normalize_preserves_model_variants_groups_and_billing_expression(monkeypatch):
    monkeypatch.setattr(market, "SETTINGS", {})
    payload = {
        "data": [{
            "model_name": "[MAX-CC]claude-opus-4-6",
            "vendor_id": 10,
            "quota_type": 0,
            "model_ratio": 2.5,
            "completion_ratio": 5,
            "cache_ratio": 0.1,
            "create_cache_ratio": 1.25,
            "enable_groups": ["default", "MAX-CC"],
            "supported_endpoint_types": ["anthropic", "openai"],
            "billing_mode": "tiered_expr",
            "billing_expr": 'tier("standard", p * 5 + c * 25 + cr * 0.5)',
        }],
        "group_ratio": {"default": 1, "MAX-CC": 0.7},
        "usable_group": {"default": "默认组", "MAX-CC": "MAX 专用组"},
        "auto_groups": ["default"],
        "vendors": [{"id": 10, "name": "Anthropic"}],
    }
    rows = market._normalize_payload(market.PROVIDERS[0], payload, 123)
    assert len(rows) == 2
    assert {r["group"] for r in rows} == {"default", "MAX-CC"}
    assert next(r for r in rows if r["group"] == "MAX-CC")["group_ratio"] == 0.7
    assert next(r for r in rows if r["group"] == "default")["auto_group"] is True
    assert all(r["model_name"] == "[MAX-CC]claude-opus-4-6" for r in rows)
    assert all(r["vendor"] == "Anthropic" for r in rows)
    assert all(r["billing_expr"].startswith('tier("standard"') for r in rows)
    assert all("api_key" not in r for r in rows)
    assert all(r["pricing_available"] is True and r["monitor"] is None for r in rows)


def test_configured_matching_uses_exact_host_and_model_without_returning_secrets(monkeypatch):
    monkeypatch.setattr(market, "SETTINGS", {
        "custom_model_routes": [{
            "id": "private-route",
            "name": "my relay",
            "base_url": "https://api.shuaiapi.com/v1",
            "api_key": "sk-super-secret-test",
            "models": [{"key": "my-opus", "model": "claude-opus-4-6"}],
        }]
    })
    payload = {"data": [{"model_name": "claude-opus-4-6", "enable_groups": ["Claude-标准"]}]}
    provider = next(p for p in market.PROVIDERS if p["id"] == "shuaiapi")
    row = market._normalize_payload(provider, payload, 123)[0]
    assert row["configured"] is True
    assert "sk-super-secret-test" not in repr(row)
    assert "api_key" not in row
    other = market._normalize_payload(market.PROVIDERS[0], payload, 123)[0]
    assert other["configured"] is False
    monkeypatch.setitem(market.SETTINGS["custom_model_routes"][0], "base_url", "https://api.shuaiapi.com:8443/v1")
    wrong_port = market._normalize_payload(provider, payload, 123)[0]
    assert wrong_port["configured"] is False


def test_configured_route_index_exposes_safe_route_and_model_key_metadata(monkeypatch):
    monkeypatch.setattr(market, "SETTINGS", {
        "custom_model_routes": [{
            "id": "private-route", "name": "my relay", "base_url": "https://api.shuaiapi.com/v1",
            "api_key": "sk-never-return-this", "models": [{"key": "my-opus", "model": "claude-opus-4-6", "protocol": "anthropic"}],
        }],
        "seat_model_routes": [{
            "id": "seat_lucien", "name": "Lucien 专属线路", "base_url": "https://api.shuaiapi.com/v2",
            "api_key": "sk-seat-secret", "models": [{"key": "lucien-opus", "model": "claude-opus-4-6"}],
        }],
    })
    index = market._configured_route_index()
    entries = index[("https", "api.shuaiapi.com", 443), "claude-opus-4-6"]
    assert {(item["route_id"], item["model_key"], item["route_scope"]) for item in entries} == {
        ("private-route", "my-opus", "自定义线路"), ("seat_lucien", "lucien-opus", "角色专属线路")
    }
    assert "api_key" not in repr(index)
    assert "sk-never-return-this" not in repr(index)
    assert "sk-seat-secret" not in repr(index)


def test_catalog_attaches_route_level_usage_without_claiming_group_access(monkeypatch):
    import usage_log
    provider = next(p for p in market.PROVIDERS if p["id"] == "shuaiapi")
    monkeypatch.setattr(market, "PROVIDERS", (provider,))
    monkeypatch.setattr(market, "_catalog_lock", asyncio.Lock())
    monkeypatch.setattr(market, "SETTINGS", {
        "custom_model_routes": [{
            "id": "route-a", "name": "My Shuai Route", "base_url": "https://api.shuaiapi.com/v1",
            "api_key": "sk-do-not-expose", "models": [{"key": "my-opus", "model": "claude-opus-4-6"}],
        }]
    })
    async def fake_provider(item, force=False):
        return {"provider_id": item["id"], "status": "ok", "message": "", "rows": [{
            "id": "line-1", "provider_id": item["id"], "provider": item["name"],
            "model_name": "claude-opus-4-6", "group": "Claude-标准", "configured": False,
            "pricing_available": True, "price_url": item["price_url"], "monitor_url": item["monitor_url"],
        }], "fetched_at": 123, "model_count": 1}
    async def fake_monitor(item, force=False):
        return {"status": "not_integrated", "rows": [], "fetched_at": 0, "message": ""}
    monkeypatch.setattr(market, "_load_provider", fake_provider)
    monkeypatch.setattr(market, "_load_monitor", fake_monitor)
    monkeypatch.setattr(usage_log, "load_prices", lambda: {"routes": {"route-a": {
        "billing": "token", "inp": 10, "out": 20, "cache": 2, "write": 5, "call": None,
    }}})
    monkeypatch.setattr(usage_log, "route_model_activity", lambda days: [{
        "route": "route-a", "model": "my-opus", "requests": 7, "prompt": 700,
        "completion": 70, "estimated": 1, "cache_read": 200, "cache_write": 50,
        "cache_write_1h": 20, "completed": 5, "failed": 1, "interrupted": 1,
        "error_types": {"HTTPStatusError": 1}, "last_seen": 123, "private_prompt": "must-not-leak",
    }])
    result = asyncio.run(market.build_catalog(False))
    row = result["models"][0]
    assert row["configured"] is True
    assert row["configured_routes"][0]["route_id"] == "route-a"
    assert row["configured_routes"][0]["model_key"] == "my-opus"
    assert row["configured_routes"][0]["activity"]["requests"] == 7
    assert row["configured_routes"][0]["activity"]["cost_cny"] == 0.0066
    assert row["configured_routes"][0]["activity"]["cost_basis"] == "token"
    assert row["configured_routes"][0]["activity"]["error_types"] == {"HTTPStatusError": 1}
    assert "private_prompt" not in repr(row)
    assert "sk-do-not-expose" not in repr(result)
    assert "api_key" not in repr(result) and "base_url" not in repr(result)


def test_bad_payload_is_not_treated_as_empty_success():
    provider = market.PROVIDERS[0]
    try:
        market._normalize_payload(provider, {"data": "not-a-list"}, 123)
    except ValueError as error:
        assert "模型目录" in str(error)
    else:
        raise AssertionError("invalid provider payload must be rejected")


def test_catalog_endpoints_require_same_origin_browser_marker(monkeypatch):
    async def fake_catalog(force=False):
        return {"providers": [], "models": [], "generated_at": 123}
    monkeypatch.setattr(market, "build_catalog", fake_catalog)
    app = FastAPI()
    app.include_router(market.router)
    client = TestClient(app)
    denied = client.get("/api/model-market/catalog")
    assert denied.status_code == 403
    cross = client.get("/api/model-market/catalog", headers={
        "X-AH-Request": "1", "Sec-Fetch-Site": "cross-site",
    })
    assert cross.status_code == 403
    ok = client.get("/api/model-market/catalog", headers={
        "X-AH-Request": "1", "Sec-Fetch-Site": "same-origin",
    })
    assert ok.status_code == 200
    assert ok.json()["generated_at"] == 123
    post = client.post("/api/model-market/refresh", headers={
        "X-AH-Request": "1", "Sec-Fetch-Site": "same-origin",
    })
    assert post.status_code == 200


def test_dzzi_public_monitor_maps_exact_model_and_does_not_cross_groups(monkeypatch):
    provider = next(p for p in market.PROVIDERS if p["id"] == "dzzi")
    monkeypatch.setattr(market, "_monitor_cache", {})
    async def fake_read(url):
        if url.endswith("/api/status-page/a"):
            return {"publicGroupList": [{"name": "官KEY-Claude", "monitorList": [
                {"id": 17, "name": "opus-4-6", "type": "http"},
                {"id": 18, "name": "Claude", "type": "group"},
            ]}]}
        if url.endswith("/api/status-page/heartbeat/a"):
            return {"heartbeatList": {"17": [
                {"status": 1, "time": "2026-11-30 10:00:00", "ping": 1000},
                {"status": 0, "time": "2026-11-30 10:05:00", "ping": None},
            ]}}
        raise AssertionError(url)
    monkeypatch.setattr(market, "_read_public_json", fake_read)
    result = asyncio.run(market._load_monitor(provider, True))
    assert result["status"] == "ok"
    assert result["rows"][0]["status"] == "error"
    assert result["rows"][0]["success_rate"] == 50.0
    assert market._match_monitor("dzzi", "[官KEY]claude-opus-4-6", result["rows"])["label"] == "异常"
    assert market._match_monitor("dzzi", "[正价kiro]claude-opus-4-6", result["rows"]) is None


def test_jumeng_public_monitor_can_list_models_without_public_prices(monkeypatch):
    provider = next(p for p in market.PROVIDERS if p["id"] == "jumeng")
    monkeypatch.setattr(market, "_monitor_cache", {})
    async def fake_read(url):
        assert "window=6h" in url
        return {"updated_at": 1796032708, "time_window": "6h", "data": [{
            "model_name": "[K2-个人]claude-opus-4-6",
            "current_status": "warning",
            "current_status_label": "波动",
            "success_rate": 89.0,
            "total_requests": 4348,
            "average_use_time_sec": 56,
            "quota_type": 0,
            "enable_groups": ["default"],
        }]}
    monkeypatch.setattr(market, "_read_public_json", fake_read)
    result = asyncio.run(market._load_monitor(provider, True))
    assert result["status"] == "ok"
    assert result["rows"][0]["success_rate"] == 89.0
    rows = market._monitor_only_rows(provider, result["rows"], set())
    assert len(rows) == 1
    assert rows[0]["pricing_available"] is False
    assert rows[0]["monitor"]["label"] == "波动"


def test_monitor_name_matching_does_not_collapse_thinking_variant():
    monitor = [{"model_name": "opus-4-6", "group": "官KEY-Claude", "status": "error", "label": "异常"}]
    assert market._monitor_match_key("[官KEY]claude-opus-4-6") == market._monitor_match_key("opus-4-6")
    assert market._monitor_match_key("[官KEY]claude-opus-4-6-thinking") != market._monitor_match_key("opus-4-6")


def test_embed_monitor_uses_public_config_then_batch_status(monkeypatch):
    provider = next(p for p in market.PROVIDERS if p["id"] == "jiushi")
    monkeypatch.setattr(market, "_monitor_cache", {})
    async def fake_read(url):
        assert url == provider["monitor_base"] + "/api/model-status/embed/config/selected"
        return {
            "success": True, "time_window": "1h",
            "data": ["[k-个人]claude-opus-4-6"],
            "custom_groups": [{"name": "Claude", "models": ["[k-个人]claude-opus-4-6"]}],
        }
    calls = []
    async def fake_post(url, payload):
        calls.append((url, payload))
        return {"success": True, "data": [{
            "model_name": "[k-个人]claude-opus-4-6",
            "current_status": "green",
            "success_rate": 97.98,
            "total_requests": 445,
            "response_time_p50_ms": 26000,
            "first_token_p50_ms": 5970,
            "empty_rate": 2.02,
            "time_window": "1h",
            "slot_data": [],
        }]}
    monkeypatch.setattr(market, "_read_public_json", fake_read)
    monkeypatch.setattr(market, "_request_public_json", fake_post)
    result = asyncio.run(market._load_monitor(provider, True))
    assert result["status"] == "ok"
    assert calls[0][1] == ["[k-个人]claude-opus-4-6"]
    row = result["rows"][0]
    assert row["group"] == "Claude"
    assert row["status"] == "healthy"
    assert row["success_rate"] == 97.98
    assert row["latency_ms"] == 26000
    assert row["first_token_p50_ms"] == 5970
    assert row["empty_rate"] == 2.02
    assert market._match_monitor("jiushi", "[k-个人]claude-opus-4-6", result["rows"]) is row


def test_embed_monitor_rejects_unexpected_window_and_maps_status_colors():
    assert market._monitor_status("green") == ("healthy", "正常")
    assert market._monitor_status("yellow") == ("warning", "波动")
    assert market._monitor_status("red") == ("error", "异常")
    assert market._monitor_status("unknown-color") == ("unknown", "未知")


def test_public_status_batch_rejects_untrusted_urls_and_oversized_model_lists():
    try:
        asyncio.run(market._request_public_json("http://127.0.0.1/private", []))
    except ValueError as error:
        assert "安全要求" in str(error)
    else:
        raise AssertionError("non-HTTPS monitor URL must be rejected")
    try:
        asyncio.run(market._request_public_json("https://example.com/status", ["model"] * 501))
    except ValueError as error:
        assert "模型目录" in str(error)
    else:
        raise AssertionError("oversized monitor model list must be rejected")


def test_embed_matching_never_borrows_other_channel_status():
    rows = [{"model_name": "[A]claude-opus-4-6", "group": "Claude"}]
    assert market._match_monitor("jiushi", "[B]claude-opus-4-6", rows) is None
    assert market._match_monitor("jiushi", "[A]claude-opus-4-6", rows) is rows[0]


def test_public_line_prices_use_group_once_and_recharge_reference():
    row = {"group": "standard", "group_ratio": .5, "quota_type": 0, "model_ratio": 2.5,
           "completion_ratio": 5, "cache_ratio": .1, "create_cache_ratio": None, "billing_mode": ""}
    basis = market._price_basis({"data": {"quota_per_unit": 500000, "quota_display_type": "CNY", "price": 2}})
    result = market._line_quote(row, basis, "")
    assert result["nominal"] == {"input": 2.5, "output": 12.5, "cache_read": .25, "cache_write": None}
    assert result["cny"] == {"input": 5, "output": 25, "cache_read": .5, "cache_write": None}
    assert market._line_quote({**row, "group_ratio": None}, basis, "") is None
    assert market._line_quote({**row, "auto_group": True}, basis, "") == result
    assert market._line_quote({**row, "group": "auto"}, basis, "") is None
    assert market._line_quote(row, None, "") is None
    custom = market._price_basis({"data": {"quota_per_unit": 500000, "quota_display_type": "CUSTOM", "price": 1}})
    assert market._line_quote(row, custom, "")["cny"] is None
    assert market._price_basis({"data": {"quota_per_unit": 123, "quota_display_type": "CNY", "price": 1}}) is None


def test_single_tier_rules_are_parsed_completely_and_conditional_not_ranked():
    basis = {"cny_rate": 1}
    row = {"group": "g", "group_ratio": .5, "quota_type": 0, "billing_mode": "tiered_expr",
           "model_ratio": 99, "model_price": .01}
    result = market._line_quote(row, basis, 'v1: tier("base", p * 5 + c * 25 + cr * .5 + cc * 6.25 + cc1h * 10)')
    assert result["cny"] == {"input": 2.5, "output": 12.5, "cache_read": .25, "cache_write": 3.125, "cache_write_1h": 5}
    assert market._line_quote(row, basis, 'p > 1000 ? tier("a", p * 5 + c * 25) : tier("b", p * 1 + c * 5)') is None
    assert market._line_quote(row, basis, 'tier("a", p * 5 + c * 25 + p * 1)') is None
    assert market._line_quote(row, basis, 'tier("a", p * 5 + c * 25) * 2') is None
    req = {**row, "quota_type": 1}
    assert market._line_quote(req, basis, 'tier("request", fixed(.4))')["cny"]["request"] == .2
    assert market._line_quote(req, basis, 'p > 100 ? tier("a", fixed(2)) : tier("b", fixed(.4))') is None
    assert market._line_quote({**req, "billing_mode": ""}, basis, "")["cny"]["request"] == .005


def test_price_status_failure_keeps_catalog_without_inventing_currency(monkeypatch):
    provider = market.PROVIDERS[0]
    monkeypatch.setattr(market, "_provider_cache", {})
    monkeypatch.setattr(market, "SETTINGS", {})
    async def fake_read(url):
        if url.endswith("/api/status"):
            raise TimeoutError()
        return {"data": [{"model_name": "m", "quota_type": 0, "model_ratio": 2, "enable_groups": ["g"]}],
                "group_ratio": {"g": 1}}
    monkeypatch.setattr(market, "_read_public_json", fake_read)
    result = asyncio.run(market._load_provider(provider, True))
    assert result["status"] == "ok" and result["rows"][0]["price_quote"] is None


def test_comparison_profile_uses_shared_chat_sample_and_does_not_invent_cache():
    fallback = market._comparison_profile({})
    assert fallback["source"] == "example" and not fallback["cache_profile_available"]
    chat = {"name": "聊天", "requests": 20, "prompt": 200000, "completion": 10000,
            "cache_read": 100000, "cache_write": 20000, "cache_write_1h": 10000, "estimated": 0}
    p = market._comparison_profile({"by_kind": [chat]})
    assert p["source"] == "home_chat" and p["samples"] == 20
    assert (p["prompt"], p["completion"], p["cache_read"], p["cache_write"], p["cache_write_1h"]) == (10000, 500, 5000, 1000, 500)
    assert p["cache_profile_available"]
    assert not market._comparison_profile({"by_kind": [{**chat, "estimated": 1}]})["cache_profile_available"]
    assert not market._comparison_profile({"by_kind": [{**chat, "cache_read": 200000}]})["cache_profile_available"]
    assert market._comparison_profile({"by_kind": [{**chat, "requests": 0}]}) == fallback


def test_comparison_quote_same_workload_per_request_and_per_token():
    import pytest
    p = {"prompt": 10000, "completion": 500, "cache_read": 5000, "cache_write": 1000,
         "cache_write_1h": 500, "cache_profile_available": True}
    rates = {"input": 2, "output": 10, "cache_read": .2, "cache_write": 2.5, "cache_write_1h": 4}
    row = {"quota_type": 0, "price_quote": {"cny": rates, "nominal": None}}
    assert market._comparison_quote(row, p) == {"cny": {"plain": pytest.approx(2.5), "cached": pytest.approx(1.725)}}
    missing = {**row, "price_quote": {"cny": {**rates, "cache_write_1h": None}}}
    assert market._comparison_quote(missing, p) == {"cny": {"plain": pytest.approx(2.5)}}
    zero = {**row, "price_quote": {"cny": {k: 0 for k in rates}}}
    assert market._comparison_quote(zero, p)["cny"] == {"plain": 0, "cached": 0}
    fixed = {"quota_type": 1, "price_quote": {"cny": {"request": .02}}}
    assert market._comparison_quote(fixed, p)["cny"] == {"plain": 2, "cached": 2}
    assert market._comparison_quote({**row, "pricing_available": False}, p) == {}
    assert market._comparison_quote({**row, "price_quote": None}, p) == {}
    assert "cached" not in market._comparison_quote(row, {**p, "cache_profile_available": False})["cny"]


def test_comparison_catalog_prices_current_not_stale_and_keeps_unknown_group(monkeypatch):
    import usage_log
    p = market.PROVIDERS[0]
    q = market.PROVIDERS[1]
    monkeypatch.setattr(market, "PROVIDERS", (p, q))
    monkeypatch.setattr(market, "_catalog_lock", asyncio.Lock())
    monkeypatch.setattr(market, "SETTINGS", {})
    monkeypatch.setattr(usage_log, "summary", lambda days: {"by_kind": [
        {"name": "聊天", "requests": 10, "prompt": 100000, "completion": 5000,
         "cache_read": 0, "cache_write": 0, "cache_write_1h": 0, "estimated": 0}]})
    monkeypatch.setattr(usage_log, "route_model_activity", lambda days: [])
    monkeypatch.setattr(usage_log, "load_prices", lambda: {"routes": {}})
    async def load(provider, force=False):
        row = {"model_name": "same-model", "group": "g", "quota_type": 1,
               "price_quote": {"cny": {"request": .01}}, "pricing_available": True}
        return {"provider_id": provider["id"], "status": "ok" if provider == p else "stale",
                "message": "", "model_count": 1, "fetched_at": 123, "rows": [row]}
    async def monitor(provider, force=False):
        return {"status": "not_integrated", "rows": []}
    monkeypatch.setattr(market, "_load_provider", load)
    monkeypatch.setattr(market, "_load_monitor", monitor)
    result = asyncio.run(market.build_catalog())
    assert result["comparison_profile"]["samples"] == 10
    assert result["models"][0]["comparison_quote"] == {"cny": {"plain": 1}}
    assert result["models"][1]["comparison_quote"] == {}
    assert not result["models"][0]["configured"]


def test_group_declaration_endpoint_requires_current_exact_route_and_catalog(monkeypatch, tmp_path):
    import time
    import market_identity as identity
    monkeypatch.setattr(identity, "DB", tmp_path / "identity.db")
    provider = next(p for p in market.PROVIDERS if p["id"] == "shuaiapi")
    model = {"key": "my-opus", "model": "claude-opus-4-6"}
    route = {"id": "route-a", "name": "my relay", "base_url": provider["base"] + "/v1",
             "api_key": "test-key-not-for-browser", "models": [model]}
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes": [route]})
    row = {"model_name": model["model"], "group": "standard", "pricing_available": True}
    other = {**row, "group": "cheap"}
    cache = {provider["id"]: {"status": "ok", "fetched_at": int(time.time()), "rows": [row, other]}}
    monkeypatch.setattr(market, "_provider_cache", cache)
    monkeypatch.setattr(market, "_catalog_lock", asyncio.Lock())
    app = FastAPI()
    app.include_router(market.router)
    headers = {"X-AH-Request": "1", "Sec-Fetch-Site": "same-origin"}
    client = TestClient(app)
    def association(r=row):
        candidate = market._binding_candidates()[("route-a", "my-opus")]
        return market._association(r, provider, *candidate,
                                   identity.read_all().get(("route-a", "my-opus")), fresh=True)
    def body(r=row, **kw):
        return {"provider_id": provider["id"], "group": r["group"], "route_id": "route-a",
                "model_key": model["key"], "model_name": model["model"], "ticket": association(r)["ticket"], **kw}
    url = "/api/model-market/group-declaration"
    assert not identity.DB.exists()
    initial = body()
    assert not identity.DB.exists()
    assert client.post(url, json=initial).status_code == 403
    assert client.post(url, json={**initial, "group": "cheap"}, headers=headers).status_code == 409
    assert client.post(url, json=initial, headers=headers).json() == {"ok": True, "status": "owner_declared"}
    assert association()["status"] == "owner_declared"
    assert association(other)["status"] == "declared_elsewhere"
    assert "test-key-not-for-browser" not in repr(identity.read_all())
    assert "signature" not in association() and "salt" not in association()
    assert client.post(url, json=initial, headers=headers).status_code == 409
    previous = body()
    route["api_key"] = "replacement-key"
    assert association()["status"] == "identity_changed"
    assert client.post(url, json=previous, headers=headers).status_code == 409
    assert client.post(url, json=body(other), headers=headers).status_code == 200
    assert association(other)["status"] == "owner_declared"
    route["base_url"] = provider["base"] + "/other"
    assert association(other)["status"] == "identity_changed"
    assert client.post(url, json=body(other), headers=headers).status_code == 200
    assert client.post(url, json=body(other, clear=True), headers=headers).status_code == 200
    assert association(other)["status"] == "unassigned"
    # Restore the original credential/config: an old pre-declaration ticket
    # must still be rejected after revocation.
    route["api_key"] = "test-key-not-for-browser"
    route["base_url"] = provider["base"] + "/v1"
    assert client.post(url, json=initial, headers=headers).status_code == 409
    route["base_url"] = "https://new-site.example/v1"
    assert association(other) is None
    route["base_url"] = provider["base"] + "/v1"
    cache[provider["id"]]["fetched_at"] = 1
    assert client.post(url, json=body(), headers=headers).status_code == 409


def test_group_binding_rejects_case_aliases_and_private_routes(monkeypatch):
    provider = market.PROVIDERS[0]
    route = {"id": "a", "base_url": provider["base"] + "/v1", "api_key": "fixture",
             "models": [{"key":"m", "model":"Opus"}]}
    row = {"model_name":"opus", "group":"standard", "pricing_available": True}
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes":[route]})
    candidate = market._binding_candidates()[("a", "m")]
    assert market._association(row, provider, *candidate, None, fresh=True) is None
    row["model_name"] = "Opus"
    assert market._association({**row, "group":"auto"}, provider, *candidate, None, fresh=True) is None
    assert market._association(row, provider, *candidate, None, fresh=False) == {"status":"unassigned"}
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes":[route], "seat_model_routes":[
        {**route, "id":"seat_test"}]})
    assert market._binding_candidates() == {}


def test_group_declaration_ticket_expires_even_if_service_stays_up(monkeypatch, tmp_path):
    import market_identity as identity
    import time
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setattr(identity, "DB", tmp_path / "market-identity.db")
    provider = next(p for p in market.PROVIDERS if p["id"] == "shuaiapi")
    model = {"key": "private-model", "model": "claude-opus-4-6"}
    route = {"id": "test-route", "name": "sample", "base_url": provider["base"] + "/v1",
             "api_key": "test-only", "models": [model]}
    row = {"model_name": model["model"], "group": "standard", "pricing_available": True}
    issued_at = 1_800_000_000
    monkeypatch.setattr(identity.time, "time", lambda: issued_at)
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes": [route]})
    monkeypatch.setattr(market, "_provider_cache", {
        provider["id"]: {"status": "ok", "fetched_at": issued_at, "rows": [row]}
    })
    monkeypatch.setattr(market, "_catalog_lock", asyncio.Lock())
    association = market._association(row, provider, route, model, None, fresh=True)
    receipt = association["ticket"]
    body = {"provider_id": provider["id"], "group": "standard",
            "route_id": route["id"], "model_key": model["key"],
            "model_name": model["model"], "ticket": receipt}
    app = FastAPI()
    app.include_router(market.router)
    client = TestClient(app)
    headers = {"X-AH-Request": "1", "Sec-Fetch-Site": "same-origin"}
    url = "/api/model-market/group-declaration"
    assert identity.verify_ticket(route, model, provider["id"], "standard", "", receipt)
    assert not identity.verify_ticket(route, model, provider["id"], "other", "", receipt)
    assert not identity.verify_ticket({**route, "api_key": "changed"}, model, provider["id"], "standard", "", receipt)
    assert not identity.verify_ticket(route, model, provider["id"], "standard", "", receipt + "a")
    monkeypatch.setattr(identity.time, "time", lambda: issued_at + 601)
    assert not identity.verify_ticket(route, model, provider["id"], "standard", "", receipt)
    # Catalog itself remains fresh, but the owner receipt alone has expired.
    assert client.post(url, json=body, headers=headers).status_code == 409
    assert not identity.DB.exists()
    # Future forged timestamps are refused even with a valid MAC.
    future_receipt = receipt.split(".", 1)[0]
    monkeypatch.setattr(identity.time, "time", lambda: issued_at - 31)
    assert not identity.verify_ticket(route, model, provider["id"], "standard", "", receipt)


def test_group_declaration_real_access_middleware(monkeypatch, tmp_path):
    """Use the production access wrappers with synthetic signed credentials.
    No production app state, network, real credentials or paid requests.
    """
    import time
    import httpx
    import cf_access
    import market_identity as identity
    from request_limits import BodySizeLimitMiddleware
    from security_access import SecurityAccessMiddleware, SecurityAccessService
    from test_cf_access import TEAM, AUD, HOST, OUTING_AUD, _jwks, token, service_token

    monkeypatch.setenv("AIONSHOME_CF_ACCESS_TEAM", TEAM)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_AUD", AUD)
    monkeypatch.setenv("AIONSHOME_PUBLIC_HOST", HOST)
    monkeypatch.setenv("AIONSHOME_CF_ACCESS_OUTING_AUD", OUTING_AUD)
    monkeypatch.setattr(cf_access, "_CERTS", cf_access._Certs())

    async def fake_certs(issuer):
        return _jwks()

    monkeypatch.setattr(cf_access, "_fetch_certs", fake_certs)
    monkeypatch.setattr(identity, "DB", tmp_path / "identity.db")
    provider = market.PROVIDERS[0]
    model = {"key": "m", "model": "sample"}
    route = {"id": "r", "name": "sample", "base_url": provider["base"] + "/v1",
             "api_key": "fixture-only", "models": [model]}
    rows = [{"model_name": model["model"], "group": group, "pricing_available": True}
            for group in ("standard", "cheap")]
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes": [route]})
    monkeypatch.setattr(market, "_provider_cache", {
        provider["id"]: {"status": "ok", "fetched_at": int(time.time()), "rows": rows}
    })
    monkeypatch.setattr(market, "_catalog_lock", asyncio.Lock())
    service = SecurityAccessService(tmp_path / "audit")
    app = FastAPI()
    app.include_router(market.router)
    app.add_middleware(SecurityAccessMiddleware, service=service)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(cf_access.CloudflareAccessMiddleware)
    common = {"X-AH-Request": "1", "Sec-Fetch-Site": "same-origin", "Origin": f"https://{HOST}"}
    owner = {**common, "Cf-Access-Jwt-Assertion": token()}
    url = "/api/model-market/group-declaration"

    def body(row):
        return {"provider_id": provider["id"], "group": row["group"],
                "route_id": route["id"], "model_key": model["key"], "model_name": model["model"],
                "ticket": market._association(row, provider, route, model, None, fresh=True)["ticket"]}

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url=f"https://{HOST}") as client:
            first, second = map(body, rows)
            # Even knowing a valid declaration receipt cannot bypass Access.
            for headers in (common,
                            {**common, "Cf-Access-Jwt-Assertion": service_token()},
                            {**common, "Cf-Access-Jwt-Assertion": service_token(aud=[AUD])},
                            {**common, "Cf-Access-Jwt-Assertion": token(exp=time.time()-3600)},
                            {**owner, "Origin": "https://different.example"},
                            {**owner, "Sec-Fetch-Site": "cross-site"},
                            {k:v for k,v in owner.items() if k != "X-AH-Request"}):
                result = await client.post(url, json=first, headers=headers)
                assert result.status_code == 403
                assert not identity.DB.exists()
            # Two competing declarations for the same route/revision:
            # one succeeds and the other must conflict, not overwrite.
            results = await asyncio.gather(client.post(url, json=first, headers=owner),
                                           client.post(url, json=second, headers=owner))
            assert sorted(r.status_code for r in results) == [200, 409]
            saved = identity.read_all()[("r", "m")]
            winner = first if results[0].status_code == 200 else second
            assert saved["group_name"] == winner["group"]
            assert (await client.post(url, json=winner, headers=owner)).status_code == 409
        await service.stop()

    asyncio.run(run())

def test_new_supplier_addresses_and_codeflow_quote(monkeypatch):
    providers = {p["id"]: p for p in market.PROVIDERS}
    assert providers["cc-coding"]["base"] == "https://modelrouter.fun"
    assert providers["codeflow"]["base"] == "https://codeflow.sh"
    assert providers["4router"]["monitor_url"] == "https://status.4router.net"
    assert all(p["monitor_url"] for p in providers.values())
    assert providers["switchbase"].get("pricing_api") is None
    # Old URL config is not silently treated as a new-origin route.
    monkeypatch.setattr(market, "SETTINGS", {"custom_model_routes": [{
        "id": "old", "name": "old", "base_url": "https://codeflow.asia/v1",
        "api_key": "old-key-not-to-transfer", "models": [{"key":"m", "model":"sample"}],
    }]})
    provider = providers["codeflow"]
    item = {"model":"sample", "displayName":"Example", "inputPricePerMillionTokens":10,
            "outputPricePerMillionTokens":50, "cachedInputPricePerMillionTokens":0,
            "cacheWritePricePerMillionTokens":12.5, "rules":[]}
    rows = market._normalize_codeflow(provider, {"cnyPerUsd":.2, "models":[
        item, {**item,"model":"conditional","rules":[{"kind":"price","inputTokensOver":100000}]},
        {**item,"model":"missing-rules","rules":None},
        {**item,"model":"negative","inputPricePerMillionTokens":-1},
    ]}, 123)
    first = rows[0]
    assert first["group"] == "未注明分组" and not first["configured"]
    assert first["price_quote"] == {"nominal":{"input":10,"output":50,"cache_read":0,"cache_write":12.5},
                                    "cny":{"input":2,"output":10,"cache_read":0,"cache_write":2.5},"cny_rate":.2}
    assert not market._concrete_group(first)
    assert first["price_scope"] == "public_base"
    assert market._comparison_quote(first, market._comparison_profile({})) == {}
    assert all(r["price_quote"] is None for r in rows[1:])
    assert "old-key-not-to-transfer" not in repr(rows)
    unknown = market._normalize_codeflow(provider, {"models":[item]}, 123)[0]
    assert unknown["price_quote"]["cny"] is None


def test_codeflow_loader_uses_verified_custom_endpoint_only(monkeypatch):
    provider = next(p for p in market.PROVIDERS if p["id"] == "codeflow")
    monkeypatch.setattr(market, "_provider_cache", {})
    monkeypatch.setattr(market, "SETTINGS", {})
    monkeypatch.setattr(market, "_fetch_semaphore", asyncio.Semaphore(4))
    calls = []
    async def read(url):
        calls.append(url)
        return {"cnyPerUsd": .2, "models":[{"model":"sample","inputPricePerMillionTokens":1,
                                           "outputPricePerMillionTokens":2,"rules":[]}]}
    monkeypatch.setattr(market, "_read_public_json", read)
    result = asyncio.run(market._load_provider(provider, True))
    assert result["status"] == "ok" and result["model_count"] == 1
    assert calls == ["https://codeflow.sh/api/pricing"]
    assert result["rows"][0]["price_quote"]["cny"]["output"] == .4

def test_4router_public_probe_exact_group_and_model(monkeypatch):
    from datetime import datetime, timezone
    now = 1800000000
    monkeypatch.setattr(market.time, "time", lambda: now)
    monkeypatch.setattr(market, "_monitor_cache", {})
    monkeypatch.setattr(market, "_fetch_semaphore", asyncio.Semaphore(4))
    stamp = datetime.fromtimestamp(now - 30, timezone.utc).isoformat()
    def probe(id_, name, model, status, checked=stamp):
        return {"id":id_, "latest":{"name":name,"model":model,"groupName":"Claude",
                                     "status":status,"checkedAt":checked,"latencyMs":1200,
                                     "message":"must-not-leak","endpoint":"https://private.example"}}
    payload = {"providerTimelines":[probe("a","cheapClaude","claude-opus-5","error"),
                                    probe("b","ClaudeApiV","claude-opus-5","operational"),
                                    probe("c","ClaudeMax","opus","operational","2020-01-01T00:00:00Z")],
               "availabilityStats":{"a":[{"period":"7d","totalChecks":100,"operationalCount":10}],
                                    "b":[{"period":"30d","totalChecks":300,"operationalCount":299},
                                         {"period":"7d","totalChecks":100,"operationalCount":80}],
                                    "c":[{"period":"7d","totalChecks":100,"operationalCount":100}]}}
    calls = []
    async def read(url):
        calls.append(url)
        return payload
    monkeypatch.setattr(market, "_read_public_json", read)
    provider = next(p for p in market.PROVIDERS if p["id"] == "4router")
    result = asyncio.run(market._load_monitor(provider, True))
    assert calls == ["https://status.4router.net/api/dashboard?trendPeriod=7d"]
    assert result["status"] == "ok" and len(result["rows"]) == 3
    rows = result["rows"]
    matched = market._match_monitor("4router","claude-opus-5",rows,"ClaudeApiV")
    assert matched["success_rate"] == 80 and matched["probe_checks"] == 100
    assert matched["status"] == "healthy" and matched["total_requests"] is None
    assert matched["sample_kind"] == "probe"
    assert market._match_monitor("4router","claude-opus-5",rows,"cheapClaude")["status"] == "error"
    assert market._match_monitor("4router","claude-opus-5",rows,"ClaudeMax") is None
    assert market._match_monitor("4router","claude-opus-5",rows) is None
    assert market._match_monitor("4router","claude-opus-5",rows+[matched],"ClaudeApiV") is None
    assert market._match_monitor("4router","opus",rows,"ClaudeMax")["status"] == "unknown"
    assert "must-not-leak" not in repr(rows) and "private.example" not in repr(rows)

def test_new_embed_sources_and_empty_monitor_is_not_success(monkeypatch):
    providers = {p["id"]: p for p in market.PROVIDERS}
    assert providers["selart"]["monitor_base"] == "https://sub.selart.cc"
    assert providers["ebutterfly"]["monitor_base"] == "https://status.ebutterfly.cc"
    monkeypatch.setattr(market, "_monitor_cache", {})
    monkeypatch.setattr(market, "_fetch_semaphore", asyncio.Semaphore(4))
    calls = []
    async def read(url):
        calls.append(url)
        return {"data":["sample"],"time_window":"24h"}
    async def batch(url, selected):
        calls.append(url)
        assert selected == ["sample"]
        return {"data":[{"model_name":"sample","current_status":"healthy",
                         "total_requests":12,"success_rate":75}]}
    monkeypatch.setattr(market, "_read_public_json", read)
    monkeypatch.setattr(market, "_request_public_json", batch)
    for provider_id in ("selart", "ebutterfly"):
        result = asyncio.run(market._load_monitor(providers[provider_id], True))
        assert result["status"] == "ok" and len(result["rows"]) == 1
        base = providers[provider_id]["monitor_base"]
        assert calls[-2:] == [base+"/api/model-status/embed/config/selected",
                             base+"/api/model-status/embed/status/batch?window=24h"]
    async def empty(url):
        return {"data":[]}
    monkeypatch.setattr(market, "_read_public_json", empty)
    assert asyncio.run(market._load_monitor(providers["selart"], True))["status"] == "stale"
    monkeypatch.setattr(market, "_monitor_cache", {})
    assert asyncio.run(market._load_monitor(providers["selart"], True))["status"] == "unavailable"


def test_jixiang_public_logs_keep_model_aggregate_separate_from_group(monkeypatch):
    now = 1800000000
    monkeypatch.setattr(market.time, "time", lambda: now)
    monkeypatch.setattr(market, "_monitor_cache", {})
    monkeypatch.setattr(market, "_fetch_semaphore", asyncio.Semaphore(4))
    item = {"model":"[A]claude","current_status":"available","count_source":"logs",
            "calls":4,"successes":3,"availability":100,"group":"","groups":["a","b"],
            "response_p50":2.5,"first_token_p50":.125,"channel_names":["private-upstream"]}
    payload = {"metric_source":"logs","window_minutes":5,"collected_at":now-10,
               "models":[item,{**item,"group":"a","calls":2,"successes":0,"current_status":"unavailable"},
                         {**item,"model":"probe","count_source":"probe"},
                         {**item,"model":"zero","calls":0,"successes":0}]}
    calls = []
    async def read(url):
        calls.append(url)
        return payload
    monkeypatch.setattr(market, "_read_public_json", read)
    provider = next(p for p in market.PROVIDERS if p["id"] == "jixiang")
    result = asyncio.run(market._load_monitor(provider, True))
    assert calls == ["https://online.jixiangai.xyz/api/status"]
    assert result["status"] == "ok" and len(result["rows"]) == 3
    rows = result["rows"]
    matched = market._match_monitor("jixiang","[A]claude",rows,"b")
    assert matched["success_rate"] == 75 and matched["total_requests"] == 4
    assert matched["group"] == "跨分组日志汇总" and matched["latency_ms"] == 2500
    assert matched["first_token_p50_ms"] == 125
    assert market._match_monitor("jixiang","[A]claude",rows,"a")["status"] == "error"
    assert market._match_monitor("jixiang","[A]claude",rows+[matched],"b") is None
    assert market._match_monitor("jixiang","[a]claude",rows,"a") is None
    assert market._match_monitor("jixiang","probe",rows,"a") is None
    assert market._match_monitor("jixiang","zero",rows,"a")["sample_sufficient"] is False
    assert "private-upstream" not in repr(rows)
    stale = market._normalize_jixiang_logs({**payload,"collected_at":now-601}, now)
    assert all(r["status"] == "unknown" for r in stale)


def test_timi_monitor_only_rows_do_not_invent_public_prices(monkeypatch):
    from datetime import datetime, timezone
    now = 1800000000
    monkeypatch.setattr(market.time, "time", lambda: now)
    monkeypatch.setattr(market, "_monitor_cache", {})
    monkeypatch.setattr(market, "_fetch_semaphore", asyncio.Semaphore(4))
    async def read(url):
        assert url == "https://status.timicc.com/api/dashboard?trendPeriod=7d"
        return {"providerTimelines":[{"id":"a","latest":{
            "model":"sample","name":"probe A","groupName":"marketing category",
            "status":"operational","checkedAt":datetime.fromtimestamp(now-20,timezone.utc).isoformat()}}],
            "availabilityStats":{"a":[{"period":"7d","totalChecks":100,"operationalCount":90}]}}
    monkeypatch.setattr(market, "_read_public_json", read)
    provider = next(p for p in market.PROVIDERS if p["id"] == "timi")
    result = asyncio.run(market._load_monitor(provider, True))
    assert result["status"] == "ok"
    monitor = result["rows"][0]
    assert monitor["sample_kind"] == "probe" and monitor["source"].startswith("TIMI")
    rows = market._monitor_only_rows(provider,result["rows"],set())
    assert len(rows) == 1 and rows[0]["pricing_available"] is False
    assert rows[0]["group"] == "probe A" and rows[0]["monitor"] == monitor
    assert rows[0]["quota_type"] is None and not market._concrete_group(rows[0])
    assert market._comparison_quote(rows[0],market._comparison_profile({})) == {}
    assert market._match_monitor("timi","sample",result["rows"],"marketing category") is None

def test_auth_page_and_official_status_do_not_count_as_relay_monitor(monkeypatch):
    providers = {p["id"]: p for p in market.PROVIDERS}
    monkeypatch.setattr(market, "_provider_cache", {})
    monkeypatch.setattr(market, "_monitor_cache", {})
    timi = asyncio.run(market._load_provider(providers["timi"], True))
    assert timi["status"] == "auth_or_private" and "401" not in timi["message"]
    assert timi["rows"] == [] and "登录" in timi["message"]
    codeflow = asyncio.run(market._load_monitor(providers["codeflow"], True))
    assert codeflow["status"] == "not_integrated" and "非本站线路实测" in codeflow["message"]
    kbq = asyncio.run(market._load_monitor(providers["kbq"], True))
    assert kbq["status"] == "not_integrated" and "匿名读取被拒绝" in kbq["message"]

def test_directory_observation_is_opt_in_and_expires(monkeypatch):
    import time
    import market_identity as identity
    provider = market.PROVIDERS[0]
    route = {"id":"fixture","name":"fixture","base_url":provider["base"]+"/v1",
             "api_key":"synthetic-fixture","models":[{"key":"m","model":"Opus"},
                                                     {"key":"n","model":"Other"}]}
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":[route]})
    now = [int(time.time())]
    monkeypatch.setattr(market.time,"time",lambda:now[0])
    monkeypatch.setattr(market,"_provider_cache",{provider["id"]:{
        "status":"ok","fetched_at":now[0],"rows":[{"model_name":"Opus"},{"model_name":"Other"}]}})
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    monkeypatch.setattr(market,"_directory_cache",{})
    monkeypatch.setattr(market,"_directory_busy",False)
    calls=[]
    async def offline_directory(*args):
        calls.append(1)
        return frozenset({"Opus","other"})
    monkeypatch.setattr(market.relay_models,"fetch_market_list",offline_directory)
    app=FastAPI()
    app.include_router(market.router)
    client=TestClient(app)
    headers={"X-AH-Request":"1","Sec-Fetch-Site":"same-origin"}
    url="/api/model-market/directory-check"
    def body(key="m",name="Opus"):
        saved,model=market._binding_candidates()[("fixture",key)]
        return {"provider_id":provider["id"],"route_id":"fixture","model_key":key,"model_name":name,
                "ticket":identity.directory_ticket(saved,model,provider["id"]),"confirmed":True}
    initial=body()
    assert client.post(url,json=initial).status_code==403
    assert client.post(url,json={**initial,"confirmed":False},headers=headers).status_code==400
    assert client.post(url,json={**initial,"model_name":"opus"},headers=headers).status_code==409
    assert not calls and not market._directory_cache
    assert client.post(url,json=initial,headers=headers).json()["status"]=="listed"
    assert client.post(url,json=body("n","Other"),headers=headers).json()["status"]=="not_listed"
    assert len(calls)==1
    route["api_key"]="new-synthetic-fixture"
    assert client.post(url,json=initial,headers=headers).status_code==409
    saved,model=market._binding_candidates()[("fixture","m")]
    assert market._directory_evidence(provider,saved,model,"Opus",fresh=False)=={"status":"unchecked"}
    assert client.post(url,json=body(),headers=headers).json()["status"]=="listed"
    now[0]+=601
    assert market._directory_evidence(provider,saved,model,"Opus",fresh=False)=={"status":"unchecked"}
    assert client.post(url,json=body(),headers=headers).status_code==409
    assert len(calls)==2


def test_directory_check_rejects_changed_config_and_unsupported_paths(monkeypatch):
    import time
    import market_identity as identity
    provider=market.PROVIDERS[0]
    route={"id":"r","base_url":provider["base"]+"/v1","api_key":"fixture",
           "models":[{"key":"m","model":"sample"}]}
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":[route]})
    monkeypatch.setattr(market,"_provider_cache",{provider["id"]:{
        "status":"ok","fetched_at":int(time.time()),"rows":[{"model_name":"sample"}]}})
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    monkeypatch.setattr(market,"_directory_cache",{})
    monkeypatch.setattr(market,"_directory_busy",False)
    saved,model=market._binding_candidates()[("r","m")]
    ticket=identity.directory_ticket(saved,model,provider["id"])
    assert not identity.verify_directory_ticket(saved,model,provider["id"],identity.ticket(saved,model,provider["id"],"standard",""))
    assert not market._directory_candidate(provider,{**saved,"base_url":"https://other.example/v1"},model,"sample")
    assert not market._directory_candidate(provider,{**saved,"base_url":provider["base"]+"/other"},model,"sample")
    async def changed(*args):
        route["api_key"]="changed-fixture"
        return frozenset({"sample"})
    monkeypatch.setattr(market.relay_models,"fetch_market_list",changed)
    app=FastAPI()
    app.include_router(market.router)
    client=TestClient(app)
    result=client.post("/api/model-market/directory-check",
        json={"provider_id":provider["id"],"route_id":"r","model_key":"m","model_name":"sample",
              "ticket":ticket,"confirmed":True},headers={"X-AH-Request":"1"})
    assert result.status_code==409 and not market._directory_cache and not market._directory_busy

def test_market_directory_parser_rejects_partial_or_malformed_lists():
    import pytest
    import relay_models as relay
    assert relay._exact_market_ids({"data":[{"id":"Opus"},{"id":"models/opus"}]}) == frozenset({"Opus","models/opus"})
    assert relay._exact_market_ids({"data":[]}) == frozenset()
    for payload in ({"data":[{"id":"model"}],"has_more":True},
                    {"data":[{"id":"model"}],"next_page":"page2"},
                    {"data":[{"id":"model"}],"success":False},
                    {"data":[{"id":"model"}],"error":{"message":"failed"}},
                    {"data":[{"id":"model"},{"name":"missing id"}]},
                    {"data":[{"id":" model"}]},
                    {"data":[{"id":"x"}]*(relay.MAX_ITEMS+1)},
                    {"models":["model"]},None):
        with pytest.raises(relay.RelayModelsError):
            relay._exact_market_ids(payload)

def test_market_directory_network_policy_uses_no_private_addresses(monkeypatch):
    import pytest
    import httpx
    import relay_models as relay
    async def resolve(*args):
        return ["93.184.216.34","127.0.0.1"]
    monkeypatch.setattr(relay,"_resolve",resolve)
    monkeypatch.setenv("AIONSHOME_RELAY_ALLOW","fixture.example:443")
    u=httpx.URL("https://fixture.example/v1/models")
    with pytest.raises(relay.RelayModelsError):
        asyncio.run(relay._pick_address(u,public_only=True))
    async def multicast(*args):
        return ["224.0.0.1"]
    monkeypatch.setattr(relay,"_resolve",multicast)
    with pytest.raises(relay.RelayModelsError):
        asyncio.run(relay._pick_address(u,public_only=True))
    async def public(*args):
        return ["93.184.216.34"]
    monkeypatch.setattr(relay,"_resolve",public)
    assert asyncio.run(relay._pick_address(u,public_only=True))=="93.184.216.34"

def test_market_directory_fetch_with_offline_http_transport(monkeypatch):
    import pytest
    import httpx
    import relay_models as relay
    calls=[]
    async def resolve(url, *, public_only=False):
        assert public_only and url.host=="fixture.example"
        return "93.184.216.34"
    monkeypatch.setattr(relay,"_pick_address",resolve)
    monkeypatch.setattr(relay,"_active",0)
    class Stream(httpx.AsyncByteStream):
        def __init__(self,body):
            self.body=body
        async def __aiter__(self):
            yield self.body
    def handler(request):
        calls.append((request.method,request.url.path,request.headers["Host"]))
        assert not request.content
        if len(calls)==1:
            return httpx.Response(200,stream=Stream(b'{"data":[{"id":"Opus"},{"id":"models/opus"}]}'))
        return httpx.Response(302,headers={"Location":"https://other.example/v1/models"},stream=Stream(b""))
    monkeypatch.setattr(relay,"_client",lambda:httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                                follow_redirects=False,trust_env=False))
    result=asyncio.run(relay.fetch_market_list("https://fixture.example/v1","synthetic-fixture"))
    assert result==frozenset({"Opus","models/opus"})
    with pytest.raises(relay.RelayModelsError):
        asyncio.run(relay.fetch_market_list("https://fixture.example/v1","synthetic-fixture"))
    assert calls==[("GET","/v1/models","fixture.example")]*2
    assert relay._active==0

def test_route_group_declaration_preserves_legacy_and_limits_matching_rows(monkeypatch, tmp_path):
    import time
    import market_identity as identity
    import usage_log
    monkeypatch.setattr(identity,"DB",tmp_path/"identity.db")
    provider=next(p for p in market.PROVIDERS if p["id"]=="shuaiapi")
    route={"id":"r","name":"standard fixture","base_url":provider["base"]+"/v1","api_key":"fixture",
           "models":[{"key":"a","model":"Opus"},{"key":"b","model":"Sonnet"},{"key":"c","model":"Other"}]}
    another={"id":"other-route","base_url":provider["base"]+"/v1","api_key":"fixture",
             "models":[{"key":"d","model":"Opus"}]}
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":[route,another]})
    monkeypatch.setattr(market,"PROVIDERS",(provider,))
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    rows=[{"id":name+"|"+group,"provider_id":provider["id"],"provider":provider["name"],
           "model_name":name,"group":group,"pricing_available":True}
          for name,group in (("Opus","standard"),("Opus","cheap"),("Sonnet","standard"),("Other","cheap"))]
    result={"provider_id":provider["id"],"status":"ok","message":"","fetched_at":int(time.time()),"rows":rows,"model_count":3}
    monkeypatch.setattr(market,"_provider_cache",{provider["id"]:result})
    async def load(*args):
        return result
    async def monitor(*args):
        return {"status":"not_integrated","rows":[]}
    monkeypatch.setattr(market,"_load_provider",load)
    monkeypatch.setattr(market,"_load_monitor",monitor)
    monkeypatch.setattr(usage_log,"route_model_activity",lambda days:[{"route":"r","model":"a","requests":7}])
    monkeypatch.setattr(usage_log,"load_prices",lambda:{"routes":{}})
    monkeypatch.setattr(usage_log,"summary",lambda days:{})
    saved,model=market._binding_candidates()[("r","a")]
    identity.set_binding(saved,model,provider["id"],"cheap","")
    saved,model=market._binding_candidates()[("r","b")]
    identity.set_binding(saved,model,provider["id"],"standard","")
    legacy=identity.read_all()
    assert not identity.read_routes()
    def catalog():
        return {r["id"]:r for r in asyncio.run(market.build_catalog(False))["models"]}
    def assoc(catalog_,row,route_id="r"):
        return next(r for r in catalog_[row]["configured_routes"] if r["route_id"]==route_id)["group_association"]
    data=catalog()
    a=assoc(data,"Opus|standard")
    assert a["status"]=="declared_elsewhere" and a["legacy_groups"]==["cheap","standard"]
    assert a["route_coverage"]==2 and a["route_total"]==3
    assert not data["Opus|standard"]["group_configured"]
    app=FastAPI()
    app.include_router(market.router)
    client=TestClient(app)
    url="/api/model-market/group-declaration"
    headers={"X-AH-Request":"1"}
    body={"provider_id":provider["id"],"route_id":"r","model_key":"a","model_name":"Opus",
          "group":"standard","ticket":a["route_ticket"],"scope":"route"}
    assert client.post(url,json={**body,"group":"cheap"},headers=headers).status_code==409
    assert client.post(url,json={**body,"scope":"model"},headers=headers).status_code==409
    assert client.post(url,json=body,headers=headers).json()=={"ok":True,"status":"owner_declared","scope":"route"}
    assert identity.read_all()==legacy
    assert client.post(url,json=body,headers=headers).status_code==409
    data=catalog()
    assert data["Opus|standard"]["group_configured"] and data["Sonnet|standard"]["group_configured"]
    assert not data["Opus|cheap"]["group_configured"] and not data["Other|cheap"]["group_configured"]
    assert assoc(data,"Other|cheap")["group"]=="standard"
    assert assoc(data,"Opus|standard","other-route")["status"]=="unassigned"
    assert next(r for r in data["Opus|cheap"]["configured_routes"] if r["route_id"]=="r")["activity"] is None
    assert next(r for r in data["Opus|standard"]["configured_routes"] if r["route_id"]=="r")["activity"]["requests"]==7
    a=assoc(data,"Opus|standard")
    assert "ticket" not in a and a["scope"]=="route"
    clear={**body,"ticket":a["route_ticket"],"clear":True}
    assert client.post(url,json=clear,headers=headers).status_code==200
    assert assoc(catalog(),"Opus|cheap")["status"]=="unassigned"
    assert identity.read_all()==legacy
    assert client.post(url,json=body,headers=headers).status_code==409


def test_route_group_receipt_and_durable_identity_are_distinct(monkeypatch,tmp_path):
    import market_identity as identity
    monkeypatch.setattr(identity,"DB",tmp_path/"identity.db")
    route={"id":"r","base_url":"https://example.com/v1","api_key":"fixture",
           "models":[{"key":"a","model":"Opus"}]}
    t=identity.route_ticket(route,"p","standard",None,{})
    assert identity.verify_route_ticket(route,"p","standard",None,{},t)
    more={**route,"models":route["models"]+[{"key":"b","model":"Sonnet"}]}
    assert not identity.verify_route_ticket(more,"p","standard",None,{},t)
    assert not identity.verify_route_ticket(route,"p","cheap",None,{},t)
    identity.set_route_binding(route,"p","standard","")
    assert identity.read_all()=={}
    saved=identity.read_routes()["r"]
    assert identity.route_description(saved,more,"p","standard")["status"]=="owner_declared"
    assert identity.route_description(saved,{**route,"api_key":"changed"},"p","standard")["status"]=="identity_changed"
    assert identity.route_description(saved,{**route,"base_url":"https://new.example/v1"},"p","standard")["status"]=="identity_changed"

def test_monitor_without_matching_price_is_visible_without_guessing_group(monkeypatch, tmp_path):
    import time
    import market_identity as identity
    import usage_log
    monkeypatch.setattr(identity,"DB",tmp_path/"identity.db")
    provider=next(p for p in market.PROVIDERS if p["id"]=="4router")
    monkeypatch.setattr(market,"PROVIDERS",(provider,))
    monkeypatch.setattr(market,"SETTINGS",{})
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    quote={"id":"price","provider_id":"4router","provider":"4router","model_name":"gemini-4-neon",
           "group":"standard","pricing_available":True}
    async def price(*args):
        return {"provider_id":"4router","status":"ok","message":"","fetched_at":int(time.time()),"rows":[quote],"model_count":1}
    matched={"model_name":"gemini-4-neon","group":"standard","status":"healthy","success_rate":99,"sample_sufficient":True}
    other={**matched,"group":"other-probe","status":"error","success_rate":5}
    extra={**matched,"model_name":"gemini-4-hydrogen","group":"new-probe"}
    duplicate={**matched,"model_name":"duplicate","group":"unknown"}
    async def monitor(*args):
        return {"status":"ok","rows":[matched,other,extra,duplicate,{**duplicate}],"fetched_at":int(time.time())}
    monkeypatch.setattr(market,"_load_provider",price)
    monkeypatch.setattr(market,"_load_monitor",monitor)
    monkeypatch.setattr(usage_log,"route_model_activity",lambda days:[])
    monkeypatch.setattr(usage_log,"load_prices",lambda:{"routes":{}})
    monkeypatch.setattr(usage_log,"summary",lambda days:{})
    rows=asyncio.run(market.build_catalog(False))["models"]
    assert len(rows)==3
    assert rows[0]["monitor"]["success_rate"]==99
    assert rows[0]["group"]=="standard"
    evidence=[r for r in rows if r["pricing_available"] is False]
    assert {r["group"] for r in evidence}=={"other-probe","new-probe"}
    assert all(r["group_ratio"] is None and r["comparison_quote"]=={} and r["configured_routes"]==[] for r in evidence)
    assert all("非已验证的计费分组" in r["group_description"] for r in evidence)


def test_own_inventory_includes_unlisted_models_and_preserves_group_identity(monkeypatch,tmp_path):
    import market_identity as identity
    monkeypatch.setattr(identity,"DB",tmp_path/"identity.db")
    p=next(p for p in market.PROVIDERS if p["id"]=="4router")
    route={"id":"r","name":"fixture","base_url":p["base"]+"/v1","api_key":"synthetic-fixture",
           "models":[{"key":"a","model":"gemini-4-neon"},{"key":"b","model":"gemini-unlisted"}]}
    unknown={"id":"u","name":"another fixture","base_url":"https://unlisted.example/v1","api_key":"synthetic-other",
             "models":[{"key":"c","model":"gemini-4-carbon"}]}
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":[route,unknown]})
    candidates=market._binding_candidates()
    saved,model=candidates[("r","a")]
    identity.set_route_binding(saved,p["id"],"standard","")
    price={"provider_id":p["id"],"model_name":"gemini-4-neon","group":"standard","pricing_available":True}
    monitor={"provider_id":p["id"],"model_name":"gemini-unlisted","group":"standard","pricing_available":False}
    activity={("r","a"):{"requests":3,"completed":2,"failed":1}}
    def inventory():
        return market._own_feed_inventory((p,),[price,monitor],identity.read_all(),identity.read_routes(),
                                          market._binding_candidates(),activity,{},None)
    r,u=inventory()
    a,b=r["models"]
    assert a["group_status"]=="owner_declared" and a["group"]=="standard" and a["catalog_count"]==1
    assert a["activity"]["completed"]==2
    assert b["catalog_count"]==0 and b["group_status"]=="group_not_in_catalog"
    assert u["provider_id"] is None and u["models"][0]["catalog_count"]==0
    assert "synthetic-fixture" not in repr([r,u]) and "base_url" not in repr([r,u]) and "signature" not in repr([r,u])
    route["api_key"]="replacement-fixture"
    assert inventory()[0]["models"][0]["group_status"]=="identity_changed"

def test_inventory_directory_check_without_public_quote_is_explicit_and_scoped(monkeypatch):
    import time
    import market_identity as identity
    provider=market.PROVIDERS[0]
    route={"id":"inventory","name":"fixture","base_url":provider["base"]+"/v1","api_key":"synthetic-fixture",
           "models":[{"key":"a","model":"gemini-saved"},{"key":"b","model":"gemini-removed"}]}
    another={"id":"another","name":"fixture2","base_url":provider["base"]+"/v1","api_key":"synthetic-another",
             "models":[{"key":"c","model":"gemini-other"}]}
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":[route,another]})
    monkeypatch.setattr(market,"_provider_cache",{})
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    monkeypatch.setattr(market,"_directory_cache",{})
    monkeypatch.setattr(market,"_directory_busy",False)
    now=[int(time.time())]
    monkeypatch.setattr(market.time,"time",lambda:now[0])
    calls=[]
    async def offline_directory(*args):
        calls.append(1)
        return frozenset({"gemini-saved","gemini-new","private-fixture-id"})
    monkeypatch.setattr(market.relay_models,"fetch_market_list",offline_directory)
    rows=[{"provider_id":provider["id"],"model_name":name,"group":"standard","pricing_available":True}
          for name in ("gemini-saved","gemini-new")]
    def inventory(status="ok"):
        return market._own_feed_inventory((provider,),rows,{}, {},market._binding_candidates(),{}, {},None,
            {("inventory","a"):{"completed":3,"failed":1,"interrupted":2,"last_seen":now[0]}},{provider["id"]:status})
    r,other=inventory()
    assert not calls and not market._directory_cache
    assert r["models"][0]["public_directory"]=="listed"
    assert r["models"][1]["public_directory"]=="not_listed"
    assert inventory("stale")[0]["models"][1]["public_directory"]=="unknown"
    assert r["models"][0]["recent_activity"]["failed"]==1
    assert r["models"][1]["recent_activity"] is None
    assert r["models"][0]["directory_evidence"]["status"]=="unchecked"
    body=r["directory_check"]
    app=FastAPI()
    app.include_router(market.router)
    client=TestClient(app)
    url="/api/model-market/directory-check"
    headers={"X-AH-Request":"1"}
    assert client.post(url,json=body).status_code==403
    assert client.post(url,json={**body,"confirmed":False},headers=headers).status_code==400
    assert client.post(url,json={**body,"scope":"catalog"},headers=headers).status_code==409
    assert client.post(url,json={**body,"route_id":"another","model_key":"c","model_name":"gemini-other"},headers=headers).status_code==409
    assert not calls
    assert client.post(url,json=body,headers=headers).json()["status"]=="listed"
    assert client.post(url,json=body,headers=headers).json()["status"]=="listed"
    assert len(calls)==1
    r,other=inventory()
    assert r["models"][0]["directory_evidence"]["status"]=="listed"
    assert r["models"][1]["directory_evidence"]["status"]=="not_listed"
    assert other["models"][0]["directory_evidence"]["status"]=="unchecked"
    assert r["discovery"]["directory_count"]==3 and r["discovery"]["new_count"]==2
    assert r["discovery"]["public_new_ids"]==["gemini-new"]
    assert "private-fixture-id" not in repr(r) and "synthetic-fixture" not in repr(r)
    assert inventory("stale")[0]["discovery"]["public_new_ids"]==[]
    now[0]+=601
    assert inventory()[0]["discovery"] is None
    assert inventory()[0]["models"][0]["directory_evidence"]["status"]=="unchecked"
    assert client.post(url,json=body,headers=headers).status_code==409
    fresh=inventory()[0]["directory_check"]
    route["api_key"]="replacement-fixture"
    assert client.post(url,json=fresh,headers=headers).status_code==409
    assert len(calls)==1

def test_supplier_inventory_exact_endpoint_group_and_price(monkeypatch,tmp_path):
    import time
    import market_identity as identity
    import usage_log
    monkeypatch.setattr(identity,"DB",tmp_path/"identity.db")
    p=next(p for p in market.PROVIDERS if p["id"]=="4router")
    routes=[{"id":id_,"name":id_,"base_url":p["base"]+path,"api_key":"synthetic-"+id_,
             "models":[{"key":id_+"-m","model":"gemini-4-neon"}]}
            for id_,path in (("standard","/v1"),("cheap","/v1/"),("other","/other"),("unknown","/v1"))]
    monkeypatch.setattr(market,"SETTINGS",{"custom_model_routes":routes})
    monkeypatch.setattr(market,"PROVIDERS",(p,))
    monkeypatch.setattr(market,"_catalog_lock",asyncio.Lock())
    monkeypatch.setattr(market,"_directory_cache",{})
    rows=[{"id":group,"provider_id":p["id"],"provider":p["name"],"model_name":"gemini-4-neon",
           "group":group,"group_description":"description-"+group,"quota_type":0,
           "pricing_available":True,"price_quote":{"cny":{"input":price,"output":price*5}}}
          for group,price in (("standard",4),("cheap",1.8))]
    result={"provider_id":p["id"],"status":"ok","message":"","fetched_at":int(time.time()),"rows":rows,"model_count":1}
    monkeypatch.setattr(market,"_provider_cache",{p["id"]:result})
    async def load(*args):return result
    async def monitor(*args):return {"status":"ok","rows":[]}
    monkeypatch.setattr(market,"_load_provider",load)
    monkeypatch.setattr(market,"_load_monitor",monitor)
    monkeypatch.setattr(usage_log,"route_model_activity",lambda days:[])
    monkeypatch.setattr(usage_log,"load_prices",lambda:{"routes":{}})
    monkeypatch.setattr(usage_log,"summary",lambda days:{})
    for id_,group in (("standard","standard"),("cheap","cheap"),("other","standard")):
        route,_=market._binding_candidates()[(id_,id_+"-m")]
        identity.set_route_binding(route,p["id"],group,"")
    def inventory():
        return {r["route_id"]:r for r in asyncio.run(market.build_catalog(False))["own_routes"]}
    inv=inventory()
    assert inv["standard"]["endpoint_bucket"]==inv["cheap"]["endpoint_bucket"]==inv["unknown"]["endpoint_bucket"]
    assert inv["standard"]["endpoint_bucket"]!=inv["other"]["endpoint_bucket"]
    assert inv["standard"]["models"][0]["group_quote"]["price_quote"]["cny"]["input"]==4
    assert inv["cheap"]["models"][0]["group_quote"]["price_quote"]["cny"]["input"]==1.8
    assert inv["unknown"]["models"][0]["group_quote"] is None
    assert inv["unknown"]["models"][0]["group_price_status"]=="unassigned"
    assert inv["standard"]["group_management"]["current_group"]=="standard"
    assert [a["group"] for a in inv["standard"]["group_management"]["choices"]]==["cheap"]
    assert [a["group"] for a in inv["unknown"]["group_management"]["choices"]]==["cheap","standard"]
    assert "synthetic-standard" not in repr(inv) and "base_url" not in repr(inv)
    # Owner can manage a removed group even when the price source is unreadable.
    result["status"]="stale"
    inv=inventory()
    assert inv["standard"]["models"][0]["group_price_status"]=="source_unknown"
    assert inv["standard"]["models"][0]["group_quote"] is None
    assert not inv["standard"]["group_management"]["choices"]
    clear=inv["standard"]["group_management"]["clear"]
    app=FastAPI();app.include_router(market.router);client=TestClient(app)
    url="/api/model-market/group-declaration"
    headers={"X-AH-Request":"1"}
    assert client.post(url,json=clear).status_code==403
    assert client.post(url,json={**clear,"clear":False},headers=headers).status_code==409
    assert client.post(url,json={**clear,"group":"cheap"},headers=headers).status_code==409
    assert client.post(url,json={**clear,"route_id":"cheap","model_key":"cheap-m"},headers=headers).status_code==409
    assert client.post(url,json=clear,headers=headers).status_code==200
    assert client.post(url,json=clear,headers=headers).status_code==409
    after=inventory()
    assert after["standard"]["group_management"]["current_group"] is None
    assert after["cheap"]["group_management"]["current_group"]=="cheap"
    assert after["other"]["group_management"]["current_group"]=="standard"


def test_public_catalog_history_successful_snapshots_not_failures(tmp_path):
    history=market.market_catalog_history
    now=1800000000
    p={"id":"p","pricing_api":"https://example.com/api/pricing"}
    def snapshot(stamp,pairs,status="ok"):
        return {"provider_id":"p","status":status,"fetched_at":stamp,
                "rows":[{"model_name":name,"group":group,"pricing_available":True} for name,group in pairs]}
    def read(stamp,pairs,status="ok",provider=p):
        return history.update_and_read([provider],[snapshot(stamp,pairs,status)],stamp,600)
    assert read(now,[("gemini-old","standard"),("gemini-same","cheap")])["events"]==[]
    assert read(now+60,[],"timeout")["events"]==[]
    assert read(now+120,[])["events"]==[]
    assert read(now+180,[("gemini-same","cheap"),("gemini-same","cheap")])["events"]==[]
    events=read(now+240,[("gemini-new","standard"),("gemini-same","cheap")])["events"]
    assert {(e["model_name"],e["group_name"],e["kind"]) for e in events}=={
        ("gemini-old","standard","absent"),("gemini-new","standard","listed")}
    assert all(e["previous_at"]==now and e["observed_at"]==now+240 for e in events)
    assert len(read(now+240,[("gemini-new","standard"),("gemini-same","cheap")])["events"])==2
    new_provider={**p,"pricing_api":"https://new.example/api/pricing"}
    assert len(read(now+300,[("gemini-different","standard")],provider=new_provider)["events"])==2
    after=read(now+360,[("gemini-different","cheap")],provider=new_provider)["events"]
    assert len(after)==4
    assert {(e["group_name"],e["kind"]) for e in after if e["observed_at"]==now+360}=={("standard","absent"),("cheap","listed")}
    assert history.update_and_read([new_provider],[],now+history.RETENTION_SECONDS+400,600)["events"]==[]

def test_micu_public_model_performance_preserves_group_and_unknown_sample(monkeypatch):
    provider=next(p for p in market.PROVIDERS if p["id"]=="micu")
    monkeypatch.setattr(market,"_monitor_cache",{})
    monkeypatch.setattr(market,"_fetch_semaphore",asyncio.Semaphore(4))
    calls=[]
    now=int(market.time.time())
    async def read(url):
        calls.append(url)
        if url.endswith("/groups"):
            return {"data":[{"group_name":"standard","availability_rate":100,"updated_at":now,"is_online":True},
                            {"group_name":"cheap","availability_rate":5,"updated_at":now-10000,"is_online":False}]}
        assert url.endswith("/model-performance")
        return {"data":{"enabled":True,"window_hours":1,"groups":{
            "standard":[{"model_name":"gemini-fixture","success_rate":99,"avg_latency_ms":5000,"avg_ttft_ms":600,"has_ttft":True}],
            "cheap":[{"model_name":"gemini-fixture","success_rate":5,"avg_latency_ms":2000,"has_ttft":False},
                     {"model_name":"invalid","success_rate":120}]}}}
    monkeypatch.setattr(market,"_read_public_json",read)
    d=asyncio.run(market._load_monitor(provider,True))
    assert d["status"]=="ok" and len(d["rows"])==2 and len(calls)==2
    assert all(url.startswith(provider["base"]+"/api/monitoring/public/") for url in calls)
    a=market._match_monitor("micu","gemini-fixture",d["rows"],"standard")
    assert a["status"]=="unknown" and a["sample_sufficient"] is False
    assert a["reported_success_rate"]==99 and a["success_rate"] is None
    assert a["total_requests"] is None and a["updated_at"] is None
    assert a["first_token_avg_ms"]==600
    assert market._match_monitor("micu","gemini-fixture",d["rows"],"cheap")["reported_success_rate"]==5
    assert market._match_monitor("micu","gemini-fixture",d["rows"],"other") is None
    assert market._match_monitor("micu","gemini-fixture",d["rows"]+[a],"standard") is None
    assert [g["fresh"] for g in d["group_observations"]]==[True,False]


def test_monitor_failure_stays_stale_until_next_success(monkeypatch):
    provider=next(p for p in market.PROVIDERS if p["id"]=="micu")
    monkeypatch.setattr(market,"_monitor_cache",{})
    monkeypatch.setattr(market,"_fetch_semaphore",asyncio.Semaphore(4))
    now=[int(market.time.time())]
    monkeypatch.setattr(market.time,"time",lambda:now[0])
    calls=[]
    fail=[False]
    async def read(url):
        calls.append(url)
        if fail[0]:raise TimeoutError()
        if url.endswith("/groups"):return {"data":[]}
        return {"data":{"enabled":True,"window_hours":1,"groups":{"standard":[{"model_name":"fixture","success_rate":99}]}}}
    monkeypatch.setattr(market,"_read_public_json",read)
    first=asyncio.run(market._load_monitor(provider,True))
    assert first["status"]=="ok"
    fail[0]=True;now[0]+=1
    stale=asyncio.run(market._load_monitor(provider,True))
    assert stale["status"]=="stale" and stale["fetched_at"]==first["fetched_at"]
    assert stale["attempted_at"]==now[0]
    assert asyncio.run(market._load_monitor(provider,False))["status"]=="stale"
    assert len(calls)==4
    now[0]+=market.MONITOR_CACHE_SECONDS+1;fail[0]=False
    assert asyncio.run(market._load_monitor(provider,False))["status"]=="ok"
    assert len(calls)==6

def test_old_source_observations_do_not_reappear_as_healthy():
    now=1796359500
    base={"status":"healthy","success_rate":98,"total_requests":12}
    for provider,age in (("jumeng",600),("apistar",1800)):
        old={**base,"updated_at":now-age-1}
        fresh={**base,"updated_at":now-1}
        assert market._current_monitor_observation(provider,old,"ok",now)["status"]=="unknown"
        assert market._current_monitor_observation(provider,fresh,"ok",now)["status"]=="healthy"
        assert market._current_monitor_observation(provider,fresh,"stale",now)["success_rate"] is None
    from datetime import datetime,timezone
    fmt=lambda ts:datetime.fromtimestamp(ts,timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    assert market._current_monitor_observation("dzzi",{**base,"updated_at":fmt(now-601)},"ok",now)["status"]=="unknown"
    assert market._current_monitor_observation("dzzi",{**base,"updated_at":fmt(now-60)},"ok",now)["status"]=="healthy"
    assert market._current_monitor_observation("micu",{"reported_success_rate":100,"sample_sufficient":False},"ok",now)["status"]=="unknown"
    assert market._current_monitor_observation("micu",{"reported_success_rate":100},"stale",now)["reported_success_rate"] is None
