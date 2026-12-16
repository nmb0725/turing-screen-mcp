# PR: AI HUD 覆盖 Orca 托管的 Antigravity (agy) 会话

> **建议分支**：`feat/orca-agy-hud`
> **状态**：调研完成 · 方案草稿（本文件只记录调研与计划，尚未改主程序）
> **关联**：`docs/AI_HUD_DESIGN.md`（现有 A1/A2/A3 HUD 设计）

---

## 1. 背景

现有 AI HUD 只监控桌面版 Antigravity 的会话目录
（`~/.gemini/antigravity/conversations`，配合 `agy-powertools` 的 `parseSessionData`）。

实际使用中，很多 Antigravity 会话是从 **Orca 里启动**的（`orca agent list` 中 `agent == "antigravity"` 的会话）。
实测这些会话：

- 数据写在 Orca 自己的隔离目录里，**不在**桌面 Antigravity 的目录；
- **不加载** `agy-powertools` 插件；
- 因此 HUD 目前**看不到**这些会话，也不会有 A1/A2/A3 提示。

本 PR 目标：让 HUD 也能覆盖 Orca 托管的 agy 会话（复用现有 powertools 解析链路，不引入 Orca runtime 依赖）。

---

## 2. 调研发现（2026-12-16 实测）

### 2.1 Orca agy 会话的数据在 Orca 的隔离目录

| | 桌面 Antigravity | Orca 托管的 agy |
|---|---|---|
| 会话目录 | `~/.gemini/antigravity/conversations/` | `~/Library/Application Support/Orca/agy-sessions/<paneKey去横线>/conversations/` |
| 规模（当前） | 54 个月会话文件 | 10 个 pane 目录，共 15 个会话文件 |
| 插件 | 桌面 `~/.gemini/config/plugins/agy-powertools` 等 9 个 | 每个 pane 的 `builtin/plugins` 只有 `swarm` |
| 登录态 | 已登录 | 未登录（`antigravity-oauth-token.orca-empty`，日志报 "You are not logged into Antigravity"） |

`paneKey` 示例：`dd481127-1184-4f91-a9a2-e15366729ea2` → 目录名 `dd48112711842f9109a2e15366729ea2`。
对应的 `brain/<convId>/`、`conversation_summaries.db`、`settings.json` 等也在该 pane 目录下。
`plugin_data` 是指向 `~/.gemini/antigravity-cli/plugin_data` 的软链。

### 2.2 Orca agy 不触发 powertools

- Orca agy 日志中 `powertools` 命中 **0 次**；
- `~/.gemini/antigravity-cli/plugin_data/agy-powertools/` 的缓存停在 Dec 10/13，无更新；
- powertools 是桌面 app 的插件，Orca 里的 `antigravity-cli` 不会加载它。

**结论：powertools 插件本身不会被 Orca agy 触发**（但下文 2.3 说明：它的解析函数可以被我们主动调用）。

### 2.3 实测：把 `parseSessionData` 指向 Orca 的 pane 目录即可读

用现有 `_NODE_EXTRACT_SCRIPT` 直接调用：

```bash
node --input-type=module -e <_NODE_EXTRACT_SCRIPT> \
  ~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs \
  <convId> \
  "<Orca agy-sessions/<pane> 目录>"
```

两个会话实测（`dd481127…` pane）：

| convId | usedTokens | maxTokens | cacheHit | tasks | recentActivity | 状态 |
|---|---|---|---|---|---|---|
| `b5d2a765…`（Mail） | 37490 | **null** | 63.6% | 0 | 2 | complete |
| `bc5a5a81…` | 272284 | **null** | 74.7% | 4/4 (100%) | 2 | complete |

能拿到的字段（`parse_session_payload` 映射后）：

- `used_tokens`、`categories`（但只落到「对话消息」桶，其余为 0）
- `cache_hit_percent`（整场）、`tool_count`、`turn_count`、`context_history`（仅有 3 个点）
- `tasks[]` / `completed` / `total` / `percent`（来源 `update_steps`，有则可用）
- `recent_activity[]`、`status`、`elapsed_ms`、`phase`

拿不到 / 退化：

- **`maxTokens = null` → `max_tokens = 0`、`used_percent = None`**（A1 无法显示百分比）
- `workspace/workspaceDetails = null` → `repo_label` 退化为 `Antigravity`
- `telemetry` 里 `tps / avgTtftMs / requestCount / thinkingTokens` 均为空/0
- `progress.recentActivity` 只有 2 条；`stale=true`

### 2.4 为什么不走 Orca 自己的 journal SQLite（已评估否决）

`~/Library/Application Support/Orca/agent-session-domain.db`（WAL，~100MB）里：

- `contextUsage` 只有 `inputTokens / window.tokens`（`estimate`），`cacheRead/cacheCreation/outputTokens` 全库恒为 0；
- 没有分类/缓存/TPS/思考占比/子代理；
- 任务清单仅当 agent 调了 `todo_write` / `update_steps` 才有；
- `contextUsage` 只在每次模型请求时刷新（长工具调用期间 `rev/capturedAt` 不动）；
- 没有推送接口，只能轮询；提醒能力与 Orca 自带通知/手机推送重复；
- 共享单库，多会话混杂，门控要按 `session_id` 做。

→ **结论：Orca journal 的 HUD 价值低，本 PR 不采用。**
仅当未来需要「Orca 里非 agy 的会话（dsh 等）」状态灯时再单独评估。

---

## 3. 计划改动

### 3.1 配置（`renderer/config.py` 的 `AiHudConfig` + `config.yaml`）

新增可选扫描来源（默认关闭，兼容现有行为）：

```yaml
ai_hud:
  # 现有：
  conversations_dir: "~/.gemini/antigravity/conversations"
  powertools_parser_path: "~/.gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
  # 新增（计划）：
  extra_conversations_globs:
    - "~/Library/Application Support/Orca/agy-sessions/*/conversations"
```

- 每个来源目录的「会话数据根目录」（即 `conversations` 的父目录）就是传给
  `parseSessionData` 的 `appDataDir`；现有桌面链路传的就是 `conversations_dir.parent`，天然兼容。
- 未配置或目录不存在时静默跳过，不影响现有桌面链路。

### 3.2 采集器（`collectors/ai_context.py`）

- `_scan_latest_session`：在现有的单 `conversations_dir` 之外，展开 `extra_conversations_globs`，
  对每个目录用同样的「扫后缀 + 取最新 mtime」逻辑；候选项带上 `(app_data_dir, conv_id, stamp)`。
- 跨来源选最新：按 mtime 候选里取最新；`stamp` 里加入 `app_data_dir`，避免同名会话误判。
- `_invoke_parser`：`appDataDir` 改为按候选传入（不再固定用 `conversations_dir.parent`）。
- 成本：当前 10 个 pane 目录 / 15 个文件，`os.scandir` + `stat` 实测约 0ms；
  解析仍由 mtime 门控触发，running 时 3s 重解析（沿用现有节奏）。

### 3.3 缺失 `maxTokens` 的优雅降级（重点）

- `used_percent = None` 时：
  - A1：不显示百分比/分段占比（或显示 `--`），保留 `used_tokens` 与「容量未知」提示；
  - A3 完成提示已兼容：`max_tokens <= 0` 时显示 `--`、文案「当前已用上下文 xx」（见 `app.py` 现有逻辑）。
- `repo_label` 为空时回落「Antigravity」（现有逻辑已兼容）。
- 不要在 UI 上伪造 `maxTokens`（除非后续能从别处拿到模型窗口）。

### 3.4 测试（`tests/test_ai_context.py`）

- 多来源扫描：同一/不同来源下取 mtime 最新；`app_data_dir` 正确传给 parser（mock node 调用参数）。
- `maxTokens=null` 的 fixture：`used_percent is None`、`max_tokens == 0`、`parse_session_payload` 不抛错。
- `tasks`/`recent_activity` 的解析（用本次实测的字段样本）。
- 现有单目录扫描测试保持通过。

---

## 4. 不在本 PR 范围

- Orca journal（`agent-session-domain.db`）驱动的 HUD —— 已否决（见 2.4）
- Orca 插件 / push 事件（`agent.status.changed`、`agent.tool.*`）—— 仅做了 API 调研，接入另议
- 为 Orca agy 推断 `context window` 大小
- 桌面 Antigravity 现有链路的行为变更（除降级兼容外）

---

## 5. 验证方法（复现调研）

```bash
# 1) 查看 Orca agy 会话目录
ls -lt ~/Library/Application\ Support/Orca/agy-sessions/*/conversations/ | head

# 2) 用 powertools 解析器直接读某个 Orca agy 会话
python - <<'PY'
import subprocess, json
from pathlib import Path
from turing_screen.collectors.ai_context import _NODE_EXTRACT_SCRIPT
parser = Path.home()/".gemini/config/plugins/agy-powertools/lib/session-parser.mjs"
appdir = Path.home()/"Library/Application Support/Orca/agy-sessions/dd48112711842f9109a2e15366729ea2"
conv = "bc5a5a81-03f6-451b-b4ab-5b5bfab5fc8e"
p = subprocess.run(["node","--input-type=module","-e",_NODE_EXTRACT_SCRIPT,
                    str(parser), conv, str(appdir)], capture_output=True, text=True, timeout=20)
print(p.returncode, p.stdout[:400], p.stderr[:200])
PY
```

---

## 6. 风险 / 待确认

1. **跨平台路径**：macOS 是 `~/Library/Application Support/Orca/agy-sessions`；Windows/Linux 路径不同，配置项需可覆盖。
2. **pane 目录与 convId 唯一性**：convId 是 UUID，理论上跨 pane 唯一；`stamp` 已带 `app_data_dir` 防冲突。
3. **Orca agy 未登录**：会话仍能写出数据（实测可解析），但若 Orca 升级改变目录结构需重新验证。
4. **`maxTokens` 缺失**：HUD 的核心卖点（占比）在这条链路上打折；是否值得接入需产品判断——
   目前可用信息为：已用 tokens、任务清单、缓存命中、工具数、上下文增长曲线（3 点）。
5. **多会话并发**：Orca agy 可能有多个 pane 同时 running；选择「最新 mtime」会只跟随最新一个（与现有桌面逻辑一致）。
