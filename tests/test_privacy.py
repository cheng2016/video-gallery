# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path

from vg import cache
from vg import privacy
from vg import web
from vg.drives import load_prefs, save_prefs
from vg.privacy import pack_thumb_bytes, unpack_thumb_bytes, set_privacy, privacy_snapshot
from vg.state import STATE


class PrivacyModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.old_vg = cache.VGDATA_DIR
        self.old_key = cache.KEY_FILE
        self.old_prefs = None
        try:
            from vg import config as cfg
            from vg import drives

            self.old_prefs_file = drives.PREFS_FILE if hasattr(drives, "PREFS_FILE") else None
            cache.VGDATA_DIR = self.base / "preview_cache"
            cache.KEY_FILE = cache.VGDATA_DIR / "vault.key"
            import vg.config as c

            self._c_vg = c.VGDATA_DIR
            self._c_key = c.KEY_FILE
            self._c_prefs = c.PREFS_FILE
            c.VGDATA_DIR = cache.VGDATA_DIR
            c.KEY_FILE = cache.KEY_FILE
            c.PREFS_FILE = cache.VGDATA_DIR / "prefs.json"
            drives.PREFS_FILE = c.PREFS_FILE
            drives.VGDATA_DIR = cache.VGDATA_DIR
        except Exception:
            pass
        cache.VGDATA_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        import vg.config as c
        from vg import drives

        cache.VGDATA_DIR = self.old_vg
        cache.KEY_FILE = self.old_key
        c.VGDATA_DIR = self._c_vg
        c.KEY_FILE = self._c_key
        c.PREFS_FILE = self._c_prefs
        drives.PREFS_FILE = self._c_prefs
        drives.VGDATA_DIR = self._c_vg
        self.tmp.cleanup()

    def test_plain_and_encrypted_roundtrip(self):
        jpeg = b"\xff\xd8" + b"x" * 120 + b"\xff\xd9"
        set_privacy(encrypt_thumbs=True)
        enc = pack_thumb_bytes(jpeg)
        self.assertTrue(enc.startswith(b"VG1\0"))
        self.assertEqual(unpack_thumb_bytes(enc), jpeg)

        set_privacy(encrypt_thumbs=False)
        plain = pack_thumb_bytes(jpeg)
        self.assertEqual(plain[:2], b"\xff\xd8")
        self.assertEqual(unpack_thumb_bytes(plain), jpeg)
        # 仍可读旧加密文件
        self.assertEqual(unpack_thumb_bytes(enc), jpeg)

    def test_disk_cache_dir(self):
        root = self.base / "videos"
        root.mkdir()
        set_privacy(cache_location_value="disk")
        cache_dir = privacy.resolve_cache_dir_for_root(root)
        self.assertEqual(cache_dir, root / ".video_gallery_cache")
        self.assertTrue(cache_dir.is_dir())
        set_privacy(cache_location_value="program")
        prog = privacy.resolve_cache_dir_for_root(root)
        self.assertTrue(str(prog).startswith(str(cache.VGDATA_DIR)))

    def _write_disk_catalog(self, root: Path) -> Path:
        disk_cache = root / ".video_gallery_cache"
        disk_cache.mkdir(parents=True, exist_ok=True)
        (disk_cache / "catalog.sqlite").write_bytes(b"sqlite-bytes")
        (disk_cache / "thumb.vgt").write_bytes(b"thumb-bytes")
        return disk_cache

    def test_switching_to_program_keeps_disk_catalog_cache(self):
        root = self.base / "videos"
        root.mkdir()
        set_privacy(cache_location_value="disk")
        cache.ensure_cache_dir(root)
        disk_cache = self._write_disk_catalog(root)

        set_privacy(cache_location_value="program")
        prog = cache.ensure_cache_dir(root)

        self.assertTrue(disk_cache.is_dir())
        self.assertEqual((disk_cache / "catalog.sqlite").read_bytes(), b"sqlite-bytes")
        self.assertEqual((disk_cache / "thumb.vgt").read_bytes(), b"thumb-bytes")
        self.assertTrue(str(prog).startswith(str(cache.VGDATA_DIR)))
        self.assertNotEqual(prog, disk_cache)

    def test_program_mode_still_removes_obsolete_disk_cache_names(self):
        root = self.base / "videos"
        root.mkdir()
        obsolete = root / "video_gallery_cache"
        older = root / ".vgdata"
        obsolete.mkdir()
        older.mkdir()
        (obsolete / "index.json").write_text("{}", encoding="utf-8")
        (older / "index.json").write_text("{}", encoding="utf-8")
        disk_cache = self._write_disk_catalog(root)

        set_privacy(cache_location_value="program")
        cache.ensure_cache_dir(root)

        self.assertFalse(obsolete.exists())
        self.assertFalse(older.exists())
        self.assertTrue(disk_cache.is_dir())
        self.assertTrue((disk_cache / "catalog.sqlite").is_file())

    def test_disk_mode_does_not_delete_obsolete_or_current_cache(self):
        root = self.base / "videos"
        root.mkdir()
        obsolete = root / "video_gallery_cache"
        obsolete.mkdir()
        (obsolete / "index.json").write_text("{}", encoding="utf-8")
        set_privacy(cache_location_value="disk")
        disk_cache = cache.ensure_cache_dir(root)
        self._write_disk_catalog(root)

        cache.cleanup_legacy_disk_cache(root)

        self.assertTrue(obsolete.is_dir())
        self.assertTrue(disk_cache.is_dir())
        self.assertTrue((disk_cache / "catalog.sqlite").is_file())

    def test_privacy_api_switch_to_program_keeps_disk_cache(self):
        root = self.base / "videos"
        root.mkdir()
        old_root = STATE.get("root")
        old_cache = STATE.get("cache_dir")
        STATE["root"] = str(root)
        client = web.app.test_client()
        try:
            disk_resp = client.post("/api/privacy", json={"cache_location": "disk"})
            self.assertEqual(disk_resp.status_code, 200)
            self.assertTrue(disk_resp.get_json()["ok"])
            disk_cache = self._write_disk_catalog(root)

            prog_resp = client.post("/api/privacy", json={"cache_location": "program"})
            self.assertEqual(prog_resp.status_code, 200)
            payload = prog_resp.get_json()
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["cache_location"], "program")
            self.assertIn(".video_gallery_cache", payload["msg"])
            self.assertTrue(disk_cache.is_dir())
            self.assertEqual((disk_cache / "catalog.sqlite").read_bytes(), b"sqlite-bytes")
        finally:
            STATE["root"] = old_root
            STATE["cache_dir"] = old_cache

    def test_probe_settings_default_off_and_persist(self):
        initial = privacy_snapshot()
        self.assertFalse(initial["probe_video_duration"])
        self.assertFalse(initial["probe_video_audio"])

        saved = set_privacy(
            probe_video_duration=True,
            probe_video_audio=True,
        )
        self.assertTrue(saved["probe_video_duration"])
        self.assertTrue(saved["probe_video_audio"])
        self.assertTrue(load_prefs()["probe_video_duration"])
        self.assertTrue(load_prefs()["probe_video_audio"])

        reset = set_privacy(
            probe_video_duration=False,
            probe_video_audio=False,
        )
        self.assertFalse(reset["probe_video_duration"])
        self.assertFalse(reset["probe_video_audio"])

    def test_full_logging_defaults_to_aggregated_and_persists(self):
        self.assertFalse(privacy_snapshot()["full_logging"])
        enabled = set_privacy(full_logging=True)
        self.assertTrue(enabled["full_logging"])
        self.assertTrue(load_prefs()["full_logging"])
        disabled = set_privacy(full_logging=False)
        self.assertFalse(disabled["full_logging"])

    def test_adult_themes_default_off_and_filter_facets(self):
        from vg.privacy import sanitize_theme_filter, visible_theme_facets

        self.assertFalse(privacy_snapshot()["show_adult_themes"])
        self.assertEqual(sanitize_theme_filter("AV"), "")
        self.assertEqual(sanitize_theme_filter("科幻"), "科幻")
        rows = [
            {"id": "科幻", "name": "科幻", "count": 3},
            {"id": "AV", "name": "AV", "count": 2},
            {"id": "里番", "name": "里番", "count": 1},
        ]
        self.assertEqual(
            [row["name"] for row in visible_theme_facets(rows)],
            ["科幻"],
        )
        enabled = set_privacy(show_adult_themes=True)
        self.assertTrue(enabled["show_adult_themes"])
        self.assertEqual(sanitize_theme_filter("AV"), "AV")
        self.assertEqual(
            [row["name"] for row in visible_theme_facets(rows)],
            ["科幻", "AV", "里番"],
        )
        set_privacy(show_adult_themes=False)


if __name__ == "__main__":
    unittest.main()
