# -*- coding: utf-8 -*-
"""Make browser-hard codecs playable by serving a cached H.264 MP4."""
from __future__ import annotations

import hashlib
import subprocess
import sys
import threading
from pathlib import Path

from vg.config import VGDATA_DIR
from vg.state import STATE
from vg.util import log

HEVC_CODECS = frozenset({"hevc", "h265", "hev1", "hvc1"})
COMPAT_DIR = VGDATA_DIR / "browser_compat"
_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}
# 本次运行内转码失败的缓存键：播放器每个 Range 请求都会进来，不能反复重转。
_failed: set[str] = set()
TRANSCODE_TIMEOUT_SEC = 3600


def is_hevc_codec(codec: str | None) -> bool:
    return (codec or "").strip().lower() in HEVC_CODECS


def wants_browser_compat(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "h264", "true", "yes"}


def _file_lock(key: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def compat_cache_path(src: Path) -> Path:
    stat = src.stat()
    digest = hashlib.sha1(
        f"{src.resolve()}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8", "replace")
    ).hexdigest()[:20]
    return COMPAT_DIR / f"{digest}.mp4"


def _ffmpeg_bin() -> str | None:
    ffmpeg = STATE.get("ffmpeg")
    return str(ffmpeg) if ffmpeg else None


def ensure_browser_compat_mp4(src: Path, *, video_codec: str | None = None) -> Path | None:
    """Return a browser-playable MP4 for HEVC sources, or None to keep original."""
    if not src.is_file():
        return None
    if not is_hevc_codec(video_codec):
        return None
    try:
        out = compat_cache_path(src)
    except OSError:
        return None
    if out.is_file() and out.stat().st_size > 1024:
        return out
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg:
        log("[浏览器兼容] 未找到 ffmpeg，无法把 H.265 转成网页可播格式")
        return None

    lock = _file_lock(str(out))
    with lock:
        if out.is_file() and out.stat().st_size > 1024:
            return out
        if str(out) in _failed:
            return None
        COMPAT_DIR.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp.mp4")
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "2",
            "-movflags", "+faststart",
            str(tmp),
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        log(f"[浏览器兼容] 开始转 H.264: {src.name}")
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=TRANSCODE_TIMEOUT_SEC,
                creationflags=creationflags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            log(f"[浏览器兼容] 转码失败: {exc}")
            _failed.add(str(out))
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        if result.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1024:
            err = (result.stderr or result.stdout or "ffmpeg 失败").strip()[:240]
            log(f"[浏览器兼容] 转码失败: {err}")
            _failed.add(str(out))
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        tmp.replace(out)
        log(f"[浏览器兼容] 转码完成: {out.name} bytes={out.stat().st_size}")
        return out
