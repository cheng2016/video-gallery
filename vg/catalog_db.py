# -*- coding: utf-8 -*-
"""每个缓存目录一份 SQLite 片库：视频列表 + 探测字段，行级 UPSERT。"""
from __future__ import annotations

import heapq
import json
import os
import sqlite3
import threading
import time
from contextlib import ExitStack, closing
from datetime import datetime
from itertools import islice
from pathlib import Path

from vg.config import VGDATA_DIR
from vg.duplicates import duplicate_name_key
from vg.schema import (
    INDEX_SCHEMA_VERSION,
    PROBE_RESULT_FIELDS,
    THUMB_RESULT_FIELDS,
    media_item_signature,
    media_source_unchanged,
    serialize_video_item,
)
from vg.util import _clear_path_attrs_windows, log

CATALOG_DB_NAME = "catalog.sqlite"
# 文件夹校验 TTL 标记放在 ``catalog.sqlite`` 外面。改 sqlite meta 会动 DB 文件
# mtime；目录树缓存现在按 ``structure_mtime``（仅成员变更写入）键控，
# 这样 probe UPSERT 不会把仍有效的目录树打掉。标记本身也不进 sqlite。
CATALOG_VALIDATION_MARKER_NAME = "catalog_validation.marker"
STRUCTURE_MTIME_META_KEY = "structure_mtime"
# 搜索文本与内存查询共用拼音/演员感知构建器。抬高 DB schema，让旧行重建一次，
# 而不是把更窄的老 SQL 搜索串当 ``_q`` 恢复回来。
CATALOG_DB_SCHEMA = 3


def _like_contains_pattern(value: object) -> str:
    """Build a SQLite LIKE pattern for a literal substring.

    User search text can contain ``%``/``_``/``\\``.  Without escaping those
    characters SQLite treats them as wildcards, making SQL-backed paging
    return rows that the in-memory search path would reject.
    """
    text = str(value or "").casefold()
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"

_db_locks_guard = threading.Lock()
_db_locks: dict[str, threading.RLock] = {}
_schema_ready: set[str] = set()
_schema_ready_lock = threading.Lock()
# (cache_key, category, search) -> (catalog_mtime, rows)。
# 避免每次 offset=0 的 /api/videos 都重读上千行筛选面
# （压测曾出现 api_videos_sql_facet_rows_load_slow 在锁竞争下 0.5–4s）。
_facet_rows_memo: dict[tuple[str, str, str], tuple[float, list[dict]]] = {}
_facet_rows_memo_lock = threading.Lock()
_FACET_ROWS_MEMO_MAX = 32


def catalog_db_path(cache: Path | None) -> Path | None:
    if not cache:
        return None
    return Path(cache) / CATALOG_DB_NAME


def _catalog_validation_marker_path(cache: Path | None) -> Path | None:
    if not cache:
        return None
    return Path(cache) / CATALOG_VALIDATION_MARKER_NAME


def _lock_for(cache: Path) -> threading.RLock:
    try:
        key = str(Path(cache).resolve()).casefold()
    except OSError:
        key = str(cache).casefold()
    with _db_locks_guard:
        lock = _db_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _db_locks[key] = lock
        return lock


def _db_guard(cache: Path, operation: str = "catalog_db"):
    from vg.diagnostics import timed_lock

    return timed_lock(_lock_for(cache), operation, cache=cache)


def _schema_repair_reason(conn: sqlite3.Connection) -> str:
    """Return why a catalog needs bootstrap, or an empty string when ready.

    ``_schema_ready`` is only an in-process hint.  The database can be removed
    or replaced while the app is running (cache cleanup, another process, or a
    failed previous write), so trusting that hint alone can leave a fresh
    zero-byte database without ``meta``/``videos`` tables.
    """
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing_tables = {"meta", "videos"} - tables
        if missing_tables:
            return "missing_tables:" + ",".join(sorted(missing_tables))
        required_columns = {
            "id", "rel", "file_sig", "name_key", "size", "data", "updated_at",
            "root", "category", "folder", "ext", "mtime", "duration", "kind",
            "name", "search_text", "genres_text", "themes_text", "backgrounds_text",
        }
        columns = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(videos)").fetchall()
        }
        missing_columns = required_columns - columns
        if missing_columns:
            return "missing_columns:" + ",".join(sorted(missing_columns))
        schema_row = conn.execute(
            "SELECT 1 FROM meta WHERE key='catalog_schema' LIMIT 1"
        ).fetchone()
        if schema_row is None:
            return "missing_catalog_schema"
    except sqlite3.Error as exc:
        return f"schema_check_failed:{type(exc).__name__}"
    return ""


def _norm_rel(rel: str | None) -> str:
    return (rel or "").replace("\\", "/").strip("/")


def _name_key_for(item: dict) -> str:
    return duplicate_name_key(item)


def _size_of(item: dict) -> int:
    try:
        return int(item.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def _query_columns(item: dict, root_s: str = "") -> tuple:
    folder = _norm_rel(item.get("folder"))
    category = folder.split("/", 1)[0] if folder else ""
    try:
        mtime = float(item.get("mtime") or 0)
    except (TypeError, ValueError):
        mtime = 0.0
    try:
        duration = float(item.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    name = str(item.get("name") or Path(item.get("filename") or "").stem or "")
    # 索引里的搜索文本必须和 Python 搜索缓存逐字节一致。
    # 冷启动才能直接恢复 ``_q``，不用对每部再做一遍拼音/演员抽取。
    try:
        from vg.search import build_search_text

        search_text = build_search_text(item)
    except Exception:
        # 可选的搜索依赖缺失时，片库仍要能落盘；退回旧的拼接串。
        search_parts = [
            name,
            str(item.get("filename") or ""),
            str(item.get("rel") or ""),
            " ".join(str(x) for x in (item.get("genres") or [])),
            " ".join(str(x) for x in (item.get("themes") or [])),
            " ".join(str(x) for x in (item.get("backgrounds") or [])),
            " ".join(str(x) for x in (item.get("actors") or [])),
        ]
        search_text = " ".join(search_parts).casefold()
    def tokens(values) -> str:
        return "|" + "|".join(str(x).strip() for x in (values or []) if str(x).strip()) + "|"

    return (
        root_s or str(item.get("_lib_root") or item.get("root") or ""),
        category,
        folder,
        str(item.get("ext") or "").lower(),
        mtime,
        duration,
        str(item.get("kind") or ""),
        name,
        search_text,
        tokens(item.get("genres")),
        tokens(item.get("themes")),
        tokens(item.get("backgrounds")),
    )


def catalog_mtime(cache: Path | None) -> float:
    path = catalog_db_path(cache)
    if not path:
        return 0.0
    try:
        return path.stat().st_mtime if path.is_file() else 0.0
    except OSError:
        return 0.0


def catalog_structure_mtime(cache: Path | None) -> float:
    """目录树/筛选面磁盘缓存用的成员世代。

    全量 ``save_catalog``（扫描增删替换）才会推进它。探测 UPSERT 只改 JSON，
    不能改这个值——否则 ffprobe 还在跑时热启动会把目录树当成过期，重新分类几千行。
    """
    if not catalog_exists(cache):
        return 0.0
    with _db_guard(cache, "catalog_structure_mtime"):
        try:
            conn = _connect(cache)
            try:
                raw = _meta_get(conn, STRUCTURE_MTIME_META_KEY)
                if raw:
                    try:
                        value = float(raw)
                    except (TypeError, ValueError):
                        value = 0.0
                    if value > 0.0:
                        return value
                file_mt = catalog_mtime(cache)
                if file_mt > 0.0:
                    _meta_set(conn, STRUCTURE_MTIME_META_KEY, f"{file_mt:.9f}")
                return file_mt
            finally:
                conn.close()
        except sqlite3.Error:
            return catalog_mtime(cache)


def catalog_exists(cache: Path | None) -> bool:
    path = catalog_db_path(cache)
    try:
        return bool(path and path.is_file() and path.stat().st_size > 0)
    except OSError as exc:
        from vg.diagnostics import error

        error("catalog_stat_failed", exc, cache=cache, path=path)
        return False


def _connect(cache: Path) -> sqlite3.Connection:
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    path = catalog_db_path(cache)
    assert path is not None
    try:
        cache_key = str(path.resolve()).casefold()
    except OSError:
        cache_key = str(path).casefold()
    with _schema_ready_lock:
        first_open = cache_key not in _schema_ready
    if first_open:
        _clear_path_attrs_windows(path)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if first_open:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
    else:
        conn.execute("PRAGMA temp_store=MEMORY")
    repair_reason = "" if first_open else _schema_repair_reason(conn)
    if first_open or repair_reason:
        if not first_open:
            from vg.diagnostics import emit

            emit(
                "WARN",
                "sqlite_schema_repair",
                force=True,
                cache=cache,
                reason=repair_reason,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        _ensure_schema(conn)
        with _schema_ready_lock:
            _schema_ready.add(cache_key)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS videos (
            id TEXT PRIMARY KEY,
            rel TEXT NOT NULL COLLATE NOCASE,
            file_sig TEXT,
            name_key TEXT,
            size INTEGER,
            root TEXT,
            category TEXT,
            folder TEXT,
            ext TEXT,
            mtime REAL,
            duration REAL,
            kind TEXT,
            name TEXT,
            search_text TEXT,
            genres_text TEXT,
            themes_text TEXT,
            backgrounds_text TEXT,
            data TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_videos_rel ON videos(rel COLLATE NOCASE)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_sig ON videos(file_sig)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_name_size ON videos(name_key, size)"
    )
    existing = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(videos)").fetchall()
    }
    for name, sql_type in (
        ("root", "TEXT"),
        ("category", "TEXT"),
        ("folder", "TEXT"),
        ("ext", "TEXT"),
        ("mtime", "REAL"),
        ("duration", "REAL"),
        ("kind", "TEXT"),
        ("name", "TEXT"),
        ("search_text", "TEXT"),
        ("genres_text", "TEXT"),
        ("themes_text", "TEXT"),
        ("backgrounds_text", "TEXT"),
    ):
        if name not in existing:
            conn.execute(f"ALTER TABLE videos ADD COLUMN {name} {sql_type}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_mtime ON videos(mtime DESC, id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_scope_mtime "
        "ON videos(category, folder, mtime DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_category_mtime "
        "ON videos(category, mtime DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_category_size "
        "ON videos(category, size DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_category_duration "
        "ON videos(category, duration DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_videos_scope_name "
        "ON videos(category, folder, name COLLATE NOCASE)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_videos_ext ON videos(ext)")
    row = conn.execute(
        "SELECT value FROM meta WHERE key='catalog_schema'"
    ).fetchone()
    old_schema = int(row["value"]) if row and str(row["value"]).isdigit() else 0
    if old_schema < CATALOG_DB_SCHEMA:
        migration_started = time.perf_counter()
        root_row = conn.execute(
            "SELECT value FROM meta WHERE key='root'"
        ).fetchone()
        root_s = str(root_row["value"]) if root_row else ""
        rows = conn.execute("SELECT id, data FROM videos").fetchall()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for video_row in rows:
                item = _decode_row(video_row)
                if not item:
                    continue
                conn.execute(
                    """
                    UPDATE videos
                    SET root=?, category=?, folder=?, ext=?, mtime=?, duration=?,
                        kind=?, name=?, search_text=?, genres_text=?, themes_text=?,
                        backgrounds_text=?
                    WHERE id=?
                    """,
                    (*_query_columns(item, root_s), video_row["id"]),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        from vg.diagnostics import emit

        emit(
            "INFO",
            "catalog_schema_migrated",
            force=True,
            old_schema=old_schema,
            new_schema=CATALOG_DB_SCHEMA,
            rows=len(rows),
            elapsed_ms=f"{(time.perf_counter() - migration_started) * 1000.0:.1f}",
        )
    if not row or old_schema < CATALOG_DB_SCHEMA:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('catalog_schema', ?)",
            (str(CATALOG_DB_SCHEMA),),
        )
    _backfill_taxonomy(conn)


def _backfill_taxonomy(conn: sqlite3.Connection) -> None:
    """主题/背景规则升级后重分类旧行。筛选走 SQL 列，只在内存里重算不够。"""
    from vg.taxonomy import TAXONOMY_VERSION, ensure_video_taxonomy

    if _meta_get(conn, "taxonomy_ver") == str(TAXONOMY_VERSION):
        return
    root_s = _meta_get(conn, "root") or ""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for video_row in conn.execute("SELECT id, data FROM videos").fetchall():
            item = _decode_row(video_row)
            if not item or item.get("taxonomy_ver") == TAXONOMY_VERSION:
                continue
            ensure_video_taxonomy(item)
            columns = _query_columns(item, root_s)
            conn.execute(
                "UPDATE videos SET data=?, search_text=?, themes_text=?, backgrounds_text=? WHERE id=?",
                (
                    json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                    columns[8],
                    columns[10],
                    columns[11],
                    video_row["id"],
                ),
            )
        _meta_set(conn, "taxonomy_ver", str(TAXONOMY_VERSION))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _meta_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        (key, value),
    )


def _decode_row(row: sqlite3.Row) -> dict | None:
    try:
        data = json.loads(row["data"])
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def read_catalog_counts(cache: Path) -> tuple[int | None, dict[str, int] | None]:
    """Return (file_count, folder_counts). Both None when catalog has no counts."""
    if not catalog_exists(cache):
        return None, None
    with _db_guard(cache, "catalog_read_counts"):
        try:
            conn = _connect(cache)
            try:
                if _meta_get(conn, "folder_counts") is None:
                    return None, None
                folders_raw = _meta_get(conn, "folder_counts", "{}") or "{}"
                try:
                    folders = json.loads(folders_raw)
                except json.JSONDecodeError:
                    folders = {}
                if not isinstance(folders, dict):
                    folders = {}
                out: dict[str, int] = {}
                for key, value in folders.items():
                    try:
                        folder = str(key or "").replace("\\", "/").strip("/")
                        count = int(value)
                    except (TypeError, ValueError):
                        continue
                    if count > 0:
                        out[folder] = count
                try:
                    file_count = int(_meta_get(conn, "file_count", "0") or 0)
                except (TypeError, ValueError):
                    file_count = sum(out.values())
                return file_count, out
            finally:
                conn.close()
        except sqlite3.Error as e:
            log(f"[目录库] 读取计数失败 {cache}: {e}")
            return None, None


def read_catalog_validation_time(cache: Path) -> float:
    """Return the last completed background folder-count validation timestamp."""
    if not catalog_exists(cache):
        return 0.0
    marker = _catalog_validation_marker_path(cache)
    if marker is not None:
        try:
            raw_marker = marker.read_text(encoding="ascii").strip()
            if raw_marker:
                return float(raw_marker)
        except (OSError, TypeError, ValueError):
            pass
    with _db_guard(cache, "catalog_read_validation_time"):
        try:
            conn = _connect(cache)
            try:
                raw = _meta_get(conn, "last_validation_at", "0") or "0"
                return float(raw)
            finally:
                conn.close()
        except (sqlite3.Error, TypeError, ValueError):
            return 0.0


def clear_catalog_validation_time(cache: Path) -> bool:
    """Drop the background-validation cooldown marker (e.g. before force rescan)."""
    marker = _catalog_validation_marker_path(cache)
    cleared = False
    if marker is not None:
        try:
            if marker.exists():
                marker.unlink()
            cleared = True
        except OSError:
            cleared = False
    with _db_guard(cache, "catalog_clear_validation_time"):
        try:
            conn = _connect(cache)
            try:
                _ensure_schema(conn)
                _meta_set(conn, "last_validation_at", "0")
                conn.commit()
                return True
            finally:
                conn.close()
        except sqlite3.Error:
            return cleared
    return cleared


def write_catalog_validation_time(cache: Path, timestamp: float | None = None) -> bool:
    """Persist a successful validation marker without touching catalog mtime.

    The marker intentionally lives beside SQLite.  A validation-only update
    must not invalidate the unified tree/facets cache, whose signature uses
    ``catalog.sqlite`` mtime to detect real catalog changes.  The SQLite meta
    value remains as a read fallback for catalogs created before this marker
    was introduced.
    """
    value = float(timestamp if timestamp is not None else time.time())
    marker = _catalog_validation_marker_path(cache)
    if marker is None:
        return False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_suffix(marker.suffix + ".tmp")
        tmp.write_text(f"{value:.6f}\n", encoding="ascii")
        tmp.replace(marker)
        return True
    except (OSError, TypeError, ValueError):
        # Fall back to the legacy SQLite meta field if the sidecar cannot be
        # created (read-only or unusual cache location).
        pass
    with _db_guard(cache, "catalog_write_validation_time"):
        try:
            conn = _connect(cache)
            try:
                _meta_set(conn, "last_validation_at", f"{value:.6f}")
                return True
            finally:
                conn.close()
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return False


def load_catalog_videos(
    cache: Path,
    root: Path | str | None = None,
    *,
    restore_search_cache: bool = False,
) -> list[dict]:
    """读出一个缓存片库里的全部视频行。"""
    if not catalog_exists(cache):
        return []
    started = time.perf_counter()
    from vg.diagnostics import emit, perf, timed_lock

    with timed_lock(_lock_for(cache), "catalog_load_all", cache=cache):
        try:
            conn = _connect(cache)
            try:
                if root is not None:
                    stored = (_meta_get(conn, "root") or "").strip()
                    if stored:
                        try:
                            want = str(Path(root).expanduser().resolve())
                        except OSError:
                            want = str(root).strip()
                        if stored.casefold() != want.casefold():
                            emit(
                                "WARN",
                                "catalog_root_mismatch",
                                force=True,
                                cache=cache,
                                stored_root=stored,
                                requested_root=want,
                                action="return_rows_for_caller_filter",
                            )
                facet_mtime = catalog_mtime(cache) if restore_search_cache else 0.0
                columns = "data, search_text"
                if restore_search_cache:
                    columns += ", folder, ext, genres_text, themes_text, backgrounds_text"
                rows = conn.execute(f"SELECT {columns} FROM videos").fetchall()
                if restore_search_cache and facet_mtime == catalog_mtime(cache):
                    facet_rows = [{
                        "folder": _norm_rel(row["folder"]),
                        "ext": str(row["ext"] or "").strip().lower(),
                        "genres_text": row["genres_text"],
                        "themes_text": row["themes_text"],
                        "backgrounds_text": row["backgrounds_text"],
                    } for row in rows]
                    try:
                        cache_key = str(Path(cache).resolve()).casefold()
                    except OSError:
                        cache_key = str(cache).casefold()
                    with _facet_rows_memo_lock:
                        _facet_rows_memo[(cache_key, "", "")] = (facet_mtime, facet_rows)
                        if len(_facet_rows_memo) > _FACET_ROWS_MEMO_MAX:
                            _facet_rows_memo.pop(next(iter(_facet_rows_memo)), None)
                else:
                    facet_rows = []
                out: list[dict] = []
                restored_search_text = 0
                for row in rows:
                    item = _decode_row(row)
                    if item and item.get("id"):
                        # ``_q`` 只活在内存里，但索引列 search_text 已是 SQL 用的规范值。
                        # 恢复它，冷启动就不用逐行重做拼音/规范化。
                        # 分类/题材版本变化仍由各自的辅助函数作废这份缓存。
                        search_text = str(row["search_text"] or "")
                        if restore_search_cache and search_text:
                            item["_q"] = search_text
                            restored_search_text += 1
                        out.append(item)
                built_ms = (time.perf_counter() - started) * 1000.0
                emit_started = time.perf_counter()
                perf(
                    "catalog_load_all",
                    built_ms,
                    cache=cache,
                    rows=len(out),
                    requested_root=root,
                    search_text_restored=restored_search_text,
                    search_text_missing=max(0, len(out) - restored_search_text),
                    facet_rows_warmed=len(facet_rows),
                )
                emit_ms = (time.perf_counter() - emit_started) * 1000.0
                if emit_ms >= 20.0:
                    print(
                        f"[PERF] catalog_load_emit_overhead elapsed_ms={emit_ms:.1f} "
                        f"decode_ms={built_ms:.1f} rows={len(out)} cache={cache}",
                        flush=True,
                    )
                return out
            finally:
                conn.close()
        except sqlite3.Error as e:
            log(f"[目录库] 读取失败 {cache}: {e}")
            return []


def load_catalog_by_rel(
    cache: Path,
    *,
    restore_search_cache: bool = False,
) -> dict[str, dict]:
    """rel → 行，供增量扫描复用（跳过 ts_set）。"""
    out: dict[str, dict] = {}
    for item in load_catalog_videos(cache, restore_search_cache=restore_search_cache):
        if item.get("kind") == "ts_set":
            continue
        rel = _norm_rel(item.get("rel"))
        if rel:
            out[rel] = item
    return out


_SORT_SQL = {
    "mtime_desc": "mtime DESC, id",
    "mtime_asc": "mtime ASC, id",
    "name": "name COLLATE NOCASE ASC, id",
    "size_desc": "size DESC, id",
    "size_asc": "size ASC, id",
    "duration_desc": "duration DESC, id",
    "duration_asc": "duration ASC, id",
}
_SQL_NOCASE_TRANSLATION = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _page_filter(
    *,
    category: str = "",
    folder: str = "",
    include_descendants: bool = True,
    ext: str = "",
    search: str = "",
    genre: str = "",
    theme: str = "",
    background: str = "",
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    category_n = _norm_rel(category)
    folder_n = _norm_rel(folder)
    if category_n == "__root__":
        # 哨兵：只要盘根下、没有一级分类目录的条目。
        clauses.append("category=''")
    elif category_n:
        clauses.append("category=?")
        params.append(category_n)
    if folder_n:
        if include_descendants:
            # 本目录，或本目录之下。ESCAPE 防止路径里的 % _ 被当成通配。
            clauses.append("(folder=? OR folder LIKE ? ESCAPE '\\')")
            escaped = folder_n.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.extend((folder_n, escaped + "/%"))
        else:
            clauses.append("folder=?")
            params.append(folder_n)
    if ext:
        ext_n = ext.lower()
        if not ext_n.startswith("."):
            ext_n = "." + ext_n
        clauses.append("ext=?")
        params.append(ext_n)
    if search:
        clauses.append("search_text LIKE ? ESCAPE '\\'")
        params.append(_like_contains_pattern(search))
    for column, value in (
        ("genres_text", genre),
        ("themes_text", theme),
        ("backgrounds_text", background),
    ):
        if value:
            clauses.append(f"{column} LIKE ?")
            params.append(f"%|{value}|%")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, params


def query_catalog_page(
    cache: Path,
    *,
    category: str = "",
    folder: str = "",
    include_descendants: bool = True,
    ext: str = "",
    search: str = "",
    genre: str = "",
    theme: str = "",
    background: str = "",
    sort: str = "mtime_desc",
    offset: int = 0,
    limit: int = 60,
) -> tuple[list[dict], int]:
    """用 SQL 筛一页平铺列表，避免把整库 JSON 都解码出来。"""
    if not catalog_exists(cache):
        return [], 0
    where, params = _page_filter(
        category=category, folder=folder, include_descendants=include_descendants,
        ext=ext, search=search, genre=genre, theme=theme, background=background,
    )
    order = _SORT_SQL.get(sort, _SORT_SQL["mtime_desc"])
    page_params = [*params, max(1, min(int(limit), 10_000)), max(0, int(offset))]
    started = time.perf_counter()
    from vg.diagnostics import timed_lock

    with timed_lock(_lock_for(cache), "sqlite_query_page", cache=cache):
        try:
            conn = _connect(cache)
            try:
                count_started = time.perf_counter()
                total = int(
                    conn.execute(
                        f"SELECT COUNT(*) AS n FROM videos{where}",
                        params,
                    ).fetchone()["n"]
                )
                count_ms = (time.perf_counter() - count_started) * 1000.0
                select_started = time.perf_counter()
                rows = conn.execute(
                    f"SELECT data FROM videos{where} ORDER BY {order} LIMIT ? OFFSET ?",
                    page_params,
                ).fetchall()
                select_ms = (time.perf_counter() - select_started) * 1000.0
                decode_started = time.perf_counter()
                root_s = (_meta_get(conn, "root") or "").strip()
                out = []
                for row in rows:
                    item = _decode_row(row)
                    if not item:
                        continue
                    if root_s and not item.get("root"):
                        item["root"] = root_s
                    out.append(item)
                decode_ms = (time.perf_counter() - decode_started) * 1000.0
                from vg.diagnostics import perf

                perf(
                    "sqlite_query_page",
                    (time.perf_counter() - started) * 1000.0,
                    rows=len(out),
                    total_rows=total,
                    offset=offset,
                    limit=limit,
                    cache=cache,
                    count_ms=f"{count_ms:.1f}",
                    select_ms=f"{select_ms:.1f}",
                    decode_ms=f"{decode_ms:.1f}",
                    category=_norm_rel(category) or "all",
                    folder=_norm_rel(folder),
                    search=bool(search),
                    sort=sort,
                )
                return out, total
            finally:
                conn.close()
        except sqlite3.Error as exc:
            from vg.diagnostics import error

            error("sqlite_query_page_failed", exc, cache=cache)
            return [], 0


def _ordered_page_keys(cursor: sqlite3.Cursor, disk: int, sort: str, cache: Path):
    """Match SQLite's NULL placement, ASCII NOCASE and ascending id tie-break."""
    descending = sort.endswith("_desc")
    try:
        for vid, value in cursor:
            if value is None:
                yield (1 if descending else -1, 0, vid, disk)
                continue
            if sort == "name":
                value = value.translate(_SQL_NOCASE_TRANSLATION)
            elif descending:
                value = -value
            yield (0, value, vid, disk)
    except sqlite3.Error as exc:
        # A removable drive may go offline after execute(), while fetching.
        from vg.diagnostics import error

        error("sqlite_query_page_failed", exc, cache=cache)


def query_catalogs_page(
    caches: list[Path],
    **kwargs,
) -> tuple[list[dict], int]:
    """多盘按排序列与 ID 归并，仅为当前页读取并解析 JSON。"""
    from vg.diagnostics import error, perf

    offset = max(0, int(kwargs.pop("offset", 0) or 0))
    limit = max(1, min(int(kwargs.pop("limit", 60) or 60), 200))
    sort = str(kwargs.pop("sort", "mtime_desc"))
    if sort not in _SORT_SQL:
        sort = "mtime_desc"
    order = _SORT_SQL[sort]
    field = order.split()[0]
    where, params = _page_filter(**kwargs)
    total = 0
    started = time.perf_counter()
    per_cache: list[str] = []
    sources = []
    with ExitStack() as stack:
        # One read snapshot per disk keeps the count, ordered IDs and details
        # consistent across concurrent WAL writes. Never hold two Python locks.
        for cache in caches:
            if not catalog_exists(cache):
                continue
            cache_started = time.perf_counter()
            try:
                with _db_guard(cache, "sqlite_query_page"):
                    conn = stack.enter_context(closing(_connect(cache)))
                    conn.execute("BEGIN")
                    count = conn.execute(f"SELECT COUNT(*) FROM videos{where}", params).fetchone()[0]
                if count:
                    sources.append((cache, conn, count))
                    total += count
                per_cache.append(
                    f"{cache.name}:total={count},ms={(time.perf_counter() - cache_started) * 1000.0:.1f}"
                )
            except sqlite3.Error as exc:
                error("sqlite_query_page_failed", exc, cache=cache)
        if offset >= total:
            return [], total

        streams = []
        for disk, (cache, conn, count) in enumerate(sources):
            try:
                cursor = conn.execute(
                    f"SELECT id, {field} FROM videos{where} ORDER BY {order} LIMIT ?",
                    [*params, min(count, offset + limit)],
                )
                streams.append(_ordered_page_keys(cursor, disk, sort, cache))
            except sqlite3.Error as exc:
                error("sqlite_query_page_failed", exc, cache=cache)
                total -= count

        selected: dict[int, dict[str, int]] = {}
        keys = islice(heapq.merge(*streams), offset, offset + limit)
        for position, (_, _, vid, disk) in enumerate(keys):
            selected.setdefault(disk, {})[vid] = position

        by_position = [None] * limit
        for disk, positions in selected.items():
            cache, conn, _ = sources[disk]
            try:
                root_s = (_meta_get(conn, "root") or "").strip()
                for row in _existing_rows(conn, "SELECT id, data FROM videos WHERE id", set(positions)):
                    item = _decode_row(row)
                    if item:
                        if root_s and not item.get("root"):
                            item["root"] = root_s
                        by_position[positions[row["id"]]] = item
            except sqlite3.Error as exc:
                error("sqlite_query_page_failed", exc, cache=cache)
    page = [item for item in by_position if item is not None]
    perf(
        "sqlite_multi_page_merge",
        (time.perf_counter() - started) * 1000.0,
        caches=len(caches),
        candidates=min(total, offset + limit),
        rows=len(page),
        total_rows=total,
        offset=offset,
        limit=limit,
        sort=sort,
        per_cache=" | ".join(per_cache),
    )
    return page, total


def merge_catalog_facets(facets: list[dict]) -> dict:
    started = time.perf_counter()
    out = {"genres": [], "themes": [], "backgrounds": [], "subfolders": [], "types": []}
    for key in out:
        counts: dict[str, dict] = {}
        for payload in facets:
            for row in payload.get(key) or []:
                identity = str(row.get("id") or row.get("name") or "")
                if not identity:
                    continue
                current = counts.get(identity)
                if current is None:
                    current = dict(row)
                    current["count"] = 0
                    counts[identity] = current
                current["count"] = int(current.get("count") or 0) + int(
                    row.get("count") or 0
                )
        out[key] = sorted(
            counts.values(),
            key=lambda row: (-int(row.get("count") or 0), str(row.get("name") or "")),
        )
    from vg.diagnostics import perf

    perf(
        "catalog_facets_merged",
        (time.perf_counter() - started) * 1000.0,
        payload_count=len(facets),
        genres=len(out["genres"]),
        themes=len(out["themes"]),
        backgrounds=len(out["backgrounds"]),
        subfolders=len(out["subfolders"]),
        types=len(out["types"]),
    )
    return out


def _empty_facets() -> dict:
    return {"genres": [], "themes": [], "backgrounds": [], "subfolders": [], "types": []}


def load_catalog_facet_rows(
    cache: Path,
    *,
    category: str = "",
    search: str = "",
) -> list[dict]:
    """Load facet columns once per disk. Callers derive type/level/ext views in memory."""
    if not catalog_exists(cache):
        from vg.diagnostics import emit_rate_limited

        emit_rate_limited(
            "WARN",
            "facet_catalog_missing",
            key=str(cache),
            interval=60.0,
            force=True,
            cache=cache,
            category=_norm_rel(category) or "all",
        )
        return []
    category_n = _norm_rel(category)
    search_n = str(search or "")
    try:
        cache_key = str(Path(cache).resolve()).casefold()
    except OSError:
        cache_key = str(cache).casefold()
    mtime = float(catalog_mtime(cache) or 0.0)
    memo_key = (cache_key, category_n, search_n.casefold())
    with _facet_rows_memo_lock:
        hit = _facet_rows_memo.get(memo_key)
        if hit is not None and hit[0] == mtime:
            try:
                from vg.diagnostics import perf

                perf(
                    "sqlite_query_facets_memo_hit",
                    0.0,
                    cache=cache,
                    source_rows=len(hit[1]),
                    category=category_n or "all",
                )
            except Exception:
                pass
            return hit[1]

    clauses: list[str] = []
    params: list[object] = []
    if category_n == "__root__":
        clauses.append("category=''")
    elif category_n:
        clauses.append("category=?")
        params.append(category_n)
    if search_n:
        clauses.append("search_text LIKE ? ESCAPE '\\'")
        params.append(_like_contains_pattern(search_n))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    from vg.diagnostics import timed_lock
    from vg.state import scan_lock_status

    scan_before = scan_lock_status()
    started = time.perf_counter()
    cpu_started = time.thread_time()
    process_cpu_started = time.process_time()

    with timed_lock(_lock_for(cache), "sqlite_query_facets", cache=cache):
        lock_wait_ms = (time.perf_counter() - started) * 1000.0
        stage_started = time.perf_counter()
        stage = "connect"
        try:
            conn = _connect(cache)
            connect_ms = (time.perf_counter() - stage_started) * 1000.0
            query_started = time.perf_counter()
            query_cpu_started = time.thread_time()
            stage = "execute"
            try:
                cursor = conn.execute(
                    "SELECT folder, ext, genres_text, themes_text, backgrounds_text "
                    f"FROM videos{where}",
                    params,
                )
                execute_ms = (time.perf_counter() - query_started) * 1000.0
                execute_cpu_ms = (time.thread_time() - query_cpu_started) * 1000.0
                fetch_started = time.perf_counter()
                fetch_cpu_started = time.thread_time()
                stage = "fetch"
                fetched = cursor.fetchall()
                fetch_ms = (time.perf_counter() - fetch_started) * 1000.0
                fetch_cpu_ms = (time.thread_time() - fetch_cpu_started) * 1000.0
                query_ms = (time.perf_counter() - query_started) * 1000.0
                query_cpu_ms = (time.thread_time() - query_cpu_started) * 1000.0
            finally:
                stage_started = time.perf_counter()
                conn.close()
                close_ms = (time.perf_counter() - stage_started) * 1000.0
        except sqlite3.Error as exc:
            from vg.diagnostics import error

            error("sqlite_facets_failed", exc, cache=cache, stage=stage,
                  elapsed_ms=round((time.perf_counter() - started) * 1000.0, 1))
            return []
    stage_started = time.perf_counter()
    try:
        rows = [
            {
                "folder": _norm_rel(row["folder"]),
                "ext": str(row["ext"] or "").strip().lower(),
                "genres_text": row["genres_text"],
                "themes_text": row["themes_text"],
                "backgrounds_text": row["backgrounds_text"],
            }
            for row in fetched
        ]
    except Exception as exc:
        from vg.diagnostics import error

        error(
            "facet_rows_decode_failed",
            exc,
            cache=cache,
            fetched_rows=len(fetched),
            category=category_n or "all",
        )
        raise
    from vg.diagnostics import perf

    decode_ms = (time.perf_counter() - stage_started) * 1000.0
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    cpu_ms = (time.thread_time() - cpu_started) * 1000.0
    perf(
        "sqlite_query_facets",
        elapsed_ms,
        cache=cache,
        source_rows=len(rows),
        category=category_n or "all",
        has_search=bool(search_n),
        memo_reason="cold" if hit is None else "catalog_mtime_changed",
        cached_mtime=hit[0] if hit is not None else None,
        catalog_mtime=mtime,
        thread=threading.current_thread().name,
        scan_before=scan_before,
        scan_after=scan_lock_status(),
        cpu_ms=round(cpu_ms, 1),
        process_cpu_ms=round((time.process_time() - process_cpu_started) * 1000.0, 1),
        non_cpu_ms=round(max(0.0, elapsed_ms - cpu_ms), 1),
        lock_wait_ms=round(lock_wait_ms, 1),
        connect_ms=round(connect_ms, 1),
        query_ms=round(query_ms, 1),
        query_cpu_ms=round(query_cpu_ms, 1),
        query_non_cpu_ms=round(max(0.0, query_ms - query_cpu_ms), 1),
        execute_ms=round(execute_ms, 1),
        execute_cpu_ms=round(execute_cpu_ms, 1),
        fetch_ms=round(fetch_ms, 1),
        fetch_cpu_ms=round(fetch_cpu_ms, 1),
        close_ms=round(close_ms, 1),
        decode_ms=round(decode_ms, 1),
    )
    with _facet_rows_memo_lock:
        _facet_rows_memo[memo_key] = (mtime, rows)
        if len(_facet_rows_memo) > _FACET_ROWS_MEMO_MAX:
            # Drop an arbitrary old entry; mtime mismatch already self-heals.
            _facet_rows_memo.pop(next(iter(_facet_rows_memo)), None)
    return rows


def catalog_folder_has_child_folders(cache: Path, folder: str) -> bool:
    """True when any row lives strictly under ``folder/`` (cheap EXISTS).

    Used for include_descendants decisions without loading every facet row
    (bench: ``api_videos_sql_include_descendants_probe_slow`` at 0.4–2s).
    """
    folder_n = _norm_rel(folder)
    if not folder_n or not catalog_exists(cache):
        return False
    prefix = folder_n + "/"
    glob_prefix = (
        prefix.replace("[", "[[]").replace("*", "[*]").replace("?", "[?]") + "*"
    )
    started = time.perf_counter()
    from vg.diagnostics import timed_lock

    row = None
    with timed_lock(_lock_for(cache), "sqlite_folder_has_children", cache=cache):
        try:
            conn = _connect(cache)
            try:
                row = conn.execute(
                    "SELECT 1 FROM videos WHERE folder GLOB ? LIMIT 1",
                    (glob_prefix,),
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            from vg.diagnostics import error

            error("sqlite_folder_has_children_failed", exc, cache=cache, folder=folder_n)
            return False
    try:
        from vg.diagnostics import perf

        perf(
            "sqlite_folder_has_children",
            (time.perf_counter() - started) * 1000.0,
            cache=cache,
            folder=folder_n,
            hit=bool(row),
        )
    except Exception:
        pass
    return bool(row)


def subfolders_from_counts(folders: dict[str, int], prefix: str) -> list[dict]:
    """Count immediate children once per distinct folder, including its descendants."""
    start = prefix + "/" if prefix else ""
    counts: dict[str, int] = {}
    for path, count in folders.items():
        if not path.startswith(start):
            continue
        child = path[len(start):].partition("/")[0]
        if child:
            counts[child] = counts.get(child, 0) + count
    return [
        {"id": start + name, "name": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


def facets_from_rows(
    rows: list[dict],
    *,
    category: str = "",
    folder: str = "",
    include_descendants: bool = True,
    ext: str = "",
    include_other_types: bool = False,
    genre: str = "",
    theme: str = "",
    background: str = "",
) -> dict:
    """Count the three tag axes, folders and available formats in one pass.

    格式、主题、背景互相联动：每一行应用另外两行的已选值，不应用自己的。
    已选值在当前目录范围内存在、但与另外两行组合后为 0 时仍返回（count=0），
    范围内根本没有的值不返回，前端据此清掉。
    """
    folder_n = _norm_rel(folder)
    prefix = folder_n + "/"
    ext_n = str(ext or "").lower()
    if ext_n and not ext_n.startswith("."):
        ext_n = "." + ext_n

    type_counts: dict[str, int] = {}
    folder_counts: dict[str, int] = {}
    tag_counts = {column: {} for column in ("genres_text", "themes_text", "backgrounds_text")}
    genre_token = f"|{genre}|" if genre else ""
    theme_token = f"|{theme}|" if theme else ""
    background_token = f"|{background}|" if background else ""
    has_ext = has_theme = has_background = False
    for row in rows:
        path = row.get("folder") or ""
        if folder_n and path != folder_n and not (include_descendants and path.startswith(prefix)):
            continue
        ext_value = row.get("ext") or ""
        matches = not ext_n or ext_value == ext_n
        genre_ok = not genre_token or genre_token in (row.get("genres_text") or "")
        theme_ok = not theme_token or theme_token in (row.get("themes_text") or "")
        background_ok = not background_token or background_token in (row.get("backgrounds_text") or "")
        has_ext = has_ext or ext_value == ext_n
        has_theme = has_theme or bool(theme_token and theme_ok)
        has_background = has_background or bool(background_token and background_ok)
        # The format picker stays switchable while the other facets follow ext.
        if ext_value and genre_ok and theme_ok and background_ok and (matches or include_other_types):
            key = str(ext_value).strip().lower()
            if key:
                type_counts[key] = type_counts.get(key, 0) + 1
        if not matches:
            continue
        folder_counts[path] = folder_counts.get(path, 0) + 1
        for column, counts in tag_counts.items():
            if column == "themes_text" and not (genre_ok and background_ok):
                continue
            if column == "backgrounds_text" and not (genre_ok and theme_ok):
                continue
            tokens = row.get(column)
            if not tokens or tokens == "||":
                continue
            for value in str(tokens).strip("|").split("|"):
                if value:
                    counts[value] = counts.get(value, 0) + 1

    if ext_n and has_ext and include_other_types:
        type_counts.setdefault(ext_n, 0)
    if has_theme:
        tag_counts["themes_text"].setdefault(theme, 0)
    if has_background:
        tag_counts["backgrounds_text"].setdefault(background, 0)
    result = {
        column.removesuffix("_text"): [
            {"id": value, "name": value, "count": count}
            for value, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
        ]
        for column, counts in tag_counts.items()
    }
    result["subfolders"] = subfolders_from_counts(folder_counts, folder_n or _norm_rel(category))
    result["types"] = [
        {
            "id": ext_value,
            "ext": ext_value,
            "label": ext_value.lstrip("."),
            "name": ext_value.lstrip("."),
            "count": count,
        }
        for ext_value, count in sorted(type_counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    return result


def query_catalog_facets(
    cache: Path,
    *,
    category: str = "",
    folder: str = "",
    include_descendants: bool = True,
    ext: str = "",
    search: str = "",
) -> dict:
    """Read narrow indexed columns for first-page facets, never full JSON blobs."""
    if not catalog_exists(cache):
        return _empty_facets()
    rows = load_catalog_facet_rows(cache, category=category, search=search)
    return facets_from_rows(
        rows,
        category=category,
        folder=folder,
        include_descendants=include_descendants,
        ext=ext,
    )


def checkpoint_catalog(cache: Path, *, truncate: bool = True) -> bool:
    """Checkpoint WAL after bulk work; never required on a request hot path."""
    if not catalog_exists(cache):
        return False
    with _db_guard(cache, "catalog_checkpoint"):
        try:
            conn = _connect(cache)
            try:
                conn.execute(
                    "PRAGMA wal_checkpoint(TRUNCATE)"
                    if truncate
                    else "PRAGMA wal_checkpoint(PASSIVE)"
                )
                return True
            finally:
                conn.close()
        except sqlite3.Error as exc:
            from vg.diagnostics import error

            error("sqlite_checkpoint_failed", exc, cache=cache)
            return False


_INSERT_VIDEO = """
    INSERT INTO videos(
        id, rel, file_sig, name_key, size,
        root, category, folder, ext, mtime, duration, kind, name, search_text,
        genres_text, themes_text, backgrounds_text, data, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def save_catalog(
    cache: Path,
    root: Path | str,
    videos: list[dict],
    *,
    file_count: int | None = None,
    folder_counts: dict[str, int] | None = None,
) -> bool:
    """整库替换一个缓存目录的片库（扫描结束时用），并推进 structure_mtime。"""
    started = time.perf_counter()
    try:
        root_s = str(Path(root).expanduser().resolve())
    except OSError:
        root_s = str(root).strip()

    with _db_guard(cache, "catalog_save"):
        try:
            conn = _connect(cache)
            db_started = None
            try:
                preserved_count = _meta_get(conn, "file_count")
                preserved_folders = _meta_get(conn, "folder_counts")
                if folder_counts is not None:
                    use_folders = {
                        str(k or "").replace("\\", "/").strip("/"): int(v)
                        for k, v in folder_counts.items()
                        if int(v) > 0
                    }
                elif preserved_folders:
                    try:
                        raw = json.loads(preserved_folders)
                        use_folders = {
                            str(k or "").replace("\\", "/").strip("/"): int(v)
                            for k, v in (raw or {}).items()
                            if int(v) > 0
                        } if isinstance(raw, dict) else {}
                    except (TypeError, ValueError, json.JSONDecodeError):
                        use_folders = {}
                else:
                    use_folders = {}

                if file_count is not None:
                    use_count = int(file_count)
                elif preserved_count is not None:
                    try:
                        use_count = int(preserved_count)
                    except (TypeError, ValueError):
                        use_count = sum(use_folders.values())
                else:
                    use_count = sum(use_folders.values())

                now = time.time()
                conn.execute("BEGIN IMMEDIATE")
                # Record the point at which SQLite granted the write
                # transaction. Measuring before BEGIN includes lock wait and
                # makes a serialized write look like an overlap.
                db_started = time.monotonic()
                # 扫描开拍之后才提交的探测/封面结果要留下来。
                # 全量替换会先 DELETE 再 INSERT；签名仍相同的旧行，把这些字段抄回新行。
                # Decode and release old rows lazily. Never retain a second
                # full set of serialized inserts alongside the source videos.
                previous = {row["id"]: row for row in conn.execute("SELECT id, data FROM videos")}
                conn.execute("DELETE FROM videos")

                def insert_rows():
                    for raw in videos:
                        if not isinstance(raw, dict) or not raw.get("id"):
                            continue
                        item = serialize_video_item(raw, root=root_s, cache=cache)
                        vid = (item.get("id") or "").strip()
                        if not vid:
                            continue
                        old_row = previous.pop(vid, None)
                        old = _decode_row(old_row) if old_row is not None else None
                        signature_item = raw if raw.get("_lib_root") or raw.get("root") else item
                        if old is not None and media_item_signature(old) == media_item_signature(signature_item):
                            for field in (*PROBE_RESULT_FIELDS, *THUMB_RESULT_FIELDS):
                                if field in old:
                                    raw[field] = old[field]
                                    item[field] = old[field]
                                else:
                                    raw.pop(field, None)
                                    item.pop(field, None)
                        rel = _norm_rel(item.get("rel"))
                        query_values = _query_columns(item, root_s)
                        yield (
                            vid, rel, str(item.get("file_sig") or "") or None,
                            _name_key_for(item) or None, _size_of(item), *query_values,
                            json.dumps(item, ensure_ascii=False, separators=(",", ":")), now,
                        )

                conn.executemany(_INSERT_VIDEO, insert_rows())
                _meta_set(conn, "schema_ver", str(INDEX_SCHEMA_VERSION))
                _meta_set(conn, "catalog_schema", str(CATALOG_DB_SCHEMA))
                _meta_set(conn, "root", root_s)
                _meta_set(conn, "file_count", str(int(use_count)))
                _meta_set(
                    conn,
                    "folder_counts",
                    json.dumps(use_folders, ensure_ascii=False, separators=(",", ":")),
                )
                _meta_set(conn, "updated", datetime.now().isoformat())
                _meta_set(conn, STRUCTURE_MTIME_META_KEY, f"{time.time():.9f}")
                conn.execute("COMMIT")
                from vg.diagnostics import note_catalog_db_op, perf

                elapsed_ms = (time.perf_counter() - started) * 1000.0
                perf(
                    "sqlite_save_catalog",
                    elapsed_ms,
                    force=True,
                    rows=len(videos),
                    cache=cache,
                )
                note_catalog_db_op(
                    "save_catalog",
                    cache=cache,
                    rows=len(videos),
                    elapsed_ms=elapsed_ms,
                    started_at=db_started,
                )
                return True
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        except (OSError, sqlite3.Error, TypeError, ValueError) as e:
            from vg.diagnostics import error

            error("sqlite_save_catalog_failed", e, cache=cache)
            return False


def _write_batches(items: list[dict], root_s: str, cache: Path):
    """Bound temporary copies and support older SQLite builds limited to 999 parameters."""
    for start in range(0, len(items), 900):
        batch = []
        for raw in items[start:start + 900]:
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            item = serialize_video_item(raw, root=root_s, cache=cache)
            source_id = (item.get("id") or "").strip()
            if source_id:
                batch.append((raw, item, source_id))
        if batch:
            yield batch


def _existing_rows(conn: sqlite3.Connection, query: str, values: set[str]):
    if values:
        placeholders = ",".join("?" for _ in values)
        yield from conn.execute(f"{query} IN ({placeholders})", tuple(values))


def patch_catalog_video_fields(
    cache: Path,
    root: Path | str,
    items: list[dict],
    *,
    fields: tuple,
) -> list[dict]:
    """Patch matching rows; staged thumbnails publish only after source validation."""
    if not items:
        return []
    started = time.perf_counter()
    db_started = None
    with _db_guard(cache, "catalog_patch_fields"):
        try:
            if any(field not in (*PROBE_RESULT_FIELDS, *THUMB_RESULT_FIELDS) for field in fields):
                raise ValueError("catalog media patch contains non-result fields")
            if not catalog_exists(cache):
                return []
            try:
                root_s = str(Path(root).expanduser().resolve())
            except OSError:
                root_s = str(root).strip()
            conn = _connect(cache)
            try:
                committed: list[dict] = []
                changed = 0
                now = time.time()
                conn.execute("BEGIN IMMEDIATE")
                db_started = time.monotonic()
                stored_root = _meta_get(conn, "root")
                if stored_root and media_item_signature({"root": stored_root})[0] != media_item_signature({"root": root_s})[0]:
                    conn.execute("ROLLBACK")
                    return []
                for batch in _write_batches(items, root_s, cache):
                    # Repeated patches to one id must see earlier updates.
                    current_by_id = {
                        row["id"]: _decode_row(row)
                        for row in _existing_rows(
                            conn, "SELECT id, data FROM videos WHERE id",
                            {source_id for _, _, source_id in batch},
                        )
                    }
                    for raw, signature_item, source_id in batch:
                        current = current_by_id.get(source_id)
                        if current is None:
                            continue
                        current_signature = dict(current, root=root_s, _lib_root=root_s)
                        if media_item_signature(current_signature) != media_item_signature(signature_item):
                            continue
                        if not media_source_unchanged(raw):
                            continue
                        pending_s = raw.get("_thumb_pending_path")
                        if pending_s and any(field in THUMB_RESULT_FIELDS for field in fields):
                            pending = Path(pending_s)
                            target_s = raw.get("_thumb_target_path")
                            if pending.suffix.lower() != ".pending" or not target_s:
                                raise ValueError("invalid pending thumbnail paths")
                            target = Path(target_s)
                            if target == pending:
                                raise ValueError("pending thumbnail cannot be its own target")
                            if not media_source_unchanged(raw):
                                continue
                            os.replace(pending, target)
                            from vg.cache import thumb_cache_invalidate, thumb_version

                            thumb_cache_invalidate(target.stem, target.parent)
                            raw["thumb_v"] = thumb_version(target.parent, target.stem)
                        row_changed = False
                        for field in fields:
                            if field in raw:
                                if field not in current or current[field] != raw[field]:
                                    current[field] = raw[field]
                                    row_changed = True
                            elif field in current:
                                current.pop(field)
                                row_changed = True
                        if row_changed:
                            try:
                                duration = float(current.get("duration") or 0)
                            except (TypeError, ValueError):
                                duration = 0.0
                            conn.execute(
                                "UPDATE videos SET data=?, duration=?, updated_at=? WHERE id=?",
                                (
                                    json.dumps(current, ensure_ascii=False, separators=(",", ":")),
                                    duration,
                                    now,
                                    source_id,
                                ),
                            )
                            changed += 1
                        committed.append(raw)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        except Exception as exc:
            from vg.diagnostics import error

            error("sqlite_patch_fields_failed", exc, cache=cache, rows=len(items))
            return []
    try:
        from vg.diagnostics import note_catalog_db_op, perf

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        perf(
            "sqlite_patch_fields",
            elapsed_ms,
            rows=changed,
            matched=len(committed),
            cache=cache,
        )
        note_catalog_db_op(
            "patch_fields",
            cache=cache,
            rows=changed,
            elapsed_ms=elapsed_ms,
            started_at=db_started,
        )
    except Exception:
        pass
    return committed


def upsert_catalog_videos(
    cache: Path,
    root: Path | str,
    items: list[dict],
    *,
    allow_insert: bool = False,
) -> int:
    """按行 UPSERT，不重写整库。返回实际改动的行数。

    ``allow_insert=False`` 时只更新已有 id 或 rel，避免迟到的探测任务把已删除条目插回来。
    不推进 ``structure_mtime``：成员没变，目录树缓存仍然有效。
    """
    if not items:
        return 0
    started = time.perf_counter()
    db_started = None
    try:
        root_s = str(Path(root).expanduser().resolve())
    except OSError:
        root_s = str(root).strip()

    with _db_guard(cache, "catalog_upsert"):
        try:
            conn = _connect(cache)
            try:
                now = time.time()
                changed = 0
                conn.execute("BEGIN IMMEDIATE")
                db_started = time.monotonic()
                if not _meta_get(conn, STRUCTURE_MTIME_META_KEY):
                    # 旧库没有成员世代：用当前文件 mtime 补上。
                    # 之后的 probe UPSERT 只改 JSON，不能把目录树签名打失效。
                    file_mt = catalog_mtime(cache)
                    if file_mt > 0.0:
                        _meta_set(
                            conn,
                            STRUCTURE_MTIME_META_KEY,
                            f"{file_mt:.9f}",
                        )
                for batch in _write_batches(items, root_s, cache):
                    ids = {source_id for _, _, source_id in batch}
                    by_id = dict(_existing_rows(conn, "SELECT id, rel FROM videos WHERE id", ids))
                    # SQLite NOCASE folds ASCII only. Common metadata updates
                    # match every id and need no fallback path lookup.
                    by_rel = {}
                    if len(by_id) < len(ids):
                        rels = {_norm_rel(item.get("rel")) for _, item, _ in batch}
                        rels.discard("")
                        for row in _existing_rows(
                            conn, "SELECT id, rel FROM videos WHERE rel COLLATE NOCASE", rels
                        ):
                            by_id[row["id"]] = row["rel"]
                        by_rel = {rel.translate(_SQL_NOCASE_TRANSLATION): vid for vid, rel in by_id.items()}

                    for _, item, source_id in batch:
                        rel = _norm_rel(item.get("rel"))
                        old_id = source_id if source_id in by_id else None
                        if old_id is None and rel:
                            old_id = by_rel.get(rel.translate(_SQL_NOCASE_TRANSLATION))
                        if old_id is None and not allow_insert:
                            continue
                        payload = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                        values = (
                            source_id, rel, str(item.get("file_sig") or "") or None,
                            _name_key_for(item) or None, _size_of(item),
                            *_query_columns(item, root_s),
                            payload, now,
                        )
                        if old_id is not None:
                            conn.execute(
                                """
                                UPDATE videos
                                SET id=?, rel=?, file_sig=?, name_key=?, size=?,
                                    root=?, category=?, folder=?, ext=?, mtime=?, duration=?,
                                    kind=?, name=?, search_text=?, genres_text=?, themes_text=?,
                                    backgrounds_text=?, data=?, updated_at=?
                                WHERE id=?
                                """,
                                (*values, old_id),
                            )
                            old_rel = by_id.pop(old_id)
                            by_rel.pop(old_rel.translate(_SQL_NOCASE_TRANSLATION), None)
                        else:
                            conn.execute(_INSERT_VIDEO, values)
                        by_id[source_id] = rel
                        if rel:
                            by_rel[rel.translate(_SQL_NOCASE_TRANSLATION)] = source_id
                        changed += 1
                if changed:
                    _meta_set(conn, "updated", datetime.now().isoformat())
                    _meta_set(conn, "root", root_s)
                conn.execute("COMMIT")
                from vg.diagnostics import note_catalog_db_op, perf

                elapsed_ms = (time.perf_counter() - started) * 1000.0
                perf(
                    "sqlite_upsert",
                    elapsed_ms,
                    rows=changed,
                    cache=cache,
                )
                note_catalog_db_op(
                    "upsert",
                    cache=cache,
                    rows=changed,
                    elapsed_ms=elapsed_ms,
                    started_at=db_started,
                )
                return changed
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        except (OSError, sqlite3.Error, TypeError, ValueError) as e:
            from vg.diagnostics import error

            error("sqlite_upsert_failed", e, cache=cache, rows=len(items))
            return 0


def lookup_probe_by_sig(cache: Path, file_sig: str) -> dict | None:
    sig = (file_sig or "").strip()
    if not sig or not catalog_exists(cache):
        return None
    with _db_guard(cache, "catalog_lookup_sig"):
        try:
            conn = _connect(cache)
            try:
                row = conn.execute(
                    "SELECT data FROM videos WHERE file_sig=? LIMIT 1",
                    (sig,),
                ).fetchone()
                return _decode_row(row) if row else None
            finally:
                conn.close()
        except sqlite3.Error:
            return None


def lookup_probe_by_name_size(cache: Path, name_key: str, size: int) -> dict | None:
    key = (name_key or "").strip()
    if not key or size <= 0 or not catalog_exists(cache):
        return None
    with _db_guard(cache, "catalog_lookup_name_size"):
        try:
            conn = _connect(cache)
            try:
                row = conn.execute(
                    "SELECT data FROM videos WHERE name_key=? AND size=? LIMIT 1",
                    (key, int(size)),
                ).fetchone()
                return _decode_row(row) if row else None
            finally:
                conn.close()
        except sqlite3.Error:
            return None


def iter_catalog_cache_dirs() -> list[Path]:
    """Known cache directories that already have a catalog.sqlite."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(cache: Path) -> None:
        try:
            key = str(cache.resolve()).casefold()
        except OSError:
            key = str(cache).casefold()
        if key in seen:
            return
        if catalog_exists(cache):
            seen.add(key)
            found.append(Path(cache))

    try:
        if VGDATA_DIR.is_dir():
            for path in VGDATA_DIR.glob(f"*/{CATALOG_DB_NAME}"):
                add(path.parent)
    except OSError:
        pass

    from vg.state import STATE

    for lib in (STATE.get("disk_libs") or {}).values():
        if not isinstance(lib, dict):
            continue
        cache_s = (lib.get("cache_dir") or "").strip()
        if cache_s:
            add(Path(cache_s))
    cache = STATE.get("cache_dir")
    if cache:
        add(Path(cache))
    return found


def read_catalog_root(cache: Path) -> str:
    """Return the stored scan-root path for one catalog, or empty string."""
    if not catalog_exists(cache):
        return ""
    with _db_guard(cache, "catalog_read_root"):
        try:
            # 启动时要挨个问所有片库的根。只读打开，跳过建表/迁移检查。
            conn = _connect_readonly(cache)
            try:
                return (_meta_get(conn, "root") or "").strip()
            finally:
                conn.close()
        except (sqlite3.Error, ValueError, OSError):
            pass
        try:
            conn = _connect(cache)
            try:
                return (_meta_get(conn, "root") or "").strip()
            finally:
                conn.close()
        except sqlite3.Error:
            return ""


def _connect_readonly(cache: Path) -> sqlite3.Connection:
    """只读打开。调用方要持有该片库的 ``_db_guard``。"""
    path = catalog_db_path(cache)
    assert path is not None
    query = "mode=ro"
    # 没有未合并的 WAL 时数据都在主库里：immutable 跳过加锁和 shm，几百个片库快数倍。
    try:
        wal_size = Path(f"{path}-wal").stat().st_size
    except FileNotFoundError:
        wal_size = 0
    if not wal_size:
        query += "&immutable=1"
    conn = sqlite3.connect(
        f"{path.resolve().as_uri()}?{query}", uri=True, timeout=30.0, isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    return conn


def load_catalog_videos_matching(
    cache: Path, file_sigs: list[str], sizes: list[int],
) -> list[dict]:
    """只读出指纹或大小命中的行，供跨盘预览图复用。

    结果是超集，调用方还要按内容键复核。旧结构或只读打不开时回退到整库读取。
    """
    clauses: list[str] = []
    if file_sigs:
        clauses.append(f"file_sig IN ({','.join('?' * len(file_sigs))})")
    if sizes:
        clauses.append(f"size IN ({','.join('?' * len(sizes))})")
    if not clauses or not catalog_exists(cache):
        return []
    try:
        with _db_guard(cache, "catalog_load_matching"):
            conn = _connect_readonly(cache)
            try:
                rows = conn.execute(
                    f"SELECT data FROM videos WHERE {' OR '.join(clauses)}",
                    [*file_sigs, *sizes],
                ).fetchall()
            finally:
                conn.close()
    except (sqlite3.Error, ValueError, OSError):
        return load_catalog_videos(cache)
    return [item for item in map(_decode_row, rows) if item and item.get("id")]


def find_probe_donor(
    *,
    file_sig: str = "",
    name_key: str = "",
    size: int = 0,
    skip_bad: bool = True,
) -> dict | None:
    """Cross-cache lookup for reusable probe fields."""
    sig = (file_sig or "").strip()
    if sig:
        for cache in iter_catalog_cache_dirs():
            hit = lookup_probe_by_sig(cache, sig)
            if hit and (not skip_bad or not hit.get("bad")):
                return hit
    if name_key and size > 0:
        for cache in iter_catalog_cache_dirs():
            hit = lookup_probe_by_name_size(cache, name_key, size)
            if hit and (not skip_bad or not hit.get("bad")):
                return hit
    return None
