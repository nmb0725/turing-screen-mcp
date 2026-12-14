# AI HUD & Stream Deck 会话体检设计文档（PR Spec）

> **目标 PR 分支建议**：`feat/ai-hud`  
> **适用屏幕**：Turing Smart Screen 3.5 寸（`480×320` / `320×480`）  
> **核心原则**：固定语义 Pillow 视图（不引入 HTML/浏览器引擎）、**0 Token 零算力本地采集**（直读 `agy-powertools` 的 `parseSessionData`）、与现有音乐播放页（`now_playing`）平滑共存、无依赖时静默降级。

---

## 1. 背景与产品范围（8 个视图矩阵）

本功能在不修改 AI 提示词、不增加大模型调用的前提下，将本机 Antigravity 当前活跃会话的 **上下文占比、实时任务进度、关键状态告警** 与 **会话体检曲线** 直接呈现在 3.5 寸桌面副屏上。

### 1.1 自动流转视图（Demos 1–7）

| 编号 | 视图名称 | 触发时机 | 核心展示元素 |
| :--- | :--- | :--- | :--- |
| **Demo 1** | **A1 · 上下文分布（正常态）** | AI 本轮执行结束（`status != running`）且活跃窗口内 | 顶栏 `仓库名 · 分支` + 模型胶囊 + `used/max`；Hero 区总占比大字 + 剩余 Token + `latestTps` (`tok/s`) + 缓存命中率 + 状态胶囊（`上下文充裕` / `上下文适中`）+ 多色分段占比条；4 项中文分类明细（对话消息 / 工具与 MCP / 系统与规则 / 技能与插件） |
| **Demo 2** | **A1 · 高占用 & 缓存骤降预警** | 占用率 `>= context_warn_threshold`（默认 `80%`）或单轮缓存命中 `< cache_warn_threshold`（默认 `40%`，且上下文 `> 20K`） | 总占比数字变琥珀色 + 胶囊变为 `建议压缩`；若单轮缓存骤降，在 Hero 区高亮红色 **`缓存骤降 XX%`** |
| **Demo 3** | **A2 · 执行中任务进度（步骤清单）** | `progress.status == "running"` 且有未过期 `tasks`（`not stale`） | 顶栏仓库名 + 紫色 `N 子代理` 徽章（`activeSubagentCount > 0` 时）+ 本轮耗时 `elapsedMs`；总进度条 + 当前 `phase` 提示；5 行步骤清单（`✓` 完成 / `●` 当前高亮行 / `○` 待执行） |
| **Demo 4** | **A2 · 执行中兜底（最近工具轨迹）** | `progress.status == "running"` 且无步骤清单或 `stale == true` | 顶部 `phase` 状态横幅（`thinking` / `tool` / `streaming` / `subagent` / `background` + `phaseDetail` + `phaseElapsedMs`）；主体展示 `recentActivity` 最近 4 条工具调用摘要与精确耗时（`20ms` / `运行中`） |
| **Demo 5** | **A3 · 自动告警：等待确认 (`waiting`)** | `progress.phase == "waiting"`（去重触发） | 琥珀色全屏增强通知 Overlay：`Antigravity` 来源胶囊 + `等待确认` Tag + 已等待时长 + `等待批准: <toolName>` + 命令/仓库摘要，直到离开 `waiting` 状态或超时自动清除 |
| **Demo 6** | **A3 · 自动告警：异常重试/断流 (`retrying`)** | `progress.phase == "retrying"`（或 `silentMs >= 90000`） | 红色全屏增强通知 Overlay：`重试 #N` 胶囊 + `异常监控` Tag + 静默时长 + `retrySummary.zh` 中文原因（如 `上游服务繁忙 (503)` / `流式断流超时`） |
| **Demo 7** | **A3 · 自动反馈：长任务完成提醒** | 本轮从 `running` 转为 `complete` 且耗时 `>= long_task_notify_sec`（默认 `30s`） | 绿色全屏反馈 Overlay（5 秒倒计时条）：完成步数、总耗时、工具调用次数与最新上下文占用，倒计时结束自动退回 A1 |

### 1.2 手动按需视图（Demo 8，不参与自动切屏）

| 编号 | 视图名称 | 触发方式 | 核心展示元素 |
| :--- | :--- | :--- | :--- |
| **Demo 8** | **会话体检与上下文增长曲线** | **仅由 Stream Deck 按键或 MCP `screen_show_ai_trends` 触发**，支持再次触发 toggle 关闭 | 顶栏 `会话体检 · 趋势` + `requestCount` 徽章 + 时长；顶部 4 格 KPI（最新速度 `latestTps`、平均 `avgTtftMs`、整场 `cacheHitPercent`、思考占比 `thinkingTokens / (thinkingTokens + outputTokens)`）；下半区复用 `widgets.draw_sparkline()` 绘制 `turns[].contextTokens` 上下文攀升曲线 |

### 1.3 策略 1：与音乐播放（`now_playing`）的协同规则

- **AI 活跃 + 正在播放音乐**：在 **A1 / A2** 底部预留 `32px` 渲染 **迷你音乐条**（`y = 280..312`，绿色 3 柱律动图标 + `歌名 · 歌手` + 实时 `elapsed / duration` + 底部 `2px` 播放进度条），上方卡片压缩至 `y = 34..274` 严格贴合 `480×320`。
- **AI 活跃 + 未放歌**：隐藏底部迷你音乐条，A1 / A2 恢复标准宽松布局（下边界延伸至 `y = 308`）。
- **AI 空闲超时（> `idle_return_sec`）+ 仍在放歌**：自动切回完整大封面的 `now_playing` 页面。
- **AI 空闲 + 音乐已停**：按原有 `media.return_delay_sec` 退回 `desk_home` 桌面主屏。

---

## 2. 状态机与页面切换优先级

参考现有 `AppState.media_auto_active` / `media_auto_suppressed` 机制，保持统一、可预测的优先级顺序（从高到低）：

1. **临时 Overlay 槽位（最高优先级）**：
   - 系统通知（`/api/notify`）、HA 历史曲线、门前摄像头、**A3 自动告警（`waiting` / `retrying` / `task_done`）**、**Demo 8 手动趋势 Overlay（`/api/sd/ai/trends`）**。
   - 倒计时到期或手动清除后，自动恢复到下层的活跃页面（不会丢失 AI 或音乐状态）。
2. **手动切页抑制（尊重用户意图）**：
   - 若用户通过 Stream Deck / HTTP / MCP 手动切到了非 `desk_home` 页面（如 `night_clock`、`event_feed`），设置 `ai_auto_suppressed = True` 与 `media_auto_suppressed = True`，自动切页暂停。
   - 用户手动切回 `desk_home`（或 `ai_hud`）时解除对应抑制。
3. **`desk_home` 自动接管层**：
   - 若 `ai_hud.enabled` 且 `ai_hud.auto_switch` 且 `state.ai_auto_active`（最近 `idle_return_sec` 内会话有更新或当前处于 `running`）且 `not state.ai_auto_suppressed`：
     - `ai_context.status == "running"` → 渲染 **A2**（放歌时带底部迷你音乐条）
     - 其他状态 → 渲染 **A1**（放歌时带底部迷你音乐条）
   - 否则若 `media.auto_switch` 且 `state.media_auto_active` 且 `not state.media_auto_suppressed`：
     - 渲染完整大封面 **`now_playing`**
   - 否则：
     - 渲染 **`desk_home`** 主屏。

---

## 3. 数据采集设计与字段契约

### 3.1 新建 Collector：`src/turing_screen/collectors/ai_context.py`

封装 `AiContextCollector`，采用 **两级零空转机制**：

1. **第 1 级（毫秒级 `mtime` 门控，默认每 `3.0s` 检查一次）**：
   - 使用 `os.scandir` 扫描 `conversations_dir`（默认 `~/.gemini/antigravity/conversations`），定位最新修改的 `.pb` / `.sqlite` / 会话条目，提取 `(conversation_id, mtime_ns, size)`。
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
| `categories`（4 桶） | `contextWindow.categories[]` | 跳过 `tone == "free"` / `剩余空间`，聚合为 4 个固定中文桶并按 `tokens` 降序：<br>• `对话消息`（`#34D399`）：`Chat Messages` / `Messages` / `输入上下文`<br>• `工具与 MCP`（`#A78BFA`）：`Tools` / `Mcp Tools`<br>• `系统与规则`（`#38BDF8`）：`System Prompt` / `Rules`<br>• `技能与插件`（`#FBBF24`）：`Skills` / `Subagents` / `Plugins` / `Unspecified` / 其他 |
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
- `AiTrendsOverlay(title, model_badge, request_count, elapsed_text, latest_tps, avg_ttft_sec, cache_hit_percent, thinking_percent, context_history, max_tokens, expires_at)`：加入 `AppState.overlay` 联合类型，负责 Demo 8 的按需渲染与自动/手动开关。

---

## 4. 配置项设计

在 `src/turing_screen/renderer/config.py` 新增 `AiHudConfig`，并在 `config/config.example.yaml` 与 `config/default_pages.yaml` 提供默认关闭的示例配置（开源仓库默认 `enabled: false`，用户本机 `config.yaml` 按需开启）：

```yaml
ai_hud:
  enabled: false
  auto_switch: true
  poll_interval_sec: 3.0
  idle_return_sec: 90.0
  long_task_notify_sec: 30.0
  cache_warn_threshold: 40.0
  context_warn_threshold: 80.0
  alert_on_waiting: true
  alert_on_retrying: true
  alert_on_task_done: true
  node_path: "node"
  powertools_parser_path: "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
  conversations_dir: "~/.gemini/antigravity/conversations"
```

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
4. **MCP Server（纳入本次 PR 范围）**：
   - 在 `src/turing_screen/mcp_server.py` 的 `ScreenBackend`、`LocalRuntimeBackend`、`HttpApiBackend` 与 `create_mcp_server()` 中正式新增 `screen_show_ai_trends(duration_sec: float = 30.0, toggle: bool = True)`（本地模式直接调用 `runtime.show_ai_trends()`，HTTP 代理模式转发 `GET /api/sd/ai/trends`），与 `screen_show_ha_chart` / `screen_show_ha_camera` 保持完全同构。
   - **仍不新增**需要 AI 主动上报上下文比例或任务进度的 MCP 工具（避免无效 Token 消耗，上下文与进度全部由零算力 Collector 自动维护）。

---

## 6. 告警防抖与生命周期规则（`app.py`）

在 `DisplayRuntime` 中维护上一次观察到的 AI 会话关键状态，避免每 3 秒重复弹同一条告警：

1. **`waiting` 告警**：仅在状态从非 `waiting` 进入 `waiting`（或 `phase_detail` 变化）时触发 `NoticeOverlay`；当状态离开 `waiting` 且当前屏幕上仍是该 `waiting` 通知时，自动 `clear_overlay()` 恢复画面。
2. **`retrying` 告警**：仅在进入 `retrying` 或 `retry_count` 递增时刷新告警；若设置了 `silentMs >= 90000` 静默告警，每个 `turn` 仅触发一次。
3. **`task_done` 反馈**：仅在同一个 `conversation_id` 上观察到 `prev_status == "running"` 且当前 `status == "complete"` 且 `elapsed_ms >= long_task_notify_sec * 1000` 时弹出 5 秒绿色完成通知。

---

## 7. 改动文件清单与实施顺序

建议在 `feat/ai-hud` 分支按以下顺序逐步实现与单测：

1. **配置与状态**：
   - [src/turing_screen/renderer/config.py](../src/turing_screen/renderer/config.py)（`AiHudConfig` 与 YAML 解析）
   - [config/config.example.yaml](../config/config.example.yaml)、[config/default_pages.yaml](../config/default_pages.yaml)
   - [src/turing_screen/state.py](../src/turing_screen/state.py)（`AiContextState`、`AiTrendsOverlay` 及线程安全读写方法）
2. **本地采集器**：
   - 新增 `src/turing_screen/collectors/ai_context.py`（`AiContextCollector`、`mtime` 门控、4 桶聚合与优雅降级）
3. **UI 原语与页面渲染**：
   - [src/turing_screen/renderer/widgets.py](../src/turing_screen/renderer/widgets.py)（新增 `draw_segmented_bar`、`draw_mini_music_bar`）
   - [src/turing_screen/renderer/engine.py](../src/turing_screen/renderer/engine.py)（新增 `_render_ai_hud_page` 覆盖 Demos 1–4、`_render_ai_trends_overlay` 覆盖 Demo 8，扩展 `_render_notice_overlay` 支持来源胶囊与副 Tag 覆盖 Demos 5–7）
4. **运行时状态机、HTTP 路由与 MCP 工具**：
   - [src/turing_screen/app.py](../src/turing_screen/app.py)（`_ai_context_loop`、策略 1 自动切页优先级、告警去重、`show_ai_trends`）
   - [src/turing_screen/preview.py](../src/turing_screen/preview.py)（`GET /api/sd/ai/trends` 与 `/api/status` 字段）
   - [src/turing_screen/mcp_server.py](../src/turing_screen/mcp_server.py)（在 `ScreenBackend` / `LocalRuntimeBackend` / `HttpApiBackend` / `create_mcp_server` 中新增 `screen_show_ai_trends`）
5. **单元测试**：
   - 新增 `tests/test_ai_context.py`：Mock `parseSessionData` JSON 覆盖 4 桶聚合、缓存骤降判断、`running` -> `complete` 切页与 `idle_return_sec` 退回、音乐迷你条协同、A3 告警去重、`AiTrendsOverlay` 渲染、`/api/sd/ai/trends` toggle-on/toggle-off、`screen_show_ai_trends` 本地与 HTTP 代理调用测试（可同步补充至 `tests/test_mcp_server.py`），以及 8 种状态全量 Pillow `480×320` 渲染冒烟测试。

---

## 8. 验收标准与视觉参考原型

### 8.1 视觉参考原型（已完成像素校验）

实现 `widgets.py` / `engine.py` 时，使用本地会话 artifact 目录中的 `480×320` 参考原型与渲染脚本校准坐标、字号与留白比例（仅本地开发调试使用，不纳入仓库）：
- 全景对比图：`demo_all_overview.png`（8 视图总览原型）
- 原图渲染脚本：`render_all_demos.py`（8 帧 Pillow 渲染对比脚本）

### 8.2 验收检查清单

- [ ] `.venv/bin/pytest -q` 全量通过（无跳过或放宽断言）。
- [ ] `ai_hud.enabled: false` 或本机缺少 `node` / `agy-powertools` 时，守护进程正常启动且零报错崩溃。
- [ ] 实体小屏（或 `/api/frame.png`）实测：AI 执行中自动展示 A2，结束后自动切 A1；同时放歌时底部出现 32px 迷你音乐条，AI 空闲 90s 后切回大封面 `now_playing`。
- [ ] Stream Deck 调用 `GET /api/sd/ai/trends` 及 MCP 调用 `screen_show_ai_trends` 均能正常弹出 Demo 8 会话体检曲线，再调用一次立即 toggle 关闭。


---

## 9. V2 视觉改版规格（对齐主界面第 1/2/3 屏与红色音乐条）

> 遵循项目全局规范 [UI_STYLE_GUIDE.md](UI_STYLE_GUIDE.md)，已于当前 `feat/ai-hud` 工作区直接完成 V2 改版并验证全量单测通过；若在其他分支或新会话复核/重构，请按以下精确参数保持一致。

### 9.1 `src/turing_screen/renderer/widgets.py` 改动
1. **`draw_mini_music_bar`（对齐第 3 屏 `now_playing` 红色风格）**：
   - 尺寸与位置：高度增至 `36px`，默认 `y0 = 274, y1 = 310`（调用时 `height - 46` 到 `height - 10`），左右边距 `10px`，`radius = 10`。
   - 配色：新增 `accent_hex: str = "#EF4444"`；调用 `draw_card(..., accent_color=parse_color(accent_hex), radius=10)` 绘制左侧 `3px` 红条；左侧 `20×18` 圆角播放角标填 `#EF4444` 配白色 3 柱矢量律动条；底部 `4px` 进度条（`y0 + 28 .. y0 + 32`）填 `#EF4444`。
   - 字号：曲名 `15pt Bold`（`#F8FAFC`）、歌手 `14pt Regular`（`#CBD5E1`）、右侧时间 `14pt Bold`（`#94A3B8`）。
2. **`draw_sparkline`**：增加可选参数 `line_width: int = 2`（向后兼容旧调用，Demo 8 传入 `line_width=3`）。

### 9.2 `src/turing_screen/renderer/engine.py` 改动
所有 8 屏全面**移除 28px `draw_top_bar`**，改为从 `y = 10` 起步的全屏 `10px` 边距大卡片体系（`bottom_y = height - 54` 有音乐条 / `height - 10` 无音乐条）：

1. **A1 上下文分布 & 预警（`_render_ai_a1_context`）**：
   - 上卡 `(10, 10, width - 10, 120)` + `top_accent_color`（正常 `theme.accent`，高占用 `theme.warn`）：
     - 首行 `y=26`：`repo_label`（`15pt Bold` `#CBD5E1`）+ 内联模型胶囊（`12pt Bold`）+ 右侧 `used / max`（`15pt Bold`）。
     - 核心区：超大占比 **`44pt Bold`**；中间双行 `14pt Bold`（上行 `剩余 + 最新速度`，下行 `缓存命中` 绿或 `缓存骤降` 红）；右侧 `28px` 高状态胶囊（`14pt Bold`）。
     - 分段条：`16px` 高（`y = 93..109`）。
   - 下卡 `(10, 128, width - 10, bottom_y)`：有音乐条时 `row_h=33`、`15pt/14pt Bold`；无音乐条时 `row_h=44`、`17pt/15pt Bold`；`10px` 圆点 + `10px` 高进度条。
2. **A2 步骤进度（`_render_ai_a2_steps`）**：
   - 上卡 `(10, 10, width - 10, 88)` + `top_accent_color`：首行 `repo_only`（`15pt`）+ 子代理/模型胶囊 + 耗时（`16pt`）；次行 `总进度 XX% · M/N`（`17pt Bold`）+ `phase_hint`（`14pt Bold`）；`10px` 进度条。
   - 下卡 `(10, 96, width - 10, bottom_y)`：**有音乐条时自动切换为 4 行滑动窗口**（`_select_visible_tasks(..., limit=4 if show_music else 5)`），保持 `15–16pt` 大字行与 `40–41px` 舒展行高，矢量化加粗状态图标（`radius=5`）。
3. **A2 工具轨迹兜底（`_render_ai_a2_activity`）**：
   - 上卡 `(10, 10, width - 10, 94)` + 左侧 `accent_color`：首行 `repo_only` + 胶囊 + 耗时；次行阶段主标题（`19pt Bold`）+ 本阶段耗时（`14pt Bold`）；第三行详情（`14pt` `#CBD5E1`）。
   - 下卡 `(10, 102, width - 10, bottom_y)`：去掉冗余小标题行，直接排 4 行工具轨迹（有音乐条 `row_h=39, 15pt`，无音乐条 `row_h=50, 17pt`），比肩第 2 屏时间线密度。
4. **A3 增强告警（`_render_enhanced_notice_overlay`）**：
   - 来源胶囊 `17pt Bold`（`h=36`）、副 Tag `15pt Bold`、右侧数字 `24pt Bold`、标题 `(30, 26, 22)` 自适应、正文 `19pt`（行距 `28px`）、底注 `15pt`。
5. **Demo 8 会话体检趋势（`_render_ai_trends_overlay`）**：
   - 无顶栏：顶部 4 格 KPI 卡片 `(y=10..96)` 带 `top_accent_color`（标签 `14pt Bold` + 数值 `24pt Bold`，过宽自动降 `20pt`）。
   - 下方曲线卡 `(10, 104, width - 10, height - 10)`：标题 `16pt Bold` + 内联 `N 请求` 胶囊 + 右侧区间范围（`16pt Bold`）+ `3px` 加粗 `draw_sparkline` + 底部 `13pt Bold` 轴刻度与累计时长。

### 9.3 V2 视觉参考验证
- `4×2` 总览验证图：本地校验生成的 `480×320` × 8（`demo_all_v2_overview.png`）
- 真实 `PageRenderer` 验证：直接驱动 `PageRenderer` 渲染 8 帧并与 [UI_STYLE_GUIDE.md](UI_STYLE_GUIDE.md) 对齐像素坐标与字阶。
