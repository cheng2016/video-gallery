# Git 历史与架构演变分析

基准：`b1f2060`（2026-12-28）。行号对应该版本。

## 方法和局限

- 历史是线性的，`main` 上 73 个提交（另有 2 个 stash 提交），时间从 2026-07-23 到 2026-12-28。主要作者是 zhenjia.cheng，mitnick 做了初始提交和 README 修改。
- GitHub 上没有任何 PR 和 Issue（公开 API 返回空列表）。下文以关键提交代替 PR。
- 引用检查用的是静态文本和 AST 匹配，查不到运行时拼接的名字和仓库外的客户端。
- 没有运行应用或测试做删除验证。“安全”表示静态搜索无引用。
- 大文件是抽读的，提交归因部分依据提交信息和改动统计，没有逐行 blame。

## 一、架构演变

| 阶段 | 时间 | 关键提交 | 变化 |
|---|---|---|---|
| 单文件原型 | 07-23 ~ 08-03 | `eccc930` `0a6648a` `96c2154` `8366f92` | `app.py` 从 2777 行长到 3663 行；m3u8 解析、转 MP4、虚拟网格 |
| 拆包 | 08-04 | `9204235` | 拆出 `vg/`，`app.py` 剩 9 行 |
| 多盘 | 08-04 ~ 08-06 | `634c202` `8dfcf6c` `d42b7ca` `5119384` | 多盘片库、按盘隔离落盘、隐私模式、打包 |
| 契约分层 | 08-06 | `d4067fb` | schema、catalog、repository、8 个路由模块；`web.py` 1767 → 1207 行 |
| 增量持久化与跨平台 | 08-06 ~ 08-19 | `08ffcf9` `a2fe977` `c7490b2` | macOS、静态导出、探测结果增量保存 |
| SQLite | 08-19 | `f520651` | `index.json` 改为 `catalog.sqlite`，明确不迁移旧文件 |
| 可观测性与性能 | 08-20 ~ 08-26 | `42d791f` `8d94556` `9c7e3eb` `c741649` `0c8c381` `1ef8d47` | 结构化日志、磁盘缓存、采样指纹查重、并行扫盘 |
| 双平面与热启动 | 09 月 | `b8256c7` `690315a` `f2ebc21` `f1a7894` `4958b54` | 运行时与持久化分离、单飞加载、目录快照 |
| 功能扩展与收敛 | 10 月 ~ 12 月 | `4898b5b` `18bbd0b` `de5d8b6` `7ca9e60` `1c7a4b6` `b1f2060` | GIF/截段、扫描与补图解耦、旋转和 H.265 兼容 |

主要趋势：`d4067fb` 做过一次分层，之后只新增了一个路由模块（`excerpt`）。浏览、播放、缩略图、删除仍在 `web.py`，它又涨回 4524 行。`templates/index.html` 有 11586 行。

## 二、有意的设计（保留）

| 设计 | 位置 | 提交 | 依据 |
|---|---|---|---|
| 写库统一走 `serialize_video_item` | `vg/schema.py:121-173` | `d4067fb` | `docs/data-contract.md`、契约测试 |
| 持久化/运行时双平面 | `docs/data-contract.md` | `b8256c7` | 提交信息和文档 |
| 比较根路径时不访问文件系统 | `vg/catalog_repository.py:48-80` | `f2ebc21` | docstring 记录了 20–30 秒卡顿 |
| 片库单飞加载 | `vg/disk_libs.py:24-62` | `690315a` | 注释、测试 |
| 探测写库不推进 `structure_mtime` | `vg/catalog_db.py` | `4958b54` | 注释、测试 |
| 校验时间写 sidecar | `vg/catalog_db.py:533-565` | `0c8c381` | 避免打掉树缓存 |
| 扫描结果异常偏少时拒绝覆盖 | `vg/scan.py` | `0c8c381` | 提交信息 |
| 只做 192KB 采样指纹 | `vg/duplicates.py`、`vg/signatures.py` | `c741649` | 全文件哈希曾让启动卡数分钟（`805e726`） |
| 离线盘探测带超时 | `vg/drives.py:103-140` | `de5d8b6` | 测试 |
| 路由模块依赖注入 | `vg/routes/` | `d4067fb` | 契约文档、路由契约测试 |
| 转码失败缓存 | `vg/browser_play.py` | `1c7a4b6` | 避免 Range 请求反复重转 |

## 三、历史遗留和过时内容

### 功能被替换后留下的代码

| 内容 | 来源 | 现状 |
|---|---|---|
| `startConvertMp4`、`startFps30`、`updateToMp4Button`、`updateFps30Button` | `96c2154` / `cc87377` | `b8256c7` 统一转换面板后，各只剩定义（已复核） |
| `/api/convert-mp4/<vid>`、`/api/fix-audio/<vid>`、`/api/fps30/<vid>` | 同上 | 前端改用 `/api/transcode`，契约测试仍固定这些路由 |
| 播放页后台探测链（`media.py:790-951`） | `cc87377` | 启动入口在 `4958b54` 被移除，`web.py` 里的 pending 分支走不到 |
| `themeRow` / `themeTags` 整套 | `a2fe977` | 标签合并渲染后不再使用，`test_taxonomy.py` 仍断言 |
| `scan.py` 的重导出和兼容包装 | `d4067fb` | 文档写明“暂时”，只有测试依赖 |

### 要解决的问题已经不存在

| 内容 | 位置 | 说明 |
|---|---|---|
| `INDEX_NAME = "index.json"` | `vg/config.py:116` | `f520651` 后没有任何读取方 |
| 剥离旧“盘标签前缀” | `vg/roots.py:165-171` | 推断：旧数据来源已不再读取。删前需确认 |
| “兼容旧缓存页面”的旧节点监听 | `index.html:9559` | 推断：旧页面运行的是它自己的旧 JS |
| G 盘不同步诊断 | `vg/roots.py:545-577`、`vg/routes/roots.py:71-92` | `01a2a70` 称根因已修。仍强制落盘，可降级 |
| bootlog 自诊断输出 | `vg/bootlog.py` | 为日志序号问题加的，无法证明问题不会复发 |

播放卡住诊断（`1c7a4b6`）和删除索引残留诊断（`9635953`）要追的问题没有证据表明已解决，保留。

### 过时文档

- `docs/data-contract.md:47`、`README.md:142` 说重复判定含“同名”，`afb7bc7` 起已改为同大小加采样指纹。
- `docs/data-contract.md:9` 称 `index.json` 是兼容遗留，实际没有代码读它。
- Issue 模板要求附 `startup.log`，应改为 `logs/latest.txt` 指向的文件。
- `release.yml` 打包的 `HOW_IT_WORKS.md` 图片链接在发布包里会断。

## 四、可移除清单

### 第一批：静态搜索无引用

| 文件 | 符号 |
|---|---|
| `templates/index.html` | 上面四个旧 JS 函数；未使用的 CSS 类 `.collapsed`、`.lib-nav-label`、`.lib-nav-text`、`.type-list`、`.media-row-btn` |
| `templates/static_site.html` | `ensureHttpGallery` |
| `vg/disk_libs.py` | `save_library_items`、`_root_key`、`_RUNTIME_INDEX_FIELDS` |
| `vg/cache.py` | `has_encrypted_thumb`、`_normalize_folder_counts` |
| `vg/catalog_db.py` | `load_catalog_by_rel` |
| `vg/scan.py` | `_fill_missing_thumbs`、`find_video_by_id` 包装 |
| 其他 | `state.metadata_running_for`、`thumb_jobs.thumbnail_recently_failed`、`util.log_perf`、`diagnostics.inflight_request_snapshot`、`bootlog._MAX_LOG_BYTES`/`_KEEP_LOG_BYTES`、`config.INDEX_NAME` |
| 未用 import | `web.py`、`scan.py`、`media.py`、`convert.py`、`cache.py`、`streaming.py`、`trash.py`、`main.py` 里的若干项 |

### 第二批：要同步改测试或调用方

`query_catalog_facets`、`find_probe_donor`、`save_libraries_by_root`、`wants_player_video_meta`、后台探测链、`_file_fingerprint`、`scan.py` 重导出、`themeRow` 整套、`drives._path_key`。

### 第三批：确认没有外部使用方后再删

三个旧转换 POST 接口、`POST /api/rescan`、`POST /api/export-static/reveal`、HTA 静态启动器。
`/api/convert-mp4/job/<id>` 和 `/cancel` 仍在使用，不能删。

### 不要删（关系到用户磁盘数据）

- SQLite schema 迁移、`structure_mtime` 补写、`last_validation_at` 回退。
- `.vgt` 的 `VG1` 解密、明文 JPEG 兼容、`vault.key`。
- 旧截帧失败标记的判断、旧缓存目录和旧导出布局清理。
- `catalog_repository.find_video_by_id`（注释写“兼容”，实际是主要入口）。

## 五、顺带发现的问题

1. **缓存模式切换会删目录（已读代码确认）。** `LEGACY_DISK_CACHE_NAMES` 包含当前“缓存放视频盘”模式使用的 `.video_gallery_cache`。从 disk 模式切回 program 模式后，`ensure_cache_dir`（`vg/cache.py:328-378`）会对该目录执行 `rmtree`。其中的预览图和片库缓存会丢失。没有检查界面是否提示过用户，也没有实际运行验证。
2. **`startup.log` 每次启动被改名为序号 0 的日志，随后容易被清理掉**（`vg/bootlog.py:205-274`）。
3. **`start.bat:12-13` 在括号块里用 `%ERRORLEVEL%`**，没有 `py` 启动器的机器可能找不到 Python。按 cmd 语义推断，未实测。
4. **没有 Python 时的 HTA 退路可能打不开页面**（`vg/export.py:413`）。HTA 用 IE 引擎，页面用了 `async`/`await`。未实测。
5. `stash@{0}` 里有一段 `catalog_exists` 诊断日志没有合并，丢弃前可先导出补丁。
6. `preview_cache` 里大量指向临时目录的缓存是测试污染，`b1f2060` 已隔离测试，旧文件仍在。
