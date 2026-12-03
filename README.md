# EmojiDMRender

全自动直播录制与彩色弹幕渲染工具，支持 B站 / 抖音 / 斗鱼录播，核心亮点是**平台彩色表情包**、**Unicode Emoji表情符号渲染**与 **WebUI 表情图鉴收藏**；下播后自动无损合并分段、生成封面、投稿至 **B站 / AcFun** 并清理源文件。

---

## 一、核心特点

### 1. 平台表情包 & Unicode Emoji表情符号渲染
告别传统字幕里表情变成 `[捂脸]` 纯文字或单色线框的尴尬：直接将平台原生彩色表情与 `Noto-3D-128.ttf` / `Segoe UI Emoji` Unicode Emoji表情符号一同高清烧录进视频。

<img src="assets/crop-emoji.jpg" width="520" alt="平台彩色表情与 Unicode Emoji表情符号渲染效果">

### 2. WebUI 表情图鉴收藏与增量更新
内置 `/emojis` 表情图鉴页，可按平台浏览、搜索所有本地与在线同步的官方/房间/隐藏/限时表情，支持只增不删的**增量检查更新**。

<img src="assets/webui-emoji-douyin.jpg" width="420" alt="WebUI 抖音表情图鉴"> <img src="assets/webui-emoji-bilibili.jpg" width="420" alt="WebUI B站表情图鉴">

### 3. 礼物 / SC / 上舰圆角面板
支持左右自由配置（默认左侧 SuperChat、右侧礼物与上舰），按金额自动匹配配色与停留时长，并支持同人连续送礼合并累加（如 `送出 跑车 ×3`）。

<img src="assets/crop-panel.jpg" width="520" alt="左侧 SuperChat 与右侧礼物/上舰累加面板">

### 4. VIP 胶囊高亮
按 UID 或昵称配置 `vip_users`，自动附加 `用户名:内容` 前缀与自定义颜色的高亮椭圆胶囊边框。

<img src="assets/crop-vip.jpg" width="560" alt="VIP 胶囊高亮效果">

### 5. 自动字体回退，告别豆腐块 `□`
当主字体缺少生僻字或楔形文字等冷门字符时，自动检索系统注册表 `FontLink` 与本机已安装字体补全字形，避免出现方框缺字。

<img src="assets/crop-cuneiform.jpg" width="560" alt="楔形文字等生僻字符自动回退渲染">

### 6. 全流程自动化与 WebUI 后台
- **自动后处理**：下播后自动按分辨率无损合片、支持人脸睁眼抽帧（MediaPipe）或模板叠加封面、B站周期追加分 P 与自动进合集、定时移入回收站。
- **WebUI 管理（默认 `http://127.0.0.1:5000`）**：任务启停与配置差异热生效、内置**投稿速查**（实时查询 B站分区 `tid` / 合集 `season_id` / 一键同步合集标题 / 常用占位符）、多平台账号扫码与续期、实时彩色日志流，以及三套可切换暗色主题。

<img src="assets/webui-record.jpg" width="280" alt="WebUI 录制监控页"> <img src="assets/webui-queue.jpg" width="280" alt="WebUI 队列状态页"> <img src="assets/webui-config.jpg" width="280" alt="WebUI 配置管理页">

---

## 二、三大渲染引擎对比与选型

| 引擎 | 视觉特性 | 实测速度 & CPU | 选型建议 |
| :--- | :--- | :---: | :--- |
| **`gpu_render`**（默认推荐） | 彩色表情 / Unicode Emoji表情符号 / VIP 胶囊 / 圆角面板 | **8.1x**（高密 7.0x）· 约 7% | 综合最佳，全程 NVIDIA 显卡硬解硬编，音画零差 |
| **`cpu_render`** | 与 `gpu_render` **100% 一致** | **4.3x**（高密 2.4x）· 较高 | 无 N 卡时的高清彩色替代方案，高弹幕密度下较慢 |
| **`ass_render`** | 仅纯色文字与矢量框（表情退化为文本/线框） | **8.3x**（高密 6.7x）· 约 11% | 硬件门槛最低、轻量快速，适合传统文字弹幕场景 |

> 以上倍速来自同一设备（RTX 4070 Ti SUPER，1080p60 抖音录像 `hevc_nvenc 6M` + `aac 128K`）的 1 小时常规分段与 30 分钟高密度（1,073 条事件）对比实测。

以下为同一视频、同一份弹幕在相同时间点的原始纯净画面与三大引擎渲染效果对比：

![原始画面与三大渲染引擎同帧对比](assets/engine-compare.jpg)

---

## 三、安装与使用

### 1. 环境要求与安装

- **系统**：Windows x64
- **Python**：**3.12**（`requirements.txt` 中的核心依赖要求 Python `>= 3.12`，请直接使用 3.12）
- **FFmpeg / biliup**：程序优先查找项目 `tools/` 目录与系统 `PATH`；Windows 下如未检测到 `ffmpeg`/`ffprobe` 或 `biliup.exe`，首次运行到对应功能时会提示「**回车自动安装**」并自动下载解压到 `tools/`（也可手动放置到 `tools/` 或加入 `PATH`）
- **显卡（推荐）**：NVIDIA 显卡与较新驱动（用于 `gpu_render`；无 N 卡可在配置中改用 `engine: cpu_render` 与 `use_gpu_encode: false`）

```powershell
# 1. 下载代码并进入项目目录（或从 Releases 下载解压后进入目录）
git clone https://github.com/zhixin626/EmojiDMRender.git
cd EmojiDMRender

# 2. 创建虚拟环境并安装依赖
py -3.12 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. 安装浏览器内核（用于 WebUI 扫码登录抖音 / 斗鱼 / AcFun 及斗鱼表情同步）
.\venv\Scripts\playwright install chromium
```

> **可选模型**：若封面 `render_on_image` / `extract_frame` 需要 AI 人脸与睁眼优选打分，可将 MediaPipe 的 `face_landmarker.task` 模型放到 `models/face_landmarker.task`（不放时自动跳过人脸打分，仍可正常抽帧）。

### 2. 快速开始

配置按 **`DMR/Config/default.yml` → `configs/global.yml` → `configs/<主播名>.yml`** 三层顺序覆盖。首次运行 `main.py` 会自动从 [configs_example/](configs_example/) 初始化 `configs/` 目录，完整参数与注释见 [default.yml](DMR/Config/default.yml)。

在 `configs/` 下新建 `<主播名>.yml`，填入直播间地址与输出目录即可：

```yaml
enable: true

download_args:
  url: https://live.bilibili.com/123456
  output_dir: Tasks文件/示例主播

upload_args:
  dm_video:
    target: bilibili
    account: b站_主账号
    tid: 65
    title: '[{STREAMER.NAME}] {STIME.MONTH}月{STIME.DAY}日直播回放'
    tag: 直播回放
```

启动程序：

```powershell
.\venv\Scripts\python.exe main.py
```

启动程序后会自动打开 `http://127.0.0.1:5000`，首次使用建议到「表情」页点一次**检查更新**下载三平台表情包。

### 3. 开播手机提醒（Bark，可选）

使用免费的 iOS / iPadOS **Bark** App，主播开播时手机自动收到带头像与标题的弹窗通知，点击直接跳转对应直播 App。

<img src="assets/bark-notify.jpg" width="380" alt="Bark 开播推送通知效果">

1. App Store 安装 **Bark**，复制首页示例链接中的 `<你的Key>`。
2. 在项目根目录运行命令写入 `.login_info/.env`（自建服务端可追加一行 `BARK_SERVER=https://你的域名`）：
   ```powershell
   New-Item -ItemType Directory -Force .login_info | Out-Null; Set-Content -Encoding UTF8 .login_info\.env "BARK_KEY=你的Key"
   ```
3. 在 `configs/global.yml` 或单个 `<主播名>.yml` 中开启并重启程序生效：
   ```yaml
   bark_args:
     is_bark: true
     sound: birdsong  # 可选：birdsong / glass / healthnotification / silence
   ```

---

## 四、项目介绍

### 独立命令行脚本
除主程序 `main.py` 外，各核心环节也支持单独离线调用：
- `render_only.py`：批量离线渲染文件夹内的录像与 `.jsonl`/`.ass`（支持 `--minutes 3` 快速预览、`--transcode` 纯净转码）。
- `render_jsonl_emoji.py`：单文件或跨段渲染指定视频与 `.jsonl`。
- `merge_only.py`：单独执行分段无损合并。
- `upload_only.py`：按任务配置单独并行分 P 投稿。
- `cover_only.py`：交互式生成视频抽帧或模板封面。

<details>
<summary>目录结构概览（点击展开）</summary>

```text
DMR/
├── Config/              # 三层配置解析、变更对比与快照回滚
├── Task/                # 直播调度状态机（录播 → 渲染 → 合并 → 上传 → 清理）
├── Downloader/          # 视频流录制（ffmpeg / streamgears）与弹幕 .jsonl 记录
├── Render/              # 弹幕渲染（FontChain 字体回退、LayoutCompiler、贴图图集、GPU/CPU/ASS 引擎）
├── Merger/              # 同分辨率分段无损拼接与超长切分
├── Uploader/            # B站 Web 接口（biliwebapi）与 AcFun 投稿
├── Cleaner/             # 延迟移动、删除与移入回收站
├── Cover/               # 封面抽帧（MediaPipe）与 Pillow 模板渲染
├── LiveAPI/             # B站 / 抖音 / 斗鱼直播间状态与弹幕协议适配
├── Login/               # Cookie 管理、浏览器扫码与斗鱼换票续期
├── EmojiPack/           # 三平台表情包增量同步
└── WebService/          # Flask WebUI 后台
```

</details>

---

## 致谢

本项目初始基于 [SmallPeaches/DanmakuRender](https://github.com/SmallPeaches/DanmakuRender) 进行深度重构与重写，并参考和使用了以下开源项目：
[THMonster/danmaku](https://github.com/THMonster/danmaku)、[wbt5/real-url](https://github.com/wbt5/real-url)、[ForgQi/biliup](https://github.com/ForgQi/biliup)。

**本程序仅供研究学习使用！**
