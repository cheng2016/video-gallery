# -*- coding: utf-8 -*-
"""休眠唤醒后盘符探测超时 / 缓存 / safe_is_dir 行为。"""
from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from vg import drives


class DriveTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        drives._DRIVES_CACHE = None
        drives._DRIVES_CACHE_AT = 0.0
        drives._DRIVES_REFRESHING = False
        with drives._DRIVE_BAD_LOCK:
            drives._DRIVE_BAD_UNTIL.clear()

    def test_call_with_timeout_returns_default_when_blocked(self) -> None:
        release = threading.Event()

        def hang() -> str:
            release.wait(5.0)
            return "late"

        value, timed_out, exc = drives._call_with_timeout(
            hang, 0.15, default="fallback"
        )
        self.assertTrue(timed_out)
        self.assertEqual(value, "fallback")
        self.assertIsNone(exc)
        release.set()

    def test_drive_entry_marks_bad_and_skips_after_timeout(self) -> None:
        release = threading.Event()

        def hang_isdir(_path: str) -> bool:
            release.wait(5.0)
            return True

        with patch.object(drives.os.path, "isdir", side_effect=hang_isdir), patch.object(
            drives, "_DRIVE_PROBE_TIMEOUT_S", 0.12
        ):
            first = drives._drive_entry("Z", 3)
            self.assertIsNone(first)
            self.assertTrue(drives._drive_is_bad("Z"))
            # 冷却期内不再开探测线程
            second = drives._drive_entry("Z", 3)
            self.assertIsNone(second)
        release.set()

    def test_list_drives_info_uses_short_cache(self) -> None:
        calls = {"n": 0}
        sample = [
            {
                "letter": "C:",
                "path": "C:\\",
                "label": "",
                "type": "本地磁盘",
                "free_h": "1G",
                "total_h": "2G",
                "display": "C:",
            }
        ]

        def fake_probe() -> list[dict]:
            calls["n"] += 1
            return [dict(row) for row in sample]

        # 绕过真实枚举：直接测缓存层语义
        drives._DRIVES_CACHE = [dict(row) for row in sample]
        drives._DRIVES_CACHE_AT = time.monotonic()
        rows1 = drives.list_drives_info()
        rows2 = drives.list_drives_info()
        self.assertEqual(rows1[0]["path"], "C:\\")
        self.assertEqual(rows2[0]["path"], "C:\\")
        # 返回副本，改一份不影响缓存
        rows1[0]["path"] = "X:\\"
        self.assertEqual(drives._DRIVES_CACHE[0]["path"], "C:\\")
        # force 刷新会重新枚举；这里用空平台路径验证 force 清缓存时间戳路径可走通
        with patch.object(drives.sys, "platform", "linux"), patch.object(
            drives.Path, "is_dir", return_value=False
        ):
            forced = drives.list_drives_info(force=True)
        self.assertEqual(forced, [])
        self.assertIsNotNone(drives._DRIVES_CACHE)

    def test_safe_is_dir_timeout_returns_false(self) -> None:
        release = threading.Event()

        class HangPath:
            def __init__(self, *_a, **_k):
                pass

            def expanduser(self):
                return self

            def is_dir(self):
                release.wait(5.0)
                return True

        with patch.object(drives, "Path", HangPath):
            ok = drives.safe_is_dir("Z:\\offline", timeout_s=0.12)
            present, status = drives.check_is_dir("Z:\\offline", timeout_s=0.12)
        self.assertFalse(ok)
        self.assertFalse(present)
        self.assertEqual(status, "timeout")
        release.set()

    def test_call_with_timeout_surfaces_exception(self) -> None:
        def boom() -> str:
            raise RuntimeError("probe exploded")

        value, timed_out, exc = drives._call_with_timeout(boom, 0.5, default="fallback")
        self.assertFalse(timed_out)
        self.assertEqual(value, "fallback")
        self.assertIsInstance(exc, RuntimeError)

    def test_get_drive_type_timeout_marks_bad(self) -> None:
        with patch.object(drives.sys, "platform", "win32"), patch.object(
            drives, "_call_with_timeout", return_value=(4, True, None)
        ):
            dtype = drives._get_drive_type("Z:\\")
        self.assertEqual(dtype, 4)
        self.assertTrue(drives._drive_is_bad("Z"))

    def test_stale_cache_returns_immediately_without_reprobe(self) -> None:
        sample = [
            {
                "letter": "C:",
                "path": "C:\\",
                "label": "",
                "type": "本地磁盘",
                "free_h": "1G",
                "total_h": "2G",
                "display": "C:",
            }
        ]
        drives._DRIVES_CACHE = [dict(row) for row in sample]
        drives._DRIVES_CACHE_AT = time.monotonic() - 120.0  # 过期
        with patch.object(drives, "_enumerate_drives") as enum:
            rows = drives.list_drives_info()
            # 过期缓存应立刻返回；刷新在后台，同步路径不能调用枚举
            time.sleep(0.05)
        self.assertEqual(rows[0]["path"], "C:\\")
        # 后台线程可能已启动；给一点时间后应调用过一次枚举
        deadline = time.time() + 1.0
        while time.time() < deadline and enum.call_count == 0:
            time.sleep(0.02)
        self.assertGreaterEqual(enum.call_count, 1)

    def test_drive_path_key_avoids_network_abspath(self) -> None:
        self.assertEqual(drives.drive_path_key("z:/"), "z:\\")
        self.assertEqual(drives.drive_path_key("Z:\\foo"), "z:\\")


if __name__ == "__main__":
    unittest.main()
