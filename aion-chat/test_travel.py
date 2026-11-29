import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import autonomy
import autonomy_niches
import travel
import travel_places
import memory_hub_jobs as _mhj

REAL_COMPLETE = _mhj.complete  # 夹具会把 complete 换成假的，先留住真的

PLACE = travel_places.Place(name="雷克雅未克", country="冰岛", weather="阴，7°C", local_time="10月10日 17:02",
                            intro="冰岛的首都。", wiki_url="https://zh.wikipedia.org/wiki/x",
                            photos=[{"path": "/uploads/travel/a.jpg", "credit": "Wikipedia"},
                                    {"path": "/uploads/travel/b.jpg", "credit": "Commons"}])


@pytest.fixture
def env(monkeypatch):
    calls = {"written": [], "private": [], "group": [], "cards": [], "events": [], "lookup": []}

    async def lookup(name, **kw):
        calls["lookup"].append(name)
        return PLACE

    import config
    for a in ("aion", "connor", "ai3"):
        monkeypatch.setitem(config.MODELS, f"own-{a}", {"provider": "custom_openai", "model": a, "route_id": f"seat_{a}"})

    async def write(model, messages, **kw):  # 假的 memory_hub_jobs.complete：模型名是 own-<座位>
        actor = model.split("own-", 1)[1]
        prompt = messages[-1]["content"]
        calls["written"].append((actor, prompt))
        if "[选旅行目的地]" in prompt:
            calls["pick_prompt"] = prompt
            return '{"place": "挪威 罗弗敦群岛", "why": "想看极光"}'
        if "[全家出游]" in prompt:
            return f"{actor} 写的一段"
        return f"{actor} 的游记正文\n标题：北边的风"

    async def private(actor, text, atts=None, **kw):
        calls["private"].append((actor, text, atts))
        return {"id": f"m-{actor}"}

    async def group(room, actor, text, **kw):
        calls["group"].append((room, actor, text, kw.get("attachments")))
        return {"id": "g"}

    async def card(**kw):
        calls["cards"].append(kw)
        return {"id": "c", **kw}

    async def event(actor, action, title, *a, **kw):
        calls["events"].append((actor, action, title))
        return {}

    monkeypatch.setattr(travel_places, "lookup", lookup)
    monkeypatch.setattr(autonomy, "_actor_context", AsyncMock(return_value=[{"role": "user", "content": "人设"}]))
    import memory_hub_jobs
    monkeypatch.setattr(memory_hub_jobs, "complete", write)
    monkeypatch.setattr(memory_hub_jobs, "own_model", lambda actor: f"own-{actor}")
    monkeypatch.setattr(autonomy, "_save_private_message", private)
    monkeypatch.setattr(autonomy, "_save_autonomy_chatroom_message", group)
    monkeypatch.setattr(autonomy, "_latest_group_room_id", AsyncMock(return_value="room-group"))
    monkeypatch.setattr(autonomy, "append_idle_event", event)
    monkeypatch.setattr(autonomy, "_actor_label", lambda a: {"aion": "小克", "connor": "Lucien", "ai3": "Jasper"}.get(a, a))
    monkeypatch.setattr(autonomy_niches, "create_niche_card", card)
    monkeypatch.setattr(travel, "_user_name", lambda: "Ceci")
    return calls


def test_solo_trip_writes_feelings_and_plans_and_keeps_a_card(env):
    result = asyncio.run(travel.trip("solo", ["ai3"], where="named", named="冰岛雷克雅未克", wish="想看海"))
    assert env["lookup"] == ["冰岛雷克雅未克"]
    actor, prompt = env["written"][0]
    assert actor == "ai3" and "[独自旅行]" in prompt
    assert "感想" in prompt and "接下来想做什么" in prompt and "想看海" in prompt
    assert "此刻天气：阴，7°C" in prompt and "不要编" in prompt
    assert env["private"] == [("ai3", "ai3 的游记正文", ["/uploads/travel/a.jpg", "/uploads/travel/b.jpg"])]
    card = env["cards"][0]
    assert card["actor"] == "ai3" and card["title"] == "北边的风" and card["photo_path"] == "/uploads/travel/a.jpg"
    assert "旅行" in card["tags"] and result["title"] == "北边的风"


def test_duo_trip_is_a_scene_together(env):
    asyncio.run(travel.trip("duo", ["aion"], where="named", named="大理"))
    prompt = env["written"][0][1]
    assert "[两人同游]" in prompt and "你和Ceci" in prompt and "情景" in prompt
    assert env["cards"][0]["tags"][1] == "和Ceci"


def test_family_trip_each_ai_writes_its_own_part_in_turn(env):
    asyncio.run(travel.trip("family", ["aion", "connor", "ai3"], where="named", named="京都"))
    order = [actor for actor, _ in env["written"]]
    assert order == ["aion", "connor", "ai3"]  # 轮流，各用自己的模型
    prompts = [p for _, p in env["written"]]
    assert "你先开场" in prompts[0] and "接着前面的写" in prompts[1] and "你来收尾" in prompts[2]
    assert "小克：aion 写的一段" in prompts[1] and "Lucien：connor 写的一段" in prompts[2]
    assert all("不要替别人说话" in p for p in prompts)
    # 11-01：每位配不同的一张（两张照片时第三位轮回第一张），不再只有第一位带图
    assert [(g[1], g[3]) for g in env["group"]] == [
        ("aion", ["/uploads/travel/a.jpg"]), ("connor", ["/uploads/travel/b.jpg"]), ("ai3", ["/uploads/travel/a.jpg"])]
    assert {c["actor"] for c in env["cards"]} == {"aion", "connor", "ai3"}
    assert [c["photo_path"] for c in env["cards"]] == ["/uploads/travel/a.jpg", "/uploads/travel/b.jpg", "/uploads/travel/a.jpg"]
    place = env["cards"][0]["sources"][0]  # 游记里存一份「这个地方」：全部照片 + 天气
    assert [p["path"] for p in place["photos"]] == ["/uploads/travel/a.jpg", "/uploads/travel/b.jpg"]
    assert place["weather"] == "阴，7°C"


def test_ai_picks_destination_with_its_own_model(env, monkeypatch):
    monkeypatch.setattr(travel, "_visited", AsyncMock(return_value=["京都"]))
    asyncio.run(travel.trip("solo", ["ai3"], where="pick"))
    assert env["lookup"] == ["挪威 罗弗敦群岛"]
    assert "最近去过：京都" in env["pick_prompt"]
    assert [a for a, _ in env["written"]] == ["ai3", "ai3"]  # 选地点和写游记都用 ai3 自己的模型


def test_near_me_only_gives_the_city(env, monkeypatch):
    monkeypatch.setattr(travel, "near_user_city", AsyncMock(return_value="杭州市"))
    asyncio.run(travel.trip("solo", ["ai3"], where="near"))
    assert "小猫现在在杭州市" in env["pick_prompt"]


def test_no_own_model_means_no_trip(env, monkeypatch):
    import memory_hub_jobs
    monkeypatch.setattr(memory_hub_jobs, "own_model", lambda actor: "" if actor == "connor" else f"own-{actor}")
    with pytest.raises(ValueError, match="TA 自己的模型"):
        asyncio.run(travel.trip("family", ["aion", "connor"], where="named", named="京都"))
    assert env["written"] == [] and not travel.busy()


def test_line_deleted_mid_trip_stops_instead_of_falling_back(env, monkeypatch):
    """不打桩 complete：走真实的核对 + stream_ai 入口，确认没有任何模型被调用。"""
    import ai_providers
    import config
    import memory_hub_jobs
    monkeypatch.setattr(memory_hub_jobs, "complete", REAL_COMPLETE)
    called = []

    async def fake_stream(messages, model_key, meta=None, *a, **kw):
        called.append(model_key)
        yield "不该出现的游记"

    monkeypatch.setattr(ai_providers, "stream_ai", fake_stream)

    async def lookup_then_delete(name, **kw):  # 查地点的时候，线路被删了
        config.MODELS.pop("own-ai3", None)
        return PLACE

    monkeypatch.setattr(travel_places, "lookup", lookup_then_delete)
    with pytest.raises(config.ModelChanged):
        asyncio.run(travel.trip("solo", ["ai3"], where="named", named="京都"))
    assert called == [] and env["private"] == [] and not travel.busy()


def test_line_swapped_under_same_name_also_stops(env, monkeypatch):
    import ai_providers
    import config
    import memory_hub_jobs
    monkeypatch.setattr(memory_hub_jobs, "complete", REAL_COMPLETE)
    called = []

    async def fake_stream(messages, model_key, meta=None, *a, **kw):
        called.append(model_key)
        yield "x"

    monkeypatch.setattr(ai_providers, "stream_ai", fake_stream)

    async def lookup_then_swap(name, **kw):  # 同名但换了线路（地址变了）
        config.MODELS["own-ai3"] = {"provider": "custom_openai", "model": "ai3", "route_id": "ordinary",
                                    "base_url": "https://other.example/v1"}
        return PLACE

    monkeypatch.setattr(travel_places, "lookup", lookup_then_swap)
    with pytest.raises(config.ModelChanged):
        asyncio.run(travel.trip("solo", ["ai3"], where="named", named="京都"))
    assert called == []


def test_only_one_trip_at_a_time(env):
    assert travel.try_claim()
    try:
        with pytest.raises(travel.TravelBusy):
            asyncio.run(travel.trip("solo", ["ai3"], where="named", named="京都"))
    finally:
        travel.release()
    asyncio.run(travel.trip("solo", ["ai3"], where="named", named="京都"))  # 放开后能出发
    assert not travel.busy()  # 走完自动放开


def test_claimed_trip_releases_even_on_failure(env, monkeypatch):
    async def boom(name, **kw):
        raise ValueError("没找到")
    monkeypatch.setattr(travel_places, "lookup", boom)
    assert travel.try_claim()
    with pytest.raises(ValueError):
        asyncio.run(travel.trip("solo", ["ai3"], where="named", named="x", claimed=True))
    assert not travel.busy()


def test_bad_combinations_are_rejected(env):
    with pytest.raises(ValueError):
        asyncio.run(travel.trip("family", ["aion"], where="pick"))
    with pytest.raises(ValueError):
        asyncio.run(travel.trip("solo", ["aion", "connor"], where="pick"))
    with pytest.raises(ValueError):
        asyncio.run(travel.trip("solo", ["aion"], where="named", named=" "))


def test_title_line_is_split_off():
    assert travel._split_title("正文\n第二行\n标题：海边", "默认") == ("正文\n第二行", "海边")
    assert travel._split_title("没有标题", "默认") == ("没有标题", "默认")


def test_foreign_place_in_chinese_retries_with_english_map_query(monkeypatch):
    """11-01：狗蛋没去成「美国 檀香山 威基基海滩」——地图认不出中文写的外国地名，换成英文写法再查。"""
    asked = []

    async def fake_lookup(name, **_):
        asked.append(name)
        if name == "Waikiki Beach, Honolulu, Hawaii, USA":
            return travel_places.Place(name="Waikīkī Beach", country="美国", latitude=21.27, longitude=-157.83)
        raise ValueError(f"没找到「{name}」这个地方")

    async def fake_complete(key, messages, snapshot=None):
        assert "美国 檀香山 威基基海滩" in messages[-1]["content"]
        return "Waikiki Beach, Honolulu, Hawaii, USA\n"

    monkeypatch.setattr(travel_places, "lookup", fake_lookup)
    monkeypatch.setattr(_mhj, "complete", fake_complete)
    place = asyncio.run(travel._lookup_place("美国 檀香山 威基基海滩", {"key": "m", "snapshot": None}))
    assert asked == ["美国 檀香山 威基基海滩", "Waikiki Beach, Honolulu, Hawaii, USA"]
    assert place.name == "美国 檀香山 威基基海滩"  # 地图只给英文名时用小猫写的整串中文，不按空格截
    assert place.latitude == 21.27


def test_place_still_not_found_reports_the_original_name(monkeypatch):
    async def never(name, **_):
        raise ValueError(f"没找到「{name}」这个地方")

    async def fake_complete(key, messages, snapshot=None):
        return "Nowhere Land, Atlantis"

    monkeypatch.setattr(travel_places, "lookup", never)
    monkeypatch.setattr(_mhj, "complete", fake_complete)
    with pytest.raises(ValueError, match="没找到「亚特兰蒂斯」"):
        asyncio.run(travel._lookup_place("亚特兰蒂斯", {"key": "m", "snapshot": None}))


def test_display_name_never_truncates_multi_word_places(monkeypatch):
    """Codex §108 M1：按空格取最后一段会把「New York Central Park」截成「Park」。"""
    async def fake_lookup(name, **_):
        if name.startswith("EN:"):
            return travel_places.Place(name="Sensoji" if "日本" in name else "Central Park", country="日本" if "日本" in name else "美国")
        raise ValueError(f"没找到「{name}」这个地方")

    async def fake_complete(key, messages, snapshot=None):
        return "EN:" + messages[-1]["content"].split("地名：")[-1]

    monkeypatch.setattr(travel_places, "lookup", fake_lookup)
    monkeypatch.setattr(_mhj, "complete", fake_complete)
    model = {"key": "m", "snapshot": None}
    assert asyncio.run(travel._lookup_place("New York Central Park", model)).name == "Central Park"
    assert asyncio.run(travel._lookup_place("美国 夏威夷 Waikiki Beach", model)).name == "美国 夏威夷 Waikiki Beach"
    assert asyncio.run(travel._lookup_place("日本 东京 浅草 寺", model)).name == "日本 东京 浅草 寺"


def test_keepsake_keeps_the_place_but_only_our_travel_photos():
    """11-01：游记里留一份「这个地方」；照片地址只认旅行下载的本站图。"""
    kept = autonomy_niches._sources([{
        "title": "威基基海滩", "url": "", "place": "威基基海滩，夏威夷，美国", "intro": "简介" * 400,
        "weather": "晴，27°C", "local_time": "11月01日 09:30",
        "photos": [{"path": "/uploads/travel/a1.jpg", "credit": "c"}, {"path": "/uploads/../config.py"},
                   {"path": "https://evil.example/a.jpg"}, {"path": "/uploads/travel/x/../y.jpg"}, "坏的"],
    }, {"title": "只有网址", "url": "https://zh.wikipedia.org/wiki/x"}, {"title": "什么都没有"}])
    assert [p["path"] for p in kept[0]["photos"]] == ["/uploads/travel/a1.jpg"]
    assert len(kept[0]["intro"]) <= 600 and kept[0]["weather"] == "晴，27°C"
    assert kept[1] == {"title": "只有网址", "url": "https://zh.wikipedia.org/wiki/x"}
    assert len(kept) == 2


def test_translated_query_cannot_change_explicit_destination_country(monkeypatch):
    async def fake_lookup(name, **_):
        if name == "Tokyo, Japan":
            return travel_places.Place("wrong place", country="中国", country_code="cn")
        raise ValueError("not found")
    async def fake_complete(*args, **kwargs):
        return "Tokyo, Japan"
    monkeypatch.setattr(travel_places, "lookup", fake_lookup)
    monkeypatch.setattr(_mhj, "complete", fake_complete)
    with pytest.raises(ValueError, match="国家不匹配"):
        asyncio.run(travel._lookup_place("日本 东京", {"key": "m", "snapshot": None}))
