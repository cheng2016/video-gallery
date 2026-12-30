# -*- coding: utf-8 -*-
"""规则升级后，数据库里的主题/背景列要跟着更新。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from vg import catalog_db
from vg.taxonomy import TAXONOMY_VERSION, classify_video_taxonomy


class TaxonomyBackfillTests(unittest.TestCase):
    def test_new_labels(self) -> None:
        self.assertEqual(classify_video_taxonomy("律政/超级英雄.mp4"), (["超级英雄"], ["律政"]))

    def test_adult_label_ignores_ordinary_words(self) -> None:
        for rel in ("成人/a.mp4", "AV/a.mp4", "收藏/成人电影.mp4", "r18/a.mp4"):
            self.assertIn("成人", classify_video_taxonomy(rel)[0], rel)
        for rel in ("家庭录像/成人礼.mp4", "长大成人.mp4", "test.av1.mp4", "av 测试.mp4"):
            self.assertNotIn("成人", classify_video_taxonomy(rel)[0], rel)

    def test_old_rows_are_reclassified_when_catalog_is_opened(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            item = {"id": "a", "name": "谍战风云", "rel": "谍战风云.mp4", "themes": [],
                    "backgrounds": [], "taxonomy_ver": TAXONOMY_VERSION - 1}
            conn = catalog_db._connect(cache)
            try:
                # 列清单按真实表结构取，非空列给占位值。
                columns = [r["name"] for r in conn.execute("PRAGMA table_info(videos)")]
                values = {name: "" for name in columns}
                values.update(id="a", data=json.dumps(item, ensure_ascii=False), themes_text="||")
                conn.execute(
                    f"INSERT INTO videos({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                    [values[name] for name in columns],
                )
                conn.execute("DELETE FROM meta WHERE key='taxonomy_ver'")
                catalog_db._backfill_taxonomy(conn)
                row = conn.execute("SELECT data, themes_text FROM videos").fetchone()
            finally:
                conn.close()
        self.assertEqual(row["themes_text"], "|谍战|")
        self.assertEqual(json.loads(row["data"])["taxonomy_ver"], TAXONOMY_VERSION)


if __name__ == "__main__":
    unittest.main()
