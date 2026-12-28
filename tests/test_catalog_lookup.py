# -*- coding: utf-8 -*-
"""跨盘预览图查找只读需要的行；测试不写程序目录。"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import bootlog, config, scan
from vg.catalog_db import (
    CATALOG_DB_NAME,
    load_catalog_videos_matching,
    read_catalog_root,
    save_catalog,
)
from vg.thumbs import _catalog_lookup_params

_REPO = Path(__file__).resolve().parent.parent


class CatalogLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "lib"
        self.root.mkdir()
        self.cache = Path(tmp.name) / "cache"
        self.videos = [
            {"id": "a", "rel": "a.mp4", "name": "a.mp4", "size": 200_000, "file_sig": "s1"},
            {"id": "b", "rel": "b.mp4", "name": "b.mp4", "size": 300_000},
            {"id": "c", "rel": "c.mp4", "name": "c.mp4", "size": 400_000},
        ]
        save_catalog(self.cache, self.root, self.videos)

    def test_only_rows_matching_signature_or_size_are_loaded(self) -> None:
        sigs, sizes = _catalog_lookup_params({"sig:s1", "name_size:b|300000"})
        rows = load_catalog_videos_matching(self.cache, sigs, sizes)
        self.assertEqual(sorted(row["id"] for row in rows), ["a", "b"])

    def test_readonly_failure_falls_back_to_full_load(self) -> None:
        with mock.patch(
            "vg.catalog_db._connect_readonly", side_effect=sqlite3.OperationalError("ro"),
        ):
            rows = load_catalog_videos_matching(self.cache, ["s1"], [])
            root = read_catalog_root(self.cache)
        self.assertEqual(sorted(row["id"] for row in rows), ["a", "b", "c"])
        self.assertEqual(Path(root).resolve(), self.root.resolve())

    def test_read_root_does_not_modify_catalog(self) -> None:
        db = self.cache / CATALOG_DB_NAME
        before = db.read_bytes()
        self.assertEqual(Path(read_catalog_root(self.cache)).resolve(), self.root.resolve())
        self.assertEqual(db.read_bytes(), before)

    def test_readonly_lookup_sees_uncheckpointed_wal_rows(self) -> None:
        conn = sqlite3.connect(self.cache / CATALOG_DB_NAME)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE videos SET file_sig='fresh' WHERE id='c'")
        conn.commit()
        rows = load_catalog_videos_matching(self.cache, ["fresh"], [])
        self.assertEqual([row["id"] for row in rows], ["c"])

    def test_busy_lock_message_hides_internal_holder_name(self) -> None:
        cases = {
            "bg_snapshot_verify:C:\\": "后台正在核对目录变化，几秒后再点一次",
            "start_scan:C:\\": "正在扫描中，请稍候",
        }
        for holder, message in cases.items():
            with mock.patch.object(scan, "try_acquire_scan_lock", return_value=False), \
                    mock.patch.object(scan, "scan_lock_status", return_value={"holder": holder}), \
                    mock.patch.dict(scan.STATE, {"scanning": False}):
                self.assertEqual(scan.start_scan(self.root), (False, message))

    def test_tests_do_not_write_into_program_directory(self) -> None:
        self.assertNotIn(_REPO, config.VGDATA_DIR.resolve().parents)
        self.assertNotIn(_REPO, bootlog.log_dir().resolve().parents)


if __name__ == "__main__":
    unittest.main()
