import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vg import cache
from vg import config
from vg import disk_libs
from vg import drives
from vg import web
from vg.cache import ensure_cache_dir, thumb_cache_get, thumb_cache_put
from vg.catalog import rebuild_indexes
from vg.catalog_db import load_catalog_videos, read_catalog_root
from vg.catalog_repository import find_video_by_id
from vg.disk_libs import (
    discover_indexed_roots,
    load_library_from_index,
    root_for_item,
    save_libraries_by_root,
    save_library_item,
    save_root_library,
)
from vg.privacy import set_privacy
from vg.roots import publish_unified_library, videos_for_scope
from vg.state import STATE
from vg.util import video_id


class MultiDiskPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root_a = self.base / "disk-a"
        self.root_b = self.base / "disk-b"
        self.root_a.mkdir()
        self.root_b.mkdir()
        (self.root_a / "same.mp4").write_bytes(b"a")
        (self.root_b / "same.mp4").write_bytes(b"b")

        self.old_vgdata = cache.VGDATA_DIR
        self.old_key = cache.KEY_FILE
        self.old_disk_vgdata = disk_libs.VGDATA_DIR
        self.old_config_vg = config.VGDATA_DIR
        self.old_config_prefs = config.PREFS_FILE
        self.old_drives_prefs = drives.PREFS_FILE
        self.old_drives_vg = drives.VGDATA_DIR
        from vg import catalog_db

        self.old_catalog_vg = catalog_db.VGDATA_DIR
        cache.VGDATA_DIR = self.base / "cache"
        cache.KEY_FILE = cache.VGDATA_DIR / "vault.key"
        disk_libs.VGDATA_DIR = cache.VGDATA_DIR
        config.VGDATA_DIR = cache.VGDATA_DIR
        catalog_db.VGDATA_DIR = cache.VGDATA_DIR
        config.PREFS_FILE = cache.VGDATA_DIR / "prefs.json"
        drives.PREFS_FILE = config.PREFS_FILE
        drives.VGDATA_DIR = cache.VGDATA_DIR
        cache.VGDATA_DIR.mkdir(parents=True, exist_ok=True)
        set_privacy(cache_location_value="program")

        self.old_state = {
            key: STATE.get(key)
            for key in (
                "root",
                "cache_dir",
                "videos",
                "by_id",
                "by_category",
                "facets",
                "tree",
                "disk_libs",
                "mounted_roots",
            )
        }
        STATE["root"] = self.root_a
        STATE["cache_dir"] = ensure_cache_dir(self.root_a)
        STATE["videos"] = []
        STATE["by_id"] = {}
        STATE["disk_libs"] = {}
        STATE["mounted_roots"] = [str(self.root_a), str(self.root_b)]

    def tearDown(self):
        for key, value in self.old_state.items():
            STATE[key] = value
        cache.VGDATA_DIR = self.old_vgdata
        cache.KEY_FILE = self.old_key
        disk_libs.VGDATA_DIR = self.old_disk_vgdata
        config.VGDATA_DIR = self.old_config_vg
        config.PREFS_FILE = self.old_config_prefs
        drives.PREFS_FILE = self.old_drives_prefs
        drives.VGDATA_DIR = self.old_drives_vg
        from vg import catalog_db

        catalog_db.VGDATA_DIR = self.old_catalog_vg
        self.tmp.cleanup()

    def item(self, root: Path, *, runtime_id=None, source_id=None):
        source_id = source_id or video_id("same.mp4")
        item = {
            "id": runtime_id or source_id,
            "name": "same",
            "filename": "same.mp4",
            "rel": "same.mp4",
            "folder": "",
            "ext": ".mp4",
            "size": 1,
            "_lib_root": str(root.resolve()),
            "_lib_cache": str(ensure_cache_dir(root)),
            "root": str(root.resolve()),
        }
        if runtime_id and runtime_id != source_id:
            item["_thumb_id"] = source_id
        return item

    def read_index(self, root: Path):
        cache_dir = ensure_cache_dir(root)
        return {
            "root": read_catalog_root(cache_dir),
            "videos": load_catalog_videos(cache_dir, root),
        }

    def test_unified_catalog_is_split_and_runtime_id_is_not_persisted(self):
        source_id = video_id("same.mp4")
        a = self.item(self.root_a, source_id=source_id)
        b = self.item(
            self.root_b,
            runtime_id="f" * 16,
            source_id=source_id,
        )

        saved = save_libraries_by_root([a, b])

        self.assertEqual(saved[str(self.root_a.resolve())], 1)
        self.assertEqual(saved[str(self.root_b.resolve())], 1)
        for root in (self.root_a, self.root_b):
            payload = self.read_index(root)
            self.assertEqual(payload["root"], str(root.resolve()))
            self.assertEqual(len(payload["videos"]), 1)
            self.assertEqual(payload["videos"][0]["id"], source_id)
            self.assertEqual(payload["videos"][0]["_lib_root"], str(root.resolve()))
            self.assertNotIn("_thumb_id", payload["videos"][0])

    def test_foreign_item_cannot_be_written_to_another_root(self):
        a = self.item(self.root_a)
        b = self.item(self.root_b)

        persisted = save_root_library(self.root_a, [a, b])

        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["_lib_root"], str(self.root_a.resolve()))

    def test_single_item_update_only_changes_owning_index(self):
        a = self.item(self.root_a)
        b = self.item(self.root_b)
        save_libraries_by_root([a, b])
        before_a = self.read_index(self.root_a)

        b["duration"] = 123.0
        self.assertTrue(save_library_item(b))

        self.assertEqual(self.read_index(self.root_a), before_a)
        self.assertEqual(self.read_index(self.root_b)["videos"][0]["duration"], 123.0)

    def test_delete_uses_root_and_only_updates_that_disk(self):
        source_id = video_id("same.mp4")
        a = self.item(self.root_a, source_id=source_id)
        b = self.item(self.root_b, runtime_id="f" * 16, source_id=source_id)
        save_libraries_by_root([a, b])
        STATE["videos"] = [a, b]
        rebuild_indexes(STATE["videos"])

        old_move = web.move_to_trash
        web.move_to_trash = lambda _path: (True, "ok")
        try:
            response = web.app.test_client().post(
                "/api/delete",
                json={
                    "items": [
                        {
                            "id": b["id"],
                            "root": str(self.root_b.resolve()),
                            "rel": b["rel"],
                        }
                    ],
                    "trash": True,
                },
            )
        finally:
            web.move_to_trash = old_move

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["removed"], [b["id"]])
        self.assertEqual(len(self.read_index(self.root_a)["videos"]), 1)
        self.assertEqual(len(self.read_index(self.root_b)["videos"]), 0)

    def test_failed_delete_does_not_publish_or_rewrite_membership(self):
        a = self.item(self.root_a)
        save_root_library(self.root_a, [a])
        STATE["videos"] = [a]
        rebuild_indexes(STATE["videos"])
        before = STATE["videos"]
        with (
            patch.object(web, "move_to_trash", return_value=(False, "denied")),
            patch.object(web, "publish_unified_library") as publish,
            patch.object(web, "rebuild_indexes") as rebuild,
        ):
            response = web.app.test_client().post("/api/delete", json={
                "items": [{"id": a["id"], "root": a["root"], "rel": a["rel"]}],
                "trash": True,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["removed"], [])
        self.assertIs(STATE["videos"], before)
        publish.assert_not_called()
        rebuild.assert_not_called()
        self.assertEqual(len(self.read_index(self.root_a)["videos"]), 1)

    def test_by_ids_confirms_missing_only_for_stable_online_loaded_catalog(self):
        root = str(self.root_a.resolve())
        cases = [
            ("stable", False, False, False, True, False, False, True),
            ("busy_start", True, False, False, True, False, False, False),
            ("busy_end", False, True, False, True, False, False, False),
            ("offline", False, False, True, True, False, False, False),
            ("unloaded", False, False, False, False, False, False, False),
            ("live", False, False, False, True, True, False, False),
            ("generation_changed", False, False, False, True, False, True, False),
        ]
        for name, busy_start, busy_end, offline, loaded, live, changed, confirmed in cases:
            with self.subTest(name=name):
                libs = {root: {"by_id": {}, "index_mtime": 1, "live": live}} if loaded else {}

                def missing(_vid, **_kwargs):
                    if changed:
                        STATE["lib_gen"] += 1
                    return None

                with (
                    patch.dict(STATE, {"lib_gen": 23, "disk_libs": libs}),
                    patch.object(web, "is_catalog_writer_busy", side_effect=[busy_start, busy_end]),
                    patch.object(web, "memory_catalog_ready", return_value=True),
                    patch.object(web, "offline_roots", return_value=[root.upper()] if offline else []),
                    patch.object(web, "find_video_by_id", side_effect=missing),
                ):
                    response = web.app.test_client().post("/api/videos-by-ids", json={
                        "ids": ["old-id"], "hints": {"old-id": {"root": root}},
                    })
                data = response.get_json()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(data["missing"][0]["confirmed"], confirmed)
                self.assertEqual(data["missing"][0].get("offline", False), offline and not busy_start)
                self.assertEqual(data["lib_gen"], 24 if changed else 23)

    def test_by_ids_confirmed_missing_keeps_current_catalog_rows(self):
        a = self.item(self.root_a)
        save_root_library(self.root_a, [a])
        STATE["videos"] = [a]
        rebuild_indexes(STATE["videos"])
        with patch.object(web, "is_catalog_writer_busy", return_value=False):
            response = web.app.test_client().post("/api/videos-by-ids", json={
                "ids": [a["id"], "old-id"],
                "hints": {vid: {"root": a["root"]} for vid in [a["id"], "old-id"]},
            })
        data = response.get_json()
        self.assertEqual([row["id"] for row in data["videos"]], [a["id"]])
        self.assertEqual(data["missing"], [{"id": "old-id", "root": a["root"], "confirmed": True}])

    def test_finished_scan_publishes_new_members_instead_of_old_unified_snapshot(self):
        from vg import roots
        from vg.cache import save_index
        a = self.item(self.root_a)
        b = self.item(self.root_b, runtime_id="f" * 16)
        save_libraries_by_root([a, b])
        STATE["videos"] = [a, b]
        rebuild_indexes(STATE["videos"])
        new = dict(a, id="new-id", rel="new.mp4", name="new", filename="new.mp4")
        self.assertTrue(save_index(ensure_cache_dir(self.root_a), self.root_a, [a, new]))
        with patch.object(roots, "archive_current_library") as archive:
            roots.on_scan_finished(self.root_a, [a, new])
        archive.assert_not_called()
        self.assertIn("new-id", STATE["disk_libs"][str(self.root_a.resolve())]["by_id"])
        self.assertEqual(len(STATE["videos"]), 3)

    def test_thumbnail_memory_cache_is_isolated_by_disk_cache(self):
        vid = video_id("same.mp4")
        cache_a = ensure_cache_dir(self.root_a)
        cache_b = ensure_cache_dir(self.root_b)

        thumb_cache_put(vid, b"a-jpeg", cache_a)
        thumb_cache_put(vid, b"b-jpeg", cache_b)

        self.assertEqual(thumb_cache_get(vid, cache_a), b"a-jpeg")
        self.assertEqual(thumb_cache_get(vid, cache_b), b"b-jpeg")

    def test_offline_item_never_falls_back_to_active_root(self):
        offline = self.base / "offline-disk"
        item = self.item(self.root_b)
        item["_lib_root"] = str(offline)
        item["root"] = str(offline)

        self.assertEqual(root_for_item(item), offline)

    def test_complete_disk_index_beats_partial_scan_state(self):
        first = self.item(self.root_a)
        second = dict(first)
        second["id"] = "e" * 16
        second["rel"] = "second.mp4"
        second["filename"] = "second.mp4"
        save_root_library(self.root_a, [first, second])
        STATE["videos"] = [first]

        scoped = videos_for_scope(str(self.root_a))

        self.assertEqual({v["rel"] for v in scoped}, {"same.mp4", "second.mp4"})

    def test_tree_count_matches_videos_for_scope_with_partial_state(self):
        from vg.roots import set_mounted_roots, tree_for_scope

        first = self.item(self.root_a)
        second = dict(first)
        second["id"] = "e" * 16
        second["rel"] = "folder/second.mp4"
        second["filename"] = "second.mp4"
        second["folder"] = "folder"
        save_root_library(self.root_a, [first, second])
        save_root_library(self.root_b, [self.item(self.root_b)])
        set_mounted_roots([str(self.root_a), str(self.root_b)], primary=str(self.root_a))
        # STATE 只剩部分片，模拟扫描中/合并滞后
        STATE["videos"] = [first]

        lib_a = str(self.root_a.resolve())
        vids = videos_for_scope(lib_a)
        tree = tree_for_scope(lib_a)
        self.assertEqual(tree["count"], len(vids))
        self.assertEqual(len(vids), 2)

        all_vids = videos_for_scope(None)
        all_tree = tree_for_scope(None)
        self.assertEqual(all_tree["count"], len(all_vids))
        self.assertEqual(len(all_vids), 3)

    def test_cached_indexes_restore_all_online_scanned_roots(self):
        from unittest.mock import patch

        a = self.item(self.root_a)
        b = self.item(self.root_b)
        save_root_library(self.root_a, [a])
        save_root_library(self.root_b, [b])

        # Simulate restart with an empty/incomplete mounted-roots preference.
        STATE["videos"] = []
        STATE["disk_libs"] = {}
        STATE["mounted_roots"] = []

        with patch("vg.drives.list_ready_drives", return_value=[]):
            restored = discover_indexed_roots()
        self.assertEqual(
            {path.lower() for path in restored},
            {str(self.root_a.resolve()).lower(), str(self.root_b.resolve()).lower()},
        )

        from vg.roots import set_mounted_roots

        set_mounted_roots(restored, primary=str(self.root_a))
        for root in restored:
            self.assertTrue(load_library_from_index(root))
        self.assertEqual(publish_unified_library(), 2)
        self.assertEqual(len(videos_for_scope(None)), 2)

    def test_preferred_root_never_falls_back_to_foreign_disk(self):
        item = self.item(self.root_a)
        save_root_library(self.root_a, [item])
        STATE["videos"] = [item]
        rebuild_indexes(STATE["videos"])

        self.assertIsNone(find_video_by_id(item["id"], prefer_root=str(self.root_b)))

    def test_preferred_lookup_uses_runtime_index_without_reloading_disk(self):
        item = self.item(self.root_a)
        STATE["videos"] = [item]
        rebuild_indexes(STATE["videos"])

        with (
            patch("vg.catalog_repository.find_in_disk_libs") as disk_lookup,
        ):
            found = find_video_by_id(item["id"], prefer_root=str(self.root_a))

        self.assertIs(found, item)
        disk_lookup.assert_not_called()

    def test_video_api_attaches_thumbnails_before_stripping_private_fields(self):
        source_id = video_id("same.mp4")
        a = self.item(self.root_a, source_id=source_id)
        b = self.item(self.root_b, source_id=source_id)
        save_libraries_by_root([a, b])
        thumb_cache_put(source_id, b"a-jpeg", ensure_cache_dir(self.root_a))
        thumb_cache_put(source_id, b"b-jpeg", ensure_cache_dir(self.root_b))
        STATE["videos"] = []
        publish_unified_library()

        response = web.app.test_client().get("/api/videos?view=flat&limit=20")
        rows = response.get_json()["videos"]

        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["has_thumb"] for row in rows))
        self.assertTrue(all(row["thumb_id"] == source_id for row in rows))
        self.assertEqual({row["root"] for row in rows}, {str(self.root_a), str(self.root_b)})


class DeleteIndexPlanTests(unittest.TestCase):
    def plan(self, rows, keys, ids):
        return web._plan_root_delete(
            rows,
            root_l="d:\\lib",
            removed_keys=keys,
            removed_ids=ids,
            root_of=lambda item: item.get("root") or "",
            rel_of=lambda item: (item.get("rel") or "").casefold(),
        )

    def test_matching_row_is_removed_without_extra_or_stale(self):
        kept, stats = self.plan(
            [{"id": "a" * 16, "root": "D:\\lib", "rel": "a.mp4"}],
            {("d:\\lib", "a.mp4")},
            {("d:\\lib", "a" * 16)},
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["removed_rows"], 1)
        self.assertEqual(stats["absent_keys"], 0)
        self.assertEqual(stats["extra_rows"], 0)
        self.assertEqual(stats["stale_rows"], 0)

    def test_missing_row_counts_as_absent(self):
        row = {"id": "b" * 16, "root": "D:\\lib", "rel": "b.mp4"}
        kept, stats = self.plan(
            [row],
            {("d:\\lib", "gone.mp4")},
            {("d:\\lib", "c" * 16)},
        )
        self.assertEqual(kept, [row])
        self.assertEqual(stats["absent_keys"], 1)
        self.assertEqual(stats["extra_rows"], 0)
        self.assertEqual(stats["stale_rows"], 0)

    def test_same_id_with_a_different_rel_stays_and_is_flagged(self):
        row = {
            "id": "a" * 16,
            "_thumb_id": "t" * 16,
            "root": "D:\\lib",
            "rel": "other.mp4",
        }
        kept, stats = self.plan(
            [row],
            {("d:\\lib", "old.mp4")},
            {("d:\\lib", "t" * 16)},
        )
        self.assertEqual(kept, [row])
        self.assertEqual(stats["absent_keys"], 1)
        self.assertEqual(stats["stale_rows"], 1)
        self.assertEqual(stats["stale_ids"], ["t" * 16])

    def test_one_key_removes_duplicate_rels(self):
        rows = [
            {"id": "a" * 16, "root": "D:\\lib", "rel": "A.mp4"},
            {"id": "b" * 16, "root": "D:\\lib", "rel": "a.mp4"},
        ]
        kept, stats = self.plan(
            rows,
            {("d:\\lib", "a.mp4")},
            {("d:\\lib", "a" * 16)},
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["removed_rows"], 2)
        self.assertEqual(stats["extra_rows"], 1)
        self.assertEqual(stats["absent_keys"], 0)


if __name__ == "__main__":
    unittest.main()
