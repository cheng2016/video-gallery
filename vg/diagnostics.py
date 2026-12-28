# -*- coding: utf-8 -*-
"""低开销结构化诊断日志（大片库场景）。

默认只打：错误、警告、慢/关键阶段。
全量日志时还会按时间顺序打印关键方法调用与参数。
循环热路径上的成功不要用 emit()，请用 aggregate() 汇总。
"""
from __future__ import annotations

import atexit
import contextlib
import queue
import sys
import threading
import time
import traceback
import uuid
from collections import defaultdict
from typing import Iterator

_full_logging = False
_slow_ms = 200.0
_agg_lock = threading.Lock()
_aggregates: dict[str, dict] = defaultdict(
    lambda: {
        "count": 0,
        "errors": 0,
        "total_ms": 0.0,
        "max_ms": 0.0,
        "samples": [],
    }
)
_last_aggregate_flush = time.monotonic()
_rate_lock = threading.Lock()
_last_events: dict[str, float] = {}

# 控制台输出绝不能卡住 waitress 工作线程。start.bat 会挂真实 Windows 控制台；
# client_action / PERF 刷屏填满缓冲区时，print(..., flush=True) 会永久阻塞，
# 整个 HTTP 线程池冻住（清理弹窗卡在「加载中…」、/api/status 超时）。
# 非 TTY 输出（pytest StringIO、重定向文件）仍同步打印，方便测试断言。
_CONSOLE_QUEUE_MAX = 256
_console_queue: queue.SimpleQueue[str | None] | None = None
_console_thread: threading.Thread | None = None
_console_lock = threading.Lock()
_console_dropped = 0

# HTTP 卡死诊断：记录进行中的 Flask 请求与锁持有者；即使 waitress 池已死、
# 新请求进不来，也能在日志里留下线索。
_inflight_lock = threading.Lock()
_inflight_requests: dict[str, dict] = {}
_last_request_begin = 0.0
_last_request_end = 0.0
_lock_holder_lock = threading.Lock()
_lock_holders: dict[str, dict] = {}
_stall_watchdog_started = False
_STALL_WARN_MS = 3000.0
_STALL_POLL_S = 2.0

# 英文事件名 → 中文短释义。事件名保持英文便于 grep/单测；展示行旁插中文一眼可读。
# 未收录的事件不硬塞空释义，保持原样。
EVENT_ZH: dict[str, str] = {
    # 启动
    "startup_summary": "启动汇总",
    "startup_lan_list": "枚举局域网地址",
    "startup_firewall_allow": "放行防火墙",
    "startup_lan_firewall_failed": "启动时防火墙放行失败",
    "startup_post_scan_to_ready": "扫盘后到就绪",
    # 扫描
    "scan_videos": "扫描视频",
    "scan_thread_failed": "扫描线程失败",
    "scan_lock_release_failed": "释放扫描锁失败",
    "scan_cache_maintenance_failed": "扫描后缓存维护失败",
    "scan_catalog_special_rows_failed": "扫描特殊目录行失败",
    "background_catalog_validation": "后台校验片库",
    "catalog_validation_marker_preserved": "保留片库校验标记",
    "background_catalog_validation_failed": "后台校验片库失败",
    "background_catalog_validation_lock_release_failed": "释放后台校验锁失败",
    "catalog_plane_snapshot": "片库双平面快照",
    "catalog_plane_conflict": "片库双平面冲突",
    "catalog_db_op_overlap": "片库写操作疑似重叠",
    "catalog_load_all": "加载全库",
    "catalog_rebuild_breakdown": "重建索引分项耗时",
    "catalog_compute_breakdown": "计算片库分项耗时",
    "catalog_facets_merged": "合并筛选面",
    "catalog_folder_count_walk": "目录计数遍历",
    "catalog_folder_count_worker": "目录计数工作线程",
    "duplicate_content_signature": "内容指纹查重",
    # 预览图
    "thumbnail_generation_failed": "生成预览图失败",
    "thumbnail_generation_unavailable": "预览图不可用",
    "thumbnail_generation_queued": "预览图已入队",
    "thumbnail_generation_wait_failed": "等待预览图失败",
    "thumbnail_generation_skipped_persisted_fail": "跳过：曾持久化失败",
    "thumbnail_generation_skipped_no_video_stream": "跳过：无视频流",
    "thumbnail_generation_skipped_recent_fail": "跳过：近期刚失败",
    "thumbnail_bulk_background_failed": "后台批量补图失败",
    "thumbnail_job_exception": "预览图任务异常",
    "thumbnail_source_index": "预览图源索引",
    "thumbnail_source_catalogs": "预览图源片库",
    "thumbnail_source_catalog_failed": "读预览图源片库失败",
    "thumbnail_source_stat_failed": "预览图源文件 stat 失败",
    "thumbnail_source_no_video_stream": "源文件无视频流",
    "thumbnail_output_dir_failed": "创建预览图目录失败",
    "thumbnail_existing_read_failed": "读已有预览图失败",
    "thumbnail_force_delete_failed": "强制删旧预览图失败",
    "thumbnail_jpeg_write_failed": "写预览图 JPEG 失败",
    "thumbnail_temp_cleanup_failed": "清理预览图临时文件失败",
    "thumbnail_corrupt_delete_failed": "删除损坏预览图失败",
    "thumbnail_failure_marker_save_failed": "写预览图失败标记失败",
    "thumbnail_reuse_stages": "预览图复用分阶段",
    "fill_thumbs_for_videos": "为视频补预览图",
    "generate_thumbs_parallel": "并行生成预览图",
    "thumb_cache_invalid": "预览图缓存无效",
    "thumb_read_failed": "读预览图失败",
    "thumb_key_write_failed": "写预览图密钥失败",
    "thumb_key_read_failed": "读预览图密钥失败",
    "thumb_cache_list_failed": "列出预览图缓存失败",
    "thumb_cache_cleanup_failed": "清理预览图缓存失败",
    "thumb_cache_quota_failed": "预览图配额清理失败",
    "legacy_cache_stat_failed": "旧缓存 stat 失败",
    "legacy_cache_delete_failed": "删除旧缓存失败",
    # 播放 / 客户端
    # client_action 本身只是外壳；真正含义看 action= 字段，由 CLIENT_ACTION_ZH 翻译。
    "client_log_ingest": "接收前端日志",
    "player_error": "播放器报错",
    "hls_error": "HLS 播放报错",
    "stream_range_invalid": "Range 请求非法",
    "stream_file_stat_failed": "流媒体 stat 失败",
    "stream_file_read_failed": "流媒体读文件失败",
    "hls_playlist_read_failed": "读 HLS 播放列表失败",
    "playlist_read_failed": "读播放列表失败",
    "media_probe_exception": "媒体探测异常",
    "fps_video_meta_worker_failed": "帧率元数据后台失败",
    "video_metadata_save_failed": "保存视频元数据失败",
    "metadata_enrichment": "补全元数据",
    "metadata_enrichment_failed": "补全元数据失败",
    "metadata_results_not_applied": "元数据结果未写回",
    "metadata_jobs_discarded": "丢弃过期元数据任务",
    "api_video_info": "视频详情接口",
    # HTTP / 树 / 列表
    "http_request": "HTTP 请求",
    "http_hot_path_slow": "热点接口偏慢",
    "http_unhandled_exception": "未捕获的 HTTP 异常",
    "http_request_end": "慢请求结束",
    "http_server_stall_suspect": "疑似 HTTP 服务卡住",
    "http_stall_watchdog_started": "HTTP 卡死看门狗已启动",
    "api_tree": "目录树接口",
    "api_videos": "视频列表接口",
    "api_videos_sql": "视频列表 SQL 分页",
    "api_videos_facets_single_pass": "筛选面单次扫描",
    "api_videos_facets_derive_failed": "推导筛选面失败",
    "api_roots": "根目录接口",
    "api_roots_response_summary": "根目录响应摘要",
    "api_scan_start": "触发扫描接口",
    "tree_build": "构建目录树",
    "tree_payload_cache_read_failed": "读树缓存失败",
    "tree_payload_build_or_store_failed": "构建/写入树缓存失败",
    "tree_disk_cache_write_failed": "写树磁盘缓存失败",
    "build_tree_payload_cache_warm_unexpected_exception": "预热树缓存异常",
    "publish_tree_disk_cache_warm_unexpected_exception": "发布后预热树缓存异常",
    "response_cache_warm": "预热响应缓存",
    "response_cache_warm_failed": "预热响应缓存失败",
    "response_cache_warm_request_failed": "预热请求失败",
    "response_cache_warm_thread_failed": "预热线程失败",
    "response_cache_warm_thread_start_failed": "启动预热线程失败",
    "roots_summary_detail": "各盘摘要明细",
    "roots_summary_slow": "各盘摘要偏慢",
    "python_video_query": "Python 侧视频查询",
    "extension_facets_built": "扩展名筛选面已建",
    "facet_rows_decode_failed": "解码筛选面行失败",
    # 片库落盘 / SQLite / 缓存
    "catalog_save_failed": "保存片库失败",
    "catalog_save_returned_false": "保存片库返回 false",
    "catalog_stat_failed": "片库文件 stat 失败",
    "catalog_cache_json_decode_failed": "片库 JSON 缓存解码失败",
    "facets_disk_cache_write_failed": "写筛选面磁盘缓存失败",
    "facets_disk_cache_save_unexpected_exception": "保存筛选面缓存异常",
    "sqlite_query_page": "SQLite 分页查询",
    "sqlite_query_page_failed": "SQLite 分页失败",
    "sqlite_query_facets": "SQLite 筛选面查询",
    "sqlite_query_facets_memo_hit": "SQLite 筛选面命中备忘",
    "sqlite_facets_failed": "SQLite 筛选面失败",
    "sqlite_folder_has_children": "判断文件夹是否有子项",
    "sqlite_folder_has_children_failed": "判断子文件夹失败",
    "sqlite_save_catalog": "SQLite 保存片库",
    "sqlite_save_catalog_failed": "SQLite 保存片库失败",
    "sqlite_upsert": "SQLite 增量写入",
    "sqlite_upsert_failed": "SQLite 增量写入失败",
    "sqlite_patch_fields": "SQLite 补丁字段",
    "sqlite_patch_fields_failed": "SQLite 补丁字段失败",
    "sqlite_checkpoint_failed": "SQLite checkpoint 失败",
    "sqlite_multi_page_merge": "多盘分页合并",
    "disk_library_root_resolve_failed": "解析盘片库根失败",
    "library_media_patch_failed": "补丁内存片库失败",
    "library_media_patch_fields_failed": "补丁片库字段失败",
    "library_media_patch_cache_invalidation_failed": "补丁后失效缓存失败",
    "disk_read_failed": "读盘失败",
    # 磁盘枚举 / 首页（休眠唤醒后易堵）
    "drive_type_timeout": "GetDriveTypeW 超时",
    "drive_probe_timeout": "盘符探测超时",
    "drive_probe_error": "盘符探测异常",
    "drive_probe_cooldown_skip": "盘符冷却中跳过",
    "drive_enum_budget_exceeded": "盘符枚举预算耗尽",
    "drive_enum_stale_served": "返回过期盘符缓存",
    "drive_enum_refresh_failed": "后台刷新盘符失败",
    "drive_enum_done": "盘符枚举完成",
    "index_page_served": "首页已发送",
    "index_drives_inject_failed": "首页注入盘符失败",
    "path_is_dir_timeout": "路径 is_dir 超时",
    "path_is_dir_error": "路径 is_dir 异常",
    "disk_cache_root_unreachable": "缓存根目录不可达",
    "discover_root_unreachable": "发现片库根不可达",
    # 锁 / 其它诊断
    "lock_waiting": "等待锁",
    "lock_acquired": "已拿到锁",
    "delete_resolve": "删除解析路径",
    "delete_profile": "删除耗时画像",
    "delete_remaining_filter": "删除后过滤残留",
    "delete_index_save": "删除后保存索引",
    "trash_ps_error": "回收站 PowerShell 报错",
}


# 启动 STEP 名 → 中文（bootlog.step 使用；与 EVENT_ZH 分开，避免和诊断事件混用）。
STEP_ZH: dict[str, str] = {
    "boot_begin": "引导开始",
    "main_begin": "主流程开始",
    "args": "解析参数",
    "port_selected": "已选定端口",
    "reuse_instance": "复用已运行实例",
    "root_from_argv": "根目录来自命令行",
    "root_default_begin": "开始解析默认根目录",
    "root_default": "使用默认根目录",
    "root_readable": "根目录可读",
    "find_ffmpeg": "查找 ffmpeg",
    "restore_indexed_roots": "恢复已索引根目录",
    "restore_unified_library": "恢复统一片库",
    "start_scan": "开始扫描",
    "start_scan_cache_mode": "扫描缓存模式",
    "start_scan_done": "扫描启动完成",
    "ready": "服务就绪",
    "open_browser": "打开浏览器",
    "run_server": "运行服务",
    "waitress_serve": "waitress 监听",
    "flask_serve": "Flask 回退监听",
    "server_stopped": "服务已停止",
    "port_retry": "端口重试",
    "keyboard_interrupt": "键盘中断退出",
    "latest_pointer_committed": "已提交 latest 指针",
    "latest_pointer_skipped": "跳过 latest 指针",
}


# client_action 日志里 action= 才是具体前端事件；这里按动作名释义。
CLIENT_ACTION_ZH: dict[str, str] = {
    # 预览图
    "thumb_ready": "预览图已就绪",
    "thumb_give_up": "预览图放弃重试",
    "thumb_retry": "预览图重试",
    "thumb_visible_refresh": "刷新可见预览图",
    "thumb_stuck_refresh": "刷新卡住的预览图",
    "thumb_refresh_gate": "预览图刷新门控",
    "thumb_catalog_rearm": "预览图目录重新布防",
    # 播放
    "player_error": "播放器报错",
    "player_opened": "打开播放器",
    "player_closed": "关闭播放器",
    "player_source_set": "设置播放源",
    "player_play_rejected": "播放被拒绝",
    "player_probe_poll": "探测媒体信息轮询",
    "player_probe_timeout": "探测媒体信息超时",
    "player_media_event": "播放器媒体事件",
    "player_sample": "播放器状态采样",
    "player_resume_seek": "续播定位",
    "player_current_time_set": "设置播放位置",
    "hls_error": "HLS 播放报错",
    "hls_manifest_parsed": "HLS 清单已解析",
    "video_open_requested": "请求打开视频",
    "video_open_failed": "打开视频失败",
    "series_open_requested": "请求打开剧集",
    "play_progress_saved": "播放进度已保存",
    "play_progress_skipped": "播放进度未保存",
    "play_progress_error": "播放进度保存失败",
    "history_loaded": "打开播放历史",
    # 页面 / 列表
    "page_load_requested": "请求加载列表页",
    "page_load_completed": "列表页加载完成",
    "page_load_failed": "列表页加载失败",
    "page_load_aborted": "列表页加载中止",
    "load_more_start": "开始加载更多",
    "load_more_done": "加载更多完成",
    "load_more_failed": "加载更多失败",
    "load_more_aborted": "加载更多中止",
    "load_more_no_data": "加载更多无数据",
    "load_more_has_more_repaired": "修复 has_more 标志",
    "auto_load_more_triggered": "自动触发加载更多",
    "sentinel_load_more_triggered": "哨兵触发加载更多",
    "list_requests_cancelled": "取消列表请求",
    "tree_load_requested": "请求加载目录树",
    "tree_load_completed": "目录树加载完成",
    "tree_load_failed": "目录树加载失败",
    "refresh_start": "开始刷新",
    "refresh_end": "刷新结束",
    "refresh_stage": "刷新阶段",
    "refresh_queued": "刷新已入队",
    "refresh_dequeued": "刷新出队执行",
    "refresh_dispatched": "派发刷新",
    "refresh_render_completed": "刷新渲染完成",
    "refresh_failed": "刷新失败",
    "refresh_aborted": "刷新中止",
    "refresh_superseded": "刷新被更新请求取代",
    "refresh_soft_mode": "软刷新模式",
    "refresh_data_state": "刷新数据状态",
    "refresh_run_finally": "刷新收尾",
    "refresh_state_normalized": "刷新状态已纠正",
    "refresh_filters_reset": "刷新时重置筛选",
    "refresh_filters_reset_done": "筛选重置完成",
    "refresh_mount_filter_reset": "重置盘筛选",
    "refresh_mount_filter_reset_done": "盘筛选重置完成",
    "refresh_loaded_buffer_preserved": "保留已加载缓冲",
    "refresh_timer_scheduled": "安排刷新定时器",
    "refresh_timer_fired": "刷新定时器触发",
    "refresh_timer_cleared": "清除刷新定时器",
    "refresh_timer_overdue": "刷新定时器过期",
    "refresh_timer_dispatch_failed": "刷新定时器派发失败",
    "poll_decision": "轮询决策",
    "poll_tick_skipped": "跳过本轮轮询",
    "poll_tick_failed": "轮询失败",
    # UI 交互
    "ui_click": "点击控件",
    "ui_change": "改动控件",
    "ui_input": "输入控件",
    "channel_click_state": "点击频道",
    "channel_click_state_changed": "频道选择变化",
    "channel_rendered": "频道栏已渲染",
    "category_filter_click": "点击分类筛选",
    "category_filter_state_changed": "分类筛选变化",
    "category_tags_rendered": "分类标签已渲染",
    "format_filter_click": "点击格式筛选",
    "format_filter_state_changed": "格式筛选变化",
    "format_tags_rendered": "格式标签已渲染",
    "taxonomy_filter_click": "点击主题筛选",
    "taxonomy_tags_rendered": "主题标签已渲染",
    "background_tags_rendered": "背景标签已渲染",
    "subfolder_click": "点击子文件夹",
    "subfolder_state_changed": "子文件夹状态变化",
    "subfolder_render_before": "渲染子文件夹前",
    "subfolder_render_after": "渲染子文件夹后",
    "subfolder_render_cleared": "清空子文件夹条",
    "subfolder_render_skipped": "跳过子文件夹渲染",
    "tree_click_state": "点击目录树",
    "tree_click_state_changed": "目录树选择变化",
    "sticky_filter_rendered": "粘性筛选条已渲染",
    "sidebar_visibility_changed": "侧栏显隐变化",
    "sidebar_mobile_overlay_changed": "手机侧栏遮罩变化",
    "sidebar_preference_save_failed": "侧栏偏好保存失败",
    "nav_highlight": "导航高亮",
    "nav_cache_synced": "导航缓存已同步",
    "nav_chrome_rendered": "导航外壳已渲染",
    "mounts_rendered": "挂载盘列表已渲染",
    "ext_tags_priority_reset": "扩展名标签优先级重置",
    "lan_share_click": "点击局域网分享",
    "lan_share_boot": "启动时同步局域网开关",
    "lan_share_ui_sync": "局域网开关 UI 同步",
    # 网格 / 虚拟滚动
    "render_grid": "渲染封面网格",
    "render_grid_head_trimmed": "网格头部裁剪",
    "render_grid_replaced_while_scrolled": "滚动中替换网格",
    "grid_card_coverage": "封面卡片覆盖统计",
    "virtual_grid_spacer_jump": "虚拟滚动占位跳变",
    "virtual_append_scroll_preserved": "追加时保留滚动位置",
    "scroll_position_jump": "滚动位置跳动",
    "scroll_position_compensated": "滚动位置已补偿",
    "soft_silent_rebase_sorted": "静默重排已排序缓冲",
    "soft_silent_rebase_sorted_failed": "静默重排失败",
    "soft_silent_rebase_skipped": "跳过静默重排",
    "loaded_card_meta_refreshed": "已加载卡片元数据刷新",
    "loaded_card_meta_chunk_slow": "卡片元数据分块偏慢",
    "loaded_card_meta_detached": "卡片元数据已剥离",
    "loaded_card_meta_detached_failed": "剥离卡片元数据失败",
    "loaded_card_missing_pruned": "清理缺失卡片",
    "continue_bar_lookup_failed": "继续看条查找失败",
    # 封面 / 转换
    "cover_seek_start": "开始微调封面",
    "cover_seek_failed": "微调封面失败",
    "cover_local_applied": "本地封面已应用",
    "cover_upload_start": "开始上传封面",
    "cover_upload_done": "封面上传完成",
    "cover_upload_failed": "封面上传失败",
    "convert_poll_error": "转码队列轮询出错",
    "convert_done_soft_refresh": "转码完成软刷新",
    "convert_done_soft_refresh_failed": "转码完成软刷新失败",
    "queue_load_failed": "加载队列失败",
    "queue_load_exception": "加载队列异常",
    # 浏览器
    "browser_javascript_error": "浏览器 JS 报错",
    "browser_unhandled_rejection": "未处理的 Promise 拒绝",
}


def zh_for_event(event: str) -> str:
    """返回事件中文释义；没有收录则空串。"""
    return EVENT_ZH.get(str(event) or "", "")


def zh_for_step(name: str) -> str:
    """返回启动 STEP 中文释义；没有收录则空串。"""
    return STEP_ZH.get(str(name) or "", "")


def zh_for_client_action(action: str) -> str:
    """返回前端 action= 的中文释义；没有收录则空串。"""
    return CLIENT_ACTION_ZH.get(str(action) or "", "")


def _stdout_is_tty() -> bool:
    try:
        out = sys.stdout
        return bool(out is not None and getattr(out, "isatty", lambda: False)())
    except Exception:
        return False


def _console_writer() -> None:
    global _console_dropped
    q = _console_queue
    if q is None:
        return
    while True:
        try:
            item = q.get()
        except Exception:
            return
        if item is None:
            return
        try:
            print(item, flush=True)
        except Exception:
            pass


def _ensure_console_writer() -> queue.SimpleQueue[str | None]:
    global _console_queue, _console_thread
    with _console_lock:
        if _console_queue is None:
            _console_queue = queue.SimpleQueue()
        if _console_thread is None or not _console_thread.is_alive():
            _console_thread = threading.Thread(
                target=_console_writer,
                name="diag-console-writer",
                daemon=True,
            )
            _console_thread.start()
        return _console_queue


def _emit_console(line: str) -> None:
    """尽力把日志镜像到控制台；TTY 满时绝不阻塞调用方。"""
    global _console_dropped
    try:
        if not _stdout_is_tty():
            print(line, flush=True)
            return
        q = _ensure_console_writer()
        # SimpleQueue 本身无界；这里用队列长度手动限流，积压时丢弃新行。
        pending = q.qsize()
        if pending >= _CONSOLE_QUEUE_MAX:
            _console_dropped += 1
            return
        q.put_nowait(line)
    except Exception:
        pass


def flush_console(timeout: float = 1.0) -> None:
    """等到异步控制台队列排空（测试 / 关机时用）。"""
    q = _console_queue
    if q is None:
        return
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        try:
            if q.qsize() == 0:
                return
        except Exception:
            return
        time.sleep(0.01)


def set_full_logging(enabled: bool) -> None:
    global _full_logging
    _full_logging = bool(enabled)


def full_logging_enabled() -> bool:
    return bool(_full_logging)


def request_id() -> str:
    return uuid.uuid4().hex[:8]


def _fields_text(fields: dict) -> str:
    parts: list[str] = []
    for key, value in fields.items():
        if value is None or value == "":
            continue
        text = str(value).replace("\r", " ").replace("\n", " ")
        parts.append(f"{key}={text}")
    return " ".join(parts)


def emit(
    level: str,
    event: str,
    *,
    force: bool = False,
    detail: str = "",
    **fields,
) -> None:
    """打印一行结构化日志。

    ERROR/WARN 总会打印。其它级别需要 force=True（关键/慢阶段），
    或走 call() 做全量方法轨迹。全量日志也不会刷循环成功项。
    绝不向外抛：记日志失败不能改变调用方结果。
    TTY 上控制台写入是异步的，避免 start.bat 控制台堵死 waitress；
    文件日志先写。
    """
    try:
        level_n = (level or "INFO").upper()
        if level_n not in {"ERROR", "WARN"} and not force:
            return
        suffix = _fields_text(fields)
        # 形如：[ERROR] disk_read_failed 读盘失败 path=E:/Movies
        # client_action 外壳无信息量，改用 action= 具体动作的中文：
        # [INFO] client_action 预览图已就绪 action=thumb_ready ...
        line = f"[{level_n}] {event}"
        if event == "client_action":
            zh = zh_for_client_action(str(fields.get("action") or ""))
        else:
            zh = zh_for_event(event)
        if zh:
            line += " " + zh
        if suffix:
            line += " " + suffix
        if detail:
            line += " detail=" + str(detail).replace("\r", " ").replace("\n", " | ")
        try:
            from vg import bootlog

            bootlog.write(line, urgent=level_n == "ERROR")
        except Exception:
            pass
        _emit_console(line)
    except Exception:
        pass


def error(event: str, exc: BaseException | None = None, **fields) -> None:
    """始终打印可操作的错误与堆栈。"""
    detail = ""
    if exc is not None:
        detail = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ).strip()
    emit("ERROR", event, force=True, detail=detail, **fields)


def call(method: str, **params) -> None:
    """仅全量日志：关键方法及其参数的一条时间线。"""
    if not _full_logging:
        return
    emit("CALL", method, force=True, **params)


def emit_rate_limited(
    level: str,
    event: str,
    *,
    key: str = "",
    interval: float = 30.0,
    force: bool = False,
    **fields,
) -> bool:
    """同一 event/key 窗口内最多打一次。返回是否真正发出。"""
    identity = f"{event}|{key}"
    now = time.monotonic()
    with _rate_lock:
        previous = _last_events.get(identity, 0.0)
        if now - previous < max(0.0, interval):
            return False
        _last_events[identity] = now
    emit(level, event, force=force, **fields)
    return True


# 上一次片库双平面计数：写方可据此发现「静默清空」竞态，不必瞎猜。
# 每次 catalog_plane_snapshot 都会对比。
_plane_lock = threading.Lock()
_last_plane: dict[str, object] = {}


def catalog_plane_snapshot(reason: str, *, force: bool = True, **fields) -> dict:
    """打一条双平面快照：持久层 vs 运行时叠加层计数。

    用来证实/证伪「非原子插入弄坏片库」vs「轻量 publish/换列表清空了运行时叠加」：
    - videos 列表身份 + lib_gen
    - dup（仅运行时）vs bad/duration（已持久化）计数
    - 并发写标志（meta/scan/thumb）
    - 相对上次快照的增量（尤其 dup_rows 突然掉到 0）
    """
    from vg.state import STATE
    import vg.state as runtime_state

    videos = STATE.get("videos") or []
    dup_rows = 0
    bad_rows = 0
    duration_rows = 0
    for video in videos:
        if not isinstance(video, dict):
            continue
        if video.get("dup"):
            dup_rows += 1
        if video.get("bad"):
            bad_rows += 1
        if (
            video.get("duration_h")
            or video.get("duration")
            or video.get("probe_duration_done")
            or video.get("seg_count")
            or video.get("kind") in ("series", "m3u8")
        ):
            duration_rows += 1

    snapshot = {
        "reason": reason,
        "thread": threading.current_thread().name,
        "lib_gen": int(STATE.get("lib_gen") or 0),
        "videos_id": id(videos),
        "videos_len": len(videos),
        "dup_rows": dup_rows,
        "bad_rows": bad_rows,
        "duration_known_rows": duration_rows,
        "scanning": bool(STATE.get("scanning")),
        "meta_running": bool(getattr(runtime_state, "_meta_running", False)),
        "thumb_bulk": bool(runtime_state.thumb_bulk_running()),
        **fields,
    }
    conflict = ""
    with _plane_lock:
        prev = dict(_last_plane) if _last_plane else {}
        if prev:
            snapshot["prev_lib_gen"] = prev.get("lib_gen")
            snapshot["prev_videos_id"] = prev.get("videos_id")
            snapshot["prev_videos_len"] = prev.get("videos_len")
            snapshot["prev_dup_rows"] = prev.get("dup_rows")
            snapshot["prev_bad_rows"] = prev.get("bad_rows")
            snapshot["list_replaced"] = prev.get("videos_id") != snapshot["videos_id"]
            prev_dup = int(prev.get("dup_rows") or 0)
            # Classic light-publish wipe: list length stable/grew but runtime
            # dup overlay vanished without an explicit remake log nearby.
            if prev_dup > 0 and dup_rows == 0 and len(videos) >= int(prev.get("videos_len") or 0):
                conflict = "runtime_dup_wiped"
            prev_bad = int(prev.get("bad_rows") or 0)
            if prev_bad > 0 and bad_rows == 0 and len(videos) >= int(prev.get("videos_len") or 0):
                conflict = conflict or "persisted_bad_wiped"
        _last_plane.clear()
        _last_plane.update(
            {
                "lib_gen": snapshot["lib_gen"],
                "videos_id": snapshot["videos_id"],
                "videos_len": snapshot["videos_len"],
                "dup_rows": dup_rows,
                "bad_rows": bad_rows,
                "reason": reason,
            }
        )
    if conflict:
        snapshot["plane_conflict"] = conflict
        # Light publish / mid-scan list replace intentionally drops runtime-only
        # dup fields until remake. Treat those as expected; warn only when a
        # "stable" writer leaves the overlay wiped.
        expected = reason in {
            "apply_catalog_to_state",
            "publish_unified_after_merge",
            "scan_publish_live",
        }
        snapshot["conflict_expected"] = expected
        emit(
            "INFO" if expected else "WARN",
            "catalog_plane_conflict" if not expected else "catalog_plane_snapshot",
            force=True,
            **snapshot,
        )
    else:
        emit("INFO", "catalog_plane_snapshot", force=force, **snapshot)
    return snapshot


# Detect full-catalog replace overlapping incremental UPSERT on the same
# catalog.sqlite (audit: cache._index_lock vs catalog_db._lock_for).
_db_op_lock = threading.Lock()
_last_db_op: dict[str, dict[str, object]] = {}


def note_catalog_db_op(
    op: str,
    *,
    cache,
    rows: int = 0,
    elapsed_ms: float = 0.0,
    started_at: float | None = None,
) -> None:
    """Record a catalog.sqlite write and warn only for a real time overlap.

    The previous cooldown-style check treated two different writes completed
    within two seconds as overlapping. That produced false WARNs for writes
    which were already serialized by the catalog lock.
    """
    try:
        cache_key = str(cache)
    except Exception:
        cache_key = repr(cache)
    now = time.monotonic()
    # Callers commonly measure with perf_counter while this registry uses
    # monotonic. Derive the interval from elapsed_ms unless an explicitly
    # monotonic timestamp was supplied.
    operation_started = (
        float(started_at)
        if started_at is not None
        else now - max(0.0, float(elapsed_ms or 0.0)) / 1000.0
    )
    thread = threading.current_thread().name
    overlap = None
    with _db_op_lock:
        prev = _last_db_op.get(cache_key)
        if prev:
            previous_finished = float(prev.get("ended_at") or prev.get("at") or 0.0)
            previous_started = float(prev.get("started_at") or previous_finished)
            prev_op = str(prev.get("op") or "")
            if (
                operation_started < previous_finished
                and previous_started < now
                and prev_op
                and prev_op != op
                and {prev_op, op} == {"save_catalog", "upsert"}
            ):
                overlap = {
                    "prev_op": prev_op,
                    "prev_thread": prev.get("thread"),
                    "prev_rows": prev.get("rows"),
                    "overlap_ms": round(
                        max(0.0, min(now, previous_finished) - max(operation_started, previous_started))
                        * 1000.0,
                        1,
                    ),
                }
        _last_db_op[cache_key] = {
            "op": op,
            "at": now,
            "started_at": operation_started,
            "ended_at": now,
            "thread": thread,
            "rows": int(rows or 0),
        }
    if overlap:
        emit(
            "WARN",
            "catalog_db_op_overlap",
            force=True,
            cache=cache_key,
            op=op,
            rows=int(rows or 0),
            elapsed_ms=round(float(elapsed_ms or 0.0), 1),
            thread=thread,
            **overlap,
        )


def info(event: str, *, force: bool = False, **fields) -> None:
    """打一条 INFO 诊断事件。"""
    emit("INFO", event, force=force or _full_logging, **fields)


def warn(event: str, *, force: bool = True, **fields) -> None:
    """打一条 WARN（默认总会打印）。"""
    emit("WARN", event, force=force, **fields)


def perf(event: str, elapsed_ms: float, *, force: bool = False, **fields) -> None:
    """慢阶段或显式 force 时打印 PERF。"""
    emit(
        "PERF",
        event,
        force=force or elapsed_ms >= _slow_ms,
        elapsed_ms=f"{elapsed_ms:.1f}",
        **fields,
    )


@contextlib.contextmanager
def span(event: str, *, force: bool = False, **fields) -> Iterator[dict]:
    """测量一个阶段；调用方可往 yield 出的 dict 里塞结果字段。"""
    started = time.perf_counter()
    result: dict = {}
    try:
        yield result
    except Exception as exc:
        elapsed = (time.perf_counter() - started) * 1000.0
        error(event, exc, elapsed_ms=f"{elapsed:.1f}", **fields, **result)
        raise
    else:
        elapsed = (time.perf_counter() - started) * 1000.0
        perf(event, elapsed, force=force, **fields, **result)


@contextlib.contextmanager
def timed_lock(
    lock,
    event: str,
    *,
    warn_after: float = 1.0,
    **fields,
) -> Iterator[None]:
    """获取锁；只有等得够久、看着像卡住时才打日志。"""
    started = time.perf_counter()
    warned = False
    while True:
        acquired = lock.acquire(timeout=max(0.05, float(warn_after)))
        if acquired:
            break
        waited_ms = (time.perf_counter() - started) * 1000.0
        warned = True
        holder = lock_holder_snapshot(event)
        emit(
            "WARN",
            "lock_waiting",
            force=True,
            lock=event,
            waited_ms=f"{waited_ms:.1f}",
            thread=threading.current_thread().name,
            holder=holder.get("holder") or "",
            holder_thread=holder.get("thread") or "",
            holder_held_ms=holder.get("held_ms") or 0,
            **fields,
        )
    waited_ms = (time.perf_counter() - started) * 1000.0
    # 无竞争立刻拿到的锁是热路径噪音。即便开了全量日志，也只在真正等过锁时
    # 才报 acquired；否则大元数据循环会刷出上千行，反而扭曲要诊断的耗时。
    if warned:
        emit(
            "PERF",
            "lock_acquired",
            force=True,
            lock=event,
            waited_ms=f"{waited_ms:.1f}",
            thread=threading.current_thread().name,
            **fields,
        )
    mark_lock_held(event, thread=threading.current_thread().name, **fields)
    try:
        yield
    finally:
        mark_lock_released(event)
        lock.release()


def mark_lock_held(event: str, *, thread: str = "", **fields) -> None:
    with _lock_holder_lock:
        _lock_holders[str(event)] = {
            "holder": str(event),
            "thread": thread or threading.current_thread().name,
            "since": time.perf_counter(),
            "fields": dict(fields),
        }


def mark_lock_released(event: str) -> None:
    with _lock_holder_lock:
        _lock_holders.pop(str(event), None)


def lock_holder_snapshot(event: str = "") -> dict:
    with _lock_holder_lock:
        if event:
            row = dict(_lock_holders.get(str(event)) or {})
        else:
            # Longest-held lock overall (best-effort hang clue).
            row = {}
            oldest = None
            for item in _lock_holders.values():
                since = float(item.get("since") or 0.0)
                if oldest is None or since < oldest:
                    oldest = since
                    row = dict(item)
    if not row:
        return {"holder": "", "thread": "", "held_ms": 0}
    since = float(row.get("since") or 0.0)
    held_ms = ((time.perf_counter() - since) * 1000.0) if since else 0.0
    return {
        "holder": row.get("holder") or "",
        "thread": row.get("thread") or "",
        "held_ms": round(held_ms, 1),
    }


def lock_holders_summary(limit: int = 8) -> str:
    now = time.perf_counter()
    with _lock_holder_lock:
        rows = sorted(
            (
                (
                    (now - float(item.get("since") or now)) * 1000.0,
                    str(item.get("holder") or ""),
                    str(item.get("thread") or ""),
                )
                for item in _lock_holders.values()
            ),
            reverse=True,
        )
    parts = [
        f"{name}@{thread}:{held_ms:.0f}ms"
        for held_ms, name, thread in rows[: max(1, int(limit))]
        if name
    ]
    return " | ".join(parts)


def begin_request_trace(
    request_id: str,
    *,
    method: str = "",
    path: str = "",
    operation_id: str = "",
) -> None:
    """登记一条进行中的 HTTP 请求，供卡死看门狗使用。"""
    global _last_request_begin
    rid = str(request_id or "") or uuid.uuid4().hex[:8]
    now = time.perf_counter()
    with _inflight_lock:
        _last_request_begin = now
        _inflight_requests[rid] = {
            "request_id": rid,
            "method": method,
            "path": path,
            "operation_id": operation_id,
            "thread": threading.current_thread().name,
            "started": now,
        }


def end_request_trace(request_id: str, *, status: int | None = None) -> None:
    global _last_request_end
    rid = str(request_id or "")
    now = time.perf_counter()
    with _inflight_lock:
        row = _inflight_requests.pop(rid, None)
        _last_request_end = now
        inflight_n = len(_inflight_requests)
    if not row:
        return
    elapsed_ms = (now - float(row.get("started") or now)) * 1000.0
    path = str(row.get("path") or "")
    if elapsed_ms >= _STALL_WARN_MS:
        emit(
            "WARN",
            "http_request_end",
            force=True,
            request_id=rid,
            operation_id=row.get("operation_id") or "",
            method=row.get("method") or "",
            path=path,
            status=status if status is not None else "",
            elapsed_ms=f"{elapsed_ms:.1f}",
            thread=row.get("thread") or "",
            inflight=inflight_n,
        )


def inflight_request_snapshot(limit: int = 12) -> list[dict]:
    now = time.perf_counter()
    with _inflight_lock:
        rows = [
            {
                "request_id": row.get("request_id") or "",
                "method": row.get("method") or "",
                "path": row.get("path") or "",
                "thread": row.get("thread") or "",
                "operation_id": row.get("operation_id") or "",
                "elapsed_ms": round((now - float(row.get("started") or now)) * 1000.0, 1),
            }
            for row in _inflight_requests.values()
        ]
    rows.sort(key=lambda item: float(item.get("elapsed_ms") or 0.0), reverse=True)
    return rows[: max(1, int(limit))]


def _stall_watchdog_loop() -> None:
    while True:
        time.sleep(_STALL_POLL_S)
        try:
            now = time.perf_counter()
            with _inflight_lock:
                begin_age_ms = (
                    (now - _last_request_begin) * 1000.0 if _last_request_begin else -1.0
                )
                end_age_ms = (now - _last_request_end) * 1000.0 if _last_request_end else -1.0
                inflight = [
                    {
                        "request_id": row.get("request_id") or "",
                        "method": row.get("method") or "",
                        "path": row.get("path") or "",
                        "thread": row.get("thread") or "",
                        "elapsed_ms": round(
                            (now - float(row.get("started") or now)) * 1000.0, 1
                        ),
                    }
                    for row in _inflight_requests.values()
                ]
            stuck = [
                row
                for row in inflight
                if float(row.get("elapsed_ms") or 0.0) >= _STALL_WARN_MS
            ]
            if not stuck and not (
                inflight and end_age_ms >= _STALL_WARN_MS and begin_age_ms >= _STALL_WARN_MS
            ):
                continue
            scan_bits = {}
            try:
                from vg.state import STATE, scan_lock_status, thumb_bulk_roots

                scan_bits = {
                    "scanning": bool(STATE.get("scanning")),
                    "updating": bool(STATE.get("updating")),
                    "scan_root": STATE.get("scan_root") or STATE.get("root") or "",
                    "lib_gen": STATE.get("lib_gen") or 0,
                    "thumb_bulk": ",".join(thumb_bulk_roots()[:6]),
                    **scan_lock_status(),
                }
            except Exception:
                scan_bits = {}
            sample = " | ".join(
                f"{row.get('method')}:{row.get('path')}@{row.get('thread')}:{row.get('elapsed_ms')}ms"
                for row in (stuck or inflight)[:8]
            )
            emit(
                "WARN",
                "http_server_stall_suspect",
                force=True,
                inflight=len(inflight),
                stuck=len(stuck),
                begin_age_ms=f"{begin_age_ms:.0f}",
                end_age_ms=f"{end_age_ms:.0f}",
                locks=lock_holders_summary(),
                sample=sample,
                **scan_bits,
            )
        except Exception:
            continue


def ensure_stall_watchdog() -> None:
    """只启动一次：报告卡住的 waitress/Flask 请求线程。"""
    global _stall_watchdog_started
    if _stall_watchdog_started:
        return
    _stall_watchdog_started = True
    threading.Thread(
        target=_stall_watchdog_loop,
        daemon=True,
        name="http-stall-watchdog",
    ).start()
    emit("INFO", "http_stall_watchdog_started", force=True, poll_s=_STALL_POLL_S)


def aggregate(event: str, elapsed_ms: float = 0.0, *, failed: bool = False) -> None:
    """汇总高 QPS 成功路径；出错时仍应另外调用 error()。"""
    global _last_aggregate_flush
    now = time.monotonic()
    with _agg_lock:
        row = _aggregates[event]
        row["count"] += 1
        row["errors"] += int(failed)
        row["total_ms"] += max(0.0, elapsed_ms)
        row["max_ms"] = max(row["max_ms"], elapsed_ms)
        samples = row["samples"]
        if len(samples) < 512:
            samples.append(max(0.0, elapsed_ms))
        if now - _last_aggregate_flush < 5.0:
            return
        snapshot = dict(_aggregates)
        _aggregates.clear()
        _last_aggregate_flush = now
    for name, values in snapshot.items():
        _emit_aggregate(name, values)


def _emit_aggregate(name: str, values: dict) -> None:
    if not values["errors"] and values["max_ms"] < _slow_ms:
        return
    count = int(values["count"])
    avg = values["total_ms"] / count if count else 0.0
    samples = sorted(values["samples"])
    p50 = samples[int((len(samples) - 1) * 0.50)] if samples else 0.0
    p95 = samples[int((len(samples) - 1) * 0.95)] if samples else 0.0
    emit(
        "PERF",
        name,
        force=True,
        count=count,
        errors=int(values["errors"]),
        avg_ms=f"{avg:.1f}",
        p50_ms=f"{p50:.1f}",
        p95_ms=f"{p95:.1f}",
        max_ms=f"{values['max_ms']:.1f}",
    )


def flush_aggregates() -> None:
    global _last_aggregate_flush
    with _agg_lock:
        snapshot = dict(_aggregates)
        _aggregates.clear()
        _last_aggregate_flush = time.monotonic()
    for name, values in snapshot.items():
        _emit_aggregate(name, values)


atexit.register(flush_aggregates)
