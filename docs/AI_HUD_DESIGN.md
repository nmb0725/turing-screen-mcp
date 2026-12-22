# AI HUD & Stream Deck 会话体检设计文档（PR Spec）

> **目标 PR 分支建议**：`feat/ai-hud`  
> **适用屏幕**：Turing Smart Screen 3.5 寸（`480×320` 横屏 / `320×480` 竖屏）  
> **核心原则**：固定语义 Pillow 视图（不引入 HTML/浏览器引擎）、**0 Token 零算力本地采集**（直读 `agy-powertools` 的 `parseSessionData`）、与现有音乐播放页（`now_playing`）平滑共存、无依赖时静默降级。  
> **扩展阅读**：DeepSeek Harness（DSH）独立采集、v2 靛蓝-青绿双色系与 D1–D4 视图设计见 [DSH_HUD_DESIGN.md](DSH_HUD_DESIGN.md)；配色与字号定稿见 [UI_COLOR_TYPE_SPEC.md](UI_COLOR_TYPE_SPEC.md)（v1.2）。

---

## 1. 背景与产品范围（8 个视图矩阵）

本功能在不修改 AI 提示词、不增加大模型调用的前提下，将本机 Antigravity 当前活跃会话的 **上下文占比、实时任务进度、关键状态告警** 与 **会话体检曲线** 直接呈现在 3.5 寸桌面副屏上。

### 1.1 自动流转视图（Demos 1–7）

| 编号 | 视图名称 | 触发时机 | 核心展示元素 |
| :--- | :--- | :--- | :--- |
| **Demo 1** | **A1 · 上下文与效率总览（对齐 DSH D2）** | AI 本轮执行结束（`status != running`）且活跃窗口内 | 顶栏 `AGY`/`CDX` 实心角标 + `仓库 · 分支` + 中性模型胶囊 + `N 轮 · M 步/请求`；上卡 4 格 KPI（`上下文` / `缓存命中 ✓` / AGY `输出速度 + TTFT` 或 CDX `请求数 + 压缩/工具次数` / `思考占比 + 总耗时`）；下卡品牌色模型/工具耗时分色条（AGY `#38BDF8`/`#BAE6FD`，CDX `#E2E8F0`/`#64748B`）+ 2×2 四项语义分类明细 |
| **Demo 2** | **A1 · 高占用 & 缓存骤降预警** | 占用率 `>= context_warn_threshold`（默认 `80%`）或单轮缓存命中 `< cache_warn_threshold`（默认 `40%`，且上下文 `> 20K`） | 高占用时顶边条与上下文数值变琥珀色 + 顶栏 `建议压缩` 胶囊；单轮缓存骤降时顶边条与缓存格标红 **`骤降 XX%`** |
| **Demo 3** | **A2 · 执行中任务进度（步骤清单）** | `progress.status == "running"` 且有未过期 `tasks`（`not stale`） | 顶栏 `AGY` 角标 + 仓库名 + `N 子代理` / 模型胶囊 + 本轮耗时 `elapsedMs`；总进度条 + 当前 `phase` 提示；4–5 行步骤清单（`✓` 完成降灰 / `◉` 当前高亮行 / `○` 待执行） |
| **Demo 4** | **A2 · 执行中驾驶舱（最近轨迹与实时阶段）** | `progress.status == "running"` 且无步骤清单或 `stale == true` | 顶部 DSH D1 同款驾驶舱：干净中文阶段名（无 `当前阶段:`/英文括号/`waiting-model`）+ 右侧 `latestTps · phaseElapsedMs`、`第 N 轮 · M 步 · K 工具` + 实时上下文占用（超阈值变琥珀）及模型/工具耗时分色条；下区为去前缀、去重复路径、MCP 提取 `toolSummary`/结构化摘要的紧凑人话轨迹行（过滤 `update_steps`/`exit_plan_mode` 元工具，区分 `recorded` 排队态与 `failed` 错误态），非工具阶段（`thinking`/`streaming`/`waiting`/`retrying`/`subagent`/`background`）底部动态补高亮活跃行与实时跳表 |
| **Demo 5** | **A3 · 自动告警：等待确认 (`waiting`)** | `progress.phase == "waiting"`（去重触发） | 琥珀色全屏增强通知 Overlay：`Antigravity` 来源胶囊 + `等待确认` Tag（带琥珀底色 `#3A2C10`）+ 已等待时长 + `等待批准: <toolName>` + 命令/仓库摘要，直到离开 `waiting` 状态或超时自动清除 |
| **Demo 6** | **A3 · 自动告警：异常重试/断流 (`retrying`)** | `progress.phase == "retrying"`（或 `silentMs >= 90000`） | 红色全屏增强通知 Overlay：实心危险红 **`重试 #N`** 胶囊（`#DC2626` + 白字）+ `异常监控` Tag（底色 `#3A1A20`）+ 静默时长 + `retrySummary.zh` 中文原因（如 `上游服务繁忙 (503)` / `流式断流超时`） |
| **Demo 7** | **A3 · 自动反馈：长任务完成提醒** | 本轮从 `running` 转为 `complete` 且耗时 `>= long_task_notify_sec`（默认 `30s`，且 `auto_show_trends: false`） | 绿色全屏反馈 Overlay（底部 5 秒自动倒计时条）：完成步数、总耗时、工具调用次数与最新上下文占用，倒计时结束自动退回 A1 |

### 1.2 趋势视图（Demo 8，自动复盘 + 手动按需开关）

| 编号 | 视图名称 | 触发方式 | 核心展示元素 |
| :--- | :--- | :--- | :--- |
| **Demo 8** | **会话体检与上下文增长曲线** | `auto_show_trends: true` 时任务结束自动弹出 `10s`，或由 Stream Deck 按键 / MCP `screen_show_ai_trends` 手动触发并支持再次触发 `toggle` 关闭 | 顶部 4 格 KPI（最新速度 `latestTps`、平均 `avgTtftMs`、整场 `cacheHitPercent`、思考占比）；下半区 `AGY` 实心角标 + `requestCount` 徽章 + 模型胶囊 + 复用 `widgets.draw_sparkline()` 绘制 `turns[].contextTokens` 上下文攀升曲线（3 个 Y 刻度 + 末点圆点，按 `max(0, min - 10% span, min × 0.8)` 自适应缩放；`<3` 点显示「数据不足」，`<1K` 波动画居中平线并标「无明显变化」） |

### 1.3 策略 1：与音乐播放（`now_playing`）的协同规则

- **AI 活跃 + 正在播放音乐**：在 **A1 / A2** 底部预留 `36px` 渲染 **迷你音乐条**（`y = 274..310`，中性底 `#151B2B` 无左侧竖条，配 **柔玫红 `#F472B6` 实心角标 + 深色 `#0D111C` 3 柱矢量律动条（7.12:1）** + `歌名 · 歌手` + 实时 `elapsed / duration` + 底部 `3px` `#F472B6` 进度线），与危险红/`全权限` 彻底隔离。
- **AI 活跃 + 未放歌**：隐藏底部迷你音乐条，A1 / A2 恢复标准宽松布局（下边界延伸至 `y = 308`）。
- **AI 空闲超时（> `idle_return_sec`，默认 `20s`）+ 仍在放歌**：自动切回完整大封面的 `now_playing` 页面。
- **AI 空闲 + 音乐已停**：按原有 `media.return_delay_sec` 退回 `desk_home` 桌面主屏。

---

## 2. 状态机与页面切换优先级

参考现有 `AppState.media_auto_active` / `media_auto_suppressed` 机制，保持统一、可预测的优先级顺序（从高到低）：

1. **临时 Overlay 槽位（最高优先级）**：
   - 系统通知（`/api/notify`）、HA 历史曲线、门前摄像头、**A3 自动告警（`waiting` / `retrying` / `task_done`）**、**Demo 8 自动/手动趋势 Overlay（`/api/sd/ai/trends`）**。
   - 倒计时到期或手动清除后，自动恢复到下层的活跃页面（不会丢失 AI 或音乐状态）。
2. **手动切页抑制（尊重用户意图）**：
   - 若用户通过 Stream Deck / HTTP / MCP 手动切到了非 `desk_home` 页面（如 `night_clock`、`event_feed`、`now_playing`），设置 `ai_auto_suppressed = True` 与 `media_auto_suppressed = True`，自动切页暂停；其中手动停留在 `now_playing` 页时在播放行内轻灰字追加 `· 固定`，仅当 AI 后台运行时最右出现 `● AI` 轻提示，与自动接管模式区分。
   - 若用户停留在 `desk_home` 下通过 `peek/desk_home` 临时查看纯主屏，在时钟卡底行拼接 `· 临时查看`（默认 **30 秒后自动回弹** 恢复原覆盖视图）；`desk_home` 与自动 `now_playing` 不再显示 `AI 静音` / `AI 后台` 角标。`cycle_ai_view`（AI 轮切）第三切从趋势视图回到主页时，按源隔离处理：已空闲/完成的源直接清零（`*_auto_active = False`、`*_auto_suppressed = False`），仅对当前仍在 `running`/`stale` 的源置 `*_auto_suppressed = True`（同步屏蔽本轮 HUD 接管与本轮结束的 `auto_show_trends`），同时干净显示纯主屏或完整 `now_playing`；检测到新一轮 AI 运行（非 `running` 重新进入 `running`、`turnCount` 递增、切换至新的运行中会话或两次轮询间完成的快回合）或空闲超时会自动将对应源的 `*_auto_suppressed` 重置为 `False`，未处于 `peek` 且已空闲无活跃态的残留抑制也会在轮询/重新启用时自动清理。
   - 从非 `desk_home` 页面调用 `/api/sd/page/peek/desk_home`（或 `desk_home`）时，直接干净复位回自动托管主页，不再双锁或记录旧页快照；`next_page` / `prev_page` / `set_page` 切页时同样清空 `media_auto_suppressed`。
3. **`desk_home` 自动接管层**：
   - 若 `ai_hud.enabled` 且 `ai_hud.auto_switch` 且 `state.ai_auto_active`（最近 `idle_return_sec` 内会话有更新或当前处于 `running`）且 `not state.ai_auto_suppressed`：
     - `ai_context.status == "running"` → 渲染 **A2**（放歌时带底部迷你音乐条）
     - 其他状态 → 渲染 **A1**（放歌时带底部迷你音乐条）
   - 否则若 `media.auto_switch` 且 `state.media_auto_active` 且 `not state.media_auto_suppressed`：
     - 渲染完整大封面 **`now_playing`**
   - 否则：
     - 渲染 **`desk_home`** 主屏。

- **优先级金字塔（三源协同，2026-12 v1.2 同步）**：`AGY > Codex (non-bot) > DSH (non-bot) > Bot`。Codex 采集器（`collectors/codex_context.py`）采用方案 A：纯 Python 增量 JSONL 尾读输出 `AiContextState(source="codex")`，复用 A1 / A2 / Trends 视图模板（**中性银白反色徽标 `CDX`：`#E2E8F0` 底 + `#0D111C` 深字**，15.3:1；四桶共用 AGY 语义色板；A2 工具摘要剥离 JS 外壳并统一为去前缀中文人话摘要，与 DSH/AGY 一致：`研读` / `修改` / `检索` / `联网` 或直出命令、无 `sh · ` 前缀；自动识别非 0 退出码与 `Script failed` 标红为 `exit N · <cmd>`；累计合并工具与模型耗时渲染 4px 银灰分色条；A2 严格三品牌隔离——AGY 纯天蓝 `#38BDF8`/`#7DD3FC`/`#BAE6FD`、CDX 纯银白 `#E2E8F0`/`#CBD5E1`/`#64748B`、DSH 靛蓝 `#7C8CFF` + 青绿 `#2DD4BF`，慢思考维持品牌色不转琥珀；Trends 顶部 4 格替换为 `请求数` / `缓存命中 ✓` / `压缩次数` / `思考占比`，X 轴补齐 `T{n}`，压缩虚线复用 D4 `#7C93C9` + 顶端矢量 `↓`；多源并发等待合并为 `CDX·DSH 等待中` / `2 源等待`），不读取 Orca 200 MB DB。
- **采集降耗（2026-12 同步）**：
  - `AiContextCollector` 默认启用常驻 Node Worker（stdin/stdout NDJSON 管道，`persistent_worker: true`），传递 `includeToolDetails: false`，复用 `session-parser.mjs` 内部 DB/WAL 缓存与 JIT（热解析由 ~58–102 ms 降至 < 2 ms）；支持空闲超时自动回收（`worker_idle_timeout_sec: 120`）、熄屏/关闭回收与 `session-parser.mjs` `mtime` 热重启。
  - `_build_brain_stamp` 补齐 `telemetry.jsonl` / `powertools-telemetry.jsonl`；`running` 态文件 `stamp` 未变时在 Python 侧本地递增耗时与静默计时，每 `running_reparse_interval_sec`（默认 `30s`）强制走一次 worker 保底校验。
  - `DshContextCollector` 增加目录 `mtime` 快速门控（15s 全量扫，期间跳过两层 `os.scandir`），并将 `orca automations list --json` 缓存 TTL 调整为 `300s`。

---

## 3. 数据采集设计与字段契约

### 3.1 新建 Collector：`src/turing_screen/collectors/ai_context.py`

封装 `AiContextCollector`，采用 **两级零空转机制**：

1. **第 1 级（毫秒级 `mtime` 门控，默认每 `3.0s` 检查一次）**：
   - 使用 `os.scandir` 扫描 `conversations_dir`（默认 `~/.gemini/antigravity/conversations` 及 `extra_conversations_globs`），定位最新修改的 `.pb` / `.sqlite` / 会话条目，提取 `(conversation_id, mtime_ns, size)`。
   - 若与上次一致且 `status != "running"`，**直接跳过**（0 Node 启动、0 解析、0 重绘、0 USB 刷屏）。
2. **第 2 级（按需调用 `agy-powertools` 解析）**：
   - 当文件变化时，通过 `subprocess.run([node_path, "-e", ...], timeout=5)` 导入 `powertools_parser_path`（默认 `~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs`），调用 `parseSessionData(conversationId)` 并精简序列化所需 JSON 字段返回给 Python。
   - **容错与降级**：若 `node` 不存在、`session-parser.mjs` 路径不存在或连续解析失败，记录单次 warning 并进入指数退避（或静默跳过），绝不阻塞或拖垮主渲染循环。

### 3.2 `parseSessionData` 字段映射契约

| 目标字段 | 来源 (`parseSessionData`) | 说明 / 聚合规则 |
| :--- | :--- | :--- |
| `conversation_id` | `conversationId` | 用于会话切换检测与告警去重 |
| `repo_label` | `workspaceDetails.name` + `recordedBranch` | 如 `turing-screen-mcp · main` |
| `model_badge` | `modelName` / `latestResponseModel` | 精简为短胶囊（如 `G4 Neon`、`G4 Hydrogen`） |
| `used_tokens` / `max_tokens` / `used_percent` | `contextWindow.{usedTokens, maxTokens, usedPercent}` | 上下文窗口占用 |
| `categories`（4 桶） | `contextWindow.categories[]` | 跳过 `tone == "free"` / `剩余空间`，聚合为 4 个固定中文桶（**避开 `#38BDF8` 品牌蓝与 DSH 靛蓝**）并按 `tokens` 降序：<br>• `对话消息`（`#7DD3FC`）：`Chat Messages` / `Messages` / `输入上下文`<br>• `工具与 MCP`（`#A78BFA`）：`Tools` / `Mcp Tools`<br>• `系统与规则`（`#7C93C9`）：`System Prompt` / `Rules`<br>• `技能与插件`（`#C4B5FD`）：`Skills` / `Subagents` / `Plugins` / `Unspecified` / 其他 |
| `cache_hit_percent` | `telemetry.cacheHitPercent` | 整场缓存命中率 |
| `latest_cache_hit_percent` | `requests[-1].cacheHitPercent` | 最新单轮缓存命中率，用于“缓存骤降”标红预警 |
| `latest_tps` / `avg_ttft_ms` | `telemetry.{latestTps, avgTtftMs}` | 最新生成速度与平均首字延迟 |
| `thinking_ratio_percent` | `telemetry.{thinkingTokens, outputTokens}` | `thinkingTokens / (thinkingTokens + outputTokens) * 100` |
| `request_count` | `telemetry.requestCount` | 总请求数（Demo 8 顶栏徽章） |
| `context_history` | `turns[].contextTokens` | 最近 24 轮非零上下文总量序列（Demo 8 `draw_sparkline`） |
| `status` / `phase` / `phase_detail` / `elapsed_ms` / `phase_elapsed_ms` | `progress.{status, phase, phaseDetail, elapsedMs, phaseElapsedMs}` | 执行态状态机核心驱动字段 |
| `tasks` / `completed` / `total` / `percent` / `tasks_stale` | `progress.{tasks, completed, total, percent, stale}` | 步骤清单（A2 主视图） |
| `recent_activity` | `progress.recentActivity[]` | 最近 4 条工具轨迹（A2 无步骤清单兜底视图） |
| `retry_count` / `retry_reason_zh` / `silent_ms` / `active_subagents` | `progress.{retryCount, retrySummary.zh, silentMs, activeSubagentCount}` | A3 告警与 A2 子代理徽章 |

### 3.3 `src/turing_screen/state.py` 新增数据结构

- `AiContextCategory(label, tokens, percent, color)`
- `AiTaskItem(title, status)`
- `AiActivityItem(label, detail, status, duration_ms)`
- `AiContextState(...)`：挂载于 `AppState.ai_context`，同时在 `AppState` 上增加：
  - `ai_auto_active: bool = False`
  - `ai_auto_suppressed: bool = False`
  - `ai_last_updated_at: float = 0.0`
- `AiTrendsOverlay(title, model_badge, request_count, elapsed_text, latest_tps, avg_ttft_sec, cache_hit_percent, thinking_percent, context_history, max_tokens, expires_at)`：加入 `AppState.overlay` 联合类型，负责 Demo 8 的自动弹出与手动开关。

---

## 4. 配置项设计

在 `src/turing_screen/renderer/config.py` 新增 `AiHudConfig`，并在 `config/config.example.yaml` 与 `config/default_pages.yaml` 提供默认关闭的示例配置（开源仓库默认 `enabled: false`，用户本机 `config.yaml` 按需开启）：

```yaml
ai_hud:
  enabled: false
  auto_switch: true
  poll_interval_sec: 3.0
  idle_return_sec: 20.0
  auto_show_trends: true
  auto_trends_duration_sec: 10.0
  long_task_notify_sec: 30.0
  cache_warn_threshold: 40.0
  context_warn_threshold: 80.0
  alert_on_waiting: true
  alert_on_retrying: true
  alert_on_silent: true
  silent_alert_sec: 90.0
  alert_on_task_done: true
  node_path: "node"
  powertools_parser_path: "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
  conversations_dir: "~/.gemini/antigravity/conversations"
```

> 其中 `ai_hud.idle_return_sec`、`ai_hud.auto_show_trends` 与 `ai_hud.auto_trends_duration_sec` 由 AGY 与 DSH 共用，可在 Web `/settings` 中统一调整并持久化。

同时支持在 `pages` 中配置 `type: ai_hud`（`id: ai_hud`），以便用户随时通过 `/api/sd/page/ai_hud` 或 MCP `screen_switch_page("ai_hud")` 手动切入查看。

---

## 5. API 与 Stream Deck 集成

在 `src/turing_screen/preview.py` 新增及扩展接口：

1. **Stream Deck 快捷趋势开关（Demo 8）**：
   - `GET /api/sd/ai/trends?duration_sec=30&toggle=true`
   - 行为对齐现有 `/api/sd/chart/ha`：如果当前正显示 `AiTrendsOverlay` 且 `toggle=true`，再次请求立即 `clear_overlay()` 关闭；否则立即抓取/读取最新 `AiContextState` 渲染 Demo 8 并展示 `duration_sec` 秒。
2. **Stream Deck 切页（复用现有路由）**：
   - `GET /api/sd/page/ai_hud` 即可手动切到 `ai_hud` 页。
3. **`GET /api/status` 补充摘要字段**：
   - 返回 `ai_auto_active`、`ai_status`、`ai_used_percent`、`ai_model`，方便 Web 预览面板与外部脚本观测状态。
4. **MCP Server**：
   - 在 `src/turing_screen/mcp_server.py` 的 `ScreenBackend`、`LocalRuntimeBackend`、`HttpApiBackend` 与 `create_mcp_server()` 中新增 `screen_show_ai_trends(duration_sec: float = 30.0, toggle: bool = True)`（本地模式直接调用 `runtime.show_ai_trends()`，HTTP 代理模式转发 `GET /api/sd/ai/trends`），与 `screen_show_ha_chart` / `screen_show_ha_camera` 保持同构。
   - 不新增需要 AI 主动上报上下文比例或任务进度的 MCP 工具（上下文与进度全部由零算力 Collector 自动维护）。

---

## 6. 告警防抖与生命周期规则（`app.py`）

在 `DisplayRuntime` 中维护上一次观察到的 AI 会话关键状态，避免每 3 秒重复弹同一条告警：

1. **`waiting` 告警**：仅在状态从非 `waiting` 进入 `waiting`（或 `phase_detail` 变化）时触发 `NoticeOverlay`；当状态离开 `waiting` 且当前屏幕上仍是该 `waiting` 通知时，自动 `clear_overlay()` 恢复画面。
2. **`retrying` 告警**：仅在进入 `retrying` 或 `retry_count` 递增时刷新告警；若设置了 `silentMs >= 90000` 静默告警，每个 `turn` 仅触发一次。
3. **`task_done` 结束流转（含快回合触发）**：同一个 `conversation_id` 上观察到 `running -> complete` 或同会话 `turn_count` 递增时触发结束复盘：
   - 当 `auto_show_trends: true`（默认）时：先自动弹出 **`10s` `AiTrendsOverlay`**（Demo 8），到期后展示 **`20s` A1 柱状分布复盘页**，计时归零后自动退回主页或 `now_playing`。
   - 当 `auto_show_trends: false` 时：跳过趋势图直接展示 A1 复盘页；若 `elapsed_ms >= long_task_notify_sec * 1000`，则按原规则弹出 5 秒绿色完成通知。
4. **全局 6 层优先级金字塔与 DSH 协同**（详见 [DSH_HUD_DESIGN.md](DSH_HUD_DESIGN.md)）：
   - `L0 显式插播 > L1 AGY > L2 DSH 非 Bot > L3 主人触发的 DSH Bot（owner_dispatch / owner_chat） > L4 音乐页 now_playing > L5 桌面主页 desk_home`。
   - AGY 运行期间不让位给 DSH（DSH 非 Bot `waiting` 仅在 AGY 顶行挂 `DSH 等待中` 胶囊，不弹全屏遮罩）；AGY 刚完成且 DSH 非 Bot 仍在运行时，先播完 AGY 的 `10s` 自动趋势图，随即立刻切给 DSH 非 Bot（跳过 AGY `20s` 柱状图）。

---

## 7. 改动文件清单与实施顺序

1. **配置与状态**：
   - [src/turing_screen/renderer/config.py](../src/turing_screen/renderer/config.py)（`AiHudConfig`、`ThemeConfig` 与 YAML 解析）
   - [config/config.example.yaml](../config/config.example.yaml)、[config/default_pages.yaml](../config/default_pages.yaml)
   - [src/turing_screen/state.py](../src/turing_screen/state.py)（`AiContextState`、`AiTrendsOverlay` 及线程安全读写方法）
2. **本地采集器**：
   - `src/turing_screen/collectors/ai_context.py`（`AiContextCollector`、`mtime` 门控、4 桶聚合与优雅降级）
3. **UI 原语与页面渲染**：
   - [src/turing_screen/renderer/widgets.py](../src/turing_screen/renderer/widgets.py)（`draw_segmented_bar`、`draw_mini_music_bar`、`draw_sparkline`）
   - [src/turing_screen/renderer/engine.py](../src/turing_screen/renderer/engine.py)（`_render_ai_hud_page` 覆盖 Demos 1–4、`_render_ai_trends_overlay` 覆盖 Demo 8，`_render_enhanced_notice_overlay` 覆盖 Demos 5–7）
4. **运行时状态机、HTTP 路由与 MCP 工具**：
   - [src/turing_screen/app.py](../src/turing_screen/app.py)（`_ai_context_loop`、策略 1 自动切页优先级、告警去重、`show_ai_trends`）
   - [src/turing_screen/preview.py](../src/turing_screen/preview.py)（`GET /api/sd/ai/trends` 与 `/api/status` 字段）
   - [src/turing_screen/mcp_server.py](../src/turing_screen/mcp_server.py)（`screen_show_ai_trends`）
5. **单元测试**：
   - `tests/test_ai_context.py`、`tests/test_mcp_server.py` 与全量 Pillow `480×320` 渲染冒烟测试。

---

## 8. 验收检查清单

- [ ] `.venv/bin/pytest -v` 全量通过（无跳过或放宽断言）。
- [ ] `ai_hud.enabled: false` 或本机缺少 `node` / `agy-powertools` 时，守护进程正常启动且零报错崩溃。
- [ ] 实体小屏（或 `/api/frame.png`）实测：AI 执行中自动展示 A2，结束后按 `auto_show_trends` 先弹 `10s` Demo 8 再回 A1 驻留 `20s`；同时放歌时底部出现 `36px` 柔玫红 `#F472B6` 迷你音乐条，AI 空闲 `20s` 后切回大封面 `now_playing`。
- [ ] Stream Deck 调用 `GET /api/sd/ai/trends` 及 MCP 调用 `screen_show_ai_trends` 均能正常弹出 Demo 8 会话体检曲线，再调用一次立即 toggle 关闭。

---

## 9. V2 / V3 与 v1.1 视觉演进摘要

> 注：早期 V2 草稿中的红条迷你音乐条（`#EF4444`）与 `pt` 写法已被 V3 与当前 **v1.1 定稿**（HUD 迷你音乐条使用柔玫红 `#F472B6`、`now_playing` 全屏保留经典红 `#EF4444`）取代，所有坐标与字阶统一以像素 `px` 度量。

1. **天蓝-紫+灰蓝四桶（避开顶栏 `#38BDF8`、DSH 靛蓝与告警琥珀）**：[ai_context.py](../src/turing_screen/collectors/ai_context.py) `_BUCKET_SPECS` 调整为 `对话消息 #7DD3FC`、`系统与规则 #7C93C9`（D4 避免与 `AGY` 品牌角标同卡撞色）、`工具与 MCP #A78BFA`、`技能与插件 #C4B5FD`，将 `#34D399` / `#FBBF24` / `#F87171` 严格留给状态语义。
2. **统一顶行来源骨架与胶囊丢弃序**：A1 / A2 / Demo 8 统一使用实心 `#38BDF8` **`AGY`** 角标（不计入胶囊上限）+ 仓库/分支 + 中性深底 `#1E293B` 模型胶囊 + 并发 `DSH 等待中` 琥珀状态胶囊；一行 ≤ 3 胶囊，超出时按 `N 子代理 → 模型 → DSH 等待中` 顺序丢弃。
3. **A2 已完成项降灰**：已完成勾号与「已完成」文字统一为 `#64748B`（历史工具耗时为 `#94A3B8`），聚焦 `#38BDF8` 进行中行。
4. **Demo 8 & A3 告警协同与 v1.1 对齐**：Demo 8 4 格 KPI 顶条统一收束为 `#38BDF8`（缓存跌破阈值转红），小标题改用 `3×11px` 竖条与绿色 `✓`，趋势曲线按合并公式（`max(0, min - 10% span, min × 0.8)`）缩放并展示 3 个 Y 刻度与末点圆点（`<3` 点显示「数据不足」，`<1K` 波动画居中平线并标「无明显变化」）；A3 危险告警角标改为实心 `#DC2626` + 白字（4.83:1），`sub_tag` 使用状态底色，等待/重试隐藏假进度条，完成页保留 5s 倒计时条；HUD 底部 `36px` 迷你音乐条使用柔玫红 `#F472B6` 配深色 `#0D111C` 律动柱，全屏 `now_playing` 保留经典红 `#EF4444`。
