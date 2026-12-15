# -*- coding: utf-8 -*-
"""Parallel directory walk must find the same videos as a single-thread walk."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vg import catalog_db, scan
from vg.scan import directory_walk_workers, expand_scan_walk_jobs, scan_videos
from vg.state import STATE


class ScanWalkParallelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "lib"
        self.cache = Path(self.tmp.name) / "cache"
        self.root.mkdir()
        self.cache.mkdir()
        for name in ("alpha", "beta", "gamma"):
            folder = self.root / name
            folder.mkdir()
            (folder / f"{name}.mp4").write_bytes(b"x" * 200_000)
        self._old = {
            key: STATE.get(key)
            for key in ("cache_dir", "ffmpeg", "videos", "scanning", "disk_libs", "mounted_roots")
        }
        STATE.update({
            "cache_dir": self.cache,
            "ffmpeg": None,
            "videos": [],
            "scanning": False,
            "disk_libs": {},
            "mounted_roots": [],
        })

    def tearDown(self) -> None:
        STATE.update(self._old)
        self.tmp.cleanup()

    def _names(self) -> set[str]:
        return {str(v.get("name") or "") for v in (STATE.get("videos") or [])}

    def test_parallel_walk_finds_all_top_level_videos(self) -> None:
        with mock.patch("vg.scan.os.cpu_count", return_value=8):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
        self.assertEqual(self._names(), {"alpha", "beta", "gamma"})

    def test_serial_walk_finds_the_same_videos(self) -> None:
        with mock.patch("vg.scan.os.cpu_count", return_value=1):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
        self.assertEqual(self._names(), {"alpha", "beta", "gamma"})

    def test_expand_splits_users_shaped_tree(self) -> None:
        users = self.root / "Users"
        other = self.root / "Drivers"
        users.mkdir()
        other.mkdir()
        for name in ("alice", "bob", "public"):
            folder = users / name / "Videos"
            folder.mkdir(parents=True)
            (folder / f"{name}.mp4").write_bytes(b"x" * 200_000)
        (other / "clip.mp4").write_bytes(b"x" * 200_000)
        with mock.patch.object(scan, "_scan_walk_child_dirs", wraps=scan._scan_walk_child_dirs) as listing:
            shallow, leaves = expand_scan_walk_jobs(
                self.root,
                ["Drivers", "Users"],
                target_jobs=8,
            )
        listed = [call.args[0] for call in listing.call_args_list]
        self.assertEqual(len(listed), len(set(listed)))
        labels = {name for name, _path in leaves}
        self.assertIn("Users", {name for name, _path in shallow})
        self.assertTrue(any(name.startswith("Users/") for name in labels))
        self.assertIn("Drivers", labels | {name for name, _path in shallow})

    def test_expanded_walk_finds_videos_under_users(self) -> None:
        users = self.root / "Users"
        drivers = self.root / "Drivers"
        users.mkdir()
        drivers.mkdir()
        for name in ("alice", "bob"):
            folder = users / name / "Documents"
            folder.mkdir(parents=True)
            (folder / f"{name}.mp4").write_bytes(b"x" * 200_000)
        (drivers / "show.mp4").write_bytes(b"x" * 200_000)
        with mock.patch("vg.scan.os.cpu_count", return_value=8):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
        self.assertEqual(self._names(), {"alpha", "beta", "gamma", "alice", "bob", "show"})

    def test_expand_splits_beyond_depth_two(self) -> None:
        users = self.root / "Users"
        users.mkdir()
        for user in ("alice", "bob"):
            profile = users / user
            profile.mkdir()
            for name in (
                "Documents",
                "Downloads",
                "Desktop",
                "AppData",
                "Videos",
                "Music",
                "Pictures",
                "Favorites",
            ):
                (profile / name).mkdir()
            for i in range(10):
                (profile / "Documents" / f"proj{i}").mkdir()
        shallow, leaves = expand_scan_walk_jobs(
            self.root,
            ["Users"],
            target_jobs=8,
        )
        labels = {name for name, _path in leaves}
        self.assertTrue(
            any("/Documents/" in name for name in labels),
            labels,
        )
        shallow_capped, leaves_capped = expand_scan_walk_jobs(
            self.root,
            ["Users"],
            target_jobs=8,
            max_depth=2,
        )
        capped_labels = {name for name, _path in leaves_capped}
        self.assertFalse(
            any("/Documents/" in name for name in capped_labels),
            capped_labels,
        )
        self.assertTrue(shallow or shallow_capped)

    def test_incremental_rescan_skips_sqlite_when_tree_unchanged(self) -> None:
        saves: list[int] = []
        real_save = __import__("vg.scan", fromlist=["save_index"]).save_index

        def _counting_save(*args, **kwargs):
            saves.append(1)
            return real_save(*args, **kwargs)

        with mock.patch("vg.scan.save_index", side_effect=_counting_save):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
            self.assertGreaterEqual(len(saves), 1)
            before = len(saves)
            scan_videos(self.root, do_thumbs=False, incremental=True, quiet=True)
            self.assertEqual(len(saves), before)
            self.assertEqual(self._names(), {"alpha", "beta", "gamma"})
            (self.root / "alpha" / "extra.mp4").write_bytes(b"y" * 200_000)
            scan_videos(self.root, do_thumbs=False, incremental=True, quiet=True)
            self.assertGreater(len(saves), before)
            self.assertIn("extra", self._names())

    def test_incremental_scan_reads_one_snapshot_for_segments_and_targeted_rescan(self) -> None:
        for i in range(2):
            (self.root / "alpha" / f"{i}.ts").write_bytes(b"\x47" * 300_000)
        (self.root / "beta" / "index.m3u8").write_text("#EXTM3U\n", encoding="utf-8")
        with (
            mock.patch.dict(STATE, root=self.root, mounted_roots=[str(self.root)]),
            mock.patch("vg.privacy.resolve_cache_dir_for_root", return_value=self.cache),
            mock.patch("vg.scan.save_prefs"),
            mock.patch("vg.dir_snapshot.DirSnapshot.volume_usn_unchanged", return_value=False),
        ):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
            probes = [dict(v, duration=12) for v in STATE["videos"]]
            self.assertEqual(len(probes), 5)
            self.assertEqual(catalog_db.upsert_catalog_videos(self.cache, self.root, probes), 5)
            STATE["videos"] = []
            with mock.patch.object(catalog_db, "load_catalog_videos", wraps=catalog_db.load_catalog_videos) as load:
                scan_videos(self.root, do_thumbs=False, incremental=True, quiet=True)
                load.assert_called_once_with(self.cache, self.root, restore_search_cache=True)
                special = {v["kind"]: v["duration"] for v in STATE["videos"] if v.get("kind")}
                self.assertEqual(special, {"ts_set": 12, "m3u8": 12})

                (self.root / "alpha" / "alpha.mp4").rename(self.root / "alpha" / "new.mp4")
                (self.root / "beta" / "beta.mp4").write_bytes(b"y" * 210_000)
                load.reset_mock()
                scan_videos(self.root, do_thumbs=False, incremental=True, quiet=True, only_folders={"alpha", "beta"})
                load.assert_called_once_with(self.cache, self.root, restore_search_cache=True)
            rows = {v["rel"]: v.get("duration") for v in catalog_db.load_catalog_videos(self.cache)}
            self.assertEqual(rows, {
                "alpha/new.mp4": None, "alpha/0.ts": 12, "beta/index.m3u8": 12,
                "beta/beta.mp4": None, "gamma/gamma.mp4": 12,
            })

    def test_background_walk_uses_cpu_minus_two(self) -> None:
        self.assertEqual(directory_walk_workers(12, top_dirs=29, background=True), 10)
        self.assertEqual(directory_walk_workers(4, top_dirs=3, background=True), 2)
        self.assertEqual(directory_walk_workers(2, top_dirs=3, background=True), 1)
        self.assertEqual(directory_walk_workers(12, top_dirs=0, background=True), 1)

    def test_foreground_walk_uses_cpu_minus_two(self) -> None:
        self.assertEqual(directory_walk_workers(12, top_dirs=29, background=False), 10)
        self.assertEqual(directory_walk_workers(16, top_dirs=8, background=False), 14)
        self.assertEqual(directory_walk_workers(4, top_dirs=3, background=False), 2)

    def test_background_incremental_walk_uses_cpu_minus_two(self) -> None:
        calls: list[int] = []
        real = __import__(
            "vg.scan", fromlist=["_run_stolen_directory_walk"]
        )._run_stolen_directory_walk

        def spy(*args, **kwargs):
            calls.append(int(kwargs.get("workers") or 0))
            return real(*args, **kwargs)

        with mock.patch("vg.scan.os.cpu_count", return_value=12), mock.patch(
            "vg.scan._run_stolen_directory_walk", side_effect=spy
        ):
            scan_videos(self.root, do_thumbs=False, incremental=True, quiet=True)
        self.assertEqual(calls, [10])
        self.assertEqual(self._names(), {"alpha", "beta", "gamma"})

    def test_quiet_full_scan_uses_cpu_minus_two(self) -> None:
        calls: list[int] = []
        real = __import__(
            "vg.scan", fromlist=["_run_stolen_directory_walk"]
        )._run_stolen_directory_walk

        def spy(*args, **kwargs):
            calls.append(int(kwargs.get("workers") or 0))
            return real(*args, **kwargs)

        with mock.patch("vg.scan.os.cpu_count", return_value=12), mock.patch(
            "vg.scan._run_stolen_directory_walk", side_effect=spy
        ):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
        self.assertEqual(calls, [10])
        self.assertEqual(self._names(), {"alpha", "beta", "gamma"})

    def test_steal_walk_finds_videos_in_deep_fat_tree(self) -> None:
        work = self.root / "work" / "layer1" / "layer2"
        work.mkdir(parents=True)
        expected = {"alpha", "beta", "gamma"}
        for i in range(8):
            folder = work / f"bucket{i}"
            folder.mkdir()
            (folder / f"clip{i}.mp4").write_bytes(b"x" * 200_000)
            expected.add(f"clip{i}")
        with mock.patch("vg.scan.os.cpu_count", return_value=8):
            scan_videos(self.root, do_thumbs=False, incremental=False, quiet=True)
        self.assertEqual(self._names(), expected)
