# -*- coding: utf-8 -*-
"""磁盘发现与用户偏好。

休眠/唤醒后，Windows 上对离线网盘、休眠的 U 盘做 ``isdir`` /
``disk_usage`` / ``GetVolumeInformationW`` 可能堵死数分钟。
这些调用跑在 waitress 请求线程里时，整页 ``GET /`` 和无响应点击就会出现。
因此每个盘符探测都带超时，并短时缓存结果。
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time


import json
import string
from pathlib import Path

from vg.config import PREFS_FILE, VGDATA_DIR
from vg.util import _fmt_bytes, log

# list_drives_info：新鲜缓存 8s；过期也立刻返回并后台刷新（休眠唤醒后绝不能堵首页）。
_DRIVES_CACHE: list[dict] | None = None
_DRIVES_CACHE_AT = 0.0
_DRIVES_CACHE_TTL_S = 8.0
_DRIVES_CACHE_LOCK = threading.Lock()
_DRIVES_REFRESHING = False
# 单个盘符探测超时。超时后该字母进入冷却，避免不断开僵尸线程。
_DRIVE_PROBE_TIMEOUT_S = 1.5
_DRIVE_TYPE_TIMEOUT_S = 0.35
_DRIVE_ENUM_BUDGET_S = 2.0
_DRIVE_BAD_COOLDOWN_S = 60.0
_DRIVE_BAD_UNTIL: dict[str, float] = {}
_DRIVE_BAD_LOCK = threading.Lock()


def _call_with_timeout(fn, timeout_s: float, default=None):
    """在守护线程里跑 fn；返回 ``(value, timed_out, exc)``。

    注意：卡在内核的系统调用无法真正取消，超时只是不再等待。
    冷却表会避免同一盘符被反复开线程。
    """
    box: dict = {"done": False, "value": default, "exc": None}

    def runner() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:  # noqa: BLE001 — 探测失败当缺盘
            box["exc"] = exc
        finally:
            box["done"] = True

    thread = threading.Thread(target=runner, daemon=True, name="drive-probe")
    thread.start()
    thread.join(max(0.05, float(timeout_s)))
    if not box["done"]:
        return default, True, None
    if box["exc"] is not None:
        return default, False, box["exc"]
    return box["value"], False, None


def _mark_drive_bad(letter: str) -> None:
    with _DRIVE_BAD_LOCK:
        _DRIVE_BAD_UNTIL[letter.upper()] = time.monotonic() + _DRIVE_BAD_COOLDOWN_S


def _drive_is_bad(letter: str) -> bool:
    with _DRIVE_BAD_LOCK:
        until = float(_DRIVE_BAD_UNTIL.get(letter.upper()) or 0.0)
    return until > time.monotonic()


def _log_drive(msg: str) -> None:
    try:
        log(msg)
    except Exception:
        pass


def _volume_label(root: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(261)
        # 不设置 argtypes，避免 None 指针类型不匹配
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), buf, 261, None, None, None, None, 0
        )
        return buf.value if ok else ""
    except Exception:
        return ""


def _drive_type_name(dtype: int) -> str:
    return {2: "可移动", 3: "本地磁盘", 4: "网络"}.get(dtype, "磁盘")


def drive_path_key(path: str | None) -> str:
    """盘符路径去重键。不用 abspath：休眠后对离线盘做 abspath 本身会堵死。"""
    raw = str(path or "").strip()
    if not raw:
        return ""
    if len(raw) >= 2 and raw[1] == ":":
        return os.path.normcase(raw[0].upper() + ":\\")
    try:
        return os.path.normcase(raw.replace("/", "\\"))
    except Exception:
        return raw


# 兼容旧内部名
_path_key = drive_path_key


def _get_drive_type(root: str) -> int:
    """GetDriveTypeW 带超时。休眠后对离线网盘的裸调用可能永久卡住。"""
    if sys.platform != "win32":
        return 3

    def probe() -> int:
        import ctypes

        return int(ctypes.windll.kernel32.GetDriveTypeW(root))

    dtype, timed_out, exc = _call_with_timeout(
        probe, _DRIVE_TYPE_TIMEOUT_S, default=4
    )
    letter = (root[:1] or "?").upper()
    if timed_out:
        _mark_drive_bad(letter)
        _log_drive(
            f"[磁盘] GetDriveTypeW 超时已跳过 {letter}: "
            f"timeout={_DRIVE_TYPE_TIMEOUT_S:.2f}s（休眠唤醒后常见）"
        )
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_type_timeout",
                key=f"drive_type|{letter}",
                interval=10.0,
                force=True,
                letter=f"{letter}:",
                timeout_s=_DRIVE_TYPE_TIMEOUT_S,
            )
        except Exception:
            pass
        return 4
    if exc is not None:
        _log_drive(f"[磁盘] GetDriveTypeW 异常 {letter}: {exc!r}")
        return 3
    try:
        return int(dtype)
    except Exception:
        return 3


def _drive_entry(letter: str, dtype: int | None = None) -> dict | None:
    """探测单个盘符。网络盘/冷却中的盘只做最轻量检查。"""
    letter = (letter or "").upper()[:1]
    if not letter:
        return None
    root = f"{letter}:\\"
    type_name = _drive_type_name(dtype) if dtype is not None else "磁盘"
    # 休眠后网盘最容易堵死：冷却期内直接跳过，避免再开僵尸探测线程。
    if _drive_is_bad(letter):
        # 冷却跳过也要留痕，否则看起来像「盘突然没了」。
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_probe_cooldown_skip",
                key=f"drive_cooldown|{letter}",
                interval=30.0,
                force=True,
                letter=f"{letter}:",
                type=type_name,
            )
        except Exception:
            _log_drive(f"[磁盘] 冷却中跳过 {letter}: type={type_name}")
        return None
    # 网络盘（dtype=4）唤醒后常永久卡住；只做带超时的 isdir，拿不到就跳过。
    quick_only = dtype == 4

    def probe() -> dict | None:
        try:
            if not os.path.isdir(root):
                return None
        except OSError:
            return None
        free_h = total_h = ""
        label = ""
        if not quick_only:
            try:
                usage = shutil.disk_usage(root)
                free_h = _fmt_bytes(usage.free)
                total_h = _fmt_bytes(usage.total)
            except OSError:
                pass
            try:
                label = _volume_label(root)
            except Exception:
                label = ""
        return {
            "letter": f"{letter}:",
            "path": root,
            "label": label or "",
            "type": type_name,
            "free_h": free_h,
            "total_h": total_h,
            "display": f"{letter}: {label}" if label else f"{letter}:",
        }

    timeout = 0.6 if quick_only else _DRIVE_PROBE_TIMEOUT_S
    entry, timed_out, exc = _call_with_timeout(probe, timeout, default=None)
    if timed_out:
        _mark_drive_bad(letter)
        _log_drive(
            f"[磁盘] 探测超时已跳过 {letter}: "
            f"type={type_name} timeout={timeout:.1f}s"
            f"（常见于休眠唤醒后的网盘/U 盘）"
        )
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_probe_timeout",
                key=f"drive_timeout|{letter}",
                interval=10.0,
                force=True,
                letter=f"{letter}:",
                type=type_name,
                timeout_s=timeout,
            )
        except Exception:
            pass
        return None
    if exc is not None:
        _mark_drive_bad(letter)
        _log_drive(f"[磁盘] 探测异常已跳过 {letter}: type={type_name} err={exc!r}")
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_probe_error",
                key=f"drive_error|{letter}",
                interval=10.0,
                force=True,
                letter=f"{letter}:",
                type=type_name,
                error=repr(exc),
            )
        except Exception:
            pass
        return None
    return entry


def _mounted_entry(path: Path, label: str | None = None) -> dict | None:
    """给 POSIX 挂载点或用户媒体目录造一条盘符风格条目。"""
    try:
        path = path.expanduser().resolve()
        if not path.is_dir():
            return None
    except OSError:
        return None
    free_h = total_h = ""
    try:
        usage = shutil.disk_usage(path)
        free_h = _fmt_bytes(usage.free)
        total_h = _fmt_bytes(usage.total)
    except OSError:
        pass
    name = label or path.name or str(path)
    return {
        "letter": name,
        "path": str(path),
        "label": name,
        "type": "目录" if path.is_relative_to(Path.home()) else "挂载卷",
        "free_h": free_h,
        "total_h": total_h,
        "display": name,
    }


def _enumerate_drives(budget_s: float | None = None) -> list[dict]:
    """真正枚举盘符；受 wall-clock budget 约束，超时返回已收集到的部分结果。"""
    started = time.monotonic()
    budget = float(_DRIVE_ENUM_BUDGET_S if budget_s is None else budget_s)
    drives: list[dict] = []
    seen: set[str] = set()

    def remaining() -> float:
        return budget - (time.monotonic() - started)

    def add(entry: dict | None) -> None:
        if not entry:
            return
        key = _path_key(str(entry.get("path") or ""))
        if not key or key in seen:
            return
        seen.add(key)
        drives.append(entry)

    def budget_exceeded(stage: str) -> bool:
        if remaining() > 0:
            return False
        _log_drive(
            f"[磁盘] 枚举预算耗尽 stage={stage} "
            f"budget={budget:.1f}s got={len(drives)}（休眠唤醒后避免堵死首页）"
        )
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_enum_budget_exceeded",
                key="drive_enum_budget",
                interval=15.0,
                force=True,
                stage=stage,
                budget_s=budget,
                drives=len(drives),
            )
        except Exception:
            pass
        return True

    if sys.platform == "win32":
        try:
            import ctypes

            bitmask = int(ctypes.windll.kernel32.GetLogicalDrives())
            for i, letter in enumerate(string.ascii_uppercase):
                if budget_exceeded(f"win_letter_{letter}"):
                    break
                if not (bitmask & (1 << i)):
                    continue
                root = f"{letter}:\\"
                dtype = _get_drive_type(root)
                # 1=无效 5=光驱 跳过；类型超时会标成网络盘并进入冷却
                if dtype in (1, 5):
                    continue
                if _drive_is_bad(letter) and dtype == 4:
                    continue
                add(_drive_entry(letter, dtype))
        except Exception as e:
            _log_drive(f"[磁盘] GetLogicalDrives 失败: {e}")

        if not drives and remaining() > 0:
            for letter in string.ascii_uppercase:
                if budget_exceeded(f"win_fallback_{letter}"):
                    break
                add(_drive_entry(letter, 3))
    elif sys.platform == "darwin":
        for folder_name in ("Movies", "Videos"):
            if budget_exceeded(f"darwin_{folder_name}"):
                break
            add(_mounted_entry(Path.home() / folder_name, folder_name))
        volumes = Path("/Volumes")
        if volumes.is_dir() and remaining() > 0:
            try:
                for p in sorted(volumes.iterdir(), key=lambda item: item.name.casefold()):
                    if budget_exceeded("darwin_volumes"):
                        break
                    try:
                        if p.resolve() == Path("/").resolve():
                            continue
                    except OSError:
                        pass
                    add(_mounted_entry(p))
            except OSError:
                pass
    else:
        for base in (Path("/media"), Path("/mnt")):
            if budget_exceeded(f"posix_{base}"):
                break
            if not base.is_dir():
                continue
            try:
                for p in sorted(base.iterdir()):
                    if budget_exceeded(f"posix_iter_{base}"):
                        break
                    add(_mounted_entry(p))
            except OSError:
                continue

    elapsed_ms = (time.monotonic() - started) * 1000.0
    try:
        from vg.diagnostics import emit

        emit(
            "PERF",
            "drive_enum_done",
            force=elapsed_ms >= 500.0,
            elapsed_ms=f"{elapsed_ms:.1f}",
            drives=len(drives),
            budget_s=budget,
        )
    except Exception:
        pass
    _log_drive(f"[磁盘] 枚举完成 drives={len(drives)} elapsed_ms={elapsed_ms:.1f}")
    return drives


def _store_drives_cache(rows: list[dict]) -> list[dict]:
    global _DRIVES_CACHE, _DRIVES_CACHE_AT
    copied = [dict(row) for row in rows]
    with _DRIVES_CACHE_LOCK:
        _DRIVES_CACHE = [dict(row) for row in copied]
        _DRIVES_CACHE_AT = time.monotonic()
    return [dict(row) for row in copied]


def _refresh_drives_background() -> None:
    global _DRIVES_REFRESHING
    try:
        rows = _enumerate_drives(_DRIVE_ENUM_BUDGET_S)
        _store_drives_cache(rows)
    except Exception as exc:
        _log_drive(f"[磁盘] 后台刷新失败: {exc!r}")
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "drive_enum_refresh_failed",
                key="drive_refresh_failed",
                interval=30.0,
                force=True,
                error=repr(exc),
            )
        except Exception:
            pass
    finally:
        with _DRIVES_CACHE_LOCK:
            _DRIVES_REFRESHING = False


def list_drives_info(*, force: bool = False) -> list[dict]:
    """供前端选择的磁盘/媒体目录列表。

    有缓存时立刻返回（过期则后台刷新）；无缓存时同步枚举但有 2s 预算。
    休眠唤醒后绝不能在 waitress 线程里对 GetDriveTypeW/isdir 无限等待。
    """
    global _DRIVES_REFRESHING
    now = time.monotonic()
    with _DRIVES_CACHE_LOCK:
        cached = (
            [dict(row) for row in _DRIVES_CACHE]
            if _DRIVES_CACHE is not None
            else None
        )
        age = (now - _DRIVES_CACHE_AT) if cached is not None else None
        refreshing = _DRIVES_REFRESHING

    if cached is not None and not force:
        fresh = age is not None and age < _DRIVES_CACHE_TTL_S
        if fresh:
            return cached
        # 过期缓存：立刻返回，后台刷新。首页 GET / 不能等枚举。
        if not refreshing:
            with _DRIVES_CACHE_LOCK:
                if not _DRIVES_REFRESHING:
                    _DRIVES_REFRESHING = True
                    threading.Thread(
                        target=_refresh_drives_background,
                        daemon=True,
                        name="drive-refresh",
                    ).start()
            try:
                from vg.diagnostics import emit_rate_limited

                emit_rate_limited(
                    "INFO",
                    "drive_enum_stale_served",
                    key="drive_stale_served",
                    interval=20.0,
                    force=True,
                    age_s=round(float(age or 0.0), 1),
                    drives=len(cached),
                )
            except Exception:
                pass
        return cached

    # 无缓存或 force：同步枚举，但有预算。
    rows = _enumerate_drives(_DRIVE_ENUM_BUDGET_S)
    return _store_drives_cache(rows)


def list_lan_ipv4() -> list[str]:
    """本机局域网 IPv4（用于分享提示）。"""
    ips: list[str] = []
    try:
        import socket
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    # UDP 探测默认出口网卡
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.insert(0, ip)
        finally:
            s.close()
    except Exception:
        pass
    return ips


def list_ready_drives() -> list[Path]:
    """列出本机可用硬盘盘符。"""
    return [Path(d["path"]) for d in list_drives_info()]


def check_is_dir(
    path: str | Path | None, *, timeout_s: float = 1.5
) -> tuple[bool, str]:
    """带超时的目录探测。

    返回 ``(is_dir, status)``，status 为 ``ok`` / ``empty`` / ``missing`` /
    ``timeout`` / ``error``。调用方应用 status 区分「真不存在」和「休眠后卡住」。
    """
    if not path:
        return False, "empty"

    def probe() -> bool:
        try:
            return Path(path).expanduser().is_dir()
        except OSError:
            return False

    ok, timed_out, exc = _call_with_timeout(probe, timeout_s, default=False)
    if timed_out:
        _log_drive(f"[磁盘] is_dir 超时已当作不存在: {path} timeout={timeout_s:.1f}s")
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "path_is_dir_timeout",
                key=f"is_dir_timeout|{path}",
                interval=15.0,
                force=True,
                path=str(path),
                timeout_s=timeout_s,
            )
        except Exception:
            pass
        return False, "timeout"
    if exc is not None:
        _log_drive(f"[磁盘] is_dir 异常已当作不存在: {path} err={exc!r}")
        try:
            from vg.diagnostics import emit_rate_limited

            emit_rate_limited(
                "WARN",
                "path_is_dir_error",
                key=f"is_dir_error|{path}",
                interval=15.0,
                force=True,
                path=str(path),
                error=repr(exc),
            )
        except Exception:
            pass
        return False, "error"
    return (True, "ok") if ok else (False, "missing")


def safe_is_dir(path: str | Path | None, *, timeout_s: float = 1.5) -> bool:
    """带超时的 ``Path.is_dir()``。休眠后离线根目录上的裸 is_dir 可能堵死请求线程。"""
    ok, _status = check_is_dir(path, timeout_s=timeout_s)
    return ok


def load_prefs() -> dict:
    try:
        if PREFS_FILE.exists():
            data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_prefs(**kwargs) -> None:
    try:
        VGDATA_DIR.mkdir(parents=True, exist_ok=True)
        prefs = load_prefs()
        prefs.update({k: v for k, v in kwargs.items() if v is not None})
        PREFS_FILE.write_text(
            json.dumps(prefs, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as e:
        log(f"[偏好] 保存失败: {e}")


def default_scan_root() -> Path:
    """优先上次打开的目录；否则选择安全的默认媒体目录。"""
    prefs = load_prefs()
    last = (prefs.get("last_root") or "").strip()
    if last:
        try:
            p = Path(last)
            # 上次目录若在休眠后离线网盘上，裸 is_dir 会堵启动；用带超时探测。
            if safe_is_dir(p):
                log(f"[偏好] 使用上次目录: {p}")
                return p
        except OSError:
            pass
    drives = list_ready_drives()
    if not drives:
        raise SystemExit("未检测到可用硬盘")
    if sys.platform == "darwin":
        movies = (Path.home() / "Movies").resolve()
        default_drive = movies if movies in drives else drives[0]
    else:
        default_drive = drives[-1]
    print(f"检测到磁盘/目录: {', '.join(str(d) for d in drives)}")
    print(f"默认扫描: {default_drive}")
    if len(drives) == 1 and str(default_drive).upper().startswith("C:"):
        print("提示: 当前只有 C 盘，整盘扫描可能较慢，且会跳过 Windows 系统目录。")
        print('      若视频在子文件夹，建议指定目录: python app.py "C:\\Videos"')
    return default_drive
