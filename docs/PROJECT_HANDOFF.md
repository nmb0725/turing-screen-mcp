# 图灵 3.5 寸副屏跨平台驱动与智能桌面信息牌 —— 项目进度与技术方案文档

> 文档更新日期：2026-12-20  
> 适用对象：后续在 **Mac mini (macOS)** 上继续开发、调试与部署（开发者本人或 AI 编程助手可直接据此上下文无缝接续）  
> 相关设计规范：[UI 设计风格规范 (UI_STYLE_GUIDE.md)](UI_STYLE_GUIDE.md) ｜ [AI HUD 设计规格 (AI_HUD_DESIGN.md)](AI_HUD_DESIGN.md) ｜ [DSH HUD 设计规格 (DSH_HUD_DESIGN.md)](DSH_HUD_DESIGN.md)

---

## 1. 项目背景与定位

### 1.1 硬件基础与边界
- **目标硬件**：图灵 3.5 寸 Type-C 副屏（实测设备标识 `VID=0x1A86`, `PID=0x5722`, `Serial=USB35INCHIPSV2`）。
- **通信方式**：标准 **USB CDC ACM 虚拟串口**，而非 HDMI/DP 视频显示器。
  - Windows：`COMx`（内置 `usbser.sys`）
  - macOS：`/dev/cu.usbmodem*`（系统原生 `AppleUSBCDC` 免驱）
  - Linux / 树莓派：`/dev/ttyACM*`（系统原生 `cdc_acm` 免驱）
- **分辨率与色彩**：`480 × 320`（横屏）/ `320 × 480`（竖屏），16-bit `RGB565` 小端像素流。
- **性能边界**：受限于串口协议与全帧 307,200 字节传输量，整帧刷新约需 `~2.0s`；但同页仅更新变动区域（脏矩形增量刷新）仅需 **`~100–320ms`（约 7–21 KB）**。因此适合作为**常驻状态看板、桌面时钟、家居环境牌与远程通知/抓拍插播终端**，不适合高帧率视频播放。

### 1.2 为什么完全重写
- **旧版程序**（厂商旧版 Windows `UsbMonitor.exe`）：仅支持 Windows 的 .NET WinForms 客户端，依赖早已停更的 `OpenHardwareMonitorLib.dll`，无跨平台与 HA 联动能力。
- **官方近期开源仓库**（`xushouzun/TurzxOpenSource`）：同样仅面向 Windows/.NET（主力服务新款 WinUSB/Win207 屏），其 3.5 寸串口模块仅用于旧 `.data` 主题演示播放，不接实时传感器、不支持 macOS/Linux、无 MQTT/HA 或远程 API。
- **本项目定位**：基于 Python 3 打造**跨平台轻量显示守护进程**，常驻运行在 **24/7 开机的 Mac mini** 上（也可零改动迁移至闲置树莓派或 Docker），既能显示本机系统状态，又能双向接入 **树莓派 4 Docker 上的 Home Assistant + MQTT Broker**，并对外提供远程推图/通知 HTTP API。

---

## 2. 当前开发进度（截至 2026-12-20，`v1.1.0` 已发布并持续迭代）

### 已完成（第 1 步 ~ 第 5 步全部核心模块已落地）
- [x] **串口协议逆向与官方校对**：完整还原并核验 [protocol.md](protocol.md)，包含官方 `255` 冷启动探测与唤醒序列。
- [x] **跨平台底层串口驱动**：自动串口发现（`VID=0x1A86`, `PID=0x5722` + `V2` 识别）、线程安全控制、16×16 网格脏矩形追踪、纯 Python 无 `numpy` 的 `RGB565 LE` 编码、以及 **>60% / >12 块脏矩形自动合并单帧全刷提速**。
- [x] **真机硬件问题排查与修复**：已在 Windows `COM4` 实机上发现并彻底解决 **USB CDC 64 字节包边界 29 像素错位** 与 **桌面支架 180° 倒置（修正为 `reverse_landscape`）** 两个底层坑。
- [x] **跨平台系统采集器**：基于 `psutil` 采集主机名、OS 平台、CPU（全平台统一 `cpu_percent`）、**平台自适应内存**（`sample_platform_memory()`：macOS 读 `vm_stat` 对齐活动监视器 `App + Wired + Compressed`，Windows 对齐任务管理器 `psutil`，Linux/树莓派按 `MemAvailable` 排除可回收缓存）、磁盘、网络上下行速率与运行时长。
- [x] **YAML 声明式多页面渲染引擎（定位为 Stream Deck 扩展屏）**：
  - `desk_home`（**方案 C · 默认主页**）：去顶栏释放顶部空间（仅 HA 断连时浮出黄色 `OFFLINE` 角标），大号 `100pt` `HH:MM` 无秒时钟 + `20pt` 日期星期 + `38pt` 当前温度与 `16pt` 粗体 HA 天气实体的 3 日预报 + 大字智能底栏（常态 4 格与活跃提醒右侧补位统一显示 **干燥箱湿度 + 酒柜中层温度 `wine_mid_temp`（与干燥箱同主色 `theme.accent`）+ 本机 CPU + 本机内存**；有活跃电器或超阈值告警时左侧显示 `16pt` 高亮大字提醒 pill；支持自动同步 HA `friendly_name` 与 `label:` 手动覆盖）；
  - `event_feed`（**方案 4 · 近期动态**）：去顶栏，左上 `54pt` 时钟与室外天气 + 右上最新 1 条焦点大卡（`19–21pt` 粗体 + 详情）+ 下方 3 条 `18–19pt` 大字历史时间线（已按 `(entity_id, title)` 跨分钟去重，如运行中的洗衣机仅保留最新剩余时间那一条）；
  - `now_playing`（**方案 1 · 正在播放**）：去顶栏，顶部 `64pt` 大时钟与 `32pt` 室外天气条 + 下方 `164px` 大封面、`24pt` 粗体歌名、`17pt` 歌手专辑与通栏红条进度；优先通过轻量 Apple 签名 `/usr/bin/python3` 读取 `MediaRemote`（支持任意 macOS 媒体播放），直接提取系统封面字节（`kMRMediaRemoteNowPlayingInfoArtworkData`）及当前播放应用名（`MRMediaRemoteGetNowPlayingClient`）并缓存；**在 `desk_home` 下播放音乐自动切入，播放期间每 4s 刷新进度，暂停/停播 15s 自动退回主页**（不打断插播与手动切页；`/api/sd/page/toggle` 支持在音乐自动覆盖主页时在 `now_playing` ↔ `event_feed` ↔ `desk_home` 间智能轮切）；
  - `night_clock`（极简夜钟页 **方案 1**：纯黑低眩光 `124pt` 极简超大号冷灰蓝时钟 + 日期星期 + 底部无框单行室外天气/温度/湿度），同时向后兼容 `overview` / `homelab` / `home_env` 页面类型；
  - **30s 静默事件唤醒机制**：默认轮询调整为 `30s`（天气预报 30 分钟），无像素变化跳过 USB 发送，Stream Deck 按键/MQTT 插播与插播到期倒计时精准唤醒，延迟零妥协；
  - 临时插播层：`NoticeOverlay`、`CardOverlay`（AI/脚本动态卡片）、`ImageOverlay`（支持 `overlay_key` 再按关闭与底部 `30px` 不遮挡状态栏，`show_bar` 控制状态栏显隐、`fit` 支持 `contain`/`cover` 适配）、`ChartOverlay`（双/三曲线 HA 历史时序插播，严格按调用方传入的 `color` 参数原样绘制曲线不做强行转色，支持真实时间戳横轴、极值摘要卡、重复按压开关、附带双开关状态如 `USB:开 | 插座:关`，以及智能最小 Y 轴跨度 `min_span` 与 `phosphor`/`inverted`/`dark` 配色切换）
- [x] **Home Assistant REST 实体直连采集器 + MQTT Discovery**：
  - `collectors/ha_rest.py` 直接通过 HA `/api/states`、`/api/history/period` 与 `/api/camera_proxy` 读取实时实体、历史时序及摄像头抓拍字节（`fetch_camera_snapshot`，含远程主机与节点传感器），自动翻译中文天气；
  - `integrations/mqtt_ha.py` 自动注册英文实体 `Backlight`（`light.<device_id>_backlight`）、`Display Page`（`select.<device_id>_page`）、`Clear Overlay`（`button.<device_id>_clear_overlay`），并订阅 `{prefix}/chart`（历史曲线）与 `{prefix}/camera`（摄像头抓拍）。
- [x] **内嵌 Streamable HTTP `/mcp` 端点（对齐 Stream Deck 8.0 MCP 形态）**：
  - `run_preview.py` 启动后在 `http://127.0.0.1:8765/mcp` 直接暴露 MCP（`mcp_config.json` 只需配置 `"url": "http://127.0.0.1:8765/mcp"`），同时保留 `scripts/run_mcp.py` `stdio` 代理模式。
- [x] **自动重连与部署模板**：`app.py` 支持 USB 断线自动重连并恢复画面，提供 `deploy/com.turing.screen.plist.example` 与 `Dockerfile`。
- [x] **Mac mini 实机与 Stream Deck XL 联调**：
  - 已在 Mac mini 上通过 `libusb` + `pyusb` 默认走 USB Bulk（`usb:1A86:5722`，免 `sudo`）跑通 `20%` 亮度真实 HA REST + MQTT 数据上屏；
  - 已新增 `/api/sd/*` 静默后台 GET 接口，并在 Stream Deck XL 上新建独立 `Turing Screen` 配置文件（17 个按键覆盖切页、亮度/熄屏、专注/会议/状态卡片插播、清除插播与返回导航）；
  - 已落地主配置按键与 HA 双向联动：`弱电箱` 保留实时温度显示并支持短按 `24h` / 长按 `72h` 温湿度曲线；`儿童房` 通过 HA 原生模板实体 `sensor.kids_room_env` 实现单键双行温度+湿度并支持 `24h`/`72h` 曲线；路由（CPU 温度 + 弱电箱温度）与树莓派（CPU 温度 + 空闲内存）均支持 `24h`/`72h` 双曲线。
- [x] **门前摄像头抓拍上屏与来人自动弹窗**：
  - HA 接入家用摄像头（支持局域网 CS2 直连抓拍，约 `1.4s` 返回 `640×360` JPEG，10s 缓存），并在 HA 实体注册表改名为英文 **`camera.front_door_n1`**；
  - 小屏端新增 `fetch_camera_snapshot`、`fetch_camera_image_url`（安全 URL 校验 + 5MB/5s 限额）、`show_camera_url`（异步 + `latest-wins` 去重）、`show_ha_camera_snapshot`、MQTT `{prefix}/camera`（支持通用 `image_url` 与兼容旧 `entity_id`，自动忽略 `retain` 消息且失败静默不弹窗）及 HTTP `POST /api/camera/ha`、`GET /api/sd/camera/ha`；
  - Stream Deck 主配置新增「门前画面」键（展示实体绑定对应 `switch.<camera_power>` 保持纯图标无背景图；短按推 `20s` 再按关闭，长按强制刷新 `60s`）；
  - HA `automations.yaml` 新增自动化 **`automation.front_door_motion_snapshot`**（监听 `event.<camera_motion>`，仅在 `light.turing_35_desk_backlight == on` 且 `07:30–23:00` 触发，推送通用 `image_url` 到 `{prefix}/camera` + 30s 冷却）；
  - **命名规范**：所有 HA 实体 ID、自动化 ID、MQTT 主题及代码标识符一律使用英文，禁止拼音。
  - **MCP 工具扩展与按键收尾**：用户已完成 Stream Deck 按键完善；`mcp_server.py` 已补齐 HA 历史曲线（`screen_show_ha_chart`）、摄像头抓拍（`screen_show_ha_camera`）、图表配色切换（`screen_set_chart_theme`）与 AI 会话趋势（`screen_show_ai_trends`），共 14 个 `screen_*` 工具。

- [x] **Mac 息屏/睡眠联动熄屏**：通过 `collectors/sleep_macos.py`（纯 Python `ctypes` 轮询 `CoreGraphics` `CGDisplayIsAsleep`，`display.sleep_with_host: true`）在 Mac 息屏/休眠时先推整屏纯黑帧（`to_black()` + `_tracker.reset()`）再执行 `screen_off()` 关闭背光并暂停高频背景轮询，唤醒时仅恢复此前自动关闭的背光并强制整屏重绘
- [x] **注册 MCP 到 Antigravity**：已将 `http://127.0.0.1:8765/mcp` 挂载至 `~/.gemini/config/mcp_config.json`（`turing-screen`）
- [x] **macOS 应用程序手动启动器**：新增 `deploy/macos/TuringScreenApp.swift` 与 `scripts/install_macos_app.sh`，生成 `/Applications/Turing Screen.app` 菜单栏应用（状态/预览/设置快捷入口/启停/重启/查看及清空日志/一键勾选「开机自动启动」写入 `~/Library/LaunchAgents/com.turing.screen.launcher.plist`），默认抑制 `uvicorn`/`httpx` 常规访问轮询刷屏（可通过 `--verbose` 恢复）、对断线重连失败做日志去重与时间戳格式化，并将 `~/Library/Logs/turing-screen.log` 实时截断限制在 `<= 500,000` 字节（500 KB）以内
- [x] **零 Token AI 会话 HUD（`ai_hud`）与审阅加固**：新增 `collectors/ai_context.py`（两级 mtime 门控 + `agy-powertools` 本地解析）、A1/A2/A3 视图与 `AiTrendsOverlay`、`screen_show_ai_trends` MCP 工具及 `/api/sd/ai/cycle`、`/api/sd/ai/trends`；支持竖屏 `320×480` 响应式排布、渲染异常日志兜底、Windows UTF-8 子进程解码、`maxTokens` 缺失语义、首轮防缓存误报、连续失败降级及静默告警独立配置
- [x] **全局轻量化与日常常驻加固**：消除两份常驻 `swift-frontend` 编译器进程——息屏监听改用纯 Python `ctypes` CoreGraphics（省 `71 MB`），媒体监听切换为轻量 Apple 签名 `/usr/bin/python3` MediaRemote 助手（`9 MB` vs `52 MB`，支持任意 macOS 媒体播放）；字体 `lru_cache` 收敛至 32、HA REST 复用持久连接池、息屏时暂停高频采集；本机实测整套物理内存从 `235 MB` 降至 `116 MB`（降幅 `50.6%`），常驻单核 CPU 约 `1.3%`
- [x] **iPad Kiosk 旧帧缓存修复与刷新行为修正**：
  - 现象：iPad 打开 `/ipad` 时，历史上（如 16 点）的插屏画面反复出现，点「刷新」也只能清掉几秒；
  - 根因：帧缓存标识只使用进程内 `frame_seq`，服务每次重启都会从 `0` 重新计数，与 iPad Safari 中缓存的旧帧 URL `?seq=N` / ETag `"f-N"` 碰撞；服务重启后 ETag 再次匹配，浏览器拿 304 直接显示旧缓存帧。服务端本身只有一个 `overlay` 槽位并按 `expires_at` 过期，没有插屏队列；
  - 修复：`DisplayRuntime` 启动时生成随机 `frame_epoch`；ETag 改为 `"f-<epoch>-<seq>"`，帧 URL 改为 `?seq=<seq>&e=<epoch>`，`/api/frame/meta` 与状态接口暴露 `frame_epoch`；iPad 页面检测到 epoch 变化即重新拉帧，旧缓存永不匹配；
  - `/ipad` 顶栏「刷新」按钮由「强制拉单帧」改为真正的 `window.location.reload()` 页面刷新；`reload_hours`（默认 6 小时）仍为定时页面刷新；
  - 测试已补充重启后 epoch 不同、旧 ETag 不命中 304 的断言（当时全量 97 passed，2026-12-15 已增至 **105 passed**）。
- [x] **功能设置页与配置持久化**：新增 `/settings` 页面及 `GET/POST /api/settings`，支持 `display.streamdeck_auto_wake`、`display.to_black_patch`、`display.brightness`、`display.ipad_enabled`、`media.auto_switch`、`media.return_delay_sec`、`camera.auto_overlay`、`camera.duration_sec`、`ai_hud.auto_switch`、`ai_hud.idle_return_sec`、`notice.duration_sec`；保存时保留 YAML 注释与顺序写回 `config.yaml`，并实时更新运行态。
- [x] **显示器唤醒恢复与 Stream Deck 自动恢复**：`handle_host_wake()` 释放旧 libusb 句柄并重连/冷启动小屏；受 `display.streamdeck_auto_wake` 控制，唤醒后按延迟检查 Elgato 日志，异常时 USB reset，仍异常或 HID 监听器崩溃则重启 Elgato Stream Deck 应用；菜单栏 App 新增「重置 Stream Deck USB」。
- [x] **显示输出保守时序与息屏硬件快清开关**：USB Bulk 分块恢复 `4096`，头部/位图后等待恢复 `10ms`；新增 `display.to_black_patch`（设置页名称「息屏硬件快清」，默认开启使用 `TO_BLACK + 160×320` 快速清屏，关闭则退回保守的整帧黑图刷新）。
- [x] **AI HUD 冷启动与主页文案精简**：冷启动读到已结束会话不再自动接管桌面；主页提醒文案压缩为短标签，`now_playing` 去掉「自动切入 ·」前缀。
- [x] **Python 3.10–3.12 兼容性修复（2026-12-15）**：`collectors/ai_context.py` 改用 `stat.S_ISREG` 判断文件类型，兼容 Python 3.10–3.12（`v1.1.0` 前最后一处补丁）。
- [x] **`v1.1.0` 正式发布（2026-12-15）**：打包 tag `v1.1.0`，汇总 Stream Deck USB 自动恢复、持久化运行设置、摄像头自动插播与图片插播增强等特性。
- [x] **图片插播增强与页面 Peek 精确回弹（2026-12-15）**：
  - `screen_show_image` / `show_image_bytes` / MQTT `{prefix}/image` 与 `/api/sd/image` 全链路新增 `show_bar`（底部状态栏显隐）与 `fit`（`contain` / `cover` 适配模式）参数，`ImageOverlay` 渲染层同步支持；
  - 新增 `GET /api/sd/page/peek/{page_id}` 页面 Peek 接口：预览某页后第二次按键**精确恢复**此前视图（未过期插播、音乐 `now_playing` 自动覆盖、AI HUD 状态均原样回弹），供 Stream Deck「预览-回弹」按键使用。
- [x] **iPad 导航条新增快捷功能（2026-12-16）**：
  - `/ipad` 底部控制条（点按屏幕呼出）新增「门前镜头」与「极简夜钟」两个快捷按钮：`data-action="camera"` 调 `GET /api/sd/camera/door`（读取 `config.camera.entity_id`，默认 `camera.front_door_n1`，异步抓拍 `20s` 插播、再按关闭），`data-page="night_clock"` 调 `GET /api/sd/page/night_clock`；当前页面与按钮高亮联动（`active_page_id` 驱动 `.hud-btn-active`）；
  - 新增 `GET /api/sd/camera/door`（`camera.entity_id` 未配置返回 404）与 `GET /api/sd/page/prev`，`TuringScreen` 运行态新增 `prev_page()`；`CameraConfig` 增加 `entity_id` 字段；
  - 当时全量 **105 passed**（新增 `test_kiosk_nav_buttons_camera_door_and_prev_page`）。
- [x] **DSH 独立 HUD、双 HUD 视觉对齐与 6 层全局优先级金字塔（2026-12-17）**：
  - 新增零 Token 本地 DSH 采集器 `src/turing_screen/collectors/dsh_context.py`（直读 `~/.dsh/sessions` 多帧 `.jsonl.zstd`、支持 `D1–D4` 视图、靛蓝-青绿双色族、`D1` 推理期活跃思考行 + 耗时微比例条、`sanitize_dsh_title` 清洗标签）；同步完成 AGY V3 视觉对齐（`天蓝-紫` 4 桶、统一 `AGY`/`DSH` 实心来源角标与中性胶囊、`wrap_text` 中文避头尾、曲线自适应 Y 轴缩放、HUD 底部迷你音乐条柔玫红 `#F472B6` 去红冲突）。
  - 修复 DSH 空闲停表并统一 AGY/DSH 结束流转（共享 `ai_hud.idle_return_sec` 默认 `20s`、`ai_hud.auto_show_trends` 默认开 + `10s` 自动趋势图 → `20s` 柱状复盘页 → 自动退回主页，支持跨轮询快回合触发）。
  - 落地 **6 层全局优先级金字塔**（`L0 显式插播 > L1 AGY > L2 DSH 非 Bot > L3 主人触发的 DSH Bot > L4 音乐页 > L5 桌面主页`）：按轮次正文识别并仅放行 `owner_dispatch` / `owner_chat` 两类 Bot 进入 L3，过滤定时自动任务（匹配 `orca automations list --json`）/共享聊天/系统唤醒/外部 Bot；AGY 运行期间不让位且屏蔽 `dsh:*` 遮罩（仅亮 `DSH 等待中` 胶囊），AGY 播完 `10s` 趋势图后立即切给运行中 DSH 非 Bot；降权 Bot 跑完立即退场不留 D2 与趋势图。
  - `/settings` 将 `AGY 会话监控`、`DSH 会话监控`（含 `dsh_hud_bot_mode` 下拉：`仅主任务 Bot` / `忽略全部 Bot` / `显示全部 Bot`）与 `任务结束自动显示趋势图` 作为 `AI HUD 自动插屏（总开关）` 的缩进子项持久化回 `config.yaml`；当时全量单测增至 **129 passed**。
- [x] **AI HUD 覆盖 Orca 托管的 Antigravity (agy) 会话（2026-12-20）**：
  - `AiHudConfig.extra_conversations_globs` 支持额外扫描来源（字符串/列表均可，默认空）；Mac 上已启用 `~/Library/Application Support/Orca/agy-sessions/*/conversations`。
  - `collectors/ai_context.py` 跨来源扫描并按 mtime 取全局最新，`(conversation_id, app_data_dir, stamp)` 全程携带来源根目录，`parseSessionData` 的 `appDataDir` 按候选传入；`stamp` 首位加入来源目录防止同名会话误判。
  - `maxTokens = null` 优雅降级为 `max_tokens = 0` / `used_percent = None`，A1/A3 显示 `--` 而不伪造窗口大小。
  - 新增 `test_multi_source_extra_conversations_globs_picks_latest` 等用例；2026-12-20 全量 **142 passed**。
- [x] **`/desk` 模块化重写与语音隔离边界落地（2026-12-29）**：
  - 将 `/desk` 拆分为独立模块：`src/turing_screen/desk/ha_rooms.py`（TTL 优先防 304 死锁、RFC 6455 分片 WS、摄像机健康诊断与缓存保底、低电/耗材/故障 `maintenance_items` 维护卡片）、`orca_hub.py`（零后台线程按需 TTL + 自动同步 `selectSession`）、`router.py`（独立 FastAPI `APIRouter`）、`voice_bridge.py`（独立 `DeskVoiceBridge`）与 `web/{index.html,style.css,app.js,voice.js,mic_test.html}`（严格 ES5 / iOS 12 CSS，零 `<audio>` 与 `SILENT_WAV`）。
  - **Stream Deck / 小屏语音无需按 iOS 12 试验调整**：Stream Deck（`/api/sd/voice/*` → `HaVoiceService`）走 Mac 本机 `ffmpeg` AVFoundation + `afplay` + 小屏叠加卡，不经过浏览器，因此不存在 `MediaRecorder`、`AVAudioSession` 或 `AudioContext` 问题；同时已自动复用共享底层修复：`ensure_ha_stt_safe_wav()`（防 HA STT 128 KB `LineTooLong` HTTP 500）与 `normalize_tts_audio()`（`-14 LUFS` / `44.1 kHz` MP3），且 `/desk` 切 Mac 话筒遇 Stream Deck 录音中会返回 `409` 让路。
  - 全量测试增至 **189 passed**。

### 已落地开机自启选项
- [x] **菜单栏一键「开机自动启动」**：在 `Turing Screen.app` 菜单栏直接勾选写入/移除 `~/Library/LaunchAgents/com.turing.screen.launcher.plist`（另保留 [deploy/com.turing.screen.plist.example](deploy/com.turing.screen.plist.example) 供纯无界面 `launchd` 部署参考）

---

## 3. 系统架构与代码结构

### 3.1 分层架构图

```mermaid
flowchart TD
    subgraph Collectors["数据源、AI 与外部控制层"]
        SYS["SystemCollector<br/>(psutil: CPU/内存/磁盘/网速)"]
        HAREST["HaRestCollector<br/>(HA /api/states 实体直连轮询)"]
        MQTT["HA & MQTT 接入<br/>(Discovery 实体 + 主题控制)"]
        API["HTTP API (Stream Deck / 脚本)<br/>(/api/image, /api/notify, /api/card)"]
        MCP["Streamable HTTP /mcp & stdio<br/>(14 个 screen_* 工具)"]
    end

    STATE["AppState (线程安全共享状态总线)<br/>system指标 / sensors键值表 / active_page / overlay / 亮度电源"]

    subgraph Engine["渲染与预览层"]
        CFG["YAML 配置 (default_pages.yaml / config.yaml)"]
        REND["PageRenderer (Pillow 480x320)<br/>双机主屏 / 机房 / 家居 / 夜钟 / 动态卡片"]
        WEB["FastAPI 服务 (preview.py)<br/>Web控制台 & /api/* & /mcp"]
    end

    subgraph Driver["硬件驱动层 (src/turing_screen)"]
        DIFF["DirtyRectTracker<br/>(16x16 瓦片脏矩形合并)"]
        PROTO["Protocol (6B/16B帧头 + RGB565 LE)"]
        SER["TuringScreen (pyserial)<br/>255冷启动握手 + 分包发送"]
    end

    SYS --> STATE
    HAREST --> STATE
    MQTT <--> STATE
    API --> STATE
    MCP <--> STATE
    CFG --> REND
    STATE --> REND
    REND --> WEB
    REND --> DIFF
    DIFF --> PROTO
    PROTO --> SER
```

### 3.2 目录与模块说明

| 路径 | 职责说明 |
| :--- | :--- |
| [pyproject.toml](../pyproject.toml) | 项目元数据与依赖声明（Python `>=3.10`，`pyserial`, `Pillow`, `PyYAML`, `psutil`, `fastapi`, `uvicorn`, `paho-mqtt`, `python-multipart`, `httpx`, `mcp`） |
| [config/default_pages.yaml](../config/default_pages.yaml) | 默认显示参数（`reverse_landscape`、50% 亮度）、Stream Deck 风格暗色主题与 4 套内置页面 |
| [config/config.example.yaml](../config/config.example.yaml) | 完整配置模板（复制为被 `.gitignore` 忽略的 `config.yaml` 填入 HA 令牌与 MQTT 凭据） |
| [docs/protocol.md](protocol.md) | 逆向及官方核验后的完整串口协议手册 |
| [docs/PROJECT_HANDOFF.md](PROJECT_HANDOFF.md) | 项目进度、系统架构、硬件坑汇总与 Mac mini 迁移开发指南 |
| [docs/DSH_HUD_DESIGN.md](DSH_HUD_DESIGN.md) | DSH 独立 HUD 设计、6 层全局优先级金字塔与 Bot 按轮次过滤规范 |
| [src/turing_screen/protocol.py](../src/turing_screen/protocol.py) | `Command` / `Orientation` 枚举、6B/16B 帧编码、反相亮度换算、`RGB565 LE` 像素编码 |
| [src/turing_screen/discovery.py](../src/turing_screen/discovery.py) | 跨平台串口扫描（优先匹配 `VID=0x1A86, PID=0x5722` 及 `USB35INCHIPSV2` 标记） |
| [src/turing_screen/framebuffer.py](../src/turing_screen/framebuffer.py) | 16×16 瓦片 `DirtyRectTracker`，行列合并脏矩形 |
| [src/turing_screen/driver.py](../src/turing_screen/driver.py) | 线程安全 `TuringScreen` 驱动，含 `255` 冷启动序列、CDC 分包与大面积合并全刷 |
| [src/turing_screen/state.py](../src/turing_screen/state.py) | 线程安全 `AppState`（系统指标、历史趋势、传感器键值、页面与插播过期控制、`ImageOverlay.overlay_key`、`ChartOverlay`） |
| [src/turing_screen/collectors/system.py](../src/turing_screen/collectors/system.py) | 跨平台本机系统采集器（macOS `vm_stat` / Windows `psutil` / Linux `MemAvailable` 自适应内存口径与磁盘/网络速率） |
| [src/turing_screen/collectors/ha_rest.py](../src/turing_screen/collectors/ha_rest.py) | Home Assistant `/api/states`、`/api/history/period` 与 `/api/camera_proxy` 直连采集器（属性提取、缩放、中文天气、历史曲线、摄像头抓拍） |
| [src/turing_screen/collectors/ai_context.py](../src/turing_screen/collectors/ai_context.py) | 零 Token Antigravity 会话健康采集器（两级 mtime 门控、UTF-8 编码、分类分桶、失败健康状态与 `extra_conversations_globs` 多来源扫描） |
| [src/turing_screen/collectors/dsh_context.py](../src/turing_screen/collectors/dsh_context.py) | 零 Token DeepSeek Harness 会话采集器（多帧 `.jsonl.zstd` 增量解码、Bot 轮次来源分类与同源仲裁） |
| [src/turing_screen/collectors/media_macos.py](../src/turing_screen/collectors/media_macos.py) | macOS `MediaRemote` 系统媒体播放状态、应用来源与封面采集器 |
| [src/turing_screen/collectors/sleep_macos.py](../src/turing_screen/collectors/sleep_macos.py) | macOS `NSWorkspace` + `CGDisplayIsAsleep` 息屏/睡眠/唤醒监听模块 |
| [src/turing_screen/collectors/streamdeck_recovery.py](../src/turing_screen/collectors/streamdeck_recovery.py) | 读取 Elgato Stream Deck 日志判断失联/固件预热失败/HID 监听崩溃，执行 USB reset 或重启应用 |
| [scripts/reset_streamdeck_usb.py](../scripts/reset_streamdeck_usb.py) | 手动重置 Stream Deck XL（`0fd9:006c`）USB 连接的脚本 |
| [src/turing_screen/integrations/mqtt_ha.py](../src/turing_screen/integrations/mqtt_ha.py) | HA MQTT Discovery 自动注册（`light`/`select`/`button`）与通知/卡片/曲线/摄像头/图片主题订阅 |
| [src/turing_screen/renderer/](../src/turing_screen/renderer/) | `fonts.py`、`config.py`、`widgets.py`、`engine.py`（`desk_home`/`event_feed`/`now_playing`/`night_clock` 及兼容页面、动态卡片、图片与双 Y 轴曲线插播） |
| [src/turing_screen/app.py](../src/turing_screen/app.py) | `DisplayRuntime` 主运行时（采集、HA/MQTT 联动、历史曲线与摄像头抓拍插播、PNG 预览缓存与 USB 自动重连） |
| [src/turing_screen/preview.py](../src/turing_screen/preview.py) | FastAPI 浏览器虚拟屏预览、`/settings` 设置页（含 AGY/DSH/趋势图/Bot 策略子项）、`/ipad` Kiosk 页面、`/api/*`（含 `/api/dsh/state`）与 `/api/sd/*`（含 `/api/sd/dsh/trends`）、内嵌 `/mcp` 端点 |
| [src/turing_screen/mcp_server.py](../src/turing_screen/mcp_server.py) | 14 个 `screen_*` MCP 工具定义（支持 `LocalRuntimeBackend` 与 `HttpApiBackend`） |
| [scripts/selftest.py](../scripts/selftest.py) | 硬件自检脚本（彩条、边框、亮度、息屏、脏矩形基准测试） |
| [scripts/run_preview.py](../scripts/run_preview.py) | 主守护进程入口（Web 控制台 + HTTP API + `/mcp` + `--smoke-test`，默认抑制访问刷屏、`--verbose` 恢复） |
| [scripts/run_mcp.py](../scripts/run_mcp.py) | 可选 `stdio` / `SSE` MCP 代理运行入口 |
| [deploy/com.turing.screen.plist.example](../deploy/com.turing.screen.plist.example) | macOS `launchd` 开机后台自启配置模板 |
| [deploy/macos/TuringScreenApp.swift](../deploy/macos/TuringScreenApp.swift) | macOS 手动点击启动菜单栏 App 源码（含 500 KB 日志自动截断） |
| [scripts/install_macos_app.sh](../scripts/install_macos_app.sh) | 编译生成图标并安装 `/Applications/Turing Screen.app` 的脚本 |
| [Dockerfile](../Dockerfile) | 轻量 Python 3.12 容器构建模板（可选树莓派/Linux 部署） |
| [tests/](../tests/) | 15 个测试模块（142 条用例，2026-12-20 实测全过）：`test_ai_context.py`、`test_dsh_context.py`、`test_protocol.py`、`test_framebuffer.py`、`test_driver.py`、`test_renderer.py`、`test_preview_api.py`、`test_ha_rest.py`、`test_mqtt_ha.py`、`test_mcp_server.py`、`test_media_macos.py`、`test_sleep_macos.py`、`test_system.py`、`test_settings.py`、`test_streamdeck_recovery.py` |

---

## 4. 核心技术方案与关键硬件经验

### 4.1 已验证的关键硬件坑（切勿回退）

1. **USB CDC 64 字节包边界限制（最关键）**
   - **现象**：`blit_region()` 若将 6 字节 `DISPLAY_BITMAP (197)` 帧头与像素字节拼接后一次写入，画面整体会向一侧循环错位 29 像素，脏矩形局部刷新也会出现断块。
   - **原因**：USB Full-Speed CDC Bulk 包固定为 64 字节，单片机读取第一个 USB 包前 6 字节指令后，会丢弃该包余下的 `64 - 6 = 58` 字节（恰好 29 个 RGB565 像素）。
   - **规范**：无论是否 V2 设备，必须先单独写 6 字节帧头 → `sleep(0.01)` → 再写像素负载 → `sleep(0.01)`。已由 `tests/test_driver.py` 单元测试锁定回归。
2. **`255` 冷启动握手序列**
   - 开串口后按顺序执行：`sleep(100ms)` → 发 `255 (PROBE)` → `sleep(100ms)` → 唤醒(`110` raw=0 + `109`) → `sleep(100ms)` → 设镜像(`122`)与方向(`121`) → `sleep(350ms)` → 设目标亮度(`110`)，保证 Mac mini 冷启或 USB 热插拔稳定点亮。
3. **亮度寄存器极性反转**
   - 寄存器 `110` 中 `0` 最亮、`255` 最暗。驱动层已通过 `brightness_percent_to_raw(percent)` 对外统一抽象为 `0..100%`。
4. **桌面支架默认方向**
   - 对用户当前屏幕物理支架摆放而言，`Orientation.REVERSE_LANDSCAPE`（寄存器枚举 `3` / 载荷 `103`）才是正向横屏，`config/default_pages.yaml` 与 `selftest.py` 已默认采用该方向。
5. **无 `numpy` 纯 Python `RGB565 LE` 编码**
   - 兼容 Python 3.10–3.14 及 macOS Apple Silicon，避免二进制轮子与交叉编译问题；全帧编码在 50ms 内完成，局部脏矩形编码 <2ms。
6. **macOS `AppleUSBACMData` ZLP 花屏坑（Mac mini 已实测解决）**
   - **现象**：macOS 通过 `/dev/cu.usbmodem*` 写像素时，`AppleUSBACMData` 在 64 字节对齐块后会自动补发零长度包（ZLP），单片机将其当作重复包重画，导致画面纵向拉长 ~20% 并出现周期性错行。
   - **解决**：`transport: auto` 在 macOS 下默认优先走 **`libusb` + `pyusb` 直写 USB Bulk OUT 端点 `0x03`**（`claim_interface(1)`，免 `sudo`，`4096 B` 对齐分块），已在 Mac mini 真机 `20%` 亮度实测完全清晰（全帧 ~1.93s，脏矩形平均 ~101ms）。
7. **Type-C to Type-C 直连不通**
   - 图灵 3.5 寸小屏 Type-C 母座通常缺 5.1kΩ CC 下拉电阻，直插 Mac mini C 口无反应；需改用 **USB-A to C 数据线**经由带 USB-A 口的 Hub 或显示器 Hub 连接。
8. **横屏下硬件 `TO_BLACK (103)` / `CLEAR (102)` 仅清左侧 `320×320` 区域**
   - **现象**：在 `REVERSE_LANDSCAPE`（`480×320`）下单独下发 6 字节 `Command.TO_BLACK (103)`，右侧 `160px` 会残留原画面。
   - **解决**：`driver.py` 中的 `to_black()` 与 `clear_white()` 已改为推送整屏 `480×320` 纯黑/纯白 `DISPLAY_BITMAP` 帧并调用 `self._tracker.reset()` 重置脏矩形缓存，已由 `tests/test_driver.py` 锁定回归。

### 4.2 实测性能基准（Windows `COM4` `USB35INCHIPSV2`）
- **整帧全刷（480×320）**：`307,206 bytes`，约 `2.0s`
- **自检进度条局部更新**：平均 `6,969 bytes / 100.4 ms`（节省 `97.7%` 带宽）
- **系统监控页每秒刷新**：`17,468 ~ 21,040 bytes / 292 ~ 329 ms`
- **整页切换（30+ 脏矩形）**：约 `227 KB / ~1.5–2.1s`（第 4 步可增加优化：当脏矩形总面积 > 60% 或矩形数 > 12 时自动合并成单次全刷，减少多次 20ms 帧头间隔，切页可再提速约 30%）

### 4.3 `/desk` 与 iOS 12.5.8 Safari 语音禁止回退红线

> 完整排障实录与代码范式保存在维护者本地笔记（不随仓库分发）；此处仅保留改代码时必须守住的回归红线。

1. **HTTPS 安全上下文与 `MediaRecorder` 实验开关**：`getUserMedia` 仅在 HTTPS（如 Tailscale Serve `tailnet only`，严禁 Funnel）或 `localhost` 可用，HTTP 下自动回退 Mac 话筒；iOS 12.5.8 Safari 默认关闭实验性 `MediaRecorder`，不开会导致 `ScriptProcessor` 采样全零（`maxPeak=0`）。
2. **零 `<audio>` 与零全局 `SILENT_WAV` 预解锁**：iOS 12 中 `<audio>`（Media Playback）与 `getUserMedia`（PlayAndRecord）会抢死 `AVAudioSession`，导致“修好播报就弄坏话筒”。`/desk` 与 `/desk/mic-test` 全部走纯 Web Audio API，且 `onended` / 停止 / 下次开麦前必须立即 `playCtx.close()`。
3. **`AudioContext` 时机、解锁顺序与 Safari 12 API**：录音在点击内同步 `new` → `getUserMedia().then()` 返回**后**才调 `unlockDummy` → `ScriptProcessor -> Gain(0) -> destination` 且清零 `outputBuffer`；播报在点击手势内同步预建并解锁 `playCtx` 后复用（`reused=1`），`decodeAudioData` 必用 3 参数回调 `(buf, ok, err)`，并配 350 ms `suspended` 看门狗；**严禁**在异步回调或 `setInterval` 中重建 `AudioContext`。
4. **HA STT `128 KB LineTooLong` 双重防护**：前端本地拦截空帧/`<0.25s`/`maxPeak<0.002`；后端 `ensure_ha_stt_safe_wav()` 对连续 `>64 KB` 无 `0x0a` 的静音采样仅微调 1 字节低位（`-70.3 dBFS` 无感），正常语音零拷贝。
5. **TTS 统一响度与采样率**：`normalize_tts_audio()` 经 `ffmpeg` 转为 `-14 LUFS` / `44.1 kHz` 单声道 MP3，避免 iPad 音量偏轻及 24 kHz→44.1 kHz 切换抖动。
6. **隔离与显式状态机**：`/desk` 语音独立于 `DeskVoiceBridge`（不碰 `HaVoiceService`，无 2s 状态轮询或全局心跳）；每次 HA 请求显式传 `playback: "ipad" | "mac" | "off"`（`off` 跳过 TTS），Orca 走无状态 `/api/desk/voice/transcribe`；前端严格五态互斥（`idle → starting_mic → recording → processing → playing`）+ `opGen` 代次锁。
7. **严格 ES5 / iOS 12 CSS 与诊断页**：JS 严禁 `const`/`let`/`=>`/反引号/`async`/`await`/`fetch(`（含注释），CSS 严禁 `gap:`/`row-gap:`/`column-gap:`/`inset:`/`display: contents`，由 `tests/test_desk_console.py` + `node --check` 锁定回归；`/desk/mic-test` 日志纯前端显示，`POST /api/desk/voice/mic-report` 仅存内存最新 1 份，不刷服务端日志。

---

## 5. 迁移到 Mac mini 继续开发指南

### 5.1 代码迁移（建议在 Windows 先建 Git 仓库）
在 Windows 项目本地目录建议先初始化 Git（`.gitignore` 已配好忽略 `.venv`、`__pycache__` 等）：
```powershell
git init
git add .
git commit -m "feat: step 1-2 cross-platform driver, 255 handshake, renderer & preview"
```
然后推送到 GitHub/Gitee，或直接打包（排除 `.venv`）复制到 Mac mini。

### 5.2 Mac mini 环境准备与首次运行
在 Mac mini 终端进入项目目录：

```bash
# 1. 安装 libusb，创建虚拟环境并安装依赖（macOS 自带系统字体 PingFang.ttc，自动适配中文）
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 2. 运行单元测试（无需插屏幕）
pytest -v

# 3. 插上 3.5 寸小屏（经 USB-A 口 + A-to-C 数据线），查看识别到的设备（macOS 默认自动走 usb:1A86:5722）
ls /dev/cu.usbmodem*

# 4. 运行硬件自检（验证 macOS 下点亮、RGB 色彩、亮度与脏矩形刷新）
python scripts/selftest.py --brightness 20

# 5. 运行多页面看板 + 浏览器预览（加 --host 0.0.0.0 可在局域网其他电脑/手机访问 Mac mini 的 8765 端口）
python scripts/run_preview.py --host 0.0.0.0 --web-port 8765
```

> 若暂未插屏幕，执行 `python scripts/run_preview.py --no-hardware --host 0.0.0.0` 即可纯虚拟预览调试画面。

---

## 6. 开发阶段回顾（第 3 ~ 5 步已全部落地）

> 说明：本节最初是第 3 ~ 5 步的设计蓝图，现已全部实现并完成 Mac mini 真机验证。下文保留设计意图与接口说明，便于回归对照；已落地项以 ✅ 标注。

### 6.1 画面信息与显示策略共识
结合硬件“**同页局部更新极快（~0.2s）、整页全刷较慢（~1.5–2s）**”的特性，推荐产品体验策略：
1. **主屏常驻（少做高频自动翻页）**：设计一页「**桌面综合主屏**」，将 **大号时钟/日期 + 天气 + 2~4 个核心 HA 指标 + 精简 Mac mini 状态条** 融合在同一屏内，日常稳稳停在主屏。
2. **场景触发切页**：例如白天工作用「综合主屏」或「主机监控页」，夜间 23:00 后由 HA 自动化切到低亮度暗色「极简夜钟页」，人走自动息屏、人来自动亮屏。
3. **事件优先插播**：遇到按门铃（摄像头抓拍图）、洗衣机完成、门窗告警或外部脚本发便签，立即抢占全屏展示 10~30 秒后自动恢复原页。

### 6.2 Stream Deck 互补方案与 MCP Server 接口（已实现）

#### A. Stream Deck + 3.5 寸小屏的互补定位
在 Mac mini 桌面上，**Stream Deck（带 MCP Server）**与 **3.5 寸小屏**天然构成 **「物理输入触发器」+「大画幅视觉 HUD」** 的闭环：

| 维度 | Stream Deck（已有 + MCP） | 3.5 寸小屏（480×320 + MCP） |
| :--- | :--- | :--- |
| **优势** | 实体按键触觉反馈、瞬时触发宏/脚本/HA 动作 | 完整彩色画布，可显示多行中文、趋势图、封面、抓拍图 |
| **短板** | 单键仅 72×72 px，不适合读长文本与图表 | 无实体按键与触摸，不适合直接交互 |
| **分工** | **左手遥控器 / 触发器** | **右手信息 HUD / 状态反馈屏** |

#### B. 四大核心互补玩法
1. **Stream Deck 遥控翻页 & 操作回执 HUD**：
   - 在 Stream Deck 上设 2~3 个按键调用小屏 `/api/control`（手动切到「综合主屏 / 主机监控 / 全屋环境 / 息屏」），避开高频自动翻页引起的 2s 全刷闪烁；
   - Stream Deck 按下复杂场景或宏后，顺便调用 `/api/notify` 在小屏弹出 5 秒回执卡片（如「已切至影音模式 · 客厅灯已关」）。
2. **AI Agent 的桌面实体状态牌（MCP 杀手级用法）**：
   - AI 执行长耗时构建、定时巡检或等待人工确认时，通过 MCP 工具直接把任务进度、关键指标或醒目提示刷上小屏；
   - 用户口头让 AI“查一下天气/汇率/服务状态并画到小屏”，AI 可直接调用通用动态卡片工具 `screen_render_card` 即兴排版上屏，无需提前写死插件代码。
3. **HA 桌面「看 + 控」中控**：
   - 小屏常驻看全屋温湿度/功率/时钟，Stream Deck 按键控灯/空调/窗帘；门铃触发时，HA 推门铃摄像头抓拍图上小屏，Stream Deck 同步切出开门/忽略键。
4. **媒体与专注联动**：
   - Stream Deck 控制切歌/音量/番茄钟开关，小屏自动切为大尺寸专辑封面或专注倒计时 / `ON AIR` 状态牌。

#### C. MCP Server 接口（`src/turing_screen/mcp_server.py`，14 个工具已全部实现）
基于官方 Python `mcp` SDK（支持 `stdio` 本地接入与 `Streamable HTTP` 跨机接入），与 `DisplayRuntime` 共享同一个状态与渲染实例：

| MCP Tool 名称 | 参数 | 作用 |
| :--- | :--- | :--- |
| `screen_show_notice` | `title, body, level="info", duration_sec=10` | 弹出临时通知卡片（`info`/`warn`/`alert`） |
| `screen_render_card` | `title, items, chart_values=[], footer="", duration_sec=0` | **AI 动态卡片工具**：传入键值对列表 `[{label, value, unit, color}]` 与可选折线数组，即时生成 480×320 看板 |
| `screen_show_image` | `image_path_or_base64, caption="", duration_sec=15` | 缩放并展示任意 PNG/JPG 图片、截图或专辑封面 |
| `screen_clear_overlay` | *(无)* | 立即关闭插播层，恢复常驻页面 |
| `screen_set_sensor` | `key, value, unit="", label=""` | 写入共享传感器键值总线，动态更新已绑定的页面卡片 |
| `screen_switch_page` | `page_id` | 切换到指定页面 |
| `screen_set_brightness` | `percent` (`0..100`) | 调节背光亮度 |
| `screen_set_power` | `on` (`true`/`false`) | 开启或关闭屏幕背光 |
| `screen_show_ha_chart` | `title, series, hours=24, duration_sec=30, status_entity_id?, ...` | 拉取 HA 历史时序（最多 3 条曲线 + 双状态徽章）并绘制双 Y 轴曲线，支持再按关闭与 `theme` |
| `screen_show_ha_camera` | `entity_id, caption="", duration_sec=20, toggle=True, overlay_key?` | 抓取 HA 摄像头实时抓拍画面并插播上屏，支持再次调用关闭 |
| `screen_set_chart_theme` | `theme` (`phosphor` / `inverted` / `dark` / `toggle`) | 切换或翻转全局图表配色方案 |
| `screen_show_ai_trends` | `duration_sec=30, toggle=True` | 展示 AGY/DSH 会话健康趋势图，再次调用可关闭 |
| `screen_get_status` | *(无)* | 读取当前页面、亮度、开关、硬件串口状态及本机/传感器快照 |
| `screen_get_preview` | *(无)* | 返回当前画面 Base64 PNG（让 AI 多模态模型“看见”小屏实际显示效果） |

---

### 6.3 ✅ 第 3 步：Home Assistant + MQTT 双向接入
- **依赖**：`paho-mqtt>=2.0`（已在 `pyproject.toml`）
- **已落地模块**：`src/turing_screen/integrations/mqtt_ha.py`
- **YAML 配置扩展（`mqtt:` 段）**：
  ```yaml
  mqtt:
    enabled: true
    host: "192.168.x.x"   # 树莓派 4 MQTT Broker IP
    port: 1883
    username: ""
    password: ""
    topic_prefix: "turing_screen/mac_mini"
    discovery_prefix: "homeassistant"
    subscriptions:
      living_temp:
        topic: "ha/living_room/temperature"
      living_hum:
        topic: "ha/living_room/humidity"
      home_power:
        topic: "ha/energy/total_power"
        json_path: "power"   # 可选：支持从 JSON payload 提取字段
  ```
- **HA MQTT Discovery 自动注册实体**：
  - `light` 实体（`turing_screen_backlight`）：控制小屏开关（`SCREEN_ON`/`SCREEN_OFF`）与亮度（`0..255` ↔ `0..100%`），支持亮度/开关状态回传与 LWT 离线状态。
  - `select` 实体（`turing_screen_page`）：在 HA 里下拉切换当前显示页面，并支持通过自动化按时段切页。
  - 通知/图片主题：`{prefix}/notify`（JSON `{"title","body","level","duration_sec"}` 或纯文本）、`{prefix}/image`（原始 JPEG/PNG 二进制或 Base64/URL 拉取），收到即触发插播层；同时将 `state.ha_connected = True`（页面角标从 `DEMO` 变为 `HA`）。

### 6.4 ✅ 第 4 步：远程小显示器 HTTP API、动态卡片与刷新优化
- **iPad Kiosk 帧缓存与刷新（2026-12-14 修复）**：`/ipad` 页面轮询 `/api/frame/meta`，仅在 `frame_seq` 或 `frame_epoch` 变化时拉取 `/preview/frame.png?seq=<seq>&e=<epoch>`；ETag 为 `"f-<epoch>-<seq>"`，避免服务重启后 `frame_seq` 重置导致 iPad Safari 命中旧缓存帧（曾表现为历史插屏反复出现）。顶栏「刷新」按钮执行 `window.location.reload()` 页面刷新，`reload_hours` 默认 6 小时自动页面刷新（`?reload_hours=0` 可关闭）。
- **动态卡片渲染（`CardOverlay` / `render_card`）**：在 `state.py` 与 `renderer/engine.py` 中新增结构化动态卡片模型，同时服务 HTTP `/api/card` 与 MCP `screen_render_card`。
- **扩展 `preview.py`（统一服务端口）**：
  - `POST /api/notify`：推送文本通知卡片（带 `title`, `body`, `level`, `duration_sec`）。
  - `POST /api/card`：推送结构化指标列表 + 可选折线图卡片（供外部脚本、Stream Deck 与快捷指令直接画板）。
  - `POST /api/image`：支持 `multipart/form-data` 上传图片或传入图片字节直接缩放上屏。
  - `POST /api/sensor`：外部脚本可直接更新 `AppState.sensors` 键值。
  - `POST /api/control`：统一控制切页、亮度、开关屏与清除插播（供 Stream Deck 按键直接调用）。
- **页面与刷屏提速**：
  - 新增「桌面综合主屏」模板（大号时间/日期 + 天气 + 2~4 个 HA 槽位 + 底部精简主机 CPU/内存/网速条）与暗色低亮「极简夜钟页」。
  - 在 `TuringScreen.present()` 中增加合并阈值：当脏矩形数量 > 12 或覆盖面积 > 60% 时，直接合并为单个整帧矩形发送，消除多矩形 `20ms` 累加停顿，提速切页。

### 6.5 ✅ 第 5 步：Mac mini 常驻运行与容错
- **USB 热插拔自动重连**：在 `DisplayRuntime._run_loop` 中检测 `hardware_connected == False` 时，按退避间隔（例如每 5 秒）自动尝试 `connect_hardware()` 并执行 `255` 冷启动恢复画面。
- **macOS `launchd` 开机后台自启**：创建 `deploy/com.turing.screen.plist.example`（放入 `~/Library/LaunchAgents/`，使用 `RunAtLoad` + `KeepAlive`，日志输出至 `~/Library/Logs/turing-screen.log`）。
- **可选 `Dockerfile`**：便于未来随时迁回树莓派，直接 `--device /dev/ttyACM0` 运行。

### 6.6 开发分工回顾（Windows 阶段 → Mac mini 阶段）

Windows/`COM4` 阶段承担了绝大部分编码与真机验证；迁移 Mac mini 后已完成真机常驻、Stream Deck 与 MCP 联调。当前两端分工见根目录 `AGENTS.md`。

| 阶段 | 已完成工作 | 验证方式 |
| :--- | :--- | :--- |
| **Windows 阶段（已完成）** | 1. **综合主屏 & 极简夜钟页**模板与全刷合并提速（>60% 合并单帧）<br>2. **动态卡片 `CardOverlay` + 完整 HTTP API**（`/api/card`, `/api/image`, `/api/notify`, `/api/control`, `/api/sensor`）<br>3. **MCP Server**（`screen_*` 共 14 个 Tool）<br>4. **HA + MQTT Discovery 双向接入**<br>5. **USB 热插拔断线自动重连** | `pytest` + `COM4` 真机实测 + 局域网树莓派 4 MQTT 联调 |
| **Mac mini 阶段（当前，已完成）** | 1. `pytest`（**142 passed**）与 `scripts/selftest.py` 在 macOS 真机通过<br>2. `Turing Screen.app` 菜单栏应用 + `launchd` 开机常驻（含 MCP HTTP 服务）<br>3. Stream Deck 按键绑定 `http://127.0.0.1:8765/api/*`，MCP 已注册到 Antigravity | Mac mini 真机常驻 + Stream Deck 实操联动 |

---

## 7. 给下一位助手的快速提示

- **当前主运行与验证环境是 Mac mini**：修改后先在 Mac 上执行 `pytest -v`，涉及硬件时再跑 `python scripts/selftest.py`。
- **更新 Python / 前端代码勿重跑 `scripts/install_macos_app.sh`**：ad-hoc 重签会触发 macOS 撤销 `Turing Screen.app` 麦克风 TCC 权限，直接影响 Stream Deck HA 语音与 Mac 话筒；请用 `osascript -e 'tell application "Turing Screen" to quit'` 等待 `run_preview.py` 退出后再 `open -a "/Applications/Turing Screen.app"`。
- **保持语音边界清晰**：Stream Deck / 小屏语音（`HaVoiceService`）与 `/desk` 语音（`DeskVoiceBridge`）互不共享会话状态；勿把浏览器音频兼容逻辑塞回 `HaVoiceService`。
- **Windows 端按 `AGENTS.md` 只编辑源码/文档**并 `git add/commit/push`，不安装依赖、不创建 `.venv`、不运行测试或真机脚本；所有验证在 Mac 上完成。
- 接手前先读本文件、`docs/protocol.md` 与三份 HUD/UI 规范；硬件坑与禁止回退项见第 4 节。
