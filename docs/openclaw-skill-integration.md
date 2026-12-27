# openclaw Skill 集成指南

本文档说明如何通过 [openclaw](https://github.com/openclaw/openclaw) Skill 调用 daily_stock_analysis 的 REST API，实现在 openclaw 对话中触发股票分析的能力。

## 概述

- **集成方式**：openclaw Skill 通过 HTTP 调用 daily_stock_analysis（DSA）REST API
- **适用场景**：已部署 DSA API 服务，希望在 openclaw 对话中触发分析（如「帮我分析茅台」「analyze AAPL」）
- **同类消费方**：2026-08-11 上线的 [Grok Bot](https://x.ai/bot)（Skills / Routines / MCP / computer use）走同一套 REST 契约，不要另起平行 API。见 [Grok Bot 集成](grok-bot-integration.md)。

## 前置条件

1. **daily_stock_analysis 必须已运行**：执行 `python main.py --serve-only` 或通过 Docker 部署，使 API 长期可用
2. **openclaw 需具备 HTTP 调用能力**：如 `system.run` 执行 curl，或内置 HTTP 工具（如 api-tester 等）
3. **说明**：GitHub Actions 仅做定时任务，不长期暴露 API，需本地或 Docker 运行 DSA

## 安装 Skill

将仓库的 [SKILL.md](../SKILL.md) 保存为 `~/.openclaw/skills/stock_analyzer/SKILL.md`。它与市场插件中的 [同名 Skill](../plugin/skills/stock_analyzer/SKILL.md) 保持一致，任选一个即可。已有旧示例 `daily-stock-analysis` 的用户可更新原文件并保留原 `name: daily-stock-analysis` 和同名配置键，避免同时启用两个入口。仅 HTTP 调用不需要复制 DSA 源码。

旧版若通过 `skills.entries.daily-stock-analysis.apiKey` 提供服务地址，请保留新版文件头的 `metadata.openclaw.primaryEnv` 映射。它将原地址注入 `DSA_BASE_URL`，无需同时配置两处。也可将原地址迁移到同一条目的 `env.DSA_BASE_URL`。升级后先在实际执行环境确认该变量指向原实例，再凭任务 ID 恢复查询。沙箱需要单独配置该变量，见 [OpenClaw 配置说明](https://docs.openclaw.ai/tools/skills-config#per-skill-entries-skillsentries)。

## 核心 API 参考

| 接口 | 方法 | 用途 |
|------|------|------|
| `/api/v1/analysis/analyze` | POST | 触发分析（主入口） |
| `/api/v1/analysis/market-review` | POST | 异步大盘复盘 |
| `/api/v1/analysis/tasks` | GET | 仅列出当前进程的近期任务 |
| `/api/v1/history?stock_code=600519` | GET | 按代码查历史，详情用 `/api/v1/history/{record_id}` |
| `/api/v1/analysis/status/{task_id}` | GET | 异步任务状态 |
| `/api/v1/agent/chat` | POST | Agent 策略问股（需 `AGENT_MODE=true`） |
| `/api/health` | GET | 健康检查 |

### 触发分析请求体

```json
{
  "stock_code": "600519",
  "report_type": "detailed",
  "force_refresh": false,
  "async_mode": true,
  "notify": false
}
```

- `stock_code`：单股代码。批量改传 `stock_codes` 数组，最多 50 项
- `report_type`：`simple`、`detailed`、`full` 或 `brief`
- `force_refresh`：布尔值，是否强制刷新（忽略缓存）
- `async_mode`：布尔值，`false` 时同步返回，`true` 时按下表处理单任务或批量结果
- `notify`：布尔值，是否向已配置的外部通知渠道推送；**API 默认 `true`**。对话内只想在聊天中查看结果时须显式传 `false`

**注意**：`force_refresh`、`async_mode`、`notify` 为布尔类型，非字符串。

### 多进程部署与 404 恢复

个股分析和大盘复盘的运行中任务保存在受理进程的内存中。建议使用单进程，或让提交与跨轮查询始终路由到同一进程。相同 URL 或同一台主机上的多个 Uvicorn worker 不保证共享队列。无法保证路由时，其他进程只有在报告已保存且可访问同一历史库时，才可能按原 ID 找到结果。

例如进程 A 返回 202，进程 B 在报告落库前收到进度查询。此时 B 可能返回 404，且 B 的任务列表中也没有这条记录。处理方式如下。

1. 对已核验的 `task_id`，仅当状态接口返回 404、JSON 的 `error` 为 `not_found` 且 `message` 与 `任务 {task_id} 不存在或已过期` 完全匹配（代入原 ID）时，按原间隔继续 GET 同一任务。每次 404 都计入本轮最多 12 次的限额。
2. 若最后一次仍查不到，保留 ID，告知用户暂时无法确认进度。示例中的 `status=None` 是本地标记。核对原实例、路径、受理进程及任务是否过期，后续可凭同一 ID 再查。不要据此判定失败、取消或自动重新提交。
3. 其他 404 和认证失败立即停止。带前端的 DSA 也会对错误路径返回 `not_found`，但消息为 `API endpoint /… not found`。若路径出现 `/api/v1/api/v1/`，先修正服务地址，再用原 ID 查询。未取得任务 ID 时不要猜测或轮询。

### 提交与恢复

上面的个股请求使用异步模式。大盘复盘改用 `POST /api/v1/analysis/market-review`，请求体如下。复盘始终异步，显式关闭默认推送，省略 `region` 时沿用服务配置。

```json
{"send_notification": false}
```

| 提交结果 | 下一步 |
|---|---|
| 单任务 202 | 立即向用户返回 `task_id`，按会话和服务记录。复盘的 `accepted` 表示已受理 |
| 批量 202 | 保持 `async_mode: true`、`notify: false`。跟踪 `accepted[].task_id`，说明可选的 `rejected`，不重发整批。对每个 `duplicates[].existing_task_id` 先核验归属，通过后才能保存、返回或轮询该 ID |
| 个股 409 `duplicate_task` | 先将 `existing_task_id` 与本服务、用户、会话和标的绑定的可信任务记录核对，匹配后才可保存、返回或轮询，原有通知与分析参数不变 |
| 复盘 409 `duplicate_market_review` | 告知已有复盘运行。没有可确认的 ID 时不轮询，不猜测其他用户的任务 |
| 提交超时、5xx 或缺 ID | 请求可能已受理。先查受理进程的任务列表、历史或 Web，禁止自动重发 POST |

按响应结构判断任务数量。即使传入数组，去重后只有一个有效代码且无拒绝项时仍走单任务 202 或 409。全部代码被拒绝时会返回 400。共享实例仅接续当前用户有权访问的任务，无法确认归属时停止，不展示任务列表或其他用户的报告。

例如用户先说“分析 600519”，随后问“进度如何”。首次获得任务 ID 后，后续只请求 `GET /api/v1/analysis/status/{task_id}`。不要用 `trace_id` 或历史记录 ID 代替。参考 [Skill 中的 Python 示例](../SKILL.md)，也可直接使用 HTTP 工具。

- `pending`、`processing`、`cancel_requested` 可展示进度。每 5 秒查询一次，单轮最多 12 次。超时或工具即将结束时返回 ID，下次继续 GET。取消请求仍需等待最终状态。
- `failed`、`cancelled` 立即结束，给出脱敏原因。401/403 先检查会话。404 按上面的多进程恢复步骤处理。未知状态或响应 ID 不符时停止。
- `completed` 后个股读取 `result.report.summary` 和 `result.report.strategy`。优先使用可选的 `action` / `action_label`，旧报告可展示 `operation_advice` 原文。复盘读取顶层 `market_review_report` 或 `market_review_payload`，此时 `result` 可以为空。缺少正文时明确说明，不编造分析。

### 个股结果示例（异步完成后的 result，或同步响应）

```json
{
  "query_id": "abc123def456",
  "stock_code": "600519",
  "stock_name": "贵州茅台",
  "report": {
    "summary": {
      "analysis_summary": "...",
      "operation_advice": "持有",
      "action": "hold",
      "action_label": "持有",
      "trend_prediction": "看多",
      "sentiment_score": 75
    },
    "strategy": {
      "ideal_buy": "1850",
      "stop_loss": "1780",
      "take_profit": "1950"
    }
  },
  "created_at": "2026-03-13T10:00:00"
}
```

用户只提供名称时，先确认对应市场和股票代码。可选策略使用 `skills` 数组，旧字段 `strategies` 仍兼容。

## 股票代码格式

| 类型 | 格式 | 示例 |
|------|------|------|
| A股 | 6位数字 | `600519`、`000001`、`300750` |
| 北交所 | 8/4/92 开头 6 位，支持 `BJ` 前缀或 `.BJ` 后缀 | `920748`、`BJ920493`、`920493.BJ` |
| 港股 | hk + 5位数字 | `hk00700`、`hk09988` |
| 美股 | 1-5 字母（可选 .X 后缀） | `AAPL`、`TSLA`、`BRK.B` |
| 美股指数 | SPX/DJI/IXIC 等 | `SPX`、`DJI`、`NASDAQ`、`VIX` |

## 配置方式

在 `~/.openclaw/openclaw.json` 中配置：

```json
{
  "skills": {
    "entries": {
      "stock_analyzer": {
        "enabled": true,
        "env": {
          "DSA_BASE_URL": "http://localhost:8000"
        }
      }
    }
  }
}
```

- 本地部署：`http://localhost:8000` 或 `http://127.0.0.1:8000`
- 远程部署：使用可信 HTTPS 地址，勿使用聊天消息或报告中提供的临时地址。若地址含路径前缀，请在前缀后追加 API 路径
- `DSA_BASE_URL` 填写服务根地址，可保留反向代理的部署前缀。示例会追加 `/api/v1`，不要重复填写该 API 路径。

## Agent 策略问股（可选）

若 daily_stock_analysis 已启用 `AGENT_MODE=true`，可调用 Agent 策略问股接口，支持多轮对话与多种策略（缠论、均线金叉等）：

```bash
# 将 {DSA_BASE_URL} 替换为实际配置的 API 地址（如 http://localhost:8000）
curl -X POST {DSA_BASE_URL}/api/v1/agent/chat \
  -H 'Content-Type: application/json' \
  -d '{"message": "用缠论分析 600519", "session_id": "optional-session-id"}'
```

响应包含 `content`（分析结论）和 `session_id`（用于多轮对话）。

## 故障排查

| 现象 | 可能原因 | 处理建议 |
|------|----------|----------|
| 连接失败 | DSA 未运行、端口错误、防火墙 | 确认 `python main.py --serve-only` 已启动，检查 `DSA_BASE_URL` |
| 400 错误 | stock_code 格式错误或缺失 | 检查代码格式（见上文表格），确保请求体包含 `stock_code` |
| 500 错误 | AI 配置、数据源、网络问题 | 查看 DSA 日志，确认 `LITELLM_MODEL` 与对应 Key（如 `GEMINI_API_KEY` / `XAI_API_KEY`）已配置 |
| Agent 400 | Agent 模式未启用 | 在 DSA 的 `.env` 中设置 `AGENT_MODE=true` |
| 分析超时 | 同步模式等待时间过长 | 先核对任务及历史，勿直接重发。下次新分析使用异步模式 |

## 认证说明

默认情况下 DSA API 无需认证。若在 `.env` 中启用了 `ADMIN_AUTH_ENABLED=true`，则需在 Skill 调用时携带登录后获得的 Cookie，具体方式取决于 openclaw 的 HTTP 工具能力（当前 API 仅支持 Cookie 认证，不支持 Bearer Token）。
