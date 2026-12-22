import json
import sys
import re
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context_builder import render_merged_timeline


def test_lounge_report_summary_remains_visible_in_later_model_timeline():
    summary = "刚才去朋友家聊了养花，对方最近在种薄荷。"
    rendered = render_merged_timeline(
        [
            {
                "source": "group",
                "sender": "aion",
                "content": summary,
                "created_at": 1786369912.0,
                "attachments": json.dumps(
                    [
                        {
                            "type": "lounge_visit_report",
                            "direction": "outbound",
                            "partner_name": "朋友",
                            "summary": summary,
                        }
                    ],
                    ensure_ascii=False,
                ),
            }
        ],
        "aion",
    )

    assert any(summary in item["content"] for item in rendered)


class GroupWindowContinuityTest(unittest.IsolatedAsyncioTestCase):
    async def test_family_group_keeps_current_group_and_only_own_private_background(self):
        import chatroom
        import context_builder

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "timeline.db"

            def connect():
                return aiosqlite.connect(db_path)

            async with connect() as db:
                await db.executescript("""
                    CREATE TABLE messages (
                        id TEXT, conv_id TEXT, role TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT);
                    CREATE TABLE chatroom_messages (
                        id TEXT, room_id TEXT, sender TEXT, content TEXT,
                        created_at REAL, attachments TEXT
                    );
                    INSERT INTO chatroom_rooms VALUES
                        ('old-group', 'group'), ('new-group', 'group'),
                        ('private-room', 'connor_1v1');
                """)
                # Insert out of time order; include private rows for each actor.
                for i in reversed(range(1, 41)):
                    content = f"timeline-row-{i:02d}"
                    if i % 5 == 0 and i != 40:
                        await db.execute(
                            "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
                            (str(i), "private-conv", "user", f"aion-private-row-{i:02d}", i, "[]"),
                        )
                        room_id = "private-room"
                        content = f"connor-private-row-{i:02d}"
                    else:
                        room_id = "new-group" if i == 40 else "old-group"
                    await db.execute(
                        "INSERT INTO chatroom_messages VALUES (?, ?, ?, ?, ?, ?)",
                        (str(i), room_id, "user", content, i, "[]"),
                    )
                await db.commit()

            with (
                patch.object(context_builder, "get_db", connect),
                patch.object(chatroom, "load_worldbook", return_value={}),
                patch.object(chatroom, "_read_connor_persona", return_value=""),
                patch.object(chatroom, "build_ability_block", new=AsyncMock(return_value="")),
                patch.object(chatroom, "with_current_device_context", side_effect=lambda history, **kw: history),
                patch.object(chatroom, "scoped_group_hub", new=AsyncMock(return_value="")),
                patch.object(chatroom, "build_memory_blocks", new=AsyncMock(return_value={
                    "time_block": "test time", "memory_block": "", "digest_result": {},
                })),
            ):
                for build in (chatroom.build_aion_group_context, chatroom.build_connor_group_context,
                              chatroom.build_connor_1v1_context):
                    for limit in (4, 32):
                        with self.subTest(actor=build.__name__, limit=limit):
                            history, _ = await build(
                                "new-group", [], context_limit=limit,
                                query_text="Continue the previous conversation",
                            )
                            wire = "\n".join(message["content"] for message in history)
                            if build is chatroom.build_connor_1v1_context:
                                actual = [int(m) for m in re.findall(
                                    r"(?:timeline|connor-private)-row-(\d+)", wire)]
                                self.assertEqual(list(range(41 - limit, 41)), actual)
                            else:
                                actor = "aion" if build is chatroom.build_aion_group_context else "connor"
                                other = "connor" if actor == "aion" else "aion"
                                self.assertEqual(["40"], re.findall(r"timeline-row-(\d+)", wire))
                                expected = list(range(5, 40, 5))[-min(limit, 12):]
                                self.assertEqual(expected, [int(m) for m in re.findall(
                                    actor + r"-private-row-(\d+)", wire)])
                                self.assertNotIn(other + "-private-row", wire)
                                self.assertIn("不是这个群里的发言", wire)


    async def test_family_private_background_scope_cutoff_and_text_only(self):
        import context_builder as cb
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "family.db"
            def connect():
                return aiosqlite.connect(db_path)
            async with connect() as db:
                await db.executescript("""
                    CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL, attachments TEXT);
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT, actor TEXT);
                    CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL, attachments TEXT);
                    INSERT INTO chatroom_rooms VALUES ('family','group',''), ('billiards_game','group',''),
                        ('fox','connor_1v1',''), ('bird','seat_1v1','ai3'), ('stranger','seat_1v1','ai4');
                    INSERT INTO messages VALUES ('a-old','a','user','AION_OWN_TEXT',1,'["/uploads/SECRET_IMAGE.png"]'),
                        ('a-new','a','assistant','AION_FUTURE',2,'[]'),
                        ('a-sys','a','system','SYSTEM_SECRET',1,'[]');
                    INSERT INTO chatroom_messages VALUES
                        ('c','fox','connor','CONNOR_OWN_TEXT',1,'[]'),
                        ('j','bird','ai3','JASPER_OWN_TEXT',1,'[]'),
                        ('x','stranger','ai4','OTHER_PRIVATE',1,'[]'),
                        ('bad','bird','connor','WRONG_SENDER',1,'[]'),
                        ('g','family','user','GROUP_TEXT',1,'[]');
                """)
                await db.commit()
            with patch.object(cb, "get_db", connect):
                for actor, marker in (("aion","AION_OWN_TEXT"),("connor","CONNOR_OWN_TEXT"),("ai3","JASPER_OWN_TEXT")):
                    block = await cb.family_private_background(actor, "family", 30, history_before=2)
                    self.assertIn(marker, block)
                    for denied in ("AION_OWN_TEXT","CONNOR_OWN_TEXT","JASPER_OWN_TEXT",
                                   "OTHER_PRIVATE","WRONG_SENDER","GROUP_TEXT","AION_FUTURE",
                                   "SYSTEM_SECRET","SECRET_IMAGE"):
                        if denied != marker:
                            self.assertNotIn(denied, block)
                    for room in ("", "missing", "fox", "billiards_game"):
                        self.assertEqual("", await cb.family_private_background(actor, room, 30))
                self.assertEqual("", await cb.family_private_background("ai4","family",30))
                self.assertIn("AION_FUTURE", await cb.family_private_background("aion","family",30))


class BoundedTimelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_paging_keeps_visible_system_events_and_reads_only_recent_rows(self):
        import context_builder as cb

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'timeline.db'
            async with aiosqlite.connect(path) as db:
                await db.executescript('''
                    CREATE TABLE messages (id TEXT, conv_id TEXT, role TEXT, content TEXT, created_at REAL, attachments TEXT);
                    CREATE TABLE chatroom_rooms (id TEXT, type TEXT);
                    CREATE TABLE chatroom_messages (id TEXT, room_id TEXT, sender TEXT, content TEXT, created_at REAL, attachments TEXT);
                    INSERT INTO chatroom_rooms VALUES ('old','group'),('new','group'),('private','connor_1v1');
                ''')
                await db.executemany('INSERT INTO chatroom_messages VALUES (?,?,?,?,?,?)',
                    [(str(i), 'old', 'user', f'old-{i}', i, '[]') for i in range(1000)])
                # Several pages of invisible notices, including equal timestamps.
                await db.executemany('INSERT INTO chatroom_messages VALUES (?,?,?,?,?,?)',
                    [(f'h{i}', 'new', 'system', 'UI only', 2000, '[]') for i in range(150)])
                events = [('pat', '拍一拍', '[{"type":"system_model_context"}]'),
                          ('supervision', '查看了动态：今天正常', '[]'),
                          ('web', '搜索了天气', '[]'), ('music', '点了一首歌', '[]')]
                for i, (msg_id, content, attachments) in enumerate(events):
                    await db.execute('INSERT INTO chatroom_messages VALUES (?,?,?,?,?,?)',
                                     (msg_id, 'old', 'system', content, 1500 + i, attachments))
                await db.execute("INSERT INTO messages VALUES ('p','conv','user','private',1504,'[]')")
                await db.execute("INSERT INTO chatroom_messages VALUES ('c','private','user','private',1504,'[]')")
                await db.commit()

            fetched = []
            @asynccontextmanager
            async def connect():
                async with aiosqlite.connect(path) as db:
                    execute = db.execute
                    async def counted(sql, params=()):
                        cur = await execute(sql, params)
                        original = cur.fetchall
                        async def fetchall():
                            rows = await original()
                            fetched.append(len(rows))
                            return rows
                        cur.fetchall = fetchall
                        return cur
                    db.execute = counted
                    yield db

            with patch.object(cb, 'get_db', connect), patch.object(cb, 'load_trip_products', AsyncMock(return_value={})):
                for who, private_id in [('aion', 'p'), ('connor', 'c')]:
                    fetched.clear()
                    result = await cb.fetch_merged_timeline(who, 6)
                    self.assertEqual([m['id'] for m in result], ['999','pat','supervision','web','music',private_id])
                    self.assertLess(sum(fetched), 400, 'Recent context must not materialize all old history')
                    # Bounds and room filters retain their existing meaning.
                    bounded = await cb.fetch_merged_timeline(who, 30, room_id='old', since_ts=1501, until_ts=1503)
                    self.assertEqual([m['id'] for m in bounded], ['supervision','web','music'])
                    ties = await cb.fetch_merged_timeline(who, 70, until_ts=999)
                    self.assertEqual([m['id'] for m in ties], [str(i) for i in range(930,1000)])
                async with aiosqlite.connect(path) as db:
                    await db.executemany('INSERT INTO chatroom_messages VALUES (?,?,?,?,?,?)',
                        [(f'tie{i}', 'new', 'user', 'same instant', 3000, '[]') for i in range(100)])
                    await db.commit()
                # More equal-time visible rows than one page: no skips or duplicates.
                tied = await cb.fetch_merged_timeline('connor', 90)
                self.assertEqual([m['id'] for m in tied], [f'tie{i}' for i in range(10,100)])


def test_shared_family_art_reaches_all_three_model_inputs(tmp_path, monkeypatch):
    import ai_providers
    import seat_chat
    from PIL import Image
    monkeypatch.setattr(ai_providers, "UPLOADS_DIR", tmp_path)
    actors = ("aion", "connor", "ai3")
    for author in actors:
        filename = author + ".png"
        Image.new("RGB", (4, 4), "blue").save(tmp_path / filename)
        url = "/uploads/" + filename
        rows = [
            {"source":"private","room_id":"p","sender":author,"content":"",
             "attachments":["/uploads/private.png"]},
            {"source":"group","room_id":"g","sender":"user","content":"画一张画","attachments":[]},
            {"source":"group","room_id":"g","sender":author,"content":"","attachments":[url]},
            {"source":"group","room_id":"g","sender":"user","content":"你们看看","attachments":[]},
        ]
        for viewer in actors:
            if viewer == "ai3":
                rendered = seat_chat._history(viewer, rows, 30, group=True, image_room_id="g")
            else:
                rendered = render_merged_timeline(rows, viewer)
            attachments = [a for m in rendered for a in m.get("attachments", [])]
            assert attachments == [url], (author, viewer, attachments)
            assert any("在家庭群分享的图片" in m["content"] for m in rendered)
            wire = ai_providers.build_multimodal_messages(rendered)
            images = [p for m in wire if isinstance(m["content"],list)
                      for p in m["content"] if p.get("type") == "image_url"]
            assert len(images) == 1 and images[0]["image_url"]["url"].startswith("data:image/png;base64,")
            if viewer == "ai3":
                off = seat_chat._history(viewer, rows, 30, group=True, image_room_id="g", include_image_attachments=False)
            else:
                off = render_merged_timeline(rows, viewer, include_image_attachments=False)
            assert not any(m.get("attachments") for m in off)


def test_shared_art_is_recent_and_local_only():
    from context_builder import recent_shared_art_indices, shared_art_attachments
    rows = [{"source":"group","sender":"aion","content":"","attachments":["/uploads/old.png"]}]
    rows += [{"source":"group","sender":"user","content":"next"} for _ in range(2)]
    for actor in ("aion","connor","ai3"):
        rows.append({"source":"group","sender":actor,"content":"","attachments":["/uploads/"+actor+".png"]})
    rows += [{"source":"private","sender":"ai3","content":"","attachments":["/uploads/private.png"]},
             {"source":"group","sender":"ai3","content":"","attachments":["/uploads/../secret.png","https://example.invalid/x.png"]}]
    assert recent_shared_art_indices(rows) == {4,5}
    assert not shared_art_attachments(rows[-1])
    assert not shared_art_attachments(rows[-2])


def test_private_dialogue_roles_restore_only_own_voice_with_group_transcript_unchanged():
    def row(source, sender, text, ts):
        return {"source": source, "sender": sender, "content": text, "created_at": ts, "attachments": "[]"}
    for who, own, other in (("aion", "assistant", "connor"), ("connor", "connor", "assistant")):
        merged = [row("private", "user", "PRIVATE_USER", 1),
                  row("private", own, "OWN_VOICE", 2),
                  row("private", other, "OTHER_VOICE", 3),
                  row("group", own, "GROUP_VOICE", 4),
                  row("private", "user", "CURRENT_USER", 5)]
        old = render_merged_timeline(merged, who)
        result = render_merged_timeline(merged, who, private_dialogue_roles=True)
        def matching(marker, messages):
            return next(m for m in messages if marker in m["content"])
        assert matching("OWN_VOICE", old)["role"] == "user"
        assert matching("OWN_VOICE", result)["role"] == "assistant"
        assert "历史消息 -" not in matching("OWN_VOICE", result)["content"]
        for marker in ("OTHER_VOICE", "GROUP_VOICE"):
            assert matching(marker, result)["role"] == "user"
            assert "历史消息 -" in matching(marker, result)["content"]
        assert result[-1]["role"] == "user" and "CURRENT_USER" in result[-1]["content"]
        # No final assistant role/prefill when a private reply follows the final user row.
        ended = render_merged_timeline(merged + [row("private", own, "LATE_REPLY", 6)], who, private_dialogue_roles=True)
        assert ended[-1]["role"] == "user" and "LATE_REPLY" in ended[-1]["content"]
