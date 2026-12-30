# -*- coding: utf-8 -*-
"""后台探测进度：探测中可读，结束后清掉。"""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from vg import media, scan_status
from vg.state import STATE


class ProbeStatusTests(unittest.TestCase):
    def test_updates_are_ignored_when_not_tracking(self) -> None:
        scan_status.probe_update(done=1)
        self.assertIsNone(scan_status.probe_current())

    def test_probe_reports_progress(self) -> None:
        saved = dict(STATE)
        scan_status.probe_begin()
        try:
            STATE["ffmpeg"] = "ffmpeg"
            with (
                mock.patch.object(media, "probe_duration_enabled", return_value=True),
                mock.patch.object(media, "probe_audio_enabled", return_value=True),
                mock.patch.object(media, "_wait_metadata_slot", return_value=True),
                mock.patch.object(media, "_item_probe_path", return_value=Path("a.mp4")),
                mock.patch.object(media, "media_job_snapshot", side_effect=lambda i, p: i),
                mock.patch.object(media, "probe_media_info", return_value={"ok": True}),
                mock.patch.object(media, "_apply_probe_to_item"),
                mock.patch.object(media, "_persist_probed_items"),
            ):
                media.enrich_metadata_parallel([{"id": "1"}, {"id": "2"}])
            snap = scan_status.probe_current()
        finally:
            scan_status.probe_end()
            STATE.clear()
            STATE.update(saved)
        self.assertEqual(
            (snap["stage"], snap["done"], snap["total"], snap["ok"], snap["failed"]),
            ("probe", 2, 2, 2, 0),
        )
        self.assertIsNone(scan_status.probe_current())


if __name__ == "__main__":
    unittest.main()
