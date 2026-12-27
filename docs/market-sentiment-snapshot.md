# A 股收盘情绪快照

手动触发后，服务计算最近一个已收盘交易日的情绪指标并保存至现有 SQLite。定时任务、Web 页面属于后续阶段。

## 使用方法

运行 `python main.py --serve-only --host 127.0.0.1 --port 8000`。接口继承现有 API 的管理员认证设置。

| 接口 | 行为 |
| --- | --- |
| `POST /api/v1/market-sentiment/snapshots` | 返回 HTTP 202、`task_id`、`trace_id` 和按北京时间解析的目标交易日。一期接受最近一个已收盘交易日 |
| `GET /api/v1/market-sentiment/tasks/{task_id}` | 查询后台任务状态、进度和消息。落库成功会返回 `completed` 和情绪快照摘要 |
| `GET /api/v1/market-sentiment/snapshots` | 查看已保存的快照，可传 `end_date` 和 `limit` |
| `GET /api/v1/market-sentiment/snapshots/{trade_date}` | 查看单日指标及来源 |
| `GET /api/v1/market-sentiment/trend?end_date=2026-11-13&limit=30` | 查询目标日之前的 10、30 或 60 个实际交易日 |
| `POST /api/v1/market-sentiment/narratives` | （opt-in，默认关闭）为已有快照生成 LLM 叙述字段，返回 HTTP 202 和任务 ID |

相同交易日重复生成会返回 `unchanged` 并保留现有快照。单个服务进程同时执行一个情绪任务。并发提交返回 HTTP 409。任务失败时查询状态返回 `failed`。日期晚于已收盘交易日时，生成和历史查询均返回 HTTP 422。交易日历不可用时返回 HTTP 503。

接口在项目的 OpenAPI 中声明响应模型，并使用统一的 `error` 和 `message` 错误字段。例如并发时返回 `market_sentiment_in_progress`，日历不可用时返回 `trade_calendar_unavailable`。通用分析任务列表可按同一个 `task_id` 查到任务状态，情绪指标从快照接口读取。

## 指标与来源

- 涨停与跌停家数取供应商已核实的收盘涨跌停池。涨停、炸板、跌停和昨日涨停数据目前由 [东方财富涨停板行情](https://quote.eastmoney.com/ztb/detail) 提供。请求核对交易日期、记录总数和股票代码唯一性。经核实的空池可计为零。接口失效或缺失时保留 `null`，不会将现货价格推算的涨跌停数写入股票池指标。
- 炸板率为炸板家数除以曾触及涨停家数。前提为当天涨停池和炸板池均有效且互不重叠。分母为零时比例为空。
- 上一交易日的候选股票与按上一交易日请求的实际涨停池逐只核对代码和板数，再检查目标日报送的板数可连续衔接。晋级分子来自相应昨日候选中今天继续封板的股票。东方财富的历史涨停池响应有时会在 `qdate` 回显目标日。这样的非空响应仅用于和日期已核实的昨日候选逐只对账，响应日期保留在 `provider_trace`。
- 涨跌平家数、上涨占比和成交额复用上游 `DataFetcherManager.get_market_stats()` 的多源回退。目标日当天收盘后请求新行情，跳过 Efinance 进程内的共享实时缓存。来源记录包含实际适配器、服务器发起请求的时间 `requested_at` 和取得统计值的时间 `collected_at`。腾讯以供应商报价时间核验收盘数据，交易中的股票和有成交的停牌股票需采用目标日 15:00 或之后的报价。明确停牌且无成交、或明确退市的当日记录可计入覆盖率。其他上游聚合仍以适配器的覆盖范围为准。较早交易日只使用有日期的池数据。
- 升级前保存的快照如果缺少市场统计的采集时间，读取时将该组指标置空并标为 `freshness_unverified`，快照显示为 `partial`。已验证的股票池指标仍可查询，SQLite 行保留原始记录。

可用组独立返回。部分指标无法验证时，快照可保存为 `partial`。目标日涨停池和市场涨跌统计均没有可用数据时，生成任务失败。趋势结果包含完整交易日窗口、缺失日期及不同指标版本的日期。市场涨跌统计可能来自不同适配器，跨来源比较时应检查 `provider_trace.market_stats`。腾讯备用源还会记录本地股票名单的实际覆盖量、预期量、行情日期及 `closing_quotes_verified`，覆盖不完整的快照标记为 `partial`。

## LLM 叙述层（opt-in，默认关闭）

按 issue #1939 的边界，LLM 只解释规则指标、绝不修改数值。该能力通过 `MARKET_SENTIMENT_NARRATIVE_ENABLED=true` 显式开启（默认 `false`，不配置时零额外 LLM 调用；读取路径仅新增可空 `narrative` 字段，属加性变更——快照列表与趋势的每个条目会多一个 `narrative: null`，详情多一次侧表点查，其余行为不变），是 backend-only 键，不出现在 Web 设置页。开启本身也不会自动调用 LLM，仅手动触发叙述生成时产生一次调用的 token 消耗。

- 叙述字段 `analysis`（综合解读）、`next_day_watch`（次日观察）、`risk_notes`（风险提示）存独立侧表 `market_sentiment_narratives`，与规则快照表物理隔离；任何代码路径都不会写 `market_sentiment_snapshots` 的规则指标。
- `POST /api/v1/market-sentiment/narratives` 手动触发、单日（默认最近一个已收盘交易日，可用 `trade_date` 指定任一已有快照的交易日），复用 202 + 任务 ID 模式（任务类型 `market_sentiment_narrative`）。目标日没有快照时同步返回 HTTP 404，需先生成规则快照。快照与叙述两类情绪任务在单个服务进程内互斥（与快照任务共用一把锁），并发提交返回 HTTP 409。
- LLM 输入只读已落库的规则指标快照，并经与 API 相同的读取归一化（升级前旧快照的市场宽度同样按 `partial`/`null`/`freshness_unverified` 口径进入 prompt）；`null` 指标视为数据缺失并要求叙述明确说明。输出按严格 JSON 解析（多围栏时倒序取首个含有效叙述键的候选），只接受单个 JSON 对象：候选整体为数组根节点或顶层非对象、对象位于数组容器内，或对象之后还出现第二个 JSON 对象或数组（无论是否隔着说明文字），均视为无有效 JSON，任务失败且不覆盖既有叙述；回退截取以首个 `{` 为起点，且要求它之前不出现数组开括号 `[`（含说明文字里的）、之后不出现数组闭括号 `]`、自身不落在 ASCII 双引号（JSON 字符串字面量）内；说明文字里的花括号、方括号或未配对的 ASCII 双引号都可能导致保守拒绝。逐字段降级：合法字段保留、缺失字段保持 `null`、未配对代理码点会被剔除，全部无效则任务失败；模型输出中夹带的指标类键会被丢弃，绝不落库。
- 叙述载荷记录生成所用快照的 `definition_version` 与模型标识作为溯源（快照一经写入即不可变，当前不存在旧叙述配新指标的窗口；该记录为后续阶段保持口径可核验）。`risk_notes` 按提示词约定以「AI生成，仅供参考，不构成投资建议」收尾。
- 叙述生成失败（LLM 报错、无有效 JSON、模型不可用、功能未开启）时任务返回 `failed` 和清晰错误；失败不覆盖既有叙述——已存的叙述行原样保留，无叙述时字段为 `null`——规则快照不受影响。重复生成覆盖叙述字段（幂等，任务结果 `action` 为 `overwritten`），仍不动规则指标。侧表行意外损坏时读路径降级为 `null` 并记日志，不影响详情接口。
- 详情接口 `GET /snapshots/{trade_date}` 的响应含可空 `narrative` 对象（`analysis` / `next_day_watch` / `risk_notes` / `generated_at` / `model`），无叙述时为 `null`，不占位假串。叙述跟随 `REPORT_LANGUAGE` 输出语言。

## 验证与回滚

```bash
python -m pytest -q tests/test_market_sentiment.py tests/test_market_sentiment_narrative.py
```

测试用合成数据验证源失败与回退、真实后台任务状态、SQLite 落库和按交易日查询；叙述层测试守护"生成前后规则快照 payload 逐字节不变"、LLM 失败降级与幂等覆盖。回滚代码可保留新增的 `market_sentiment_snapshots` 与 `market_sentiment_narratives` 表。
