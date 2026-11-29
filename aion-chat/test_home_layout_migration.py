"""Codex §109 M1：主页「旧排法换成新默认」那一次保存晚到时，不能盖掉别处已经存好的文件夹排法。"""

import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from routes import settings as settings_routes

HOME = Path(__file__).resolve().parent / "static" / "home.html"
OLD = {"theater": 0, "album": 1}
NEW = {"folder-later": 0, "folder-play": 1}


class HomeLayoutMigrationTests(unittest.TestCase):
    def put(self, store, positions, migration):
        body = settings_routes.HomeLayoutUpdate(version=2, positions=positions, migration=migration)
        with patch.object(settings_routes, "SETTINGS", store), patch.object(settings_routes, "save_settings"):
            return asyncio.run(settings_routes.update_home_layout(body))

    def test_late_migration_does_not_overwrite_a_folder_layout(self):
        store = {"home_layout": {"version": 2, "positions": dict(NEW)}}
        result = self.put(store, {"folder-play": 0, "folder-later": 1}, migration=True)
        self.assertEqual("already_migrated", result["skipped"])
        self.assertEqual(NEW, store["home_layout"]["positions"])

    def test_migration_replaces_an_old_layout(self):
        store = {"home_layout": {"version": 2, "positions": dict(OLD)}}
        self.put(store, NEW, migration=True)
        self.assertEqual(NEW, store["home_layout"]["positions"])

    def test_normal_drag_save_still_overwrites(self):
        store = {"home_layout": {"version": 2, "positions": dict(NEW)}}
        self.put(store, {"folder-play": 0, "folder-later": 1}, migration=False)
        self.assertEqual({"folder-play": 0, "folder-later": 1}, store["home_layout"]["positions"])

    def test_folder_edit_preserves_empty_and_rejects_old_clients(self):
        from fastapi import HTTPException
        store = {"home_layout": {"version": 2, "positions": dict(NEW)}}
        def put(**kwargs):
            body = settings_routes.HomeLayoutUpdate(**kwargs)
            with patch.object(settings_routes, "SETTINGS", store), patch.object(settings_routes, "save_settings"):
                return asyncio.run(settings_routes.update_home_layout(body))
        result = put(positions={"album": 0}, folders=[], folder_revision=0)
        self.assertEqual([], result["layout"]["folders"])
        self.assertEqual(1, result["layout"]["folder_revision"])
        self.assertEqual("already_migrated", put(positions=NEW, migration=True)["skipped"])
        for revision in (None, 0):
            with self.assertRaises(HTTPException) as error:
                put(positions=NEW, folder_revision=revision)
            self.assertEqual(409, error.exception.status_code)
        result = put(positions={"album": 3}, folder_revision=1)
        self.assertEqual([], result["layout"]["folders"])
        self.assertEqual(1, result["layout"]["folder_revision"])
        result = put(positions={"folder-custom-x": 0}, folder_revision=1,
                     folders=[{"id":"folder-custom-x","name":" 收藏 ","apps":["album"]}])
        self.assertEqual(2, result["layout"]["folder_revision"])
        self.assertEqual("收藏", result["layout"]["folders"][0]["name"])
        self.assertEqual(result["layout"], settings_routes._normalize_home_layout(store["home_layout"]))
        with self.assertRaises(HTTPException) as error:
            put(positions={}, folder_revision=2,
                folders=[{"id":"folder-a","name":"A","apps":["album"]},
                         {"id":"folder-b","name":"B","apps":["album"]}])
        self.assertEqual(400, error.exception.status_code)
        self.assertEqual(2, store["home_layout"]["folder_revision"])

    def test_page_cancels_a_pending_migration_when_the_server_already_has_folders(self):
        page = HOME.read_text(encoding="utf-8")
        self.assertIn("scheduleLayoutServerSave({ migration: true })", page)
        self.assertIn("migration: Boolean(options.migration)", page)
        sync = page[page.index("async function syncLayoutFromServer"):page.index("function requestLayoutSync")]
        self.assertLess(sync.index("cancelPendingMigrationSave();"), sync.index("const nextLayout"))


if __name__ == "__main__":
    unittest.main()
