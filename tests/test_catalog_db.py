# -*- coding: utf-8 -*-
"""SQLite catalog: replace save, row UPSERT, and cross-cache probe donor."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import catalog_db
from vg.catalog_db import (
    CATALOG_DB_NAME,
    facets_from_rows,
    find_probe_donor,
    load_catalog_facet_rows,
    load_catalog_videos,
    catalog_mtime,
    catalog_structure_mtime,
    patch_catalog_video_fields,
    query_catalog_facets,
    query_catalog_page,
    query_catalogs_page,
    read_catalog_counts,
    read_catalog_validation_time,
    save_catalog,
    upsert_catalog_videos,
    write_catalog_validation_time,
)


class CatalogDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.old_vg = catalog_db.VGDATA_DIR
        catalog_db.VGDATA_DIR = self.base / "preview_cache"
        catalog_db.VGDATA_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        catalog_db.VGDATA_DIR = self.old_vg
        self._tmp.cleanup()

    def _item(
        self,
        *,
        vid: str,
        rel: str,
        size: int = 5_000_000,
        file_sig: str = "",
        duration: float | None = None,
        bad: bool = False,
    ) -> dict:
        name = Path(rel).stem
        out = {
            "id": vid,
            "name": name,
            "filename": Path(rel).name,
            "rel": rel,
            "folder": str(Path(rel).parent).replace("\\", "/") if "/" in rel or "\\" in rel else "",
            "ext": Path(rel).suffix.lower() or ".mp4",
            "size": size,
        }
        if file_sig:
            out["file_sig"] = file_sig
        if duration is not None:
            out["duration"] = duration
            out["probe_duration_done"] = True
        if bad:
            out["bad"] = True
        return out

    def test_save_catalog_creates_sqlite_not_json(self) -> None:
        root = self.base / "lib"
        cache = self.base / "cache"
        root.mkdir()
        item = self._item(vid="aaaaaaaaaaaaaaaa", rel="a.mp4")
        self.assertTrue(
            save_catalog(cache, root, [item], file_count=1, folder_counts={"": 1})
        )
        self.assertTrue((cache / CATALOG_DB_NAME).is_file())
        self.assertFalse((cache / "index.json").exists())
        videos = load_catalog_videos(cache, root)
        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["id"], "aaaaaaaaaaaaaaaa")
        count, folders = read_catalog_counts(cache)
        self.assertEqual(count, 1)
        self.assertEqual(folders, {"": 1})

    def test_multidisk_page_boundaries_use_the_same_order_for_ties(self) -> None:
        caches = []
        all_rows = []
        names = ("Z", "a", "Á", "á", "ß", "ss")
        for disk in range(2):
            root = self.base / f"disk-{disk}"
            root.mkdir()
            cache = self.base / f"cache-{disk}"
            caches.append(cache)
            rows = [
                dict(self._item(vid=f"{i:016x}", rel=f"{i}/{names[i % len(names)]}.mp4", duration=12.0), mtime=1)
                for i in range(disk, 38, 2)
            ]
            all_rows.extend(rows)
            self.assertTrue(save_catalog(cache, root, rows))
        root = self.base / "reference"
        root.mkdir()
        reference_cache = self.base / "reference-cache"
        self.assertTrue(save_catalog(reference_cache, root, all_rows))

        for sort in ("duration_desc", "size_desc", "mtime_desc", "duration_asc", "size_asc", "mtime_asc", "name"):
            with self.subTest(sort=sort):
                expected, _ = query_catalog_page(reference_cache, sort=sort, limit=len(all_rows))
                ids = []
                for offset in range(0, len(all_rows), 5):
                    rows, count = query_catalogs_page(caches, sort=sort, offset=offset, limit=5)
                    self.assertEqual(count, len(all_rows))
                    ids.extend(row["id"] for row in rows)
                self.assertEqual(ids, [row["id"] for row in expected])

    def test_same_id_on_two_disks_keeps_both_rows_and_their_own_root(self) -> None:
        caches = [self.base / "first", self.base / "second"]
        roots = [self.base / "disk-A", self.base / "disk-B"]
        for root, cache in zip(roots, caches):
            item = self._item(vid="1" * 16, rel="电影/片名.mp4")
            self.assertTrue(save_catalog(cache, root, [item]))
        for offset, root in enumerate(roots):
            page, count = query_catalogs_page(
                caches, search="片名", category="电影", sort="name", offset=offset, limit=1,
            )
            self.assertEqual(count, 2)
            self.assertEqual([row["root"] for row in page], [str(root.resolve())])

    def test_validation_marker_does_not_touch_catalog_mtime(self) -> None:
        root = self.base / "validation-lib"
        cache = self.base / "validation-cache"
        root.mkdir()
        self.assertTrue(save_catalog(cache, root, [self._item(vid="v" * 16, rel="a.mp4")]))
        before = catalog_mtime(cache)
        marker_value = 1234567890.125
        self.assertTrue(write_catalog_validation_time(cache, marker_value))
        self.assertAlmostEqual(read_catalog_validation_time(cache), marker_value, places=5)
        self.assertEqual(catalog_mtime(cache), before)
        self.assertTrue((cache / catalog_db.CATALOG_VALIDATION_MARKER_NAME).is_file())

    def test_upsert_updates_probe_fields_without_losing_other_rows(self) -> None:
        root = self.base / "lib"
        cache = self.base / "cache"
        root.mkdir()
        a = self._item(vid="aaaaaaaaaaaaaaaa", rel="a.mp4")
        b = self._item(vid="bbbbbbbbbbbbbbbb", rel="b.mp4")
        save_catalog(cache, root, [a, b], file_count=2, folder_counts={"": 2})

        a["duration"] = 12.5
        a["probe_duration_done"] = True
        n = upsert_catalog_videos(cache, root, [a], allow_insert=False)
        self.assertEqual(n, 1)

        by_rel = {v["rel"]: v for v in load_catalog_videos(cache, root)}
        self.assertEqual(len(by_rel), 2)
        self.assertEqual(by_rel["a.mp4"]["duration"], 12.5)
        self.assertEqual(by_rel["b.mp4"]["id"], "bbbbbbbbbbbbbbbb")

    def test_patch_same_id_can_restore_original_value_in_one_batch(self) -> None:
        cache = self.base / "cache"
        original = self._item(vid="a" * 16, rel="a.mp4", duration=10)
        self.assertTrue(save_catalog(cache, self.base, [original]))
        patches = [dict(original, duration=20), original]
        committed = patch_catalog_video_fields(cache, self.base, patches, fields=("duration",))
        self.assertEqual(committed, patches)
        self.assertEqual(load_catalog_videos(cache)[0]["duration"], 10)

    def test_upsert_can_reuse_a_path_freed_earlier_in_the_batch(self) -> None:
        cache = self.base / "cache"
        old = self._item(vid="a" * 16, rel="old.mp4")
        moved = self._item(vid=old["id"], rel="new.mp4")
        replacement = self._item(vid="b" * 16, rel="OLD.mp4")
        self.assertTrue(save_catalog(cache, self.base, [old]))
        batch = [moved, replacement]
        self.assertEqual(upsert_catalog_videos(cache, self.base, batch, allow_insert=True), 2)
        self.assertEqual(
            {row["id"]: row["rel"] for row in load_catalog_videos(cache)},
            {old["id"]: "new.mp4", replacement["id"]: "OLD.mp4"},
        )

    def test_upsert_paths_follow_sqlite_ascii_only_nocase(self) -> None:
        cache = self.base / "cache"
        batch = [
            self._item(vid="a" * 16, rel="Å.mp4"),
            self._item(vid="b" * 16, rel="å.mp4"),
            self._item(vid="c" * 16, rel="Å.MP4"),
        ]
        self.assertEqual(upsert_catalog_videos(cache, self.base, batch, allow_insert=True), 3)
        self.assertEqual(
            {row["rel"]: row["id"] for row in load_catalog_videos(cache)},
            {"Å.MP4": "c" * 16, "å.mp4": "b" * 16},
        )

    def test_large_writes_use_batched_video_lookups(self) -> None:
        cache = self.base / "cache"
        rows = [self._item(vid=f"{i:016x}", rel=f"{i}.mp4") for i in range(901)]
        self.assertTrue(save_catalog(cache, self.base, rows))
        connect = catalog_db._connect
        selects = 0

        def trace(sql: str) -> None:
            nonlocal selects
            if sql.lstrip().upper().startswith("SELECT") and "FROM VIDEOS" in sql.upper():
                selects += 1

        def traced_connect(path):
            conn = connect(path)
            conn.set_trace_callback(trace)
            return conn

        with mock.patch.object(catalog_db, "_connect", traced_connect):
            self.assertEqual(upsert_catalog_videos(cache, self.base, rows), len(rows))
            self.assertIn(selects, range(1, 5))
            selects = 0
            patches = [dict(row, duration=30) for row in rows]
            committed = patch_catalog_video_fields(cache, self.base, patches, fields=("duration",))
            self.assertEqual(len(committed), len(rows))
            self.assertIn(selects, range(1, 3))
        self.assertEqual([row.get("duration") for row in load_catalog_videos(cache)], [30] * len(rows))

    def test_probe_upsert_does_not_change_structure_mtime(self) -> None:
        root = self.base / "struct-lib"
        cache = self.base / "struct-cache"
        root.mkdir()
        item = self._item(vid="s" * 16, rel="clip.mp4")
        self.assertTrue(save_catalog(cache, root, [item], file_count=1, folder_counts={"": 1}))
        structure_before = catalog_structure_mtime(cache)
        file_before = catalog_mtime(cache)
        self.assertGreater(structure_before, 0.0)

        item["duration"] = 12.0
        item["probe_duration_done"] = True
        item["width"] = 1280
        item["genres_ver"] = 1
        self.assertEqual(upsert_catalog_videos(cache, root, [item], allow_insert=False), 1)

        self.assertEqual(catalog_structure_mtime(cache), structure_before)
        self.assertGreaterEqual(catalog_mtime(cache), file_before)

    def test_upsert_repairs_zero_byte_catalog_after_cached_schema_hint(self) -> None:
        root = self.base / "lib"
        cache = self.base / "cache"
        root.mkdir()
        cache.mkdir()
        db_path = cache / CATALOG_DB_NAME
        db_path.touch()
        cache_key = str(db_path.resolve()).casefold()
        with catalog_db._schema_ready_lock:
            catalog_db._schema_ready.add(cache_key)

        item = self._item(vid="cccccccccccccccc", rel="c.mp4")
        self.assertEqual(upsert_catalog_videos(cache, root, [item], allow_insert=True), 1)
        rows = load_catalog_videos(cache, root)
        self.assertEqual([row["id"] for row in rows], [item["id"]])

    def test_find_probe_donor_matches_sig_and_skips_bad(self) -> None:
        root_a = self.base / "disk-a"
        root_b = self.base / "disk-b"
        cache_a = catalog_db.VGDATA_DIR / "A_hash"
        cache_b = catalog_db.VGDATA_DIR / "B_hash"
        root_a.mkdir()
        root_b.mkdir()
        cache_a.mkdir(parents=True)
        cache_b.mkdir(parents=True)

        donor = self._item(
            vid="dddddddddddddddd",
            rel="same.mp4",
            size=8_000_000,
            file_sig="b2:8000000:face",
            duration=100.0,
        )
        bad = self._item(
            vid="xxxxxxxxxxxxxxxx",
            rel="same.mp4",
            size=8_000_000,
            file_sig="b2:8000000:face",
            bad=True,
        )
        save_catalog(cache_a, root_a, [donor])
        save_catalog(cache_b, root_b, [bad])

        hit = find_probe_donor(file_sig="b2:8000000:face", skip_bad=True)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["duration"], 100.0)
        self.assertFalse(hit.get("bad"))

        by_name = find_probe_donor(
            name_key="same",
            size=8_000_000,
            skip_bad=True,
        )
        self.assertIsNotNone(by_name)
        assert by_name is not None
        self.assertEqual(by_name.get("duration"), 100.0)

    def test_sql_page_filters_sorts_and_returns_only_requested_rows(self) -> None:
        root = self.base / "large-lib"
        cache = self.base / "large-cache"
        root.mkdir()
        rows = []
        for i in range(500):
            row = self._item(
                vid=f"{i:016x}",
                rel=f"电影/动作/movie-{i:04d}.mp4",
                size=5_000_000 + i,
            )
            row["mtime"] = float(i)
            row["genres"] = ["动作"] if i % 2 == 0 else ["剧情"]
            rows.append(row)
        self.assertTrue(save_catalog(cache, root, rows))

        page, total = query_catalog_page(
            cache,
            category="电影",
            folder="电影/动作",
            include_descendants=True,
            genre="动作",
            sort="mtime_desc",
            offset=10,
            limit=60,
        )
        self.assertEqual(total, 250)
        self.assertEqual(len(page), 60)
        self.assertGreater(page[0]["mtime"], page[-1]["mtime"])
        facets = query_catalog_facets(
            cache,
            category="电影",
            folder="电影/动作",
        )
        self.assertEqual(
            {row["id"]: row["count"] for row in facets["genres"]},
            {"动作": 250, "剧情": 250},
        )

    def test_sql_search_treats_like_metacharacters_as_literal_text(self) -> None:
        root = self.base / "literal-search-root"
        cache = self.base / "literal-search-cache"
        root.mkdir()
        rows = [
            self._item(vid="a" * 16, rel="100%_x.mp4"),
            self._item(vid="b" * 16, rel="100abcx.mp4"),
        ]
        self.assertTrue(save_catalog(cache, root, rows))

        page, total = query_catalog_page(cache, search="100%", limit=10)
        self.assertEqual(total, 1)
        self.assertEqual([item["id"] for item in page], ["a" * 16])

        page, total = query_catalog_page(cache, search="100_", limit=10)
        self.assertEqual(total, 0)
        self.assertEqual(page, [])

    def test_hydrate_warms_exact_indexed_facets_without_second_query(self) -> None:
        root = self.base / "warm-library"
        cache = self.base / "warm-cache"
        root.mkdir()
        items = [self._item(vid="a" * 16, rel="电影/a.mp4"),
                 self._item(vid="b" * 16, rel="电视剧/b.mkv")]
        items[0]["genres"] = ["动作"]
        self.assertTrue(save_catalog(cache, root, items))
        expected = load_catalog_facet_rows(cache)
        catalog_db._facet_rows_memo.clear()
        load_catalog_videos(cache, root, restore_search_cache=True)
        with mock.patch.object(catalog_db, "_connect", side_effect=AssertionError("unexpected second SQL query")):
            self.assertEqual(load_catalog_facet_rows(cache), expected)

    def test_warmed_facets_invalidate_after_catalog_replacement(self) -> None:
        root = self.base / "changed-library"
        cache = self.base / "changed-cache"
        root.mkdir()
        self.assertTrue(save_catalog(cache, root, [self._item(vid="a" * 16, rel="old/a.mp4")]))
        load_catalog_videos(cache, root, restore_search_cache=True)
        self.assertTrue(save_catalog(cache, root, [self._item(vid="b" * 16, rel="new/b.mkv")]))
        self.assertEqual([row["folder"] for row in load_catalog_facet_rows(cache)], ["new"])

    def test_facet_hydrate_does_not_warm_filtered_or_search_results(self) -> None:
        root = self.base / "filtered-library"
        cache = self.base / "filtered-cache"
        root.mkdir()
        self.assertTrue(save_catalog(cache, root, [self._item(vid="a" * 16, rel="电影/a.mp4"),
                                                 self._item(vid="b" * 16, rel="电视剧/b.mkv")]))
        load_catalog_videos(cache, root, restore_search_cache=True)
        self.assertEqual(len(load_catalog_facet_rows(cache, category="电影")), 1)
        self.assertEqual(len(load_catalog_facet_rows(cache, search="b")), 1)

    def test_facet_rows_support_ext_and_type_views_without_requery(self) -> None:
        root = self.base / "library3"
        cache = self.base / "cache3"
        root.mkdir()
        rows = [
            self._item(vid="a" * 16, rel="电影/a.mp4", size=1),
            self._item(vid="b" * 16, rel="电影/b.mkv", size=2),
        ]
        rows[0]["ext"] = ".mp4"
        rows[0]["category"] = "电影"
        rows[0]["folder"] = "电影"
        rows[0]["genres"] = ["动作"]
        rows[1]["ext"] = ".mkv"
        rows[1]["category"] = "电影"
        rows[1]["folder"] = "电影"
        rows[1]["genres"] = ["剧情"]
        self.assertTrue(save_catalog(cache, root, rows))
        with mock.patch("vg.diagnostics.perf") as perf:
            loaded = load_catalog_facet_rows(cache, category="电影")
        self.assertEqual(len(loaded), 2)
        stage_log = next(call for call in perf.call_args_list if call.args[0] == "sqlite_query_facets")
        for stage in ["lock_wait_ms", "connect_ms", "query_ms", "close_ms", "decode_ms"]:
            self.assertGreaterEqual(stage_log.kwargs[stage], 0)
        with_ext = facets_from_rows(loaded, category="电影", folder="电影", ext=".mp4")
        without_ext = facets_from_rows(loaded, category="电影", folder="电影", ext="")
        combined = facets_from_rows(loaded, category="电影", folder="电影", ext=".mp4", include_other_types=True)
        self.assertEqual(combined, dict(with_ext, types=without_ext["types"]))
        self.assertEqual({row["id"] for row in with_ext["genres"]}, {"动作"})
        self.assertEqual({row["id"] for row in without_ext["types"]}, {".mp4", ".mkv"})
        self.assertEqual(query_catalog_facets(cache, category="电影", folder="电影", ext=".mp4")["genres"], with_ext["genres"])


if __name__ == "__main__":
    unittest.main()
