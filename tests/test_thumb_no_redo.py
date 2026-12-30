# -*- coding: utf-8 -*-
"""批量补图跳过列清单之后刚写出的预览图，但仍重做旧图。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from vg import scan
from vg.cache import thumb_path
from vg.state import STATE


class ThumbNoRedoTests(unittest.TestCase):
    def test_only_thumbs_written_before_listing_are_regenerated(self) -> None:
        saved = dict(STATE)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cache = Path(tmp)
                listed_at = time.time()
                for vid, mtime in (("fresh", listed_at + 5), ("stale", listed_at - 60)):
                    path = thumb_path(cache, vid)
                    path.write_bytes(b"x" * 64)
                    os.utime(path, (mtime, mtime))
                STATE["ffmpeg"] = "ffmpeg"
                with mock.patch.object(scan, "make_item_thumbnail", return_value=True) as make:
                    result = scan.generate_thumbs_parallel(
                        [{"id": "fresh"}, {"id": "stale"}], cache=cache, listed_at=listed_at
                    )
        finally:
            STATE.clear()
            STATE.update(saved)
        self.assertEqual(result, (2, 0))
        self.assertEqual([call.args[0]["id"] for call in make.call_args_list], ["stale"])


if __name__ == "__main__":
    unittest.main()
