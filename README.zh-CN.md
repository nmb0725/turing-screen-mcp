# 图灵 3.5 寸副屏跨平台驱动与 MCP 服务 (Turing Screen MCP)

[![CI](https://github.com/nmb0725/turing-screen-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/nmb0725/turing-screen-mcp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/nmb0725/turing-screen-mcp)](https://github.com/nmb0725/turing-screen-mcp/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
![Author](https://img.shields.io/badge/author-NMB-7c3aed)

[English](README.md) | 简体中文

面向 **3.5 寸 `320×480` USB 图灵智显副屏**（`VID 0x1A86`, `PID 0x5722`）的跨平台 Python 驱动（支持 `macOS` / `Windows` / `Linux`）、Home Assistant 智能家居桌面牌、Stream Deck 扩展屏以及 **MCP Server**。

> **无需实体硬件**：加 `--no-hardware` 启动后，在 iPad/平板上打开 `http://127.0.0.1:8765/ipad` 全屏 Kiosk 页面，即可把副屏桌面牌直接跑在平板上，无需图灵小屏。

![界面实景画廊](docs/images/gallery.png)

---

## 核心特性

- **零 `numpy` 跨平台底层驱动**：纯 Python `RGB565 LE` 像素编码、`16×16` 脏矩形增量刷新（局部更新约 `100–320ms`，整帧约 `2.0s`）、大面积变动自动合并单帧全刷、异步最新帧槽硬件推屏线程（硬件忙时自动丢弃过期帧）、USB 断线自动重连，并已解决多项常见硬件坑（macOS `AppleUSBACMData` ZLP 纵拉花屏、64 字节 CDC 边界 29px 错位、横屏 `TO_BLACK` 残留 160px 等）。
- **4 套大字体桌面页面 + 浏览器虚拟预览**：内置 `desk_home`（桌面主屏）、`event_feed`（近期动态）、`now_playing`（正在播放）、`night_clock`（极简夜钟）及兼容系统监控页；支持 `--no-hardware` 无硬件浏览器实时预览调试，并内置 `/ipad` 全屏 Kiosk 模式（纯 ES5，兼容 iOS 9.3.5 Safari），配合 `frame_seq`/ETag 条件缓存实现低延迟画面同步。
- **Home Assistant 双向联动**：通过 `/api/states`、`/api/history/period` 与 `/api/camera_proxy` 直连轮询实体、历史曲线和摄像头抓拍，自动同步并清洗 HA `friendly_name`（无需写死设备名）；同时支持 MQTT Discovery 自动注册 `light` / `select` / `button` 实体与多类主题插播。
- **丰富的全屏插播层**：支持最多 3 曲线双 Y 轴历史趋势图（严格按传入 `color` 原样渲染，提供 `phosphor` 示波器磷绿、`inverted` 倒色亮底和 `dark` 配色并支持一键切换）、摄像头实时抓拍（支持事件触发自动插播 `camera.auto_overlay`）、AI 动态 KPI 卡片与通知弹窗，支持再次按键关闭。
- **原生 MCP Server（`/mcp` & `stdio`）**：守护进程启动后直接在 `http://127.0.0.1:8765/mcp` 暴露 Streamable HTTP MCP 端点，提供 **14 个 `screen_*` 工具**（包含 `screen_get_preview` 让多模态 AI 直接“看到”小屏实时画面，以及 `screen_show_ai_trends` 展示 AI 会话趋势）。
- **Stream Deck 静默无弹窗控制（`/api/sd/*`）**：配合 Elgato Stream Deck「网站 → 后台 GET 请求（`openInBrowser: false`）」实现零窗口切页、调亮度、开关屏、切图表配色及弹窗；掉电卡死时还有 best-effort USB 自动恢复（手动兜底：`scripts/reset_streamdeck_usb.py`）。
- **网页设置控制台（`/settings`）**：浏览器里直接调亮度、iPad Kiosk 开关、Stream Deck 自动唤醒、快速黑屏补丁、媒体/相机自动插播、AI HUD 自动切页（含 AGY / DSH 独立开关、DSH Bot 策略下拉 `deprioritize` / `ignore` / `include`、任务结束自动趋势图开关及停留时长）与通知/返回时长，改动经 `/api/settings` 持久化回 `config.yaml`。
- **跨平台自适应系统监控**：CPU 全平台统一按逻辑核心总占用采样，内存自动适配各系统真实口径（macOS 读取 `vm_stat` 对齐活动监视器、Windows 对齐任务管理器 `psutil`、Linux/树莓派按 `MemAvailable` 排除可回收缓存）。
- **macOS 桌面可选增强**：支持 Mac 息屏/休眠联动熄屏（先推整屏纯黑帧再关背光）、`MediaRemote` 媒体播放自动切页以及原生 Swift 菜单栏启动器（`/Applications/Turing Screen.app`）。

---

## 界面真实截图

以下截图均由项目内置 `PageRenderer` 直接以 `480×320` 原生分辨率渲染输出（已使用脱敏示例数据）：

| 桌面主屏 (`desk_home`) | 近期动态 (`event_feed`) | 正在播放 (`now_playing`) |
| :---: | :---: | :---: |
| ![桌面主屏](docs/images/desk_home.png) | ![近期动态](docs/images/event_feed.png) | ![正在播放](docs/images/now_playing.png) |
| **极简夜钟 (`night_clock`)** | **双 Y 轴曲线 · 磷绿 (`phosphor`)** | **三分区曲线 · 倒色 (`inverted`)** |
| ![极简夜钟](docs/images/night_clock.png) | ![双Y轴曲线](docs/images/chart_phosphor.png) | ![三区温度曲线](docs/images/chart_inverted.png) |
| **AI 会话 HUD · 上下文分布 (A1)** | **AI 会话 HUD · 执行进度 (A2)** | **AI 会话趋势插播层** |
| ![AI HUD 上下文](docs/images/ai_hud_context.png) | ![AI HUD 进度](docs/images/ai_hud_steps.png) | ![AI 趋势插播](docs/images/ai_trends.png) |

---

## 已验证的硬件注意事项

1. **请使用 USB-A to USB-C 数据线**：多数 `1A86:5722` 小屏的 Type-C 母座缺少 5.1kΩ CC 下拉电阻，直接用 C-to-C 线插电脑不会枚举设备，需通过 **USB-A to C 数据线**经由带 USB-A 口的扩展坞或显示器 Hub 连接。
2. **macOS 下自动绕过 `AppleUSBACMData` ZLP 花屏**：macOS 原生串口写超过 1 KB 会自动补发 ZLP 导致画面纵向错位。本驱动在 macOS 下 `transport: auto` 默认直连 **USB Bulk OUT**（`usb:1A86:5722`，基于 `libusb` + `pyusb`，免 `sudo`）。
3. **CDC 64 字节帧头隔离**：6 字节 `DISPLAY_BITMAP (197)` 帧头不能与像素字节合并一次发送，否则首包会产生 29 像素偏移；驱动层已严格拆包并由 [tests/test_driver.py](tests/test_driver.py) 锁定回归。
4. **横屏下全黑清屏补全**：该屏在横屏（`REVERSE_LANDSCAPE 480×320`）下单独发硬件 `TO_BLACK (103)` 指令右侧会残留 `160px` 原画面（竖屏下单条指令即可整屏清黑）；驱动 `to_black()` 现改为先发 `TO_BLACK`、再补一块 `160×320` 纯黑 `DISPLAY_BITMAP` 条带（比整屏 `480×320` 全黑位图快约 3 倍）并重置脏矩形缓存。

---

## 快速开始

### 纯虚拟预览（无需连接实体小屏）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v

python scripts/run_preview.py --no-hardware --host 0.0.0.0 --web-port 8765
```

浏览器打开 `http://127.0.0.1:8765` 即可实时预览画面、调试页面与各类弹窗；打开 `http://127.0.0.1:8765/ipad` 可进入全屏 iPad/平板 Kiosk 镜像模式（点按屏幕呼出控制条，含「门前镜头」「极简夜钟」快捷按钮）。

### macOS（Apple Silicon / Intel）

```bash
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v

# 连接小屏自检与启动（macOS 默认自动走 USB Bulk）
python scripts/selftest.py --brightness 20
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

**可选：安装 macOS 菜单栏启动 App（`/Applications/Turing Screen.app`）**：

```bash
bash scripts/install_macos_app.sh
```

支持菜单栏一键启停/重启、单实例防冲突、打开预览页与日志，并将日志 `~/Library/Logs/turing-screen.log` 自动控制在 `500 KB` 以内。

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest -v

.\.venv\Scripts\python scripts\selftest.py
.\.venv\Scripts\python scripts\run_preview.py
```

### Linux / 树莓派 / Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

更多后台自启与容器模板可参考 [Dockerfile](Dockerfile) 与 [deploy/com.turing.screen.plist.example](deploy/com.turing.screen.plist.example)。

---

## 配置说明（Home Assistant & MQTT）

将 [config/config.example.yaml](config/config.example.yaml) 复制为 `config.yaml`（已被 `.gitignore` 忽略），填入你的 Home Assistant 地址/长期访问令牌与 MQTT 凭据即可：

- `ha_api.sync_friendly_names: true`：自动读取并清洗 HA 实体的 `friendly_name`，并在后台轮询时动态更新设备名称，无需硬编码。
- 单个实体若想自定义显示名，可在配置中添加可选的 `label:` 字段覆盖。
- 可在 `config.yaml` 或 [config/default_pages.yaml](config/default_pages.yaml) 中调整页面列表、刷新频率、图表默认主题（`phosphor` / `inverted` / `dark`）与联动息屏开关。
- **可选零 Token AI 会话 HUD（`ai_hud.enabled: true`）**：本地零 Token 监控 Antigravity 会话状态、上下文分类占用及等待/重试告警；需安装 Node.js（通过 `ai_hud.node_path` 配置，Windows/Linux 请调整为本机路径）及 `agy-powertools` 插件的 `session-parser.mjs`（`ai_hud.powertools_parser_path`）。
- **可选零 Token DSH 会话 HUD（`dsh_hud.enabled: true`）**：增量直读 `~/.dsh/sessions` 多帧 `.jsonl.zstd`（`D1–D4` 视图，靛蓝-青绿双色族），与 AGY 共用 `ai_hud.idle_return_sec`（默认 `20s`）及任务结束「先 `10s` 自动趋势图 → 再 `20s` 柱状复盘」流程；默认 `bot_mode: "deprioritize"` 按 6 层优先级（`AGY > DSH 非 Bot > 主任务/直聊 Bot`）自动过滤定时自动任务、他人共享与外部 Bot，详见 [docs/DSH_HUD_DESIGN.md](docs/DSH_HUD_DESIGN.md)。

### 实体屏主题

在 `/settings` →「显示与通知」→「实体屏主题」选择模式，点击保存即可生效。设置写入当前配置文件的 `display` 段。也可向 `POST /api/settings` 提交 `{"theme_mode":"auto","light_hour":6,"dark_hour":19}`。

| 模式 | theme_mode | 行为 |
| --- | --- | --- |
| 经典 | `classic` | 保留原版界面。旧配置未设置模式时使用 |
| 暖白 | `light` | 暖白底，陶土橙强调 |
| 深色 | `dark` | 夜航蓝底，薄荷绿强调 |
| 自动定时 | `auto` | 按本机时间切换，默认 06:00 暖白、19:00 深色 |
| 跟随 macOS | `system` | 每次渲染使用系统外观，读取结果缓存 30 秒。非 Mac 或读取失败时按自动定时处理 |

`light_hour`、`dark_hour` 取 0 至 23 的整数，支持跨午夜，两个值相同时回退至 6 和 19。自动切换在下一次正常渲染时生效，不额外启动定时器。切换颜色时下一帧全刷，之后恢复局刷。夜钟保持低亮，相机图像保留原色，窗景按本地时间和天气变化。经典模式沿用原有配置。暖白和深色模式下，旧版 YAML 的标准色值跟随主题，非默认自定义色保留。图表未指定样式时，默认 phosphor 随主题适配。单次请求显式指定的配色、配置中的其他图表样式以及 Stream Deck 手动切换的图表配色优先。手动图表选择在重启后恢复为配置值。

---

## 生态集成

### 1. MCP Server（AI 桌面状态看板）

运行 `scripts/run_preview.py` 后，Streamable HTTP MCP 服务端点已直接挂载于 `/mcp`：

```json
{
  "mcpServers": {
    "turing-screen": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

也可通过 `scripts/run_mcp.py --api-url http://127.0.0.1:8765` 以 `stdio` 模式挂载。内置 14 个 `screen_*` 工具：

| 工具名 | 用途 |
| :--- | :--- |
| `screen_show_notice` | 弹出临时全屏通知（`info` / `warn` / `alert`） |
| `screen_render_card` | 动态绘制 KPI 数据卡片与可选迷你折线图 |
| `screen_show_image` | 缩放显示本地图片或 Base64 PNG/JPEG(支持 `show_bar` 标题栏开关与 `fit` contain/cover 适配) |
| `screen_show_ha_chart` | 绘制 1–3 条 HA 历史曲线（含顶部开关状态徽章） |
| `screen_show_ha_camera` | 拉取 HA `/api/camera_proxy` 实时抓拍画面并插播 |
| `screen_set_chart_theme` | 切换图表配色方案（`phosphor` / `inverted` / `dark` / `toggle`） |
| `screen_show_ai_trends` | 展示 AI 会话体检 KPI 与上下文增长趋势曲线插播 |
| `screen_clear_overlay` | 立即关闭当前插播层 |
| `screen_set_sensor` | 写入自定义传感器键值 |
| `screen_switch_page` | 切换当前常驻页面 |
| `screen_set_brightness` | 调节屏幕背光亮度（`0..100`） |
| `screen_set_power` | 开关屏幕（关屏前自动推整屏纯黑再关背光） |
| `screen_get_status` | 读取硬件状态、当前页、传感器及系统监控快照 |
| `screen_get_preview` | 返回当前帧 Base64 PNG，方便 AI 视觉核对显示效果 |

### 2. Stream Deck 静默控制（`GET /api/sd/*`）

在 Elgato Stream Deck 添加「网站」操作并勾选后台 GET 请求（`openInBrowser: false`）：

- **切页 / 智能轮切**：`GET http://127.0.0.1:8765/api/sd/page/{desk_home|event_feed|now_playing|night_clock|next|prev|toggle}`
- **Peek 回弹**：`GET .../api/sd/page/peek/{page_id}` 预览某页，第二次按键精确恢复之前视图（未过期插播、音乐、AI HUD）
- **开关与亮度**：`GET .../api/sd/power/{on|off|toggle}`、`GET .../api/sd/brightness/{up|down|0..100}`
- **图表配色切换**：`GET .../api/sd/chart_theme/{toggle|phosphor|inverted|dark}`
- **曲线与抓拍**：`GET .../api/sd/chart/ha?entity_id=...&hours=24`、`GET .../api/sd/camera/ha?entity_id=...`、`GET .../api/sd/camera/door`（按 `camera.entity_id` 一键门前抓拍，再按关闭）
- **AI / DSH 视图轮切与趋势**：`GET .../api/sd/ai/cycle`、`GET .../api/sd/ai/trends?duration_sec=30&toggle=true`、`GET .../api/sd/dsh/trends?duration_sec=30&toggle=true`、`GET .../api/dsh/state`
- **通知与清屏**：`GET .../api/sd/notify?title=...&body=...&level=warn&duration_sec=15`、`GET .../api/sd/card/status`、`GET .../api/sd/overlay/clear`

### 3. HTTP JSON 与 MQTT 推送

- **HTTP JSON**：`POST http://<host>:8765/api/notify`（以及 `/api/card`、`/api/chart/ha`、`/api/camera/ha`、`/api/image`、`/api/control`）
- **MQTT**：向 `turing_screen/desk/notify`（以及 `/card`、`/chart`、`/camera`、`/image`）发布 JSON 或纯文本消息。

---

## 更多文档与开源协议

- [docs/protocol.md](docs/protocol.md) — 图灵 3.5 寸串口通讯协议完整说明
- [docs/PROJECT_HANDOFF.md](docs/PROJECT_HANDOFF.md) — 系统架构、渲染细节与硬件排障备忘录
- [config/default_pages.yaml](config/default_pages.yaml) 与 [config/config.example.yaml](config/config.example.yaml) — 页面与 HA/MQTT 配置模板

作者：[NMB](https://github.com/nmb0725) · 本项目基于 [MIT License](LICENSE) 开源。
