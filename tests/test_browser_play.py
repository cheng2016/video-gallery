# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg.browser_play import (
    compat_cache_path,
    ensure_browser_compat_mp4,
    is_hevc_codec,
    wants_browser_compat,
)


class BrowserPlayHelpersTests(unittest.TestCase):
    def test_detects_hevc_aliases(self) -> None:
        self.assertTrue(is_hevc_codec("hevc"))
        self.assertTrue(is_hevc_codec("H265"))
        self.assertTrue(is_hevc_codec("hvc1"))
        self.assertFalse(is_hevc_codec("h264"))
        self.assertFalse(is_hevc_codec(""))

    def test_compat_query_flag(self) -> None:
        self.assertTrue(wants_browser_compat("1"))
        self.assertTrue(wants_browser_compat("h264"))
        self.assertFalse(wants_browser_compat(""))
        self.assertFalse(wants_browser_compat(None))

    def test_h264_source_skips_transcode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"not-a-real-video")
            self.assertIsNone(ensure_browser_compat_mp4(src, video_codec="h264"))

    def test_unknown_codec_skips_transcode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"not-a-real-video")
            with mock.patch("vg.browser_play.subprocess.run") as run:
                self.assertIsNone(ensure_browser_compat_mp4(src, video_codec=""))
                self.assertIsNone(ensure_browser_compat_mp4(src))
            run.assert_not_called()

    def test_failed_transcode_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"broken-hevc")
            with mock.patch("vg.browser_play.COMPAT_DIR", Path(tmp) / "cache"), \
                    mock.patch("vg.browser_play._ffmpeg_bin", return_value="ffmpeg"), \
                    mock.patch("vg.browser_play.subprocess.run") as run:
                run.return_value = mock.Mock(returncode=1, stderr="bad", stdout="")
                self.assertIsNone(ensure_browser_compat_mp4(src, video_codec="hevc"))
                self.assertIsNone(ensure_browser_compat_mp4(src, video_codec="hevc"))
            self.assertEqual(run.call_count, 1)

    def test_cache_path_changes_with_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"abc")
            first = compat_cache_path(src)
            src.write_bytes(b"abcd")
            second = compat_cache_path(src)
            self.assertNotEqual(first, second)
            self.assertEqual(first.suffix, ".mp4")

    def test_ensure_returns_cached_file_without_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "clip.mp4"
            src.write_bytes(b"source-bytes-for-cache-key")
            cached = Path(tmp) / "cached.mp4"
            cached.write_bytes(b"x" * 2048)
            with mock.patch("vg.browser_play.compat_cache_path", return_value=cached):
                out = ensure_browser_compat_mp4(src, video_codec="hevc")
            self.assertEqual(out, cached)
