# -*- coding: utf-8 -*-
"""Regression tests for index, scan and API hot-path hardening."""
from __future__ import annotations

import gzip
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from vg.cache import save_index
from vg.catalog_db import CATALOG_DB_NAME, load_catalog_videos
from vg.scan import _file_fingerprint
from vg.state import STATE


class IndexWriteTests(unittest.TestCase):
    def test_concurrent_writers_leave_one_complete_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "library"
            cache = Path(tmp) / "cache"
            root.mkdir()
            barrier = threading.Barrier(8)
            results: list[bool] = []
            result_lock = threading.Lock()

            def write(i: int) -> None:
                barrier.wait()
                ok = save_index(
                    cache,
                    root,
                    [{"id": f"v{i}", "name": f"video-{i}", "rel": f"v{i}.mp4"}],
                )
                with result_lock:
                    results.append(ok)

            threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(len(results), 8)
            self.assertTrue(all(results))
            self.assertTrue((cache / CATALOG_DB_NAME).is_file())
            videos = load_catalog_videos(cache, root)
            self.assertEqual(len(videos), 1)
            self.assertFalse(list(cache.glob("*.tmp")))


class IncrementalFingerprintTests(unittest.TestCase):
    def test_fingerprint_detects_same_size_content_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clip.mp4"
            path.write_bytes(b"A" * 200_000)
            before = path.stat()
            first = _file_fingerprint(path, before)
            path.write_bytes(b"B" * 200_000)
            path.touch()
            after = path.stat()
            self.assertEqual(before.st_size, after.st_size)
            self.assertNotEqual(first, _file_fingerprint(path, after))


class IndexResponseTests(unittest.TestCase):
    def test_index_negotiates_gzip_and_identity(self) -> None:
        from vg import web

        client = web.app.test_client()
        with mock.patch.object(web, "list_drives_info", return_value=[]):
            zipped = client.get("/", headers={"Accept-Encoding": "gzip"})
            self.assertEqual(zipped.status_code, 200)
            self.assertEqual(zipped.headers.get("Content-Encoding"), "gzip")
            self.assertIn("Accept-Encoding", zipped.vary)
            html = gzip.decompress(zipped.data)
            self.assertIn(b"window.__BOOT_DRIVES__", html)
            self.assertLess(len(zipped.data), len(html))
            for encoding in ("identity", "gzip;q=0"):
                with self.subTest(encoding=encoding):
                    raw = client.get("/", headers={"Accept-Encoding": encoding})
                    self.assertNotIn("Content-Encoding", raw.headers)
                    self.assertIn("Accept-Encoding", raw.vary)
                    self.assertEqual(raw.data, html)

    def test_compressed_index_refreshes_boot_data_and_template(self) -> None:
        from vg import web

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(web, "APP_DIR", Path(tmp)),
            mock.patch.object(web, "list_drives_info") as drives,
        ):
            path = Path(tmp) / "templates" / "index.html"
            path.parent.mkdir()
            template = "<head></head>first" + "测试" * 2048
            path.write_text(template, encoding="utf-8")
            client = web.app.test_client()

            def page():
                return gzip.decompress(client.get("/", headers={"Accept-Encoding": "gzip"}).data)

            drives.return_value = [{"path": "drive-one"}]
            self.assertIn(b"drive-one", page())
            drives.return_value = [{"path": "drive-two"}]
            changed = page()
            self.assertIn(b"drive-two", changed)
            self.assertIn(b"</head>first", changed)
            stamp = path.stat().st_mtime + 10
            path.write_text(template.replace("first", "other"), encoding="utf-8")
            os.utime(path, (stamp, stamp))
            self.assertIn(b"</head>other", page())


class VideoResponseCacheTests(unittest.TestCase):
    def test_memory_search_matches_once_and_preserves_format_and_folder_counts(self) -> None:
        from vg import web

        rows = [
            {"id": str(i), "name": "clip", "folder": folder, "ext": ext}
            for i, (folder, ext) in enumerate([
                ("电影/A", ".mp4"), ("电影/A", ".mkv"), ("电影/A/1", ".mp4"),
                ("电影/B", ".mp4"), ("电影/C", ".mkv"),
            ])
        ]
        with (
            mock.patch.object(web, "videos_for_scope", return_value=rows),
            mock.patch.object(web, "video_matches_query", wraps=web.video_matches_query) as match,
        ):
            result = web._prepare_video_query(
                "", "电影", "电影/A", False, "", "", "", "clip", web.parse_search_query("clip"),
                "mp4", "flat", "name",
            )
        self.assertEqual(match.call_count, len(rows))
        self.assertEqual([row["id"] for row in result[0]], ["0"])
        self.assertEqual([item["id"] for item in result[6][0]["items"]], ["电影/A", "电影/B"])
        self.assertEqual({item["id"]: item["count"] for item in result[7]}, {".mp4": 1, ".mkv": 1})

    def test_same_query_uses_cached_response_until_catalog_generation_changes(self) -> None:
        from vg import web

        item = {
            "id": "v1",
            "name": "video",
            "filename": "video.mp4",
            "rel": "video.mp4",
            "folder": "",
            "ext": ".mp4",
            "size": 100,
            "mtime": 1,
            "duration": None,
            "genres": [],
        }
        old = {
            key: STATE.get(key)
            for key in ("videos", "root", "mounted_roots", "lan_share", "lib_gen")
        }
        web._video_response_cache.clear()
        STATE.update({"videos": [item], "root": None, "mounted_roots": [], "lan_share": False, "lib_gen": 9001})
        calls = 0

        def scoped(_lib=None):
            nonlocal calls
            calls += 1
            return [item]

        try:
            with mock.patch.object(web, "videos_for_scope", side_effect=scoped):
                client = web.app.test_client()
                item.update(_q="video", _q_sig=("internal",))
                page = client.get("/api/videos?limit=1")
                self.assertEqual(page.status_code, 200)
                self.assertNotIn("_q_sig", page.get_json()["videos"][0])
                # A different page reuses the filtered/sorted query result;
                # only pagination/serialization runs again.
                self.assertEqual(client.get("/api/videos?offset=1&limit=1").status_code, 200)
                self.assertEqual(client.get("/api/videos?limit=1").status_code, 200)
                self.assertEqual(calls, 1)
                STATE["lib_gen"] += 1
                self.assertEqual(client.get("/api/videos?limit=1").status_code, 200)
                self.assertEqual(calls, 2)
        finally:
            for key, value in old.items():
                STATE[key] = value
            web._video_response_cache.clear()

    def test_cache_buster_query_does_not_bypass_videos_cache(self) -> None:
        from vg import web

        item = {
            "id": "v1",
            "name": "video",
            "filename": "video.mp4",
            "rel": "video.mp4",
            "folder": "",
            "ext": ".mp4",
            "size": 100,
            "mtime": 1,
            "duration": None,
            "genres": [],
        }
        old = {
            key: STATE.get(key)
            for key in ("videos", "root", "mounted_roots", "lan_share", "lib_gen")
        }
        web._video_response_cache.clear()
        STATE.update({"videos": [item], "root": None, "mounted_roots": [], "lan_share": False, "lib_gen": 42})
        calls = 0

        def scoped(_lib=None):
            nonlocal calls
            calls += 1
            return [item]

        try:
            with (
                mock.patch.object(web, "videos_for_scope", side_effect=scoped),
                mock.patch.object(web, "_store_video_response", wraps=web._store_video_response) as store,
            ):
                client = web.app.test_client()
                for nonce in (111, 222, 333):
                    self.assertEqual(client.get(f"/api/videos?limit=1&_={nonce}").status_code, 200)
                store.assert_called_once()
                self.assertEqual(calls, 1)
        finally:
            for key, value in old.items():
                STATE[key] = value
            web._video_response_cache.clear()


class TreePayloadCacheTests(unittest.TestCase):
    def test_tree_payload_is_reused_until_catalog_generation_changes(self) -> None:
        from vg import web

        item = {
            "id": "v1",
            "name": "video",
            "filename": "video.mp4",
            "rel": "video.mp4",
            "folder": "电影",
            "ext": ".mp4",
            "size": 100,
            "mtime": 1,
        }
        old = {
            key: STATE.get(key)
            for key in ("videos", "root", "mounted_roots", "lan_share", "lib_gen", "facets", "scanning", "updating")
        }
        web._tree_payload_cache.clear()
        STATE.update({
            "videos": [item],
            "root": None,
            "mounted_roots": [],
            "lan_share": False,
            "lib_gen": 7,
            "facets": None,
            "scanning": False,
            "updating": False,
        })
        builds = 0
        real_build = web._build_tree_payload

        def counted(lib):
            nonlocal builds
            builds += 1
            return real_build(lib)

        try:
            with (
                mock.patch.object(web, "videos_for_scope", return_value=[item]),
                mock.patch.object(web, "tree_for_scope", return_value={"name": "全部", "path": "", "count": 1, "children": []}),
                mock.patch.object(web, "roots_summary", return_value=[]),
                mock.patch.object(web, "_build_tree_payload", side_effect=counted),
            ):
                client = web.app.test_client()
                self.assertEqual(client.get("/api/tree").status_code, 200)
                self.assertEqual(client.get("/api/tree").status_code, 200)
                self.assertEqual(builds, 1)
                STATE["lib_gen"] += 1
                self.assertEqual(client.get("/api/tree").status_code, 200)
                self.assertEqual(builds, 2)
                STATE["updating"] = True
                self.assertEqual(client.get("/api/tree").status_code, 200)
                self.assertEqual(builds, 2)
        finally:
            for key, value in old.items():
                STATE[key] = value
            web._tree_payload_cache.clear()


class ResponseCacheWarmTests(unittest.TestCase):
    def test_warmup_is_disabled_in_tests_by_default(self) -> None:
        from vg import web

        self.assertFalse(web._warm_enabled)
        before = len(web._video_response_cache)
        web.schedule_response_cache_warm()
        self.assertEqual(len(web._video_response_cache), before)

    def test_warm_response_caches_fills_default_list_query(self) -> None:
        from vg import web

        item = {
            "id": "v1",
            "name": "video",
            "filename": "video.mp4",
            "rel": "video.mp4",
            "folder": "",
            "ext": ".mp4",
            "size": 100,
            "mtime": 1,
        }
        old = {
            key: STATE.get(key)
            for key in ("videos", "root", "mounted_roots", "lan_share", "lib_gen", "facets", "scanning")
        }
        old_enabled = web._warm_enabled
        old_gen = web._warm_generation
        web._video_response_cache.clear()
        STATE.update({
            "videos": [item],
            "root": None,
            "mounted_roots": [],
            "lan_share": False,
            "lib_gen": 11,
            "facets": {"categories": [{"id": "电影", "name": "电影", "count": 1}]},
            "scanning": False,
        })
        try:
            web._warm_enabled = True
            web._warm_generation = None
            web.warm_response_caches()
            self.assertGreater(len(web._video_response_cache), 0)
        finally:
            web._warm_enabled = old_enabled
            web._warm_generation = old_gen
            for key, value in old.items():
                STATE[key] = value
            web._video_response_cache.clear()
            web._tree_payload_cache.clear()


if __name__ == "__main__":
    unittest.main()
