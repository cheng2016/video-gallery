# -*- coding: utf-8 -*-
"""批量补图成批写库；只改封面时不让目录树缓存失效。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import disk_libs, media, scan, web
from vg.cache import thumb_path
from vg.schema import THUMB_RESULT_FIELDS
from vg.state import STATE


class ThumbBatchPublishTests(unittest.TestCase):
    def setUp(self) -> None:
        saved = dict(STATE)
        self.addCleanup(lambda: (STATE.clear(), STATE.update(saved)))

    def test_bulk_generation_writes_the_catalog_in_batches(self) -> None:
        batches: list[int] = []

        def fake_make(ffmpeg, video, out, **kwargs):
            out.write_bytes(b"x" * 64)
            return True

        def fake_patch(items, *, fields):
            batches.append(len(items))
            for snapshot in items:
                Path(snapshot["_thumb_pending_path"]).replace(snapshot["_thumb_target_path"])
            return len(items)

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            items = [{"id": f"v{i}"} for i in range(12)]
            source = cache / "a.mp4"
            source.write_bytes(b"x")
            STATE["ffmpeg"] = "ffmpeg"
            with (
                mock.patch.object(media, "_video_file_for_thumb", return_value=source),
                mock.patch.object(media, "make_thumbnail", side_effect=fake_make),
                mock.patch.object(disk_libs, "patch_library_media_items", side_effect=fake_patch),
            ):
                result = scan.generate_thumbs_parallel(items, cache=cache)
            self.assertEqual(result, (12, 0))
            self.assertEqual(sum(batches), 12)
            self.assertLess(len(batches), 12)
            self.assertTrue(all(thumb_path(cache, item["id"]).is_file() for item in items))
            self.assertTrue(all(item["has_thumb"] for item in items))
            self.assertEqual(list(cache.glob(".*.pending")), [])

    def test_thumb_only_change_keeps_tree_cache_key(self) -> None:
        STATE["lib_gen"], STATE["thumb_only_gen"] = 5, 0
        before = web._tree_cache_key("")
        STATE["lib_gen"], STATE["thumb_only_gen"] = 6, 1
        self.assertEqual(web._tree_cache_key(""), before)
        STATE["lib_gen"] = 7
        self.assertNotEqual(web._tree_cache_key(""), before)

    def test_keep_tree_only_clears_the_list_cache(self) -> None:
        web._tree_payload_cache[("probe",)] = {"tree": {}}
        self.addCleanup(web._tree_payload_cache.pop, ("probe",), None)
        web.invalidate_response_caches(keep_tree=True)
        self.assertIn(("probe",), web._tree_payload_cache)
        web.invalidate_response_caches()
        self.assertNotIn(("probe",), web._tree_payload_cache)


if __name__ == "__main__":
    unittest.main()
