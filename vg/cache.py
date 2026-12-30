# -*- coding: utf-8 -*-
"""加密预览图保险库，以及索引的落盘。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from pathlib import Path

from vg.config import (
    KEY_FILE,
    LEGACY_DISK_CACHE_NAMES,
    THUMB_DIR_NAME,
    THUMB_EXT,
    THUMB_JPEG_CACHE_MAX,
    THUMB_JPEG_CACHE_MAX_BYTES,
    VGDATA_DIR,
)
from vg import state as _state
from vg.state import STATE, _thumb_jpeg_cache, _thumb_jpeg_lock
from vg.util import _clear_path_attrs_windows, log


_index_locks_guard = threading.Lock()
_index_locks: dict[str, threading.RLock] = {}


def _index_lock(cache: Path) -> threading.RLock:
    """每个缓存目录一把可重入锁，串行化这份索引的读写。"""
    try:
        key = str(cache.resolve()).casefold()
    except OSError:
        key = str(cache).casefold()
    with _index_locks_guard:
        lock = _index_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _index_locks[key] = lock
        return lock

def _thumb_cache_key(vid: str, cache: Path | None = None) -> str:
    """内存 JPEG 的键：缓存目录（大小写不敏感）+ 视频 id，避免多盘串图。"""
    return f"{str(cache.resolve()).casefold()}|{vid}" if cache else vid


def thumb_cache_get(vid: str, cache: Path | None = None) -> bytes | None:
    key = _thumb_cache_key(vid, cache)
    with _thumb_jpeg_lock:
        raw = _thumb_jpeg_cache.get(key)
        if raw is not None:
            _thumb_jpeg_cache.move_to_end(key)
        return raw


def thumb_cache_put(vid: str, raw: bytes, cache: Path | None = None) -> None:
    key = _thumb_cache_key(vid, cache)
    with _thumb_jpeg_lock:
        if not _thumb_jpeg_cache:
            _state._thumb_jpeg_cache_bytes = 0
        previous = _thumb_jpeg_cache.get(key)
        if previous is not None:
            _state._thumb_jpeg_cache_bytes -= len(previous)
        _thumb_jpeg_cache[key] = raw
        _state._thumb_jpeg_cache_bytes += len(raw)
        _thumb_jpeg_cache.move_to_end(key)
        while (
            len(_thumb_jpeg_cache) > THUMB_JPEG_CACHE_MAX
            or _state._thumb_jpeg_cache_bytes > THUMB_JPEG_CACHE_MAX_BYTES
        ):
            _, removed = _thumb_jpeg_cache.popitem(last=False)
            _state._thumb_jpeg_cache_bytes -= len(removed)


def thumb_cache_invalidate(vid: str | None = None, cache: Path | None = None) -> None:
    with _thumb_jpeg_lock:
        if vid:
            if cache:
                removed = _thumb_jpeg_cache.pop(_thumb_cache_key(vid, cache), None)
                if removed is not None:
                    _state._thumb_jpeg_cache_bytes -= len(removed)
            else:
                suffix = f"|{vid}"
                for key in [k for k in _thumb_jpeg_cache if k == vid or k.endswith(suffix)]:
                    removed = _thumb_jpeg_cache.pop(key, None)
                    if removed is not None:
                        _state._thumb_jpeg_cache_bytes -= len(removed)
        else:
            _thumb_jpeg_cache.clear()
            _state._thumb_jpeg_cache_bytes = 0
    # 重新生成的 .vgt 不能继续被先前的磁盘未命中挡住。
    thumb_neg_cache_clear(vid)


def _ensure_vault_key() -> bytes:
    """读或创建 32 字节保险库密钥。读失败时，旧 .vgt 可能解不开。"""
    VGDATA_DIR.mkdir(parents=True, exist_ok=True)
    if KEY_FILE.exists():
        _clear_path_attrs_windows(KEY_FILE)
        try:
            key = KEY_FILE.read_bytes()
            if len(key) >= 32:
                return key[:32]
        except OSError as e:
            from vg.diagnostics import error

            error(
                "thumb_key_read_failed",
                e,
                key_file=KEY_FILE,
                impact="old_thumbnails_may_be_unreadable",
            )
    key = os.urandom(32)
    try:
        _clear_path_attrs_windows(KEY_FILE)
        KEY_FILE.write_bytes(key)
    except OSError as e:
        from vg.diagnostics import error

        error("thumb_key_write_failed", e, key_file=KEY_FILE)
        raise
    return key


def _xor_stream(key: bytes, nonce: bytes, length: int) -> bytes:
    seed = hashlib.sha256(key + nonce).digest()
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(seed + counter.to_bytes(8, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_blob_with_key(data: bytes, key: bytes) -> bytes:
    """用指定密钥加密（VG1 + nonce + ciphertext）。"""
    nonce = os.urandom(16)
    stream = _xor_stream(key[:32], nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    return b"VG1\0" + nonce + cipher


def encrypt_blob(data: bytes) -> bytes:
    """本地预览图加密：VG1 + nonce + ciphertext（无密钥无法当图片打开）。"""
    return encrypt_blob_with_key(data, _ensure_vault_key())


def decrypt_blob_with_key(blob: bytes, key: bytes) -> bytes | None:
    if not blob.startswith(b"VG1\0") or len(blob) < 20:
        return None
    nonce = blob[4:20]
    cipher = blob[20:]
    stream = _xor_stream(key[:32], nonce, len(cipher))
    return bytes(a ^ b for a, b in zip(cipher, stream))


def decrypt_blob(blob: bytes) -> bytes | None:
    if not blob.startswith(b"VG1\0") or len(blob) < 20:
        return None
    return decrypt_blob_with_key(blob, _ensure_vault_key())


def thumb_path(cache: Path, vid: str) -> Path:
    return cache / f"{vid}{THUMB_EXT}"


def thumb_version(cache: Path | None, vid: str) -> int:
    """用于前端缓存破坏；有有效文件则返回 mtime。"""
    if not cache:
        return 0
    p = thumb_path(cache, vid)
    try:
        if p.exists() and p.stat().st_size > 24:
            return int(p.stat().st_mtime)
    except OSError:
        pass
    return 0


def thumb_file_ready(cache: Path | None, vid: str) -> bool:
    """只检查文件是否存在且非空，不解密（扫描/列表用，更快）。"""
    if not cache or not vid:
        return False
    p = thumb_path(cache, vid)
    try:
        return p.exists() and p.stat().st_size > 24
    except OSError:
        return False


def thumb_stat(cache: Path | None, vid: str) -> tuple[bool, int]:
    """一次 ``os.stat`` 同时给出 (文件就绪, 版本 mtime)。

    以前 ``attach_thumb_meta`` 对每个命中先 ``thumb_file_ready`` 再
    ``thumb_version``，各做一次 exists + stat。一页 18 部在机械盘上
    （多盘 D/E/F/G 更明显）能超过 1 秒：``thumb_meta_ms=1184.9``。
    """
    if not cache or not vid:
        return (False, 0)
    p = thumb_path(cache, vid)
    try:
        st = os.stat(p)
    except OSError:
        return (False, 0)
    ready = st.st_size > 24
    return (ready, int(st.st_mtime) if ready else 0)


def read_thumb_jpeg(cache: Path, vid: str) -> bytes | None:
    """读取预览图（支持加密 VG1 与明文 JPEG）；带内存 LRU。"""
    from vg.privacy import unpack_thumb_bytes

    def mark_request_layer(layer: str, elapsed_ms: float) -> None:
        # 导入时不依赖 Flask。/thumb/<vid> 调用时，这个请求内标记会被
        # vg.web 的 after-request 读走，并写进响应头 X-VG-Cache-Layer。
        try:
            from flask import g

            g._vg_cache_layer = layer
            g._vg_cache_fields = {
                "cache": str(cache),
                "video_id": vid,
                "read_ms": f"{elapsed_ms:.1f}",
            }
        except (ImportError, RuntimeError, AttributeError):
            return

    started = time.perf_counter()
    cached = thumb_cache_get(vid, cache)
    if cached is not None:
        from vg.diagnostics import aggregate

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        aggregate("thumb_l1_hit", elapsed_ms)
        mark_request_layer("L1_server_thumb_memory", elapsed_ms)
        return cached
    p = thumb_path(cache, vid)
    try:
        if not p.exists():
            from vg.diagnostics import aggregate

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            aggregate("thumb_l2_not_found", elapsed_ms)
            mark_request_layer("L3_thumb_missing", elapsed_ms)
            return None
        size = p.stat().st_size
        if size <= 24:
            from vg.diagnostics import emit

            emit(
                "WARN",
                "thumb_cache_invalid",
                force=True,
                reason="file_too_small",
                path=p,
                size=size,
                video_id=vid,
            )
            mark_request_layer(
                "L3_thumb_invalid",
                (time.perf_counter() - started) * 1000.0,
            )
            return None
        _clear_path_attrs_windows(p)
        blob = p.read_bytes()
        raw = unpack_thumb_bytes(blob)
        if raw:
            thumb_cache_put(vid, raw, cache)
            from vg.diagnostics import aggregate

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            aggregate("thumb_l2_hit", elapsed_ms)
            mark_request_layer("L2_disk_thumb", elapsed_ms)
            return raw
        from vg.diagnostics import emit

        emit(
            "WARN",
            "thumb_cache_invalid",
            force=True,
            reason="decrypt_or_jpeg_validation_failed",
            path=p,
            size=len(blob),
            prefix=blob[:4].hex(),
            video_id=vid,
        )
    except OSError as e:
        from vg.diagnostics import error

        error("thumb_read_failed", e, video_id=vid, cache=cache)
    from vg.diagnostics import aggregate

    elapsed_ms = (time.perf_counter() - started) * 1000.0
    aggregate("thumb_cache_miss", elapsed_ms)
    mark_request_layer("L3_thumb_missing", elapsed_ms)
    return None


def has_encrypted_thumb(cache: Path, vid: str) -> bool:
    """服务端校验：优先内存缓存，否则快速文件探测，必要时再解密。"""
    if thumb_cache_get(vid, cache) is not None:
        return True
    if not thumb_file_ready(cache, vid):
        return False
    return read_thumb_jpeg(cache, vid) is not None


def ensure_program_cache_subdir(root: Path) -> Path:
    """程序目录 preview_cache/<盘符_hash>/（默认，不写视频盘）。"""
    VGDATA_DIR.mkdir(parents=True, exist_ok=True)
    from vg.privacy import encrypt_thumbs_enabled

    if encrypt_thumbs_enabled():
        _ensure_vault_key()
    try:
        drive = root.resolve().drive.rstrip(":\\/") or "disk"
    except OSError:
        drive = "disk"
    safe = re.sub(r"[^\w\-]+", "_", drive)[:16] or "disk"
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:8]
    cache = VGDATA_DIR / f"{safe}_{digest}"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def ensure_cache_dir(root: Path) -> Path:
    """按隐私偏好选择缓存位置：程序目录（默认）或视频盘根下的隐藏目录。"""
    from vg.privacy import cache_location, resolve_cache_dir_for_root

    if cache_location() == "program":
        cleanup_legacy_disk_cache(root)
    return resolve_cache_dir_for_root(root)


def cleanup_legacy_disk_cache(root: Path) -> None:
    """删除早期版本留下的旧缓存目录名（仅「程序目录缓存」模式）。

    当前「缓存放视频盘」模式使用 ``THUMB_DIR_NAME``（``.video_gallery_cache``）。
    切回程序目录缓存时保留该目录，避免片库和预览图被清掉。
    """
    if not root:
        return
    from vg.privacy import cache_location

    if cache_location() == "disk":
        return
    for name in LEGACY_DISK_CACHE_NAMES:
        if name == THUMB_DIR_NAME:
            continue
        p = root / name
        try:
            if not p.is_dir():
                continue
        except OSError as exc:
            from vg.diagnostics import error

            error("legacy_cache_stat_failed", exc, path=p)
            continue
        try:
            before_bytes = 0
            before_files = 0
            try:
                for child in p.iterdir():
                    if child.is_file():
                        before_files += 1
                        before_bytes += child.stat().st_size
            except OSError:
                pass
            _clear_path_attrs_windows(p)
            shutil.rmtree(p)
            from vg.diagnostics import emit

            emit(
                "WARN",
                "legacy_cache_deleted",
                force=True,
                path=p,
                reason="cache_location_is_program",
                files=before_files,
                bytes=before_bytes,
                exists_after=p.exists(),
            )
        except OSError as e:
            from vg.diagnostics import error

            error("legacy_cache_delete_failed", e, path=p)


def _normalize_folder_counts(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        try:
            folder = str(key or "").replace("\\", "/").strip("/")
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            out[folder] = count
    return out


def read_index_counts(cache: Path) -> tuple[int | None, dict[str, int] | None]:
    """返回 (file_count, folder_counts)。片库没有计数时两者都是 None。"""
    from vg.catalog_db import read_catalog_counts

    return read_catalog_counts(cache)


def list_thumb_ids(cache: Path | None) -> set[str]:
    """一个缓存目录里 .vgt 的主文件名（一次 readdir，不碰视频盘）。

    用 ``os.scandir`` 而不是 ``Path.glob + is_file``。旧写法对每个条目再 stat，
    两千多个文件的目录一次能到 700ms 以上。Windows 上 scandir 读目录时已经带了文件类型。
    """
    ids: set[str] = set()
    if not cache:
        return ids
    try:
        with os.scandir(cache) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(THUMB_EXT):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        ids.add(name[: -len(THUMB_EXT)])
                except OSError:
                    # 过期条目或权限抖动：仍按文件名计入，避免调用方无谓地重新截帧。
                    ids.add(name[: -len(THUMB_EXT)])
    except OSError as exc:
        from vg.diagnostics import error

        error("thumb_cache_list_failed", exc, cache=cache)
    return ids


def cleanup_thumb_files(
    cache: Path | None,
    keep_ids: set[str],
    *,
    max_bytes: int = 20 * 1024 * 1024 * 1024,
) -> tuple[int, int]:
    """先删不在保留集里的孤儿预览图；超过软配额再从最旧的开始删（以后还能重新截）。"""
    if not cache:
        return 0, 0
    cache = Path(cache)
    removed = 0
    freed = 0
    candidates: list[tuple[float, int, Path, str]] = []
    try:
        paths = list(cache.glob(f"*{THUMB_EXT}"))
    except OSError as exc:
        from vg.diagnostics import error

        error("thumb_cache_list_failed", exc, cache=cache)
        return 0, 0
    for path in paths:
        try:
            stat = path.stat()
            vid = path.stem
            if vid not in keep_ids:
                path.unlink(missing_ok=True)
                thumb_cache_invalidate(vid, cache)
                removed += 1
                freed += stat.st_size
            else:
                candidates.append((stat.st_mtime, stat.st_size, path, vid))
        except OSError as exc:
            from vg.diagnostics import error

            error("thumb_cache_cleanup_failed", exc, path=path)
    total = sum(row[1] for row in candidates)
    before_total = total + freed
    orphan_removed = removed
    quota_removed = 0
    if total > max_bytes:
        # 软配额只删最旧的；这些文件以后还能重新生成。
        for _mtime, size, path, vid in sorted(candidates):
            if total <= max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
                thumb_cache_invalidate(vid, cache)
                total -= size
                removed += 1
                quota_removed += 1
                freed += size
            except OSError as exc:
                from vg.diagnostics import error

                error("thumb_cache_quota_failed", exc, path=path)
    from vg.diagnostics import emit

    if removed:
        emit(
            "INFO",
            "thumb_cache_cleanup",
            force=True,
            cache=cache,
            files_before=len(paths),
            keep_ids=len(keep_ids),
            orphan_removed=orphan_removed,
            quota_removed=quota_removed,
            removed=removed,
            bytes_before=before_total,
            bytes_freed=freed,
            bytes_after=max(0, before_total - freed),
            quota=max_bytes,
        )
    return removed, freed


def save_index(
    cache: Path,
    root: Path,
    videos: list[dict],
    *,
    file_count: int | None = None,
    folder_counts: dict[str, int] | None = None,
) -> bool:
    """把一个根的片库写入 SQLite（不再整份重写 JSON）。"""
    from vg.catalog_db import save_catalog

    from vg.diagnostics import timed_lock

    with timed_lock(_index_lock(cache), "cache_index_write", cache=cache):
        try:
            cache.mkdir(parents=True, exist_ok=True)
            ok = save_catalog(
                cache,
                root,
                videos,
                file_count=file_count,
                folder_counts=folder_counts,
            )
            if not ok:
                from vg.diagnostics import error

                error("catalog_save_returned_false", cache=cache, root=root)
            return ok
        except (OSError, ValueError) as e:
            from vg.diagnostics import error

            error("catalog_save_failed", e, cache=cache, root=root)
            return False


# 按根记住 cache_dir：同一页的视频多半共用一个根，避免每条都 is_dir / ensure_cache_dir。
_cache_dir_by_root: dict[str, Path | None] = {}
_cache_dir_by_root_lock = threading.Lock()


def _resolve_cache_dir_for_item(v: dict) -> Path | None:
    """按根备忘解析 cache_dir（每个根只做一次 is_dir）。"""
    raw = (v.get("_lib_cache") or "").strip()
    if raw:
        p = Path(raw)
        try:
            if p.is_dir():
                return p
        except OSError:
            pass
    root = (v.get("_lib_root") or v.get("root") or "").strip()
    if root:
        with _cache_dir_by_root_lock:
            cached = _cache_dir_by_root.get(root)
            if cached is not None:
                return cached
        try:
            d = ensure_cache_dir(Path(root))
            with _cache_dir_by_root_lock:
                _cache_dir_by_root[root] = d
            return d
        except OSError:
            pass
    cache = STATE.get("cache_dir")
    return Path(cache) if cache else None


# 负缓存：确认没有预览图的视频，后续调用跳过文件系统 stat。
# lib_gen 一变就清空（扫描可能刚生成了新图）。
_thumb_neg_cache: dict[str, bool] = {}
_thumb_neg_cache_gen: int = -1
_thumb_neg_cache_lock = threading.Lock()
_THUMB_NEG_CACHE_MAX = 8192


def thumb_neg_cache_clear(vid: str | None = None, cache: Path | None = None) -> None:
    """丢掉 has_thumb 的否定答案，让新写入的 .vgt 立刻可见。"""
    with _thumb_neg_cache_lock:
        if vid and cache:
            _thumb_neg_cache.pop(_thumb_cache_key(vid, cache), None)
        elif vid:
            # The same source id can exist in multiple disk catalogs. Clear
            # every disk-specific miss for this id after regenerating a thumb.
            suffix = f"|{vid}"
            for key in list(_thumb_neg_cache):
                if key == vid or key.endswith(suffix):
                    _thumb_neg_cache.pop(key, None)
        else:
            _thumb_neg_cache.clear()


def attach_thumb_meta(v: dict) -> dict:
    """给列表项补 has_thumb / thumb_v（只看文件是否存在，避免列表接口解密过慢）。"""
    from vg.roots import thumb_id_for_item
    from vg.diagnostics import aggregate

    vid = thumb_id_for_item(v) or (v.get("id") or "")
    # 热列表相信扫描/索引里的标记。每次切频道都对每张卡片重新 stat，
    # 大片库扫完后浏览会卡。
    if v.get("has_thumb") and vid:
        if not v.get("thumb_id"):
            v["thumb_id"] = vid
        if not v.get("thumb_v"):
            v["thumb_v"] = 1
        aggregate("attach_thumb_meta_fast_path", 0.0)
        return v
    if v.get("has_thumb") is False:
        v["thumb_id"] = vid
        v["thumb_v"] = 0
        aggregate("attach_thumb_meta_neg_cache", 0.0)
        return v

    cache = _resolve_cache_dir_for_item(v) or STATE.get("cache_dir")
    # 优先用盖好的所属根，这样 SQL 列表行仍能找到 .vgt，不必退回当前活动盘缓存。
    if cache is None:
        root = (v.get("root") or v.get("_lib_root") or "").strip()
        if root:
            try:
                from vg.privacy import resolve_cache_dir_for_root

                cache = resolve_cache_dir_for_root(Path(root))
            except OSError:
                cache = None

    # 负缓存必须按缓存目录隔离。同一 id 可在多盘并存，盘 A 的缺图不能
    # 把盘 B 里存在的同名 id 误判成缺图。
    neg_key = _thumb_cache_key(vid, cache) if cache else vid
    # 这一代已经确认没有预览图，就完全跳过文件系统检查。
    global _thumb_neg_cache_gen
    cur_gen = int(STATE.get("lib_gen") or 0)
    if cur_gen != _thumb_neg_cache_gen:
        with _thumb_neg_cache_lock:
            _thumb_neg_cache.clear()
            _thumb_neg_cache_gen = cur_gen
    if vid:
        with _thumb_neg_cache_lock:
            if _thumb_neg_cache.get(neg_key):
                v["has_thumb"] = False
                v["thumb_v"] = 0
                aggregate("attach_thumb_meta_neg_cache", 0.0)
                return v

    # 内存 LRU 命中时，在任何磁盘 stat 之前就返回。
    if cache and vid and thumb_cache_get(vid, cache) is not None:
        v["has_thumb"] = True
        v["thumb_v"] = thumb_version(cache, vid) or 1
        v["thumb_id"] = vid
        aggregate("attach_thumb_meta_mem_hit", 0.0)
        return v
    # 一次 os.stat 同时得到「就绪」和「版本」，不必分别调用
    # thumb_file_ready 和 thumb_version（每部两次 stat）。
    ready, ver = thumb_stat(cache, vid) if (cache and vid) else (False, 0)
    if ready:
        v["has_thumb"] = True
        v["thumb_v"] = ver or 1
        v["thumb_id"] = vid
        aggregate("attach_thumb_meta_disk_hit", 0.0)
        return v
    # 记下否定结果，下次查这部就是 O(1)。
    if vid:
        with _thumb_neg_cache_lock:
            _thumb_neg_cache[neg_key] = True
            while len(_thumb_neg_cache) > _THUMB_NEG_CACHE_MAX:
                _thumb_neg_cache.pop(next(iter(_thumb_neg_cache)), None)
    v["has_thumb"] = False
    v["thumb_v"] = 0
    aggregate("attach_thumb_meta_disk_miss", 0.0)
    return v
