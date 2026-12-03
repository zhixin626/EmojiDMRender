# EmojiDMRender

面向 **B站 / 抖音 / 斗鱼** 的全自动直播录制与彩色弹幕渲染工具：无人值守录制直播流与 `.jsonl` 弹幕，使用 GPU 将 **平台彩色表情包、3D 彩色 Emoji、礼物/SC/上舰面板** 烧录进视频，下播后自动无损合并分段、生成封面、投稿至 **B站 / AcFun** 并按规则清理源文件，内置 **WebUI** 管理界面。

## 核心特性

- **三平台直播与弹幕同步录制**：支持 **B站 / 抖音 / 斗鱼**（流媒体自动选用 `ffmpeg` / `streamgears`，弹幕独立记录为带毫秒时间戳的 `.jsonl`，支持无损对齐分段）。
- **GPU 彩色弹幕渲染（`gpu_render`）**：NVDEC 硬件解码 + CuPy GPU 合成 + NVENC 编码，支持平台官方/房间/隐藏/限时表情包、3D 彩色 Emoji、VIP 边框与左右两侧可累加礼物/SC/舰长药丸面板（GPU 不可用时自动回退 CPU `cpu_render`）。
- **自动化后处理流水线**：下播自动按分辨率无损合并分段、支持 AI 人脸睁眼检测抽帧（MediaPipe）或 Pillow 模板封面、B站周期追加分 P 与自动进合集、AcFun 投稿以及延迟移入回收站。
- **开箱即用 WebUI**：支持任务启停与配置差异对比/热应用、多平台 Cookie 扫码与一键续期、实时日志流，以及三平台 **表情图鉴与增量更新**（`/emojis`）。

---

## 渲染效果与核心能力展示

### 1. 四大视觉特性实拍（1080p60 `gpu_render` 成片截帧）

![平台彩色表情、3D Emoji 与 VIP 胶囊描边](assets/feature-emoji-vip.jpg)

![VIP 胶囊、彩色表情与右下角连击礼物面板](assets/feature-panel-showcase.jpg)

- **礼物 / SC / 舰长圆角面板（Panel）**：左侧滑入 SuperChat 卡片，右侧滑入礼物与上舰卡片；支持按人民币金额自动匹配渐变色档位与停留时长，支持**同人连续送礼合并累加**（如 `送出 跑车 ×3`），滑出与顶升动画丝滑不重叠。
- **3D 彩色 Unicode Emoji**：支持 `Noto-3D-128.ttf` / `NotoColorEmoji.ttf` / 系统 `Segoe UI Emoji`，将常规渲染里单色空心的 `😭` `👊` `🤣` `👍` `🤡` 绘成高清彩色立体表情，并支持 RAQM 复杂序列排版。
- **平台原生彩色表情包**：自动按 `.jsonl` 中的平台字段（`bilibili` / `douyin` / `douyu`）加载本地与在线同步的官方/房间/隐藏/限时表情包，精准替换 `[表情名]` 与纯表情事件，无需人工逐个映射。
- **VIP 椭圆胶囊描边**：在 `vip_users` 中配置用户 UID 或昵称后，自动为该用户弹幕加上 `用户名:内容` 前缀与自适应高光椭圆胶囊边框，且严格居中对齐、测宽与绘制 100% 同源不碰撞。
- **全系统级自动字体回退（`FontChain`）**：主字体缺字时，按「Windows 注册表 `FontLink` / 系统语言与冷门区块字体（如楔形文字 `Segoe UI Historic`）→ 懒加载全机已安装字体」自动补全，最大限度消除豆腐块 `□`。

### 2. 传统 ASS 渲染 vs 彩色光栅渲染对比

以下截图截取自同一段真实抖音直播录像与 `.jsonl` 弹幕的同帧对比：左侧为传统 ASS 字幕渲染（`ass_render`），右侧为当前 GPU 彩色渲染（`gpu_render`）。

![传统 ASS 渲染与当前 GPU 彩色渲染真实对比](assets/render-compare.jpg)

- **左侧（传统 ASS `ass_render`）**：`[捂脸]` 等平台表情退化为纯方括号文本，Unicode Emoji（`🐢` `😆` `😭`）退化为单色线框符号。
- **右侧（彩色光栅 `gpu_render` / `cpu_render`）**：精准绘制抖音官方彩色 `[捂脸]` 表情与 3D 彩色 Emoji，支持无接缝合并外轮廓的渐变圆角卡片。

---

## 三大渲染引擎对比与选型

| 引擎 | 视觉特性 | 实测速度 & CPU | 选型建议 |
| :--- | :--- | :---: | :--- |
| **`gpu_render`**（默认推荐） | 彩色表情 / 3D Emoji / 圆角面板 | **8.1x**（高密 7.0x）· 约 7% | 综合最佳，全程 GPU 硬解硬编，音画零差，需 NVIDIA 显卡 |
| **`cpu_render`** | 与 `gpu_render` **100% 一致** | **4.3x**（高密 2.4x）· 较高 | 无 N 卡的高清彩色替代方案，高弹幕密度下较慢 |
| **`ass_render`** | 仅纯色文字与矢量框 | **8.3x**（高密 6.7x）· 约 11% | 硬件门槛最低、轻量快速，适合传统文字弹幕场景 |

> 测试条件：RTX 4070 Ti SUPER，1080p60 抖音录像（`hevc_nvenc 6M` + `aac 128K`），常规分段 1h / 高密分段 30m。

---

## 环境要求与安装

### 基础环境
- **系统**：Windows x64
- **Python**：3.12（建议 3.10+）
- **FFmpeg / biliup**：程序优先查找项目 `tools/` 目录与系统 `PATH`；Windows 下如未检测到 `ffmpeg`/`ffprobe` 或 `biliup.exe`，首次运行到对应功能时会提示「**回车自动安装**」并自动下载解压到 `tools/`（也可自行将它们放到 `tools/` 或加入系统 `PATH`）
- **显卡（推荐）**：NVIDIA 显卡与较新驱动（用于 `gpu_render` 硬解硬编与 GPU 合成；无 N 卡可在配置中改用 `engine: cpu_render` 与 `use_gpu_encode: false`）

### 安装步骤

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

> **可选模型**：若封面 `render_on_image` / `extract_frame` 需要 AI 人脸与睁眼优选打分，可将 MediaPipe 的 `face_landmarker.task` 模型放到 `models/face_landmarker.task`（未放置时会自动跳过人脸打分，仍可正常抽帧）。

---

## 快速开始

### 1. 创建任务配置文件

配置按 **`DMR/Config/default.yml` → `configs/global.yml` → `configs/<主播名>.yml`** 三层顺序覆盖。首次运行 `main.py` 会自动从 [configs_example/](configs_example/) 初始化 `configs/` 目录（含默认 `global.yml` 与禁用的 `example.yml`，无需手动复制）。

新建一个任务只需在 `configs/` 下放一个 `<主播名>.yml`，写上直播间地址与输出目录即可：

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

### 2. 启动程序

```powershell
.\venv\Scripts\python.exe main.py
```

常用启动参数：
- `--config <路径>`：指定全局配置（默认 `configs/global.yml`）
- `--debug`：输出调试级日志
- `--version`：查看版本号与仓库地址

### 3. 打开 WebUI 管理后台

启动后会自动打开 `http://127.0.0.1:5000`（端口可在 `webui.port` 修改，右上角 `⋮` 菜单支持切换三套暗色主题）：
- **任务与 Cookie（`/config`）**：查看任务启停、配置差异对比/在线编辑与热应用；内置**投稿速查**（实时查询 B站分区 `tid`、合集 `season_id` 并支持一键同步合集分集标题、常用模板占位符）；支持多平台账号扫码与一键续期。
- **表情图鉴（`/emojis`）**：按 **B站 / 抖音 / 斗鱼** 分类浏览表情包与自动缓存纯表情，支持搜索与增量检查更新。
  > 首次使用建议打开 WebUI「表情包管理」页点击**检查更新**，程序会自动将三平台表情包下载到 `./emoji_pack/`（B 站房间/大表情 `emoticon` 会在渲染时按需自动下载，斗鱼表情完整；抖音因接口限制会缺少少量隐藏表情，不影响绝大部分弹幕正常渲染，如有需要可自行在安卓模拟器中提取补充到 `./emoji_pack/douyin/`）。

完整参数与默认值注释见 [default.yml](DMR/Config/default.yml)。

---

## 开播手机提醒（Bark，可选）

**Bark** 是一款免费的开源 iOS / iPadOS 推送工具。开启后，主播一开播就会向你的手机发送带主播头像与直播标题的弹窗通知，点击通知可直接跳转打开 **B站 / 抖音 / 斗鱼** App（仅需在录制电脑配置，支持 iPhone / iPad，无需额外客户端常驻）。

1. **获取推送 Key**：在 App Store 搜索安装 **Bark**，打开 App 后从首页示例链接 `https://api.day.app/<你的Key>/这里改成你自己的推送内容` 中复制 `<你的Key>`（那串字母数字）。
2. **写入 `.login_info/.env`**（Windows 资源管理器不能直接新建以 `.` 开头的文件，可在项目根目录运行下面一行 PowerShell 命令）：
   ```powershell
   New-Item -ItemType Directory -Force .login_info | Out-Null; Set-Content -Encoding UTF8 .login_info\.env "BARK_KEY=你的Key"
   ```
   > 如自建了 Bark 服务端，可在 `.login_info/.env` 再追加一行 `BARK_SERVER=https://你的域名`（不填默认使用官方公共服务器 `https://api.day.app`）；`.login_info/` 已在 `.gitignore` 中忽略，不会上传密钥。
3. **开启推送开关**：在 `configs/global.yml` 全局开启，或只在想提醒的 `configs/<主播名>.yml` 中单独开启，完成后重启程序生效：
   ```yaml
   bark_args:
     is_bark: true
     sound: birdsong  # 可选铃声：birdsong / glass / healthnotification / silence
   ```

---

## 项目结构与独立工具

### 目录概览

```text
DMR/
├── Config/              # 三层配置解析、变更对比与快照回滚
├── Task/                # 直播生命周期调度状态机（录播 → 渲染 → 合并 → 上传 → 清理）
├── Downloader/
│   ├── Stream/          # 视频流录制引擎（ffmpeg / streamgears）
│   └── Danmaku/         # 弹幕事件记录器与分段 .jsonl 落盘
├── Render/              # 弹幕渲染模块
│   ├── core/            # 统一字体回退（FontChain/FontLink/系统扫描）、分辨率、FFmpeg 封装与日志
│   ├── layout/          # 弹幕排版编译器（LayoutCompiler）与跨段轨道衔接
│   ├── sprite/          # 贴图工厂（SpriteFactory）、圆角卡片绘制与图集打包
│   └── engines/         # 渲染后端：gpu_render / cpu_render / ass_render / transcode
├── Merger/              # 同分辨率分段无损拼接与超长自动切分
├── Uploader/            # B站 Web 接口（biliwebapi）与 AcFun 投稿
├── Cleaner/             # 延迟移动、删除与移入回收站
├── Cover/               # 封面抽帧（MediaPipe）与 Pillow 模板渲染
├── LiveAPI/
│   ├── Stream/          # B站 / 抖音 / 斗鱼房间状态与取流适配
│   └── Danmaku/         # 三平台弹幕 WebSocket 与 protobuf 解码
├── Login/               # Cookie 状态管理、浏览器扫码与斗鱼换票续期
├── EmojiPack/           # 三平台表情包增量同步
└── WebService/          # Flask WebUI 后台
```

### 独立命令行脚本

除了运行主程序 `main.py`，所有核心环节都可单独调用：

- `render_only.py`：对已有录像与 `.jsonl`/`.ass` 批量离线渲染（支持 `gpu_render` / `cpu_render` 使用 `--minutes 3` 快速预览）。
- `render_jsonl_emoji.py`：按跨段状态单文件或批量渲染指定 `.jsonl` + 视频。
- `merge_only.py`：单独执行分段无损合并。
- `upload_only.py`：单独将本地成片按任务配置并行分 P 投稿。
- `cover_only.py`：交互式单独生成视频或文字封面。

---

## 致谢

本项目初始基于 [SmallPeaches/DanmakuRender](https://github.com/SmallPeaches/DanmakuRender) 进行深度重构与重写，并参考和使用了以下开源项目：
[THMonster/danmaku](https://github.com/THMonster/danmaku)、[wbt5/real-url](https://github.com/wbt5/real-url)、[ForgQi/biliup](https://github.com/ForgQi/biliup)。

**本程序仅供研究学习使用！**
