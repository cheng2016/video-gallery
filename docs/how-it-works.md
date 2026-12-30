# 三步上手：扫盘 → 封面墙 → 点播

本地视频库把硬盘文件夹变成可刷的私人影院。下面三张图讲清核心路径。

## 1. 扫盘

选择磁盘或媒体目录后点 **扫描所选项**。新磁盘会自动加入统一片库，多块盘可以一起挂着。macOS 会显示 `~/Movies`、`~/Videos` 和 `/Volumes` 下的外置卷。

![扫盘](images/01-scan.jpg)

## 2. 封面墙

扫描完成后左侧按 **频道 / 盘** 浏览，中间是封面墙。可按格式、主题、背景筛选（三行随频道联动），也可用拼音 / `ext:mkv` / `theme:科幻` 搜索。扫描过程中页面顶部显示进度面板。

![封面墙](images/02-cover-wall.jpg)

## 3. 点播

点封面即可播放：浏览器内播；难播格式可用系统播放器。m3u8 / TS 可转 MP4，浏览器无声可修声音。播放页可按起止时间制作 GIF，或把一段截成新视频加入片库。

![点播](images/03-play.jpg)

### 演示动图

![演示](images/demo.gif)

---

Windows 免安装包见 [Releases](https://github.com/cheng2016/video-gallery/releases)；macOS 源码模式双击仓库中的 `start.command`（首次可右键选择“打开”）。
示例目录结构见 [`samples/demo-library`](../samples/demo-library/)。

### 隐私与反馈

- 顶栏 **设置**：可关预览图加密；可选缓存写在程序目录或视频盘 `.video_gallery_cache`；时长和音频探测默认关闭。  
- macOS 预览图/转码推荐先运行 `brew install ffmpeg`；局域网被拦截时在系统防火墙中允许 Python 接收连接。
- **设置 → 反馈问题** → [中文 Issues 模板](https://github.com/cheng2016/video-gallery/issues/new/choose)（扫不到 / 没声音 / 封面错）。
