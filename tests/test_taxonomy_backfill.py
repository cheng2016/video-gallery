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
            self.assertIn("AV", classify_video_taxonomy(rel)[0], rel)
        self.assertIn("多人", classify_video_taxonomy("收藏/3P双飞.mp4")[0])
        # 里番/エロアニメ 先归 AV；没有近亲词时不打伦理
        self.assertIn("AV", classify_video_taxonomy("动画/里番合集.mp4")[0])
        self.assertNotIn("伦理", classify_video_taxonomy("动画/里番合集.mp4")[0])
        self.assertIn("AV", classify_video_taxonomy("アニメ/エロアニメ.mp4")[0])
        self.assertNotIn("伦理", classify_video_taxonomy("アニメ/エロアニメ.mp4")[0])
        self.assertIn("自慰", classify_video_taxonomy("收藏/自慰特辑.mp4")[0])
        self.assertIn("AV", classify_video_taxonomy("收藏/無碼特輯.mp4")[0])
        self.assertIn("多人", classify_video_taxonomy("收藏/雙飛合集.mp4")[0])
        # 已是成人后，近亲词才打伦理
        themes = classify_video_taxonomy("收藏/亂倫調教.mp4")[0]
        self.assertIn("重口", themes)
        self.assertIn("伦理", themes)
        themes = classify_video_taxonomy("收藏/近親相姦.mp4")[0]
        self.assertIn("重口", themes)
        self.assertIn("伦理", themes)
        themes = classify_video_taxonomy("收藏/无码母女.mp4")[0]
        self.assertIn("AV", themes)
        self.assertIn("伦理", themes)
        themes = classify_video_taxonomy("电影/伦理片.mp4")[0]
        self.assertIn("AV", themes)
        self.assertIn("伦理", themes)
        self.assertIn("伦理", classify_video_taxonomy("伦理/合集.mp4")[0])
        self.assertIn("自慰", classify_video_taxonomy("收藏/打飛機.mp4")[0])
        self.assertIn("AV", classify_video_taxonomy("JAV/中出し無修正.mp4")[0])
        self.assertIn("多人", classify_video_taxonomy("收藏/輪姦乱交.mp4")[0])
        self.assertIn("自慰", classify_video_taxonomy("收藏/オナニー.mp4")[0])
        # 普通片名里的近亲词不能单独打伦理
        self.assertNotIn("伦理", classify_video_taxonomy("家庭录像/母女情深.mp4")[0])
        # 易误伤弱词：单独出现不算，已是成人后才补标
        for rel, banned in (
            ("music/solo live.mp4", "自慰"),
            ("动画/女仆咖啡.mp4", "AV"),
            ("动作/野兽出击.mp4", "AV"),
            ("动画/同人誌.mp4", "AV"),
        ):
            self.assertNotIn(banned, classify_video_taxonomy(rel)[0], rel)
        self.assertIn("AV", classify_video_taxonomy("剧情/欲望都市.mp4")[0])
        self.assertIn("重口", classify_video_taxonomy("收藏/SM专题.mp4")[0])
        self.assertIn("自慰", classify_video_taxonomy("收藏/挑逗.mp4")[0])
        weak_hit = classify_video_taxonomy("收藏/无码solo女仆.mp4")[0]
        self.assertIn("AV", weak_hit)
        self.assertIn("自慰", weak_hit)
        for rel in ("家庭录像/成人礼.mp4", "长大成人.mp4", "test.av1.mp4", "av 测试.mp4"):
            themes = classify_video_taxonomy(rel)[0]
            self.assertNotIn("AV", themes, rel)
            self.assertNotIn("成人", themes, rel)
            self.assertNotIn("伦理", themes, rel)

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
