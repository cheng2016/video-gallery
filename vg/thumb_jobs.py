# -*- coding: utf-8 -*-
"""自动抽预览图的优先级调度器。

所有自动补图共用一小撮守护线程池。用户正在看的预览图请求可以把已排队的
扫盘任务提升优先级；普通翻页/播放流量会短暂推迟下一档后台任务的启动，
避免 UI 卡顿。
"""
from __future__ import annotations

import itertools
import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from vg.util import thumb_worker_count


THUMB_PRIORITY_VISIBLE = 0
THUMB_PRIORITY_BATCH = 10


@dataclass
class _ThumbJob:
    key: str
    work: Callable[[], bool | None]
    future: Future = field(default_factory=Future)
    priority: int = THUMB_PRIORITY_BATCH
    started: bool = False
    queued_at: float = field(default_factory=time.monotonic)


_queue: queue.PriorityQueue[tuple[int, int, _ThumbJob]] = queue.PriorityQueue()
_jobs: dict[str, _ThumbJob] = {}
_jobs_lock = threading.RLock()
_start_lock = threading.Lock()
_sequence = itertools.count()
_worker_n = 0
_foreground_until = 0.0
_THUMB_FAIL_COOLDOWN_S = 15 * 60
_failed_until: dict[str, float] = {}


def thumbnail_job_key(cache: Path | str, file_id: str, *, item: dict | None = None) -> str:
    try:
        root = str(Path(cache).resolve())
    except OSError:
        root = str(cache)
    key = f"{root.casefold()}::{file_id}"
    if item is not None:
        from hashlib import sha256
        from vg.schema import media_item_signature
        version = repr(media_item_signature(item)[3:]).encode("utf-8")
        key += "::" + sha256(version).hexdigest()
    return key


_fg_note_seq = 0


def note_frontend_activity(hold_seconds: float = 0.6, source: str = "unknown") -> None:
    """请还没开跑的抽帧任务让出一小段安静窗口。

    ``source`` 标明是谁在顶「前台忙」标记，日志里才能分清积压来自：
    轮询 ``/api/status``（宜短让）、翻页 ``/api/videos``、可见的 ``/thumb/*``，
    还是播放 ``/stream/*``（约 4 秒，符合预期）。
    窗口被大幅延长时打一条限频事件，用来追是哪一串 ``_foreground_until``
    把批量抽帧拖了几十秒。
    """
    global _foreground_until, _fg_note_seq
    hold = max(0.0, float(hold_seconds))
    now = time.monotonic()
    until = now + hold
    bumped = False
    with _jobs_lock:
        if until > _foreground_until:
            previous = _foreground_until
            _foreground_until = until
            bumped = True
    if bumped and hold >= 0.4:
        _fg_note_seq += 1
        from vg.diagnostics import emit_rate_limited

        emit_rate_limited(
            "INFO",
            "foreground_activity_note",
            key=source,
            interval=10.0,
            force=False,
            source=source,
            hold_s=f"{hold:.2f}",
            until_extended_ms=f"{max(0.0, until - previous) * 1000.0:.0f}" if previous else f"{hold * 1000.0:.0f}",
            pending=pending_thumbnail_jobs(),
            seq=_fg_note_seq,
        )


def batch_thumbnail_slots() -> int:
    """界面活跃时仍允许同时跑多少个批量 ffmpeg。

    可见请求优先级更高，本来就会排在等待中的批量任务前面。以前一有浏览器
    轮询就把大批量压成 1 个 worker：每次刷新延长前台窗口，几百个 ffmpeg
    干等，积压自己养自己。工人数保持配置值，公平靠优先级，不靠掐死整批。
    """
    return max(1, _worker_n)


def _wait_for_frontend_idle() -> None:
    """给可见预览图让一下路，但绝不把 worker 停死。

    旧实现是 ``while _foreground_until > now``，每次睡最多 0.1 秒。浏览器
    每约 2 秒轮询一次，``note_frontend_activity`` 不断把截止时间往前推，
    所有批量 worker 会同时停在这里。结果是 ``thumbnail_job_queue_wait``
    警告到 35 秒以上，人在翻页时扫盘积压排不完。``PriorityQueue`` 已经按
    优先级保证可见任务先于批量任务。

    现在只做一次有上限的睡眠：本任务出队前刚入队的高优先级请求，有机会被
    其他 worker 领走。浏览器一直活跃时，批量任务仍慢慢往前走，而不是停死
    把 waited_ms 撑爆。
    """
    started = time.monotonic()
    with _jobs_lock:
        remaining = _foreground_until - time.monotonic()
    if remaining > 0.0:
        # 让路有上限。120ms 够另一个 worker 拿走队列里已有的可见请求，
        # 又短到约 1800 部、14 个 worker 时，界面开着也能在几分钟内排完。
        time.sleep(min(0.12, remaining))
    waited = time.monotonic() - started
    if waited >= 0.05:
        from vg.diagnostics import aggregate

        aggregate("thumbnail_batch_frontend_yield", waited * 1000.0)


def _max_batch_started_during_foreground() -> int:
    """前台占用期间，最多几个批量槽可以真正开工。

    以前 ``_foreground_until`` 还在未来时，全部批量槽都推迟，worker 会
    反复重新入队再睡 50ms。现在允许大约 ``ceil(N/4)`` 个批量 worker 开工，
    人停在页面上积压也会慢慢排掉，其余 worker 立刻留给可见预览图。
    没有前台占用时，仍用完整的 ``batch_thumbnail_slots()``。
    """
    return max(1, (_worker_n + 3) // 4)


def _worker() -> None:
    while True:
        _priority, _seq, job = _queue.get()
        try:
            requeued = False
            with _jobs_lock:
                current = _jobs.get(job.key)
                if current is not job or job.started:
                    continue
                if job.priority >= THUMB_PRIORITY_BATCH:
                    foreground_active = _foreground_until > time.monotonic()
                    started_batch = sum(
                        1
                        for other in _jobs.values()
                        if other.started and other.priority >= THUMB_PRIORITY_BATCH
                    )
                    if foreground_active:
                        # 前台占用时不能让每个 worker 都领批量任务，其余留给可见请求。
                        # 也不能一个都不放行：以前整队停住，翻页时 waited_ms 到 35 秒。
                        cap = _max_batch_started_during_foreground()
                    else:
                        cap = batch_thumbnail_slots()
                    if started_batch >= cap:
                        _queue.put((job.priority, next(_sequence), job))
                        requeued = True
                    else:
                        job.started = True
                else:
                    job.started = True
            if requeued:
                # 从 50ms 降到 10ms。有了开工上限后重新入队少得多，
                # 不必靠长睡眠来避免在 PriorityQueue 上空转。
                time.sleep(0.01)
                continue
            if job.priority >= THUMB_PRIORITY_BATCH:
                _wait_for_frontend_idle()
            queue_wait_ms = (time.monotonic() - job.queued_at) * 1000.0
            if queue_wait_ms >= 1000.0:
                from vg.diagnostics import aggregate, emit_rate_limited

                aggregate("thumbnail_job_queue_wait", queue_wait_ms)
                if queue_wait_ms >= 5000.0:
                    emit_rate_limited(
                        "WARN",
                        "thumbnail_job_queue_wait",
                        key="backlog",
                        interval=30.0,
                        force=True,
                        waited_ms=f"{queue_wait_ms:.1f}",
                        pending=pending_thumbnail_jobs(),
                        worker=threading.current_thread().name,
                    )
            work_started = time.monotonic()
            try:
                result = job.work()
            except BaseException as exc:
                from vg.diagnostics import error

                error(
                    "thumbnail_job_exception",
                    exc,
                    key=job.key,
                    priority=job.priority,
                    queue_wait_ms=f"{queue_wait_ms:.1f}",
                )
                with _jobs_lock:
                    _failed_until[job.key] = time.monotonic() + _THUMB_FAIL_COOLDOWN_S
                job.future.set_exception(exc)
            else:
                from vg.diagnostics import aggregate

                if result:
                    with _jobs_lock:
                        _failed_until.pop(job.key, None)
                    aggregate(
                        "thumbnail_job",
                        (time.monotonic() - work_started) * 1000.0,
                    )
                # 返回 None 表示源已过时，不能把顶上来的新任务送进失败冷却。
                elif result is not None:
                    with _jobs_lock:
                        _failed_until[job.key] = time.monotonic() + _THUMB_FAIL_COOLDOWN_S
                    from vg.diagnostics import emit

                    emit(
                        "WARN",
                        "thumbnail_job_failed",
                        force=True,
                        key=job.key,
                        priority=job.priority,
                        queue_wait_ms=f"{queue_wait_ms:.1f}",
                    )
                job.future.set_result(result)
            finally:
                with _jobs_lock:
                    if _jobs.get(job.key) is job:
                        _jobs.pop(job.key, None)
        finally:
            _queue.task_done()


def ensure_thumbnail_workers(n: int | None = None) -> None:
    """拉起守护线程；后续突发扫描可以扩池，绝不缩池。"""
    global _worker_n
    want = max(1, int(n) if n is not None else thumb_worker_count())
    with _start_lock:
        before = _worker_n
        while _worker_n < want:
            _worker_n += 1
            threading.Thread(
                target=_worker,
                daemon=True,
                name=f"thumb-worker-{_worker_n}",
            ).start()
        if _worker_n != before:
            from vg.diagnostics import emit

            emit(
                "INFO",
                "thumbnail_workers_started",
                force=True,
                before=before,
                workers=_worker_n,
                requested=want,
            )


def _ensure_workers() -> None:
    ensure_thumbnail_workers()


def thumbnail_recently_failed(key: str) -> bool:
    until = _failed_until.get(key)
    return bool(until and until > time.monotonic())


def submit_thumbnail_job(
    key: str,
    work: Callable[[], bool | None],
    *,
    priority: int = THUMB_PRIORITY_BATCH,
    force: bool = False,
) -> Future:
    """入队一个去重任务；priority 数字越小越先跑。

    可见请求可以把还在等的批量任务提优先级。旧队列项无害：提升后的那条
    一开始跑，worker 会忽略旧项。``force=True`` 跳过近期失败冷却（用户手动重试封面）。
    """
    _ensure_workers()
    with _jobs_lock:
        if force:
            _failed_until.pop(key, None)
        until = _failed_until.get(key)
        if until and until > time.monotonic():
            from vg.diagnostics import aggregate

            aggregate("thumbnail_generation_skipped_recent_fail")
            done = Future()
            done.set_result(False)
            return done
        if len(_failed_until) > 2000:
            now = time.monotonic()
            for stale in [k for k, exp in _failed_until.items() if exp <= now]:
                _failed_until.pop(stale, None)
        existing = _jobs.get(key)
        if existing is not None:
            if not existing.started and priority < existing.priority:
                existing.priority = priority
                _queue.put((priority, next(_sequence), existing))
            return existing.future
        job = _ThumbJob(key=key, work=work, priority=priority)
        _jobs[key] = job
        _queue.put((priority, next(_sequence), job))
        depth = len(_jobs)
        if depth in (50, 100) or (depth >= 200 and depth % 100 == 0):
            from vg.diagnostics import emit

            emit(
                "WARN",
                "thumbnail_queue_backlog",
                force=True,
                pending=depth,
                workers=_worker_n,
                priority=priority,
            )
        return job.future


def pending_thumbnail_jobs() -> int:
    with _jobs_lock:
        return len(_jobs)
