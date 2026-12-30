# -*- coding: utf-8 -*-
"""前台扫描的实时进度：扫描线程写计数，/api/status 读快照。

计数在每个目录、每个文件上直接累加，不做节流；耗时和静默时长在读取时现算，
所以即使某一步长时间没有新数据，页面也能看出扫描还在进行。
"""
from __future__ import annotations

import threading
import time

# (key, 页面文案)；顺序即 scan_videos 的执行顺序。
STAGES = (
    ("prepare", "读取缓存"),
    ("walk", "查找视频"),
    ("verify", "核对文件"),
    ("organize", "整理列表"),
    ("save", "保存片库"),
    ("finish", "收尾"),
)
_STAGE_INDEX = {key: i for i, (key, _label) in enumerate(STAGES)}


class ScanTracker:
    def __init__(self, root: str) -> None:
        now = time.monotonic()
        self.root = root
        self._lock = threading.Lock()
        self._started = now
        self._touched = now
        self._stage = "prepare"
        self._dirs = 0
        self._found = 0
        self._done = 0
        self._total = 0
        self._current = ""

    def stage(self, key: str, total: int = 0) -> None:
        with self._lock:
            self._stage = key
            self._done = 0
            self._total = max(0, int(total))
            self._current = ""
            self._touched = time.monotonic()

    def directory(self, path: object) -> None:
        with self._lock:
            self._dirs += 1
            self._current = str(path)
            self._touched = time.monotonic()

    def video(self) -> None:
        with self._lock:
            self._found += 1
            self._touched = time.monotonic()

    def advance(self, done: int) -> None:
        with self._lock:
            self._done = int(done)
            self._touched = time.monotonic()

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            index = _STAGE_INDEX.get(self._stage, 0)
            return {
                "root": self.root,
                "stage": self._stage,
                "label": STAGES[index][1],
                "step": index + 1,
                "steps": len(STAGES),
                "dirs": self._dirs,
                "found": self._found,
                "done": self._done,
                "total": self._total,
                "current": self._current,
                "elapsed": round(now - self._started, 1),
                "quiet_for": round(now - self._touched, 1),
            }


_active_lock = threading.Lock()
_active: ScanTracker | None = None


def begin(root: object) -> tuple[ScanTracker, bool]:
    """返回 (tracker, owned)。同一根目录已在跟踪时沿用，只有 owned 的一方负责结束。"""
    global _active
    root_s = str(root)
    with _active_lock:
        if _active is not None and _active.root == root_s:
            return _active, False
        _active = ScanTracker(root_s)
        return _active, True


def end(tracker: ScanTracker) -> None:
    global _active
    with _active_lock:
        if _active is tracker:
            _active = None


def current() -> dict | None:
    tracker = _active
    return tracker.snapshot() if tracker is not None else None


class ProbeTracker:
    """后台时长/音轨探测的实时进度。阶段：waiting → reuse → probe。"""

    def __init__(self) -> None:
        now = time.monotonic()
        self._lock = threading.Lock()
        self._started = now
        self._touched = now
        self._data = {"stage": "reuse", "waiting": False, "done": 0, "total": 0,
                      "ok": 0, "failed": 0, "current": ""}

    def update(self, **fields) -> None:
        with self._lock:
            self._data.update(fields)
            self._touched = time.monotonic()

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            return {
                **self._data,
                "elapsed": round(now - self._started, 1),
                "quiet_for": round(now - self._touched, 1),
            }


_probe: ProbeTracker | None = None


def probe_begin() -> None:
    global _probe
    _probe = ProbeTracker()


def probe_update(**fields) -> None:
    """没有在跟踪时直接忽略。"""
    tracker = _probe
    if tracker is not None:
        tracker.update(**fields)


def probe_end() -> None:
    global _probe
    _probe = None


def probe_current() -> dict | None:
    tracker = _probe
    return tracker.snapshot() if tracker is not None else None
