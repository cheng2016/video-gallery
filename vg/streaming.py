# -*- coding: utf-8 -*-
"""播放列表改写与文件流式输出辅助。"""
from __future__ import annotations

import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import quote

from flask import Response, abort, request, send_file

from vg.segments import _normalize_playlist_rel

def rewrite_m3u8_for_proxy(
    text: str,
    playlist_rel: str,
    vid: str,
    root: str | None = None,
    operation_id: str | None = None,
) -> str:
    """把 m3u8 里的相对分片改写到本服务 /hls/<vid>/file?rel=..."""
    from urllib.parse import quote

    base_dir = str(Path(playlist_rel.replace("\\", "/")).parent).replace("\\", "/")
    if base_dir == ".":
        base_dir = ""

    root_q = f"&root={quote(root, safe='')}" if root else ""
    op_q = f"&op={quote(operation_id, safe='')}" if operation_id else ""

    def proxy_uri(uri: str) -> str:
        value = uri.strip()
        if not value or re.match(r"(?:https?|data):", value, re.I):
            return uri
        seg_rel = _normalize_playlist_rel(base_dir, value)
        return f"/hls/{vid}/file?rel={quote(seg_rel, safe='')}{root_q}{op_q}"

    def rewrite_uri_attributes(line: str) -> str:
        # HLS master/media tags carry child playlists in URI="...". They are
        # relative URLs just like ordinary media lines and need the same proxy
        # route. Keep attribute spelling and surrounding text intact.
        pattern = re.compile(r"(\bURI\s*=\s*\")([^\"]+)(\")", re.I)
        return pattern.sub(lambda match: match.group(1) + proxy_uri(match.group(2)) + match.group(3), line)

    lines: list[str] = []
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            lines.append(rewrite_uri_attributes(line) if raw.startswith("#") else line)
            continue
        if re.match(r"https?://", raw, re.I):
            lines.append(line)
            continue
        lines.append(proxy_uri(raw))
    return "\n".join(lines) + "\n"

def _stream_file(path: Path, mime: str | None = None):
    """按 Range 回 206；没有 Range 则整文件交给 send_file。"""
    from vg.diagnostics import emit, error

    operation_id = (request.args.get("op") or "").strip()[:64]
    mime = mime or mimetypes.guess_type(str(path))[0] or "video/mp2t"
    try:
        file_size = path.stat().st_size
    except OSError as exc:
        error(
            "stream_file_stat_failed",
            exc,
            path=path,
            operation_id=operation_id,
        )
        abort(404)
    range_header = request.headers.get("Range")

    if not range_header:
        # 播放器首次常不带 Range。conditional=True 仍处理 If-Modified-Since / If-Range。
        return send_file(path, mimetype=mime, conditional=True)

    # 只接受 bytes=start-end。end 可空，表示读到文件末尾。
    m = re.match(r"bytes=(\d+)-(\d*)", range_header)
    if not m:
        emit(
            "WARN",
            "stream_range_invalid",
            force=True,
            path=path,
            range=range_header,
            file_size=file_size,
            operation_id=operation_id,
        )
        abort(400)
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else file_size - 1
    end = min(end, file_size - 1)
    # 起点越过文件或区间为空 → 416，播放器应缩小范围再请求。
    if start > end or start >= file_size:
        emit(
            "WARN",
            "stream_range_unsatisfiable",
            force=True,
            path=path,
            start=start,
            end=end,
            file_size=file_size,
            operation_id=operation_id,
        )
        abort(416)
    length = end - start + 1

    # 按 256KiB 块 yield，不把整段 Range 读进内存。
    # 客户端中途断开是 GeneratorExit，原样抛出；磁盘错误另记日志。
    def generate():
        remaining = length
        try:
            with open(path, "rb") as f:
                f.seek(start)
                chunk = 1024 * 256
                while remaining > 0:
                    data = f.read(min(chunk, remaining))
                    if not data:
                        emit(
                            "WARN",
                            "stream_file_ended_early",
                            force=True,
                            path=path,
                            remaining=remaining,
                            operation_id=operation_id,
                        )
                        break
                    remaining -= len(data)
                    yield data
        except (OSError, GeneratorExit) as exc:
            if isinstance(exc, OSError):
                error(
                    "stream_file_read_failed",
                    exc,
                    path=path,
                    sent=length - remaining,
                    remaining=remaining,
                    operation_id=operation_id,
                )
            raise

    # direct_passthrough：WSGI 服务器直接迭代生成器，避免 Flask 再缓冲一遍。
    resp = Response(generate(), status=206, mimetype=mime, direct_passthrough=True)
    resp.headers.add("Content-Range", f"bytes {start}-{end}/{file_size}")
    resp.headers.add("Accept-Ranges", "bytes")
    resp.headers.add("Content-Length", str(length))
    return resp


