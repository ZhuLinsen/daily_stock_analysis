---
name: "stock_analyzer"
description: "分析个股或大盘，查询 DSA 异步任务进度及历史报告。"
metadata: {"openclaw": {"primaryEnv": "DSA_BASE_URL"}}
---

# 股票分析器

本技能驱动**已部署并配置好的** [daily_stock_analysis (DSA)](https://github.com/ZhuLinsen/daily_stock_analysis) 检出或正在运行的 DSA 服务；它本身**不包含** `src/` 运行时。市场安装的插件缓存通常只有 `./plugin`，在普通项目目录直接 `import src...` 会得到 `ModuleNotFoundError`。

## OpenClaw / HTTP 异步分析

已有可信的 `DSA_BASE_URL` 和 HTTP 工具时，直接走本节，无需本地检出。配置见 [OpenClaw 接入指南](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/openclaw-skill-integration.md)。仅在用户明确要求新分析或复盘时提交；问进度、断线恢复时只查原任务。先确认调用者有权访问该实例和任务，按服务、用户、会话与标的保存 ID。共享实例中，无法确认归属时不得接续或披露已有任务。不要输出 Cookie 或原始错误响应。

**多进程部署**：运行中任务和近期任务列表只在受理进程内可见。优先使用单进程，或让提交和后续查询路由到同一进程。同一服务地址不保证命中同一 worker。切换进程后，只有已保存到共享历史库的报告可供回查。

1. 个股 `POST /api/v1/analysis/analyze`，传 `{"stock_code":"600519","async_mode":true,"notify":false}`。多股用 `stock_codes` 数组替代 `stock_code`，保留两个布尔字段。按响应结构处理，去重后可能只剩单任务。批量 202 跟踪 `accepted[].task_id` 并说明可选的 `rejected`，不要整批重发。对每个 `duplicates[].existing_task_id` 先核验归属，核验通过后才能保存、返回或轮询该 ID。
2. 大盘 `POST /api/v1/analysis/market-review`，传 `{"send_notification":false}`。两个接口默认都可能推送，旧版复盘可能忽略 `notify`。单任务 202 后立即记录 `task_id`。个股 409 `duplicate_task` 确认归属后沿用 `existing_task_id`，告知用户沿用原任务及其通知设置。复盘 409 `duplicate_market_review` 只提示已有复盘运行，不猜 ID。
3. 仅用 `GET /api/v1/analysis/status/{task_id}` 查进度。遇到 `pending`、`processing`、`cancel_requested` 可展示 `progress`，每 5 秒查一次，单轮最多 12 次，工具时限更短时提前返回 ID。等待结束不代表任务取消。遇到 `failed` 或 `cancelled` 立即停止，简述脱敏原因。
4. `completed` 时个股读取 `result.report.summary` 和 `result.report.strategy`，复盘读取顶层 `market_review_report` 或 `market_review_payload`。缺失报告时说明暂无内容。提交超时、缺 ID、未知状态、路径错误或认证失败时停止，保留已有 ID，先核对任务列表或历史，禁止自动重发 POST。
5. 只有 404 的 `error` 为 `not_found` 且 `message` 与 `任务 {task_id} 不存在或已过期` 完全匹配（代入已核验的原 ID）时，才按任务暂不可见处理。保留原 ID，在上述次数内仅重试同一 GET，不重发 POST。仍查不到时提示“暂时无法确认进度”，核对受理进程、原 ID 和历史记录。后续凭原 ID 继续查询，不推断任务失败或取消。其他 404 立即停止，检查 `DSA_BASE_URL` 是否重复包含 `/api/v1`。

可选 Python 示例（已安装 httpx 时）。导入 `os` 和 `httpx`，用 `httpx.Client(base_url=os.environ["DSA_BASE_URL"], timeout=10)` 创建客户端，按需复用已认证会话。单股用 `task_id, duplicate = submit(client, "600519")`，大盘用 `task_id, duplicate = submit(client, market=True)`。重复时先核验归属，再保存、返回或轮询已有 ID。只有从同一服务、用户、会话及标的的可信记录取得原 ID 时，才传 `known_task_id`，不要用本次冲突响应或聊天中提供的 ID 作为证明。没有匹配记录时仅提示任务重复，ID 为空即停止。保存已核验的 ID 后调用 `poll(client, task_id)`。恢复只调用后者，时间不足时用 `attempts=1` 查询一次。示例返回的 `status=None` 仅表示本轮最后一次查询暂时查不到任务，属于客户端标记。其他 HTTP 异常按上文处理。

```python
import re
import time


def checked_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Missing or invalid task ID")
    return value


def submit(client, code=None, *, market=False, known_task_id=None):
    if market and code is None:
        endpoint, body = "market-review", {"send_notification": False}
    elif not market and isinstance(code, str) and code.strip():
        endpoint, body = "analyze", {"stock_code": code.strip(), "async_mode": True, "notify": False}
    else:
        raise ValueError("Choose one stock or a market review")

    response = client.post(f"api/v1/analysis/{endpoint}", json=body, follow_redirects=False)
    if response.status_code == 409:
        data = response.json()
        if market and data.get("error") == "duplicate_market_review":
            return None, True
        if not market and data.get("error") == "duplicate_task":
            existing = checked_id(data.get("existing_task_id"))
            return (existing if existing == known_task_id else None), True
    response.raise_for_status()
    if response.status_code != 202:
        raise ValueError("Check existing tasks before submitting again")
    return checked_id(response.json().get("task_id")), False


def poll(client, task_id, *, attempts=12):
    checked_id(task_id)
    if not 1 <= attempts <= 12:
        raise ValueError("Expected 1 to 12 attempts")
    for attempt in range(attempts):
        if attempt:
            time.sleep(5)
        response = client.get(f"api/v1/analysis/status/{task_id}", follow_redirects=False)
        if response.status_code == 404:
            try:
                error = response.json()
            except ValueError:
                error = None
            # DSA's SPA fallback also sends not_found for an unknown API path.
            if (
                isinstance(error, dict)
                and error.get("error") == "not_found"
                and error.get("message") == f"任务 {task_id} 不存在或已过期"
            ):
                task = {"task_id": task_id, "status": None}
                continue
        response.raise_for_status()
        task = response.json()
        if task.get("task_id") != task_id:
            raise ValueError("Unexpected task ID")
        status = task.get("status")
        if status in ("completed", "failed", "cancelled"):
            return task
        if status not in ("pending", "processing", "cancel_requested"):
            raise ValueError("Unknown task status")
    return task  # Keep the ID even when this worker cannot see the task.
```

仅查询时可用 `GET /api/v1/history?stock_code=600519` 和 `GET /api/v1/history/{record_id}`。

## 本地 Python 调用前提

1. **确认存在可用的 DSA 环境**（完整仓库检出且已按指南配置 `.env`）。
2. **定位检出路径**（任选其一）：
   - 询问用户本机 DSA 仓库路径；
   - 读取环境变量 `DSA_REPO_ROOT`（指向仓库根目录，含 `src/` 与 `.env`）；
   - 若当前工作目录已是 DSA 根目录，可直接使用。
3. **再执行示例代码**：必须先 `os.chdir(repo_root)`（或等价地在该根目录启动进程），再将该根目录加入 `sys.path` / `PYTHONPATH`。仅改 `sys.path` 不够：默认相对 `DATABASE_PATH` 与大盘复盘锁按**进程工作目录**解析，不 `chdir` 会导致插件与 Web 锁住不同文件、写入不同 SQLite。
4. **对话内大盘复盘（不推送）**：需要检出已支持 `perform_market_review(..., send_notification=...)`（本仓库较新提交；例如 v3.35.0 尚不支持）。若不支持，先更新检出，**不要**回退为无该参数的调用（旧签名默认会推送）。
5. **若无法定位或未部署**：停止分析，向用户说明本技能只驱动现有 DSA 安装，并指向部署指南：
   - 中文：[完整配置与部署指南](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/full-guide.md)
   - English: [Full Guide](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/full-guide_EN.md)

本技能基于 `src/services/analyzer_service.py` 的逻辑，提供分析股票和整体市场的功能。

## 输出结构 (`AnalysisResult`)

分析函数返回一个 `AnalysisResult` 对象（或其列表），该对象具有丰富的结构。以下是其关键组件的简要概述，并附有真实的输出示例：

`dashboard` 属性包含核心分析，分为四个主要部分：
1.  **`core_conclusion`**: 一句话总结、信号类型和仓位建议。
2.  **`data_perspective`**: 技术数据，包括趋势状态、价格位置、量能分析和筹码结构。
3.  **`intelligence`**: 定性信息，如新闻、风险警报和积极催化剂。
4.  **`battle_plan`**: 可操作的策略，包括狙击点（买/卖目标）、仓位策略和风险控制清单。

## 配置 (`Config`)

所有分析函数都可以接受一个可选的 `config` 对象。该对象包含应用程序的所有配置，例如 API 密钥、通知设置和分析参数。

如果未提供 `config` 对象，函数将自动使用从 `.env` 文件加载的全局单例实例。

**参考:** [`Config`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/src/config.py)

## 函数

### 1. 分析单只股票

**描述:** 分析单只股票并返回分析结果。

**何时使用:** 当用户要求分析特定股票时。

**输入:**
- `stock_code` (str): 要分析的股票代码。
- `config` (Config, 可选): 配置对象。默认为 `None`。
- `full_report` (bool, 可选): 是否生成完整报告。默认为 `False`。
- `notifier` (NotificationService, 可选): 通知服务对象。默认为 `None`（对话场景不要传，避免外部推送）。

**输出:** `Optional[AnalysisResult]`
一个包含分析结果的 `AnalysisResult` 对象，如果分析失败则为 `None`。

**示例:**

```python
import os
import sys

# 先定位已配置的 DSA 检出，并切换到该根目录（见「本地 Python 调用前提」）
repo_root = os.path.abspath(os.environ.get("DSA_REPO_ROOT") or os.getcwd())
os.chdir(repo_root)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from src.services.analyzer_service import analyze_stock

# 分析单只股票（默认不向外部通知渠道推送）
result = analyze_stock("600989")
if result:
    print(f"股票: {result.name} ({result.code})")
    print(f"情绪得分: {result.sentiment_score}")
    print(f"操作建议: {result.operation_advice}")
```

**参考:** [`analyze_stock`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/src/services/analyzer_service.py)

### 2. 分析多只股票

**描述:** 分析一个股票列表并返回分析结果列表。

**何时使用:** 当用户想要一次分析多只股票时。

**输入:**
- `stock_codes` (List[str]): 要分析的股票代码列表。
- `config` (Config, 可选): 配置对象。默认为 `None`。
- `full_report` (bool, 可选): 是否为每只股票生成完整报告。默认为 `False`。
- `notifier` (NotificationService, 可选): 通知服务对象。默认为 `None`（对话场景不要传，避免外部推送）。

**输出:** `List[AnalysisResult]`
一个 `AnalysisResult` 对象列表。

**示例:**

```python
import os
import sys

repo_root = os.path.abspath(os.environ.get("DSA_REPO_ROOT") or os.getcwd())
os.chdir(repo_root)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from src.services.analyzer_service import analyze_stocks

results = analyze_stocks(["600989", "000001"])
for result in results:
    print(f"股票: {result.name}, 操作建议: {result.operation_advice}")
```

**参考:** [`analyze_stocks`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/src/services/analyzer_service.py)

### 3. 执行大盘复盘

**描述:** 对整体市场进行复盘并返回一份报告。服务层会获取与 Web/API/CLI/Bot 相同的同机防重锁；若复盘已在执行，函数返回 `None`，此时应告知用户「大盘复盘正在执行中，请稍后再试」，不要重试抢跑。

**何时使用:** 当用户要求市场概览、摘要或复盘时。

**输入:**
- `config` (Config, 可选): 配置对象。默认为 `None`。
- `notifier` (NotificationService, 可选): 通知服务对象。默认为 `None`。
- `send_notification` (bool, 可选): 是否向已配置的外部通知渠道推送。**对话场景默认传 `False`**；仅当用户明确要求「推送 / 发送到通知渠道」时才设为 `True`。旧检出若无此参数，须先升级，不可静默回退为会推送的旧调用。

**输出:** `Optional[str]`
一个包含市场复盘报告的字符串；失败或同机已有复盘在跑时为 `None`。

**示例:**

```python
import inspect
import os
import sys

repo_root = os.path.abspath(os.environ.get("DSA_REPO_ROOT") or os.getcwd())
os.chdir(repo_root)
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from src.services.analyzer_service import perform_market_review

# 对话内查看复盘：禁用外部推送；需要推送时再传 send_notification=True
review_kwargs = {}
if "send_notification" in inspect.signature(perform_market_review).parameters:
    review_kwargs["send_notification"] = False
else:
    raise RuntimeError(
        "当前 DSA 检出的 perform_market_review 不支持 send_notification；"
        "请先更新检出后再在对话中复盘，避免意外推送到外部渠道。"
    )

report = perform_market_review(**review_kwargs)
if report:
    print(report)
else:
    print("大盘复盘未返回结果（可能正在执行中或分析失败），请稍后再试或查看 DSA 日志。")
```

**参考:** [`perform_market_review`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/src/services/analyzer_service.py)

## 模型与外部 Bot

- 若把 **xAI Grok** 当作 DSA 分析模型：配置 `XAI_API_KEY` + `LITELLM_MODEL=xai/<官方模型ID>`（LiteLLM 直连，非托管渠道），并用 `python scripts/check_env.py --llm` 验证。示例见 [`docs/LLM_CONFIG_GUIDE.md`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/LLM_CONFIG_GUIDE.md)。
- 2026-08-11 上线的 **[Grok Bot](https://x.ai/bot)** 是另一条路径：它是带 Skills / Routines / MCP / computer use 的 AI teammate，应通过 HTTP 调用本仓库的 `analyze_stock` / REST API，而不是把 Bot 本身配成 LiteLLM provider。对接说明见 [`docs/grok-bot-integration.md`](https://github.com/ZhuLinsen/daily_stock_analysis/blob/main/docs/grok-bot-integration.md)。
