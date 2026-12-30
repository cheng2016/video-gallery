# -*- coding: utf-8 -*-
"""Import-boundary guards for the architecture refactor."""
from __future__ import annotations

import subprocess
import sys
import unittest


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_roots_import_does_not_pull_scan_module(self) -> None:
        code = (
            "import sys; import vg.roots; "
            "assert 'vg.scan' not in sys.modules, "
            "'vg.roots eagerly imported vg.scan'"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_catalog_writers_do_not_import_web(self) -> None:
        code = (
            "import sys; import vg.catalog, vg.disk_libs, vg.roots; "
            "assert 'vg.web' not in sys.modules, "
            "'catalog writers imported vg.web'"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)


if __name__ == "__main__":
    unittest.main()
