# -*- coding: utf-8 -*-
"""统一筛选面 + 目录树的磁盘缓存。

片库没变时，用磁盘格式避免每次重启都冷跑 ``tree_build``。
以前每次重启都重算 ``STATE["facets"]`` 和每个 ``tree_for_scope(lib)``；
2785 片 / 4 盘实测 ``tree_build=199.8ms``（其中树 ``tree_ms=173ms``，其余是筛选面计数）。
命中本缓存后，成本降到几次 ``json.load`` 的毫秒级。

统一文件写在稳定的应用缓存目录（``preview_cache/unified/``），
而不是当前选中盘的片库目录下：

    facets_cache.json        统一 ``STATE["facets"]``
    tree_cache_<lib>.json    某一作用域（lib="" → ``tree_cache_all.json``）

写入都是原子的（先写 ``.tmp`` 再 rename），进程被杀也不会留下半截 JSON
害下次校验失败。

校验签名（任一不符就丢弃缓存并重算）：

* ``schema``       : int，本文件 JSON 布局变更时递增
* ``count``        : 作用域内 videos 条数
* ``genres_ver``   : vg.genres.GENRES_VERSION
* ``taxonomy_ver`` : vg.taxonomy.TAXONOMY_VERSION
* ``catalogs``     : 各已有片库挂载的 ``{root_str: structure_mtime}``。
                     用的是 sqlite meta 里的成员世代，不是 DB 文件 mtime——
                     probe UPSERT 会改文件 mtime，但不能因此丢掉仍有效的目录树。
                     没有片库的挂载会省略（空 ``D:\\`` 不能冒充键 ``D:``）。

每次读/写/失效都会打结构化 PERF 行，缓存层回退可在启动日志里直接看见。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

from vg.config import VGDATA_DIR
from vg.genres import GENRES_VERSION
from vg.taxonomy import TAXONOMY_VERSION

# JSON 外壳或筛选面/目录树载荷不兼容时递增（例如必填字段改名）。
# 旧 schema 的缓存会被忽略，下次预热写入时覆盖。
_CACHE_SCHEMA = 1

_FACETS_FILENAME = "facets_cache.json"
_TREE_FILENAME_PREFIX = "tree_cache_"
_UNIFIED_CACHE_DIRNAME = "unified"

# 写只发生在单线程改 STATE 的路径（apply_catalog_to_state /
# publish_unified_library / catalog_save），读发生在 STATE["videos"]
# 发布之后的 web 线程。仍加一把粗锁，避免两次并发的首次写入互相踩。
import threading

_facets_write_lock = threading.Lock()
_tree_write_locks: dict[str, threading.Lock] = {}
_tree_write_locks_guard = threading.Lock()


def _tree_lock(lib_key: str) -> threading.Lock:
    with _tree_write_locks_guard:
        lock = _tree_write_locks.get(lib_key)
        if lock is None:
            lock = threading.Lock()
            _tree_write_locks[lib_key] = lock
        return lock


# ---------------------------------------------------------------------------
# Validation signature
# ---------------------------------------------------------------------------

def _signature_root_key(root: str | Path | None) -> str:
    """稳定的片库键。

    ``str(path).rstrip("\\\\/")`` 会把盘符根 ``D:\\`` 收成 ``D:``，
    和 ``D:\\`` 以及该盘下真正的片库不是同一个字典键。只对裸盘符保留
    结尾斜杠，让 ``D:`` 和 ``D:\\`` 算同一次挂载。
    """
    s = str(root or "").strip().replace("/", "\\")
    if not s:
        return ""
    if len(s) == 2 and s[1] == ":":
        return s + "\\"
    s = s.rstrip("\\")
    if len(s) == 2 and s[1] == ":":
        return s + "\\"
    return s


def _collect_catalog_signatures(
    roots: Iterable[str | Path],
) -> dict[str, float]:
    """返回已有片库的挂载 ``{root_str: catalog_mtime}``。

    没有 ``catalog.sqlite``（mtime 0）的挂载不改变目录树。以前记进去会让键集合
    来回跳：空盘符根在 ``mounted_roots`` 里时，``D:\\`` 被存成 ``D:``，
    下次启动没有它就以 ``catalog_roots_diverge`` 未命中。
    """
    from vg.catalog_db import catalog_structure_mtime
    from vg.cache import ensure_cache_dir

    sig: dict[str, float] = {}
    for r in roots:
        r_s = _signature_root_key(r)
        if not r_s:
            continue
        try:
            cache_dir = ensure_cache_dir(Path(r_s))
        except Exception:
            cache_dir = None
        mtime = float(catalog_structure_mtime(cache_dir)) if cache_dir else 0.0
        if mtime <= 0.0:
            continue
        sig[r_s] = mtime
    return sig


def _catalogs_for_compare(cats: dict | None) -> dict[str, float]:
    """丢掉空片库，并把 ``D:`` / ``D:\\`` 折成同一个键。"""
    out: dict[str, float] = {}
    for key, mtime in (cats or {}).items():
        canon = _signature_root_key(key)
        if not canon:
            continue
        try:
            mt = float(mtime)
        except (TypeError, ValueError):
            mt = 0.0
        if mt <= 0.0:
            continue
        out[canon] = mt
    return out


def _mounted_roots_for_signature() -> list[str]:
    """参与片库签名的根列表。

    始终用 ``get_mounted_roots`` 去重后的挂载。原始 ``STATE["mounted_roots"]``
    里可能同时有片库路径和裸 ``D:\\``，rstrip 会把它变成第二个键。
    """
    try:
        from vg.roots import get_mounted_roots

        return [str(r) for r in get_mounted_roots() if r]
    except Exception:
        return []


def _current_signature(videos_count: int) -> dict[str, Any]:
    return {
        "schema": _CACHE_SCHEMA,
        "count": int(videos_count),
        "genres_ver": int(GENRES_VERSION),
        "taxonomy_ver": int(TAXONOMY_VERSION),
        "catalogs": _collect_catalog_signatures(_mounted_roots_for_signature()),
    }


def _signatures_equal(a: dict, b: dict) -> tuple[bool, str]:
    """比较两份签名；返回 (是否相等, 不一致原因)。不符就应丢弃缓存重算。"""
    for field in ("schema", "count", "genres_ver", "taxonomy_ver"):
        if a.get(field) != b.get(field):
            return False, f"field={field} want={a.get(field)} got={b.get(field)}"
    a_cats = _catalogs_for_compare(a.get("catalogs") or {})
    b_cats = _catalogs_for_compare(b.get("catalogs") or {})
    if set(a_cats.keys()) != set(b_cats.keys()):
        missing = set(a_cats) ^ set(b_cats)
        return False, f"catalog_roots_diverge sample={sorted(missing)[:4]}"
    for root_s, mtime in a_cats.items():
        if float(mtime) != float(b_cats.get(root_s, -1)):
            return False, f"catalog_mtime_mismatch root={root_s} want={mtime} got={b_cats.get(root_s)}"
    return True, ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _primary_cache_dir() -> Path | None:
    """统一片库用的稳定缓存目录。

    ``tree_cache_all.json`` 和筛选面描述所有已挂载根，不能跟着
    ``STATE["cache_dir"]`` 从 D: 换到 C:。各盘自己的片库和预览图
    仍在原来的 ``preview_cache/<root_hash>/``。
    """
    try:
        path = VGDATA_DIR / _UNIFIED_CACHE_DIRNAME
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        return None


def _atomic_write_json(path: Path, data: Any) -> int:
    """把 ``data`` 原子写成 JSON，返回最终字节数。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_s = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_s)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        size = tmp_path.stat().st_size
        os.replace(tmp_path, path)
        return size
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _safe_read_json(path: Path) -> Any:
    """读 JSON。损坏或解码失败时删掉坏文件并返回 ``None``。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        from vg.diagnostics import error

        error("catalog_cache_json_decode_failed", exc, path=str(path))
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


# ---------------------------------------------------------------------------
# Facets cache
# ---------------------------------------------------------------------------

def _facets_cache_path(cache_dir: Path) -> Path:
    return Path(cache_dir) / _FACETS_FILENAME


def load_facets_disk_cache(
    expected_videos_count: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """尝试从磁盘读回 ``STATE["facets"]``。

    返回 ``(facets 或 None, 日志字段)``。日志里始终有 ``event``，以及命中或未命中的原因。
    签名不符、缺字段或文件损坏都会删掉缓存，相当于失效。
    """
    t0 = time.perf_counter()
    stats: dict[str, Any] = {
        "event": "facets_disk_cache_load",
        "expected_count": int(expected_videos_count),
        "cache_scope": "unified",
    }
    cache_dir = _primary_cache_dir()
    if cache_dir is None:
        stats["miss_reason"] = "no_primary_cache_dir"
        return None, stats
    path = _facets_cache_path(cache_dir)
    stats["cache_path"] = str(path)
    raw = _safe_read_json(path)
    if not isinstance(raw, dict):
        stats["miss_reason"] = "missing_or_corrupt"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        return None, stats
    saved_sig = raw.get("signature")
    if not isinstance(saved_sig, dict):
        stats["miss_reason"] = "signature_missing"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    expected_sig = _current_signature(expected_videos_count)
    equal, why = _signatures_equal(expected_sig, saved_sig)
    if not equal:
        stats["miss_reason"] = "signature_mismatch"
        stats["mismatch"] = why
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    facets = raw.get("facets")
    if not isinstance(facets, dict):
        stats["miss_reason"] = "facets_field_missing"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    stats["hit"] = True
    try:
        stats["cache_bytes"] = int(path.stat().st_size)
    except OSError:
        stats["cache_bytes"] = 0
    stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
    return facets, stats


def save_facets_disk_cache(
    facets: dict[str, Any],
    videos_count: int,
    *,
    only_if_missing: bool = False,
) -> dict[str, Any]:
    """把筛选面和校验签名一起写入。

    ``only_if_missing=True``：已有一份仍有效的文件就跳过。读未命中后预热用，
    避免每次请求目录树都重写。
    """
    t0 = time.perf_counter()
    stats: dict[str, Any] = {
        "event": "facets_disk_cache_save",
        "count": int(videos_count),
        "cache_scope": "unified",
    }
    cache_dir = _primary_cache_dir()
    if cache_dir is None:
        stats["skip_reason"] = "no_primary_cache_dir"
        return stats
    path = _facets_cache_path(cache_dir)
    stats["cache_path"] = str(path)

    if only_if_missing:
        try:
            existing = _safe_read_json(path)
            if isinstance(existing, dict):
                expected = _current_signature(videos_count)
                equal, _why = _signatures_equal(expected, existing.get("signature") or {})
                if equal:
                    stats["skip_reason"] = "already_valid"
                    stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
                    return stats
        except Exception:
            pass

    signature = _current_signature(videos_count)
    payload = {
        "signature": signature,
        "generated_at_ms": int(time.time() * 1000),
        "facets": facets,
    }
    with _facets_write_lock:
        try:
            size = _atomic_write_json(path, payload)
        except (OSError, ValueError) as exc:
            from vg.diagnostics import error

            error("facets_disk_cache_write_failed", exc, path=str(path))
            stats["skip_reason"] = "write_error"
            stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
            return stats
    stats["bytes_written"] = size
    stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
    return stats


# ---------------------------------------------------------------------------
# Tree cache (per scope = lib)
# ---------------------------------------------------------------------------

def _lib_filename_suffix(lib: str) -> str:
    lib = (lib or "").strip().rstrip("\\/")
    if not lib:
        return "all"
    # Windows 路径（``F:\``）大小写不敏感，哈希前先规范化。
    # 十六进制只留 12 位（48 bit），一台机器上几个根不会撞。
    digest = hashlib.sha1(lib.casefold().encode("utf-8")).hexdigest()[:12]
    # 文件名前面留一小段可读前缀，不用只盯着哈希才能认出是哪一盘。
    safe_chars = [c for c in lib if c.isalnum() or c in ("-", "_")]
    prefix = "".join(safe_chars)[:16] or "lib"
    return f"{prefix}-{digest}"


def _tree_cache_path(cache_dir: Path, lib: str) -> Path:
    return Path(cache_dir) / f"{_TREE_FILENAME_PREFIX}{_lib_filename_suffix(lib)}.json"


def load_tree_disk_cache(
    lib: str,
    expected_videos_count: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """读取作用域 ``lib`` 上预先算好的文件夹树。签名不符则删除缓存。"""
    t0 = time.perf_counter()
    stats: dict[str, Any] = {
        "event": "tree_disk_cache_load",
        "lib": lib or "all",
        "expected_count": int(expected_videos_count),
        "cache_scope": "unified",
    }
    cache_dir = _primary_cache_dir()
    if cache_dir is None:
        stats["miss_reason"] = "no_primary_cache_dir"
        return None, stats
    path = _tree_cache_path(cache_dir, lib)
    stats["cache_path"] = str(path)
    raw = _safe_read_json(path)
    if not isinstance(raw, dict):
        stats["miss_reason"] = "missing_or_corrupt"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        return None, stats
    saved_sig = raw.get("signature")
    if not isinstance(saved_sig, dict):
        stats["miss_reason"] = "signature_missing"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    expected_sig = _current_signature(expected_videos_count)
    equal, why = _signatures_equal(expected_sig, saved_sig)
    if not equal:
        stats["miss_reason"] = "signature_mismatch"
        stats["mismatch"] = why
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    tree = raw.get("tree")
    if not isinstance(tree, dict):
        stats["miss_reason"] = "tree_field_missing"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    # 树顶层 ``count`` 必须正好等于该作用域的视频数。
    # 缓存若来自另一次视图（例如重扫前某个 lib 还没这些片），计数会分叉，
    # 即便整库签名仍对得上（签名里的 count 是全库总数）。
    tree_count = int(tree.get("count") or -1)
    if expected_videos_count and tree_count != int(expected_videos_count):
        stats["miss_reason"] = f"tree_count_mismatch want={expected_videos_count} got={tree_count}"
        stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None, stats
    stats["hit"] = True
    try:
        stats["cache_bytes"] = int(path.stat().st_size)
    except OSError:
        stats["cache_bytes"] = 0
    stats["read_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
    return tree, stats


def save_tree_disk_cache(
    lib: str,
    tree: dict[str, Any],
    expected_videos_count: int,
    *,
    only_if_missing: bool = False,
) -> dict[str, Any]:
    """用与筛选面相同的片库签名落盘这棵目录树。``only_if_missing`` 时有效文件不重写。"""
    t0 = time.perf_counter()
    stats: dict[str, Any] = {
        "event": "tree_disk_cache_save",
        "lib": lib or "all",
        "count": int(expected_videos_count),
        "cache_scope": "unified",
    }
    cache_dir = _primary_cache_dir()
    if cache_dir is None:
        stats["skip_reason"] = "no_primary_cache_dir"
        return stats
    path = _tree_cache_path(cache_dir, lib)
    stats["cache_path"] = str(path)

    if only_if_missing:
        try:
            existing = _safe_read_json(path)
            if isinstance(existing, dict):
                expected = _current_signature(expected_videos_count)
                equal, _why = _signatures_equal(expected, existing.get("signature") or {})
                equal_count = int(expected_videos_count) == int(
                    (existing.get("tree") or {}).get("count") or -1
                )
                if equal and equal_count:
                    stats["skip_reason"] = "already_valid"
                    stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
                    return stats
        except Exception:
            pass

    signature = _current_signature(expected_videos_count)
    payload = {
        "signature": signature,
        "generated_at_ms": int(time.time() * 1000),
        "tree": tree,
    }
    with _tree_lock(lib or ""):
        try:
            size = _atomic_write_json(path, payload)
        except (OSError, ValueError) as exc:
            from vg.diagnostics import error

            error("tree_disk_cache_write_failed", exc, path=str(path))
            stats["skip_reason"] = "write_error"
            stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
            return stats
    stats["bytes_written"] = size
    stats["elapsed_ms"] = f"{(time.perf_counter() - t0) * 1000.0:.1f}"
    return stats


# ---------------------------------------------------------------------------
# Logging helpers (thin wrappers so the caller can emit one unified line)
# ---------------------------------------------------------------------------

def emit_load_log(level: str, event: str, *, force: bool = True, **fields) -> None:
    from vg.diagnostics import emit as _emit

    _emit(level, event, force=force, **fields)


def emit_save_log(level: str, event: str, *, force: bool = True, **fields) -> None:
    from vg.diagnostics import emit as _emit

    _emit(level, event, force=force, **fields)
