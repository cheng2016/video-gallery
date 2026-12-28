# -*- coding: utf-8 -*-
"""把测试写的缓存和日志挪到临时目录，不碰程序目录里的 preview_cache/ 和 logs/。

很多模块用 ``from vg.config import VGDATA_DIR``，所以必须在导入业务测试之前改好。
unittest：由 ``tests/__init__.py`` 在 ``discover -s tests -t .`` 时加载。
pytest：由 ``conftest.py`` 加载。
"""
from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path

from vg import bootlog, config

_APPLIED = False
_SANDBOX: Path | None = None


def apply() -> Path:
    global _APPLIED, _SANDBOX
    if _APPLIED and _SANDBOX is not None:
        return _SANDBOX
    _SANDBOX = Path(tempfile.mkdtemp(prefix="vg-tests-")).resolve()
    # atexit 后进先出：这里先登记，会在 bootlog 最后一次刷盘之后才删目录。
    atexit.unregister(bootlog.shutdown)
    atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
    atexit.register(bootlog.shutdown)

    config.WRITABLE_ROOT = _SANDBOX
    config.VGDATA_DIR = _SANDBOX / "preview_cache"
    config.KEY_FILE = config.VGDATA_DIR / "vault.key"
    config.PREFS_FILE = config.VGDATA_DIR / "prefs.json"
    bootlog._LOG_DIR = _SANDBOX / "logs"
    _APPLIED = True
    return _SANDBOX
