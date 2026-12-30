# -*- coding: utf-8 -*-
"""扫描进度：扫描中随时可读，结束后清掉。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import scan, scan_status
from vg.state import STATE


class ScanStatusTests(unittest.TestCase):
    def test_same_root_reuses_tracker_and_only_owner_ends_it(self) -> None:
        tracker, owned = scan_status.begin("X:/a")
        try:
            again, owned_again = scan_status.begin("X:/a")
            self.assertIs(again, tracker)
            self.assertTrue(owned)
            self.assertFalse(owned_again)
        finally:
            scan_status.end(tracker)
        self.assertIsNone(scan_status.current())

    def test_incremental_scan_reports_counts_before_it_finishes(self) -> None:
        seen: list[dict] = []
        real_prune = scan.prune_missing_catalog_items

        def spy(videos, root, **kwargs):
            seen.append(scan_status.current())
            kept = real_prune(videos, root, **kwargs)
            seen.append(scan_status.current())
            return kept

        saved = dict(STATE)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "lib"
                (root / "sub").mkdir(parents=True)
                for name in ("a.mp4", "sub/b.mp4", "sub/c.mp4"):
                    (root / name).write_bytes(b"x")
                STATE["ffmpeg"] = None
                with (
                    mock.patch.object(scan, "ensure_cache_dir", return_value=Path(tmp) / "cache"),
                    mock.patch.object(scan, "prune_missing_catalog_items", spy),
                    mock.patch.object(scan, "is_too_small_video", return_value=False),
                    mock.patch.object(scan, "_start_metadata_after_scan"),
                    mock.patch.object(scan, "save_prefs"),
                    mock.patch("vg.roots.on_scan_finished"),
                ):
                    scan.scan_videos(root, do_thumbs=False)
        finally:
            STATE.clear()
            STATE.update(saved)

        before, after = seen
        self.assertEqual(before["stage"], "verify")
        self.assertEqual((before["dirs"], before["found"], before["total"]), (2, 3, 3))
        self.assertEqual(after["done"], 3)
        self.assertIsNone(scan_status.current())


if __name__ == "__main__":
    unittest.main()
