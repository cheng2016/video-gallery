# -*- coding: utf-8 -*-
"""格式/主题/背景分面：按频道限定、互相联动、翻页不丢标签。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import web
from vg.catalog_db import save_catalog
from vg.state import STATE
from vg.taxonomy import TAXONOMY_VERSION


def _video(n: int, rel: str, themes: list[str], backgrounds: list[str]) -> dict:
    return {
        "id": f"{n:016x}",
        "name": Path(rel).stem,
        "filename": Path(rel).name,
        "rel": rel,
        "folder": rel.rsplit("/", 1)[0],
        "ext": Path(rel).suffix,
        "size": 100 + n,
        "mtime": n,
        "genres": [],
        "themes": themes,
        "backgrounds": backgrounds,
        "taxonomy_ver": TAXONOMY_VERSION,
    }


ITEMS = [
    _video(1, "电影/a.mp4", ["动画"], ["校园"]),
    _video(2, "电影/b.mkv", ["动画"], ["公路"]),
    _video(3, "电影/c.mkv", ["武侠"], ["校园"]),
    _video(4, "电影/子/d.avi", ["短片"], []),
    _video(5, "剧集/e.mp4", [], []),
    _video(6, "剧集/f.ts", [], []),
]


def _counts(data: dict, axis: str) -> dict:
    return {row["id"]: row["count"] for row in data[axis]}


class _FacetCases:
    """两条路径跑同一组断言；子类决定走 SQL 还是内存。"""

    def get(self, **params) -> dict:
        query = {"view": "flat", "offset": 0, "limit": 2, **params}
        response = web.app.test_client().get("/api/videos", query_string=query)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def assert_facets(self, data: dict, types: dict, themes: dict, backgrounds: dict) -> None:
        self.assertEqual(_counts(data, "types"), types)
        self.assertEqual(_counts(data, "themes"), themes)
        self.assertEqual(_counts(data, "backgrounds"), backgrounds)

    def test_category_and_folder_limit_every_row(self) -> None:
        self.assert_facets(self.get(category="剧集"), {".mp4": 1, ".ts": 1}, {}, {})
        self.assert_facets(self.get(category="电影", folder="电影/子"), {".avi": 1}, {"短片": 1}, {})

    def test_rows_filter_each_other_but_not_themselves(self) -> None:
        self.assert_facets(
            self.get(category="电影", ext=".mkv"),
            {".mkv": 2, ".mp4": 1, ".avi": 1}, {"动画": 1, "武侠": 1}, {"公路": 1, "校园": 1},
        )
        self.assert_facets(
            self.get(category="电影", theme="动画"),
            {".mp4": 1, ".mkv": 1}, {"动画": 2, "武侠": 1, "短片": 1}, {"校园": 1, "公路": 1},
        )
        data = self.get(category="电影", theme="动画", background="校园")
        self.assertEqual(data["count"], 1)
        self.assert_facets(data, {".mp4": 1}, {"动画": 1, "武侠": 1}, {"校园": 1, "公路": 1})

    def test_selected_value_in_scope_stays_visible_when_combination_is_empty(self) -> None:
        data = self.get(category="电影", ext=".avi", theme="动画")
        self.assertEqual(data["count"], 0)
        self.assertEqual(_counts(data, "types"), {".mp4": 1, ".mkv": 1, ".avi": 0})
        self.assertEqual(_counts(data, "themes"), {"短片": 1, "动画": 0})

    def test_selected_value_outside_scope_is_not_returned(self) -> None:
        data = self.get(category="剧集", ext=".mkv", theme="动画", background="校园")
        self.assertNotIn(".mkv", _counts(data, "types"))
        self.assertEqual(data["themes"], [])
        self.assertEqual(data["backgrounds"], [])

    def test_paging_does_not_report_empty_facets_as_real(self) -> None:
        data = self.get(category="电影", offset=2)
        if data.get("facets_included", True):
            self.assertEqual(_counts(data, "themes"), {"动画": 2, "武侠": 1, "短片": 1})
        else:
            self.assertEqual(data["themes"], [])

    def test_facets_included_matches_what_the_page_carries(self) -> None:
        # 内存路径每页都带完整统计；SQL 路径只在首屏带。
        self.assertIs(self.get(view=self.view, offset=0)["facets_included"], True)
        self.assertIs(self.get(view=self.view, offset=1)["facets_included"], self.later_pages_included)


class SqlFacetTests(_FacetCases, unittest.TestCase):
    view = "flat"
    later_pages_included = False

    def setUp(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="vg-facet-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        root, cache = base / "root", base / "cache"
        root.mkdir()
        self.assertTrue(save_catalog(cache, root, [dict(v) for v in ITEMS]))
        web.invalidate_response_caches()
        for patcher in (
            mock.patch.dict(STATE, {"mounted_roots": [str(root)], "scanning": False, "videos": []}),
            mock.patch.object(web, "_catalog_caches_for_roots", return_value=[cache]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_uses_sql_path(self) -> None:
        self.assertIs(self.get(offset=2)["facets_included"], False)


class MemoryFacetTests(_FacetCases, unittest.TestCase):
    view = "series"
    later_pages_included = True

    def setUp(self) -> None:
        web.invalidate_response_caches()
        for patcher in (
            mock.patch.dict(STATE, {"mounted_roots": [], "root": None, "scanning": False, "videos": []}),
            mock.patch.object(web, "videos_for_scope", return_value=[dict(v) for v in ITEMS]),
            # 查询结果按 lib_gen 缓存，测试之间会串。
            mock.patch.object(web, "video_query_cache_get", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


if __name__ == "__main__":
    unittest.main()
