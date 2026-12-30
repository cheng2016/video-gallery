# -*- coding: utf-8 -*-
"""ffmpeg discovery, probing, thumbnails, metadata enrichment."""
from __future__ import annotations

import sys


import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from vg import scan_status
from vg.cache import (
    thumb_path,
)
from vg.privacy import (
    pack_thumb_bytes,
    probe_audio_enabled,
    probe_duration_enabled,
    unpack_thumb_bytes,
)
from vg.config import (
    BROWSER_FRIENDLY_AUDIO,
    MIN_VIDEO_FILE_BYTES,
    PROBE_META_VER,
)
from vg import state as _state
from vg.state import STATE, _meta_lock
from vg.schema import PROBE_RESULT_FIELDS, THUMB_RESULT_FIELDS, media_item_signature, media_source_unchanged
from vg.util import (
    _clear_path_attrs_windows,
    format_duration,
    log,
    meta_worker_count,
    resolve_under_root,
    resolve_video_path,
)

def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    if sys.platform == "darwin":
        # Finder 启动的进程通常没有 Homebrew/MacPorts 的 shell PATH。
        candidates = [
            "/opt/homebrew/bin/ffmpeg",  # Apple Silicon Homebrew
            "/usr/local/bin/ffmpeg",     # Intel Homebrew
            "/opt/local/bin/ffmpeg",     # MacPorts
        ]
    else:
        candidates = [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
        ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def probe_duration(ffmpeg: str, path: Path) -> float | None:
    info = probe_media_info(ffmpeg, path)
    if not info.get("ok"):
        return None
    dur = info.get("duration")
    return float(dur) if dur else None


def _parse_bitrate(raw) -> int | None:
    """ffprobe bit_rate is bits/sec. Ignore N/A and non-positive values."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.upper() in ("N/A", "NAN"):
        return None
    try:
        value = int(float(text))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def parse_frame_rate(raw) -> float | None:
    """Parse ffprobe r_frame_rate / avg_frame_rate strings like '60/1'."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in ("0/0", "N/A", "nan"):
        return None
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            num, den = float(num_s), float(den_s)
            if den == 0:
                return None
            value = num / den
        else:
            value = float(text)
        if value <= 0 or value > 240:
            return None
        return value
    except (TypeError, ValueError):
        return None


def is_2k_or_4k(width, height) -> bool:
    """True for 1440p / 2K / 4K class resolutions (by width or height)."""
    try:
        w = int(width or 0)
        h = int(height or 0)
    except (TypeError, ValueError):
        return False
    return w >= 2560 or h >= 1440


HIGH_FPS_CLASSES = (60, 90, 120)
FPS_TARGET_PRESETS = (15, 20, 24, 25, 30, 48, 50, 60, 72, 90, 100, 120)
_HIGH_FPS_TOLERANCE = 3.0


def classify_high_fps(fps) -> int | None:
    """Map 59.94/60, 90, 119.88/120 to a transcode class; else None."""
    try:
        value = float(fps)
    except (TypeError, ValueError):
        return None
    for cls in HIGH_FPS_CLASSES:
        if abs(value - cls) <= _HIGH_FPS_TOLERANCE:
            return cls
    return None


def fps_can_halve_to_30(fps) -> bool:
    """True when source is 60/90/120-class high fps (button eligible)."""
    return classify_high_fps(fps) is not None


def fps_target_choices(fps) -> list[int]:
    """Lower-rate presets strictly below the source."""
    try:
        src = float(fps)
    except (TypeError, ValueError):
        return []
    return [t for t in FPS_TARGET_PRESETS if t < src - 0.5]


SCALE_PRESETS = (1080, 720)


def scale_choices(width=None, height=None) -> list[int]:
    """Heights the source can downscale to (already-smaller sizes omitted)."""
    try:
        h = int(height or 0)
    except (TypeError, ValueError):
        return []
    return [s for s in SCALE_PRESETS if h > s + 8]


def normalize_target_fps(src_fps, target_fps, default: int = 30) -> int | None:
    """Return a valid integer target strictly below source, or None."""
    choices = fps_target_choices(src_fps)
    try:
        src = float(src_fps)
    except (TypeError, ValueError):
        return None
    if target_fps is None or target_fps == "":
        if default in choices:
            return default
        return choices[0] if choices else None
    try:
        target = int(round(float(target_fps)))
    except (TypeError, ValueError):
        return None
    if target in choices:
        return target
    if 1 <= target < src - 0.5:
        return target
    return None


def fps_gate_reason(
    *,
    width=None,
    height=None,
    fps=None,
    has_ffmpeg: bool = True,
    stream_like: bool = False,
) -> str:
    """Explain why fps30 is/isn't offered. Used by API payload + logs.

    Media-specific reasons (resolution/fps) are checked before ``no_ffmpeg`` so
    a 4K@30 file reports ``fps_too_low`` even when ffmpeg is missing — that is
    the user-facing reason the button stays gray.
    """
    if stream_like:
        return "stream_like"
    if not (width or height):
        return "no_video_meta"
    if not is_2k_or_4k(width, height):
        return "not_2k_or_4k"
    if fps is None:
        return "no_fps"
    if not fps_can_halve_to_30(fps):
        return "fps_too_low"
    if not has_ffmpeg:
        return "no_ffmpeg"
    return "ok"


def _probe_log_tag(
    *,
    include_duration: bool = False,
    include_audio: bool = False,
    include_video_meta: bool = False,
) -> str:
    """Log prefix for the actual ffprobe dimensions, not a catch-all."""
    if include_video_meta and (include_duration or include_audio):
        return "[媒体探测]"
    if include_video_meta:
        return "[帧率探测]"
    if include_duration and include_audio:
        return "[元数据探测]"
    if include_duration:
        return "[时长探测]"
    if include_audio:
        return "[音轨探测]"
    return "[媒体探测]"


def probe_media_info(
    ffmpeg: str,
    path: Path,
    *,
    include_duration: bool = True,
    include_audio: bool = True,
    include_video_meta: bool = False,
) -> dict:
    """Run one ffprobe for the requested dimensions.

    Duration, audio codec, and video width/height/fps/codec/bitrate can be
    collected in the same process. Callers that already decided to probe should
    request every missing dimension together.
    """
    from vg.diagnostics import emit, error

    started = time.perf_counter()

    def failed(reason: str, **fields) -> dict:
        emit(
            "WARN",
            "media_probe_failed",
            force=True,
            path=path,
            reason=reason,
            include_duration=include_duration,
            include_audio=include_audio,
            include_video_meta=include_video_meta,
            elapsed_ms=f"{(time.perf_counter() - started) * 1000.0:.1f}",
            **fields,
        )
        return {"ok": False, "err": reason[:120]}

    if not path or not path.is_file():
        return failed("文件不存在")
    ffprobe = _ffprobe_path(ffmpeg)
    if not ffprobe:
        return failed("未找到 ffprobe")
    try:
        stream_fields = ["index", "codec_type"]
        if include_audio or include_video_meta:
            stream_fields.append("codec_name")
        if include_video_meta:
            stream_fields.extend(
                ["width", "height", "r_frame_rate", "avg_frame_rate", "bit_rate"]
            )
        entries = [f"stream={','.join(stream_fields)}"]
        format_fields: list[str] = []
        if include_duration:
            format_fields.append("duration")
        if include_video_meta:
            format_fields.append("bit_rate")
        if format_fields:
            entries.append("format=" + ",".join(format_fields))
        cmd = [ffprobe, "-v", "error"]
        for entry in entries:
            cmd.extend(["-show_entries", entry])
        cmd.extend(["-of", "json", str(path)])
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if sys.platform == "win32"
            else 0
        )
        # Bulk probes run after scan; keep them below the web UI / player.
        if sys.platform == "win32":
            creationflags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        r = subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=25,
            creationflags=creationflags,
        )
        err = (r.stderr or "").strip()
        if r.returncode != 0:
            reason = (err or "ffprobe 失败")[:120]
            return failed(reason, returncode=r.returncode, stderr=err[-500:])
        payload = json.loads(r.stdout or "{}") if r.stdout else {}
        streams = payload.get("streams") or []
        has_video = False
        audio_codec = ""
        video_codec = ""
        width = None
        height = None
        fps = None
        video_bitrate = None
        for s in streams:
            ctype = (s.get("codec_type") or "").lower()
            cname = (s.get("codec_name") or "").lower().strip()
            if ctype == "video":
                has_video = True
                if include_video_meta and not video_codec and cname:
                    video_codec = cname
                if include_video_meta and width is None:
                    try:
                        w = int(s.get("width") or 0)
                        h = int(s.get("height") or 0)
                    except (TypeError, ValueError):
                        w, h = 0, 0
                    if w > 0 and h > 0:
                        width, height = w, h
                        video_bitrate = _parse_bitrate(s.get("bit_rate"))
                    fps = parse_frame_rate(s.get("avg_frame_rate")) or parse_frame_rate(
                        s.get("r_frame_rate")
                    )
            elif ctype == "audio" and not audio_codec and cname:
                audio_codec = cname
        if not has_video:
            return failed("无视频流", stream_count=len(streams))
        result = {"ok": True}
        fmt = payload.get("format") or {}
        if include_duration and fmt.get("duration"):
            try:
                d = float(fmt["duration"])
                if d > 0:
                    result["duration"] = d
            except (TypeError, ValueError):
                pass
        if include_audio:
            result["audio_codec"] = audio_codec
            result["audio_hard"] = (
                bool(audio_codec) and audio_codec not in BROWSER_FRIENDLY_AUDIO
            )
        if include_video_meta:
            if width is not None:
                result["width"] = width
            if height is not None:
                result["height"] = height
            if fps is not None:
                result["fps"] = round(fps, 3)
            result["video_codec"] = video_codec
            # Container rate first; many VBR files omit the video-stream rate.
            bitrate = _parse_bitrate(fmt.get("bit_rate")) or video_bitrate or 0
            if not bitrate:
                dur = result.get("duration")
                if not dur and fmt.get("duration"):
                    try:
                        dur = float(fmt["duration"])
                    except (TypeError, ValueError):
                        dur = None
                if dur and float(dur) > 0:
                    try:
                        size = path.stat().st_size
                    except OSError:
                        size = 0
                    if size > 0:
                        bitrate = int(round(size * 8 / float(dur)))
            result["bitrate"] = int(bitrate or 0)
            result["probe_video_meta_done"] = True
        if include_duration or include_audio or include_video_meta:
            parts = [f"{_probe_log_tag(include_duration=include_duration, include_audio=include_audio, include_video_meta=include_video_meta)} ffprobe ok path={path.name}"]
            if include_video_meta:
                parts.append(
                    f"{width or 0}x{height or 0}@"
                    f"{result.get('fps') if result.get('fps') is not None else '-'} "
                    f"vcodec={video_codec or '-'} "
                    f"bitrate={result.get('bitrate') or '-'}"
                )
            else:
                parts.append("video=(skip)")
            if include_audio:
                parts.append(f"acodec={audio_codec or '-'}")
            else:
                parts.append("audio=(skip)")
            if include_duration:
                dur = result.get("duration")
                parts.append(f"duration={dur if dur else '-'}")
            log(" ".join(parts))
        from vg.diagnostics import aggregate

        aggregate("media_probe_ok", (time.perf_counter() - started) * 1000.0)
        return result
    except subprocess.TimeoutExpired as exc:
        return failed("探测超时", timeout=exc.timeout)
    except Exception as e:
        error(
            "media_probe_exception",
            e,
            path=path,
            include_duration=include_duration,
            include_audio=include_audio,
            include_video_meta=include_video_meta,
        )
        return {"ok": False, "err": str(e)[:120]}


def _ffprobe_path(ffmpeg: str) -> str:
    ffprobe = ffmpeg.replace("ffmpeg", "ffprobe").replace("ffmpeg.exe", "ffprobe.exe")
    if not os.path.isfile(ffprobe):
        ffprobe = shutil.which("ffprobe") or ""
    return ffprobe


def make_thumbnail(
    ffmpeg: str,
    video: Path,
    out: Path,
    seek: float = 3.0,
    force: bool = False,
    *,
    background: bool = False,
    burst: bool = False,
) -> bool:
    """截帧写入预览图 out（.vgt；按隐私设置加密或明文）。有效缓存则跳过；force 或损坏则重建。"""
    from vg.diagnostics import emit, error

    started = time.perf_counter()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        error("thumbnail_output_dir_failed", exc, video=video, output=out)
        return False
    _clear_path_attrs_windows(out)
    if out.exists() and not force:
        try:
            raw = unpack_thumb_bytes(out.read_bytes())
            if raw and raw[:2] == b"\xff\xd8" and len(raw) > 100:
                return True
            emit(
                "WARN",
                "thumbnail_existing_invalid",
                force=True,
                video=video,
                output=out,
                action="delete_and_regenerate",
            )
            out.unlink(missing_ok=True)
        except OSError as exc:
            error("thumbnail_existing_read_failed", exc, video=video, output=out)
    elif out.exists() and force:
        try:
            out.unlink(missing_ok=True)
        except OSError as exc:
            error("thumbnail_force_delete_failed", exc, video=video, output=out)
            return False

    if not video.is_file():
        emit(
            "WARN",
            "thumbnail_source_missing",
            force=True,
            video=video,
            output=out,
        )
        return False

    tmp = out.with_suffix(".tmp.jpg")
    attempts: list[str] = []
    no_video_stream = False
    corrupted_input = False
    try:
        seeks = [seek]
        fallbacks = (1.0, 0.0) if background else (1.0, 0.0, 10.0, 30.0)
        for fallback in fallbacks:
            if abs(fallback - seek) > 0.05:
                seeks.append(fallback)
        for ss in seeks:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            try:
                polite = background and not burst
                thread_args = ["-threads", "1"] if (background or burst) else []
                cmd = [
                    ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                    *thread_args, "-ss", str(ss), "-i", str(video),
                    "-frames:v", "1", "-an", "-sn", "-dn",
                    "-vf", "scale=480:-2", *thread_args,
                    "-q:v", "4", str(tmp),
                ]
                run_cmd = cmd
                if polite and sys.platform != "win32":
                    nice = shutil.which("nice")
                    if nice:
                        run_cmd = [nice, "-n", "10", *cmd]
                creationflags = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    if sys.platform == "win32"
                    else 0
                )
                if polite and sys.platform == "win32":
                    creationflags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
                r = subprocess.run(
                    run_cmd,
                    capture_output=True,
                    timeout=25 if background else 60,
                    creationflags=creationflags,
                )
                if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                    raw = tmp.read_bytes()
                    if not (raw[:2] == b"\xff\xd8"):
                        attempts.append(f"seek={ss}:invalid_jpeg bytes={len(raw)}")
                        continue
                    _clear_path_attrs_windows(out)
                    out.write_bytes(pack_thumb_bytes(raw))
                    from vg.diagnostics import aggregate

                    aggregate(
                        "thumbnail_generated",
                        (time.perf_counter() - started) * 1000.0,
                    )
                    return True
                stderr = (r.stderr or b"").decode("utf-8", errors="replace").strip()
                attempts.append(
                    f"seek={ss}:exit={r.returncode}:"
                    f"{stderr[-500:] if stderr else 'no_output'}"
                )
                # Audio-only containers are still valid media files, but they
                # cannot produce a video frame.  Retrying different seek
                # positions only starts more ffmpeg processes and repeats the
                # same failure (as seen for audio-only .mp4 files in scans).
                stderr_lower = stderr.casefold()
                if (
                    "output file does not contain any stream" in stderr_lower
                    or "matches no streams" in stderr_lower
                    or "no video stream" in stderr_lower
                ):
                    emit(
                        "WARN",
                        "thumbnail_source_no_video_stream",
                        force=True,
                        video=video,
                        output=out,
                        elapsed_ms=f"{(time.perf_counter() - started) * 1000.0:.1f}",
                        attempt=f"seek={ss}",
                        reason="no_video_stream",
                    )
                    no_video_stream = True
                    break
                # Corrupted / truncated containers: retrying another seek point
                # only starts more ffmpeg processes and repeats the same failure.
                if (
                    "invalid data found when processing input" in stderr_lower
                    or "moov atom not found" in stderr_lower
                    or "error opening input" in stderr_lower
                ):
                    emit(
                        "WARN",
                        "thumbnail_source_corrupted",
                        force=True,
                        video=video,
                        output=out,
                        elapsed_ms=f"{(time.perf_counter() - started) * 1000.0:.1f}",
                        attempt=f"seek={ss}",
                        reason="invalid_input",
                    )
                    no_video_stream = True
                    corrupted_input = True
                    break
            except subprocess.TimeoutExpired as exc:
                attempts.append(f"seek={ss}:timeout={exc.timeout}s")
            except Exception as exc:
                attempts.append(f"seek={ss}:exception={type(exc).__name__}:{exc}")
                continue
        if corrupted_input:
            # Keep the specific source-corruption event above, and also emit
            # the generic failure event expected by aggregate log analysis.
            # Audio-only files intentionally remain source_no_video_stream
            # only, because that is a valid non-video container diagnosis.
            emit(
                "WARN",
                "thumbnail_generation_failed",
                force=True,
                video=video,
                output=out,
                elapsed_ms=f"{(time.perf_counter() - started) * 1000.0:.1f}",
                attempts=" || ".join(attempts),
                reason="invalid_input",
                background=background,
                burst=burst,
            )
        elif not no_video_stream:
            emit(
                "WARN",
                "thumbnail_generation_failed",
                force=True,
                video=video,
                output=out,
                elapsed_ms=f"{(time.perf_counter() - started) * 1000.0:.1f}",
                attempts=" || ".join(attempts),
                background=background,
                burst=burst,
            )
        return False
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as exc:
            error("thumbnail_temp_cleanup_failed", exc, temp=tmp, video=video)


def save_thumbnail_jpeg(out: Path, jpeg_bytes: bytes) -> bool:
    """把 JPEG 写入预览图文件（按隐私设置加密或明文）。"""
    if not jpeg_bytes or jpeg_bytes[:2] != b"\xff\xd8":
        from vg.diagnostics import emit

        emit(
            "WARN",
            "thumbnail_jpeg_rejected",
            force=True,
            output=out,
            reason="invalid_jpeg_header",
            bytes=len(jpeg_bytes or b""),
        )
        return False
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        _clear_path_attrs_windows(out)
        out.write_bytes(pack_thumb_bytes(jpeg_bytes))
        return True
    except OSError as exc:
        from vg.diagnostics import error

        error("thumbnail_jpeg_write_failed", exc, output=out, bytes=len(jpeg_bytes))
        return False


def _first_media_from_m3u8(playlist: Path) -> Path | None:
    try:
        text = playlist.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if re.match(r"https?://", s, re.I):
            continue
        cand = (playlist.parent / s.split("?")[0]).resolve()
        try:
            if cand.is_file():
                if cand.suffix.lower() == ".m3u8":
                    nested = _first_media_from_m3u8(cand)
                    if nested:
                        return nested
                    continue
                return cand
        except OSError:
            continue
    return None


def _video_file_for_thumb(item: dict) -> Path | None:
    """取可用于截帧的实体文件（TS 合集用第一段；m3u8 解析首个媒体）。"""
    from vg.disk_libs import resolve_item_rel, root_for_item

    if not root_for_item(item) and not STATE.get("root"):
        return None
    if item.get("kind") == "ts_set" and item.get("segments"):
        return resolve_item_rel(item, item["segments"][0])
    if item.get("kind") == "m3u8" or (item.get("ext") or "").lower() == ".m3u8":
        pl = resolve_item_rel(item, item.get("rel") or "")
        if pl:
            hit = _first_media_from_m3u8(pl)
            if hit:
                return hit
        return None
    return resolve_item_rel(item, item.get("rel") or "")


def _apply_probe_to_item(
    item: dict,
    info: dict,
    *,
    include_duration: bool = True,
    include_audio: bool = True,
    include_video_meta: bool = False,
) -> None:
    item["probe_ver"] = PROBE_META_VER
    if include_duration:
        item["probe_duration_done"] = True
    if include_audio:
        item["probe_audio_done"] = True
    if info.get("ok"):
        item.pop("bad", None)
        item.pop("bad_reason", None)
        if include_duration:
            dur = info.get("duration")
            if dur:
                item["duration"] = dur
                item["duration_h"] = format_duration(dur)
        if include_audio and "audio_codec" in info:
            ac = (info.get("audio_codec") or "").lower().strip()
            item["audio_codec"] = ac
            item["audio_hard"] = bool(info.get("audio_hard")) if "audio_hard" in info else (
                bool(ac) and ac not in BROWSER_FRIENDLY_AUDIO
            )
        if include_video_meta:
            if info.get("width"):
                item["width"] = int(info["width"])
            if info.get("height"):
                item["height"] = int(info["height"])
            if info.get("fps") is not None:
                try:
                    item["fps"] = float(info["fps"])
                except (TypeError, ValueError):
                    pass
            if "video_codec" in info:
                item["video_codec"] = str(info.get("video_codec") or "").strip().lower()
            if "bitrate" in info:
                try:
                    item["bitrate"] = max(0, int(float(info.get("bitrate") or 0)))
                except (TypeError, ValueError):
                    item["bitrate"] = 0
            elif item.get("width") or item.get("height"):
                item["bitrate"] = 0
            if not item.get("bitrate"):
                try:
                    dur = float(item.get("duration") or info.get("duration") or 0)
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    dur, size = 0.0, 0
                if dur > 0 and size > 0:
                    item["bitrate"] = int(round(size * 8 / dur))
            # Only mark done when we actually got resolution; otherwise allow retry.
            if item.get("width") or item.get("height"):
                item["probe_video_meta_done"] = True
            else:
                item.pop("probe_video_meta_done", None)
                log(
                    f"[帧率探测] 探测成功但无分辨率 "
                    f"path={info.get('path') or item.get('rel')} "
                    f"err=missing_width_height"
                )
    else:
        # Video-meta-only probes must not mark the whole item bad: playback can
        # still work, and this probe is optional / on-demand.
        if include_duration or include_audio:
            item["bad"] = True
            item["bad_reason"] = info.get("err") or "无法读取"
        if include_video_meta:
            # Failed on-demand fps probe: do NOT stick "done", so next open retries.
            item.pop("probe_video_meta_done", None)
        log(
            f"{_probe_log_tag(include_duration=include_duration, include_audio=include_audio, include_video_meta=include_video_meta)} "
            f"失败 vid={item.get('id') or ''} "
            f"rel={item.get('rel') or ''} err={info.get('err') or 'unknown'}"
        )


def _item_probe_path(item: dict) -> Path | None:
    from vg.disk_libs import resolve_item_rel

    thumb_src = _video_file_for_thumb(item)
    if thumb_src and thumb_src.is_file():
        return thumb_src
    rel = item.get("rel") or ""
    if rel:
        return resolve_item_rel(item, rel)
    return None


_player_probe_lock = threading.Lock()
_player_probe_inflight: set[str] = set()


def _player_probe_key(vid: str, root: str | None) -> str:
    return f"{(root or '').strip().casefold()}::{vid}"


def remember_cached_bitrate(item: dict) -> bool:
    """Store bitrate from size and duration when picture meta is already cached.

    This avoids a second ffprobe on files probed before bitrate was recorded.
    It does not read the file and does not advance the library generation.
    """
    if not isinstance(item, dict) or "bitrate" in item:
        return False
    if not item.get("probe_video_meta_done"):
        return False
    if not (item.get("width") or item.get("height")) or "video_codec" not in item:
        return False
    try:
        dur = float(item.get("duration") or 0)
        size = int(item.get("size") or 0)
    except (TypeError, ValueError):
        return False
    if dur <= 0 or size <= 0:
        return False
    item["bitrate"] = int(round(size * 8 / dur))
    return True


def _player_video_meta_done(item: dict) -> bool:
    has_dims = bool(item.get("width") or item.get("height"))
    has_codec = "video_codec" in item
    # 0 is a probed-but-unknown rate; a missing key still needs one ffprobe.
    has_bitrate = "bitrate" in item
    return bool(item.get("probe_video_meta_done")) and has_dims and has_codec and has_bitrate


def wants_player_video_meta(item: dict, *, stream_like: bool) -> bool:
    """True when player-open should (re)probe resolution/fps/bitrate/codecs."""
    if stream_like or not isinstance(item, dict):
        return False
    return not (_player_video_meta_done(item) and _audio_already_known(item))


def player_video_meta_pending(vid: str, root: str | None) -> bool:
    with _player_probe_lock:
        return _player_probe_key(vid, root) in _player_probe_inflight


def schedule_player_video_meta_probe(vid: str, root: str | None, ffmpeg: str) -> bool:
    """Start a daemon ffprobe for width/height/fps/bitrate/codecs. Never blocks."""
    if not vid or not ffmpeg:
        log(f"[帧率探测] 无法启动后台线程 vid={vid or '-'} ffmpeg={bool(ffmpeg)}")
        return False
    key = _player_probe_key(vid, root)
    with _player_probe_lock:
        if key in _player_probe_inflight:
            log(f"[帧率探测] 后台已在跑，跳过重复入队 vid={vid} key={key}")
            return False
        _player_probe_inflight.add(key)
    log(f"[帧率探测] 启动后台线程 vid={vid} root={root or ''} key={key}")
    threading.Thread(
        target=_player_video_meta_worker,
        args=(vid, root, ffmpeg, key),
        daemon=True,
        name=f"probe-vmeta-{vid[:8]}",
    ).start()
    return True


def _player_video_meta_worker(vid: str, root: str | None, ffmpeg: str, key: str) -> None:
    from vg.catalog_repository import find_video_by_id
    from vg.disk_libs import patch_library_media_items

    try:
        current = find_video_by_id(vid, prefer_root=root)
        if not current:
            log(f"[帧率探测] 后台跳过：未找到视频 vid={vid}")
            return
        item = media_job_snapshot(current, _item_probe_path(current))
        if item is None:
            return
        if remember_cached_bitrate(item):
            try:
                patch_library_media_items([item], fields=PROBE_RESULT_FIELDS)
            except Exception as exc:
                log(f"[帧率探测] 后台写入推算码率失败 vid={vid}: {exc}")
        path = _item_probe_path(item)
        want_duration = not _duration_already_known(item)
        want_audio = not _audio_already_known(item)
        want_video = not _player_video_meta_done(item)
        log(
            f"[媒体探测] 后台开始 vid={vid} path={path} "
            f"exists={bool(path and path.is_file())} "
            f"want_duration={int(want_duration)} want_video={int(want_video)} "
            f"want_audio={int(want_audio)}"
        )
        if not want_duration and not want_video and not want_audio:
            log(f"[媒体探测] 后台跳过：时长/画面/音轨均已缓存 vid={vid}")
            return
        if not path or not path.is_file() or path.suffix.lower() == ".m3u8":
            log(f"[帧率探测] 后台跳过：无实体文件 vid={vid} path={path}")
            return
        info = probe_media_info(
            ffmpeg,
            path,
            include_duration=want_duration,
            include_audio=want_audio,
            include_video_meta=want_video,
        )
        _apply_probe_to_item(
            item,
            info,
            include_duration=want_duration,
            include_audio=want_audio,
            include_video_meta=want_video,
        )
        saved = False
        try:
            saved = bool(patch_library_media_items([item], fields=PROBE_RESULT_FIELDS))
        except Exception as exc:
            log(f"[帧率探测] 后台写入片库失败 vid={vid}: {exc}")
        log(
            f"[帧率探测] 后台完成 vid={vid} ok={info.get('ok')} "
            f"{item.get('width') or 0}x{item.get('height') or 0}@"
            f"{item.get('fps')} vcodec={item.get('video_codec') or '-'} "
            f"bitrate={item.get('bitrate') or '-'} "
            f"acodec={item.get('audio_codec') or '-'} "
            f"audio_hard={int(bool(item.get('audio_hard')))} "
            f"done={bool(item.get('probe_video_meta_done'))} "
            f"audio_done={bool(item.get('probe_audio_done'))} "
            f"err={info.get('err') or ''} saved={int(saved)}"
        )
        from vg.diagnostics import emit

        emit(
            "INFO",
            "fps_video_meta_probed",
            force=True,
            video_id=vid,
            ok=bool(info.get("ok")),
            width=item.get("width") or 0,
            height=item.get("height") or 0,
            fps=item.get("fps"),
            video_codec=item.get("video_codec") or "",
            audio_codec=item.get("audio_codec") or "",
            bitrate=item.get("bitrate") or 0,
            audio_hard=bool(item.get("audio_hard")),
            err=info.get("err") or "",
            path=str(path),
            background=True,
            saved=saved,
        )
    except Exception as exc:
        from vg.diagnostics import error as diag_error

        diag_error("fps_video_meta_worker_failed", exc, video_id=vid, root=root or "")
        log(f"[帧率探测] 后台异常 vid={vid}: {exc}")
    finally:
        with _player_probe_lock:
            _player_probe_inflight.discard(key)


def _duration_already_known(item: dict) -> bool:
    """True when duration was probed before, or a real duration is already cached."""
    if item.get("probe_duration_done") or item.get("bad"):
        return True
    dur = item.get("duration")
    try:
        return dur is not None and float(dur) > 0
    except (TypeError, ValueError):
        return bool(item.get("duration_h"))


def _audio_already_known(item: dict) -> bool:
    """True when audio was probed before; empty codec still counts as done."""
    if item.get("probe_audio_done") or item.get("bad"):
        return True
    return "audio_codec" in item


def _probe_scope_label(
    *,
    want_duration: bool,
    want_audio: bool,
    want_video_meta: bool = False,
) -> str:
    """Human-readable probe target for logs / UI progress."""
    parts: list[str] = []
    if want_duration:
        parts.append("时长")
    if want_audio:
        parts.append("音轨")
    if want_video_meta:
        parts.append("画面/编码")
    return "+".join(parts) if parts else "无"


def _probe_cpu_label(workers: int) -> str:
    cpus = max(1, os.cpu_count() or 1)
    return f"{workers} 线程 / {cpus} 逻辑核"


def media_job_snapshot(item: dict, path: Path | None) -> dict | None:
    if not media_source_unchanged(item):
        return None
    if not path:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    if item.get("kind") not in ("m3u8", "ts_set"):
        # Older catalog rows (and callers constructing a lightweight item)
        # may not carry the source stat fields yet.  Treat missing fields as
        # unknown and let the probe proceed.  Comparing them with a default
        # zero would make every such row look stale and silently skip the
        # on-demand metadata worker.
        if "size" in item and item.get("size") is not None:
            try:
                if stat.st_size != int(item.get("size")):
                    return None
            except (TypeError, ValueError):
                return None
        if "mtime" in item and item.get("mtime") is not None:
            try:
                if stat.st_mtime != float(item.get("mtime")):
                    return None
            except (TypeError, ValueError):
                return None
    snapshot = dict(item)
    snapshot["_media_source_path"] = str(path)
    snapshot["_media_source_stat"] = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return snapshot


def publish_item_thumbnails(entries: list[tuple[dict, dict, Path]]) -> int:
    """把一批 (条目, 快照, 暂存图) 一次写库并发布。返回写入行数。"""
    from vg.disk_libs import patch_library_media_items

    if not entries:
        return 0
    try:
        saved = patch_library_media_items(
            [snapshot for _item, snapshot, _pending in entries], fields=THUMB_RESULT_FIELDS
        )
        for item, snapshot, pending in entries:
            # 写库成功的行，暂存图已被改名成正式图。
            applied = saved and not (snapshot.get("has_thumb") and pending.exists())
            if applied and media_item_signature(item) == media_item_signature(snapshot) and media_source_unchanged(snapshot):
                for field in THUMB_RESULT_FIELDS:
                    if field in snapshot:
                        item[field] = snapshot[field]
                    else:
                        item.pop(field, None)
        return saved
    finally:
        for _item, _snapshot, pending in entries:
            pending.unlink(missing_ok=True)


def make_item_thumbnail(
    item: dict, ffmpeg: str, cache: Path, *, burst: bool = False, deferred: list | None = None
) -> bool | None:
    """截一张封面。给了 deferred 时只截图，结果放进去由 publish_item_thumbnails 成批写库。"""
    from uuid import uuid4
    from vg.thumbs import clear_thumbnail_failure, mark_thumbnail_failure

    snapshot = media_job_snapshot(item, _video_file_for_thumb(item))
    if snapshot is None:
        return None
    file_id = str(item.get("_thumb_id") or item.get("id") or "")
    out = thumb_path(cache, file_id)
    pending = out.with_name(f".{out.stem}.{uuid4().hex}.pending")
    handed_off = False
    try:
        ok = make_thumbnail(ffmpeg, Path(snapshot["_media_source_path"]), pending, background=True, burst=burst)
        if not media_source_unchanged(snapshot):
            return None
        if ok:
            clear_thumbnail_failure(snapshot)
            snapshot.update(has_thumb=True, thumb=f"{file_id}{out.suffix}")
            snapshot["_thumb_pending_path"] = str(pending)
            snapshot["_thumb_target_path"] = str(out)
        else:
            mark_thumbnail_failure(snapshot, reason=snapshot.get("bad_reason") or "thumbnail_generation_failed")
        if deferred is not None:
            deferred.append((item, snapshot, pending))
            handed_off = True
            return bool(ok)
        saved = publish_item_thumbnails([(item, snapshot, pending)])
        return bool(ok) if saved else None
    finally:
        if not handed_off:
            pending.unlink(missing_ok=True)


def _persist_probed_items(items: list[dict]) -> None:
    if not items:
        return
    from vg.disk_libs import patch_library_media_items

    try:
        saved = patch_library_media_items(items, fields=PROBE_RESULT_FIELDS)
        if saved < len(items):
            from vg.diagnostics import emit
            emit("INFO", "metadata_results_not_applied", force=True,
                 requested=len(items), saved=saved, discarded=len(items) - saved)
    except Exception as e:
        log(f"[元数据] 中途保存失败: {e}")


def _wait_metadata_slot() -> bool:
    from vg.thumb_jobs import pending_thumbnail_jobs

    while _state._scan_lock.locked() or STATE.get("scanning") or STATE.get("updating") or _state.thumb_bulk_running() or pending_thumbnail_jobs():
        if not probe_duration_enabled() and not probe_audio_enabled():
            return False
        scan_status.probe_update(waiting=True)
        time.sleep(0.2)
    scan_status.probe_update(waiting=False)
    return probe_duration_enabled() or probe_audio_enabled()


def _needs_metadata_probe(
    item: dict,
    *,
    want_duration: bool | None = None,
    want_audio: bool | None = None,
) -> bool:
    if want_duration is None:
        want_duration = probe_duration_enabled()
    if want_audio is None:
        want_audio = probe_audio_enabled()
    if not want_duration and not want_audio:
        return False
    duration_done = _duration_already_known(item)
    audio_done = _audio_already_known(item)
    if (not want_duration or duration_done) and (not want_audio or audio_done):
        return False
    kind = item.get("kind") or ""
    if kind == "ts_set" and not item.get("segments"):
        return False
    size = int(item.get("size") or 0)
    if size and size < MIN_VIDEO_FILE_BYTES and kind not in ("m3u8", "ts_set"):
        return False
    return True


def _metadata_reuse_snapshot(
    video: dict,
    *,
    want_duration: bool,
    want_audio: bool,
) -> dict | None:
    """Copyable probe fields from a known good catalog row. Never copies bad marks."""
    if video.get("bad"):
        return None
    out: dict = {}
    if want_duration and _duration_already_known(video):
        dur = video.get("duration")
        try:
            if dur is not None and float(dur) > 0:
                out["duration"] = float(dur)
                if video.get("duration_h"):
                    out["duration_h"] = video["duration_h"]
        except (TypeError, ValueError):
            if video.get("duration_h"):
                out["duration_h"] = video["duration_h"]
        out["probe_duration_done"] = True
    if want_audio and _audio_already_known(video):
        out["audio_codec"] = (video.get("audio_codec") or "").lower().strip()
        if "audio_hard" in video:
            out["audio_hard"] = bool(video.get("audio_hard"))
        else:
            out["audio_hard"] = bool(out["audio_codec"]) and out["audio_codec"] not in BROWSER_FRIENDLY_AUDIO
        out["probe_audio_done"] = True
    if not out:
        return None
    out["probe_ver"] = video.get("probe_ver") if video.get("probe_ver") is not None else PROBE_META_VER
    return out


def build_metadata_source_index(
    *,
    want_duration: bool,
    want_audio: bool,
) -> dict[str, dict]:
    """Build one reusable probe index from memory and persisted catalogs."""
    from vg.thumbs import _iter_memory_videos, thumb_content_keys

    index: dict[str, dict] = {}

    def richer(a: dict, b: dict) -> dict:
        merged = dict(a)
        for key, value in b.items():
            if key not in merged or (key == "duration" and value and not merged.get(key)):
                merged[key] = value
        return merged

    def register(video: dict) -> None:
        snap = _metadata_reuse_snapshot(
            video,
            want_duration=want_duration,
            want_audio=want_audio,
        )
        if not snap:
            return
        for key in thumb_content_keys(video):
            prev = index.get(key)
            index[key] = snap if prev is None else richer(prev, snap)

    for video in _iter_memory_videos():
        register(video)
    persisted = 0
    started = time.perf_counter()
    try:
        from vg.catalog_db import iter_catalog_cache_dirs, load_catalog_videos

        for cache in iter_catalog_cache_dirs():
            cache_rows = load_catalog_videos(cache)
            for video in cache_rows:
                if not isinstance(video, dict):
                    continue
                snap = _metadata_reuse_snapshot(
                    video,
                    want_duration=want_duration,
                    want_audio=want_audio,
                )
                if snap:
                    persisted += 1
                    register(video)
    except Exception as exc:
        log(f"[元数据] 读取 SQLite 持久化复用索引失败: {exc}")
    log(
        f"[元数据] 持久化复用索引完成：条目 {persisted}，键 {len(index)}，"
        f"耗时 {(time.perf_counter() - started) * 1000.0:.1f}ms"
    )
    return index


def _lookup_probe_snapshot(
    item: dict,
    sources: dict[str, dict],
    *,
    want_duration: bool,
    want_audio: bool,
) -> dict | None:
    """Look up a probe snapshot in the already-built batch index.

    Batch enrichment builds the complete SQLite index once.  Falling back to
    ``find_probe_donor`` here would issue one SQLite query for every miss and
    turn a large scan into an accidental N+1 query loop.
    """
    from vg.thumbs import thumb_content_keys

    for key in thumb_content_keys(item):
        found = sources.get(key)
        if found is not None:
            return found

    return None


def reuse_existing_metadata(
    item: dict,
    sources: dict[str, dict],
    *,
    want_duration: bool,
    want_audio: bool,
) -> bool:
    """Adopt duration/audio from another disk's catalog row. No ffprobe."""
    hit = _lookup_probe_snapshot(
        item,
        sources,
        want_duration=want_duration,
        want_audio=want_audio,
    )
    if hit is None:
        return False

    applied = False
    if want_duration and not _duration_already_known(item):
        if "duration" in hit:
            item["duration"] = hit["duration"]
        if hit.get("duration_h"):
            item["duration_h"] = hit["duration_h"]
        if hit.get("probe_duration_done") or hit.get("duration"):
            item["probe_duration_done"] = True
            applied = True
    if want_audio and not _audio_already_known(item):
        if "audio_codec" in hit or hit.get("probe_audio_done"):
            item["audio_codec"] = hit.get("audio_codec") or ""
            if "audio_hard" in hit:
                item["audio_hard"] = bool(hit["audio_hard"])
            item["probe_audio_done"] = True
            applied = True
    if not applied:
        return False
    item["probe_ver"] = hit.get("probe_ver") if hit.get("probe_ver") is not None else PROBE_META_VER
    return not _needs_metadata_probe(
        item,
        want_duration=want_duration,
        want_audio=want_audio,
    )


def adopt_metadata_from_catalog(
    need: list[dict],
    *,
    want_duration: bool,
    want_audio: bool,
) -> tuple[list[dict], int]:
    """Reuse cross-disk probe results. Returns (still_need_ffprobe, reused_count)."""
    if not need:
        return [], 0
    sources = build_metadata_source_index(
        want_duration=want_duration,
        want_audio=want_audio,
    )
    started = time.perf_counter()
    total = len(need)
    leftover: list[dict] = []
    reused: list[dict] = []
    for index, item in enumerate(need, 1):
        scan_status.probe_update(stage="reuse", done=index - 1, total=total)
        if not _wait_metadata_slot():
            break
        item = media_job_snapshot(item, _item_probe_path(item))
        if item is None:
            continue
        if reuse_existing_metadata(
            item,
            sources,
            want_duration=want_duration,
            want_audio=want_audio,
        ):
            reused.append(item)
        else:
            leftover.append(item)
        if index == total or index % 40 == 0:
            log(
                f"[元数据] 跨盘复用检查 {index}/{total}"
                f"（已复用 {len(reused)}，待探测 {len(leftover)}，"
                f"耗时 {(time.perf_counter() - started) * 1000.0:.0f}ms）"
            )
    if reused:
        _persist_probed_items(reused)
        scope = _probe_scope_label(want_duration=want_duration, want_audio=want_audio)
        log(f"[元数据] 跨盘复用 {len(reused)} 个（{scope}），无需重新 ffprobe")
    return leftover, len(reused)


def enrich_metadata_parallel(items: list[dict], label: str = "元数据") -> tuple[int, int]:
    """并行 ffprobe：一次补时长、音轨编码、分辨率/帧率/视频编码。返回 (成功, 失败)。"""
    ffmpeg = STATE.get("ffmpeg")
    if not items or not ffmpeg:
        return 0, 0
    include_duration = probe_duration_enabled()
    include_audio = probe_audio_enabled()
    if not include_duration and not include_audio:
        return 0, 0
    # Same process also fills codecs + picture meta; extra JSON fields are cheap.
    include_duration = True
    include_audio = True
    include_video_meta = True
    total = len(items)
    workers = meta_worker_count(total)
    scope = _probe_scope_label(
        want_duration=include_duration,
        want_audio=include_audio,
        want_video_meta=include_video_meta,
    )
    cpu = _probe_cpu_label(workers)
    STATE["meta_progress"] = f"{label}探测{scope} 0/{total}（{cpu}）…"
    log(f"[元数据] {label}探测{scope}：共 {total} 个，占用 {cpu}")
    from vg.diagnostics import call as diagnostic_call

    diagnostic_call(
        "enrich_metadata_parallel",
        total=total,
        workers=workers,
        scope=scope,
        label=label,
    )
    scan_status.probe_update(stage="probe", done=0, total=total, current="")
    ok_n = fail_n = done = 0
    skipped_n = 0
    lock = threading.Lock()

    def one(item: dict) -> tuple[dict | None, bool, str]:
        name = item.get("name") or item.get("rel") or item.get("id") or "?"
        if not _wait_metadata_slot():
            return None, False, name
        kind = item.get("kind") or ""
        is_stream = kind in ("m3u8", "ts_set") or (item.get("ext") or "").lower() == ".m3u8"
        path = _item_probe_path(item)
        item = media_job_snapshot(item, path)
        if item is None:
            return None, False, name
        scan_status.probe_update(current=str(path))
        # 播放列表：只对真实媒体分片探测；若落到 .m3u8 本身则只记 probe，不标坏
        if is_stream and path.suffix.lower() == ".m3u8":
            item["probe_ver"] = PROBE_META_VER
            if include_duration:
                item["probe_duration_done"] = True
            if include_audio:
                item["probe_audio_done"] = True
                item["audio_codec"] = item.get("audio_codec") or ""
                item["audio_hard"] = False
            return item, True, name
        info = probe_media_info(
            ffmpeg,
            path,
            include_duration=include_duration,
            include_audio=include_audio,
            include_video_meta=include_video_meta and not is_stream,
        )
        _apply_probe_to_item(
            item,
            info,
            include_duration=include_duration,
            include_audio=include_audio,
            include_video_meta=include_video_meta and not is_stream,
        )
        return item, bool(info.get("ok")), name

    dirty: list[dict] = []
    flush_every = 40
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(one, it) for it in items]
            for fut in as_completed(futures):
                item, ok, name = fut.result()
                flush_now: list[dict] = []
                with lock:
                    done += 1
                    if item is None:
                        skipped_n += 1
                    elif ok:
                        ok_n += 1
                    else:
                        fail_n += 1
                    if item is not None:
                        dirty.append(item)
                    if len(dirty) >= flush_every or done == total:
                        flush_now = dirty
                        dirty = []
                    scan_status.probe_update(done=done, ok=ok_n, failed=fail_n)
                    STATE["meta_progress"] = (
                        f"{label}探测{scope} {done}/{total}"
                        f"（可读 {ok_n}，异常 {fail_n}，跳过 {skipped_n}，{cpu}）…"
                    )
                    if done % 40 == 0 or done == total:
                        log(
                            f"[元数据] ({done}/{total}) {'OK' if ok else '异常'}"
                            f" [{scope}] {name}"
                        )
                if flush_now:
                    _persist_probed_items(flush_now)
    finally:
        if dirty:
            _persist_probed_items(dirty)
    if skipped_n:
        from vg.diagnostics import emit
        emit("INFO", "metadata_jobs_discarded", force=True,
             total=total, skipped=skipped_n, readable=ok_n, failed=fail_n)
    return ok_n, fail_n


def start_metadata_enrichment() -> None:
    """后台一次补时长、音轨/视频编码和画面元数据（不阻塞浏览）。"""
    if not probe_duration_enabled() and not probe_audio_enabled():
        STATE["meta_progress"] = ""
        return
    if not STATE.get("ffmpeg") or not STATE.get("videos"):
        return
    with _meta_lock:
        if _state._meta_running:
            _state._meta_pending = True
            return
        _state._meta_running = True
        _state._meta_pending = False
        _state._meta_root = str(STATE.get("root") or "")
    threading.Thread(target=_bg_enrich_metadata, daemon=True, name="meta-enrich").start()


def _bg_enrich_metadata() -> None:
    started = time.perf_counter()
    try:
        # 没有待探测的条目就不显示进度面板。
        if any(_needs_metadata_probe(v) for v in list(STATE.get("videos") or [])):
            scan_status.probe_begin()
        if not _wait_metadata_slot():
            return
        videos = list(STATE.get("videos") or [])
        want_duration = probe_duration_enabled()
        want_audio = probe_audio_enabled()
        need = [
            dict(v)
            for v in videos
            if _needs_metadata_probe(
                v,
                want_duration=want_duration,
                want_audio=want_audio,
            )
        ]
        from collections import Counter

        root_counts = Counter(
            str(v.get("_lib_root") or v.get("root") or "?")
            for v in videos
            if isinstance(v, dict)
        )
        need_root_counts = Counter(
            str(v.get("_lib_root") or v.get("root") or "?")
            for v in need
            if isinstance(v, dict)
        )
        known_duration = sum(1 for v in videos if _duration_already_known(v))
        known_audio = sum(1 for v in videos if _audio_already_known(v))
        log(
            f"[元数据] 入队诊断 root={_state._meta_root or STATE.get('root') or '?'} "
            f"videos={len(videos)} need={len(need)} 已知时长={known_duration} "
            f"已知声音={known_audio} roots={dict(root_counts)} need_roots={dict(need_root_counts)}"
        )
        need, reused_n = adopt_metadata_from_catalog(
            need,
            want_duration=want_duration,
            want_audio=want_audio,
        )

        if not need:
            if reused_n:
                scope = _probe_scope_label(
                    want_duration=want_duration,
                    want_audio=want_audio,
                )
                STATE["meta_progress"] = f"元数据完成：跨盘复用 {reused_n}（{scope}）"
                log(f"[元数据] 完成：全部跨盘复用 {reused_n}（{scope}）")
            else:
                STATE["meta_progress"] = ""
            return
        tip = f"，跨盘已复用 {reused_n}" if reused_n else ""
        scope = _probe_scope_label(want_duration=want_duration, want_audio=want_audio)
        log(
            f"[元数据] 后台探测{scope}：待 ffprobe {len(need)} 个"
            f"（本盘已缓存的会跳过{tip}）…"
        )
        ok_n, fail_n = enrich_metadata_parallel(need, label="后台")
        reuse_tip = f"，复用 {reused_n}" if reused_n else ""
        STATE["meta_progress"] = (
            f"元数据完成（{scope}）：可读 {ok_n}，异常 {fail_n}{reuse_tip}"
        )
        log(f"[元数据] 完成（{scope}）：可读 {ok_n}，异常 {fail_n}{reuse_tip}")
        try:
            from vg.diagnostics import catalog_plane_snapshot

            catalog_plane_snapshot(
                "metadata_enrichment_done",
                readable=ok_n,
                failed=fail_n,
                reused=reused_n,
            )
        except Exception:
            pass
        from vg.diagnostics import perf as diagnostic_perf

        diagnostic_perf(
            "metadata_enrichment",
            (time.perf_counter() - started) * 1000.0,
            force=True,
            scope=scope,
            readable=ok_n,
            failed=fail_n,
            reused=reused_n,
        )
    except Exception as e:
        STATE["meta_progress"] = f"元数据探测失败: {e}"
        from vg.util import log_error

        log_error("metadata_enrichment_failed", e)
    finally:
        scan_status.probe_end()
        with _meta_lock:
            rerun = _state._meta_pending
            _state._meta_pending = False
            _state._meta_running = False
            _state._meta_root = ""
        if rerun:
            start_metadata_enrichment()
        else:
            def clear_progress() -> None:
                with _meta_lock:
                    if not _state._meta_running:
                        STATE["meta_progress"] = ""
            timer = threading.Timer(4.0, clear_progress)
            timer.daemon = True
            timer.start()
