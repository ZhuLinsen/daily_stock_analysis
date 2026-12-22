# 运行诊断与数据可靠性 1.0（Phase 2）

本文档记录 #1391 Phase 2 的后端落地范围：基于 Phase 1 的 `trace_id` 与 provider run 记录，生成用户可读的运行诊断摘要，并提供可复制的脱敏排障文本。

## 本轮范围

- 新增 `RunDiagnosticSummary` 聚合逻辑，输出总体状态：
  - `normal` / 正常
  - `degraded` / 部分降级
  - `failed` / 失败
  - `unknown` / 未知
- 摘要覆盖以下关键链路：
  - 实时行情
  - 日线数据
  - 新闻搜索
  - LLM
  - 通知
  - 历史保存
- `AnalysisService` 同步/异步任务结果追加可选 `diagnostic_summary`。
- 新增历史报告诊断 API：

```http
GET /api/v1/history/{record_id}/diagnostics
```

`record_id` 支持历史记录主键 ID 或 `query_id`，返回诊断摘要与 `copy_text`。

## 复制排障信息

`copy_text` 是面向 issue/排障的纯文本，包含：

- `trace_id`
- `query_id`
- `stock_code`
- `trigger_source`
- 总体 `data_status`
- 实时行情、日线、新闻、LLM、通知、历史保存的简短状态
- 首要原因

生成前会复用运行诊断脱敏规则，避免输出 token、API key、Authorization、Cookie、webhook URL、邮箱密码、代理凭据等敏感信息。

## 兼容性边界

- 本轮不新增配置项，不改变数据源优先级，不改变 fallback 策略。
- 本轮不改变任何 LLM/provider/Base URL/配置迁移语义，仅新增历史快照中的诊断字段与查询接口。
- API 只追加可选字段和新增只读接口；旧客户端可忽略。
- 旧报告没有 `context_snapshot.diagnostics` 时返回 `unknown`，不报错。
- 通知诊断在当前任务上下文中记录；历史报告如果保存时尚无通知证据，会在摘要中显示通知结果未知。显式 `notify=false` 的同步/异步/批量分析会记录通知 `skipped`（`attempts=0`），使其余链路正常的运行保持 `normal` 且不计「缺记录」。
- 诊断摘要生成失败不得影响报告读取或分析主流程。

### 结构化检测告警澄清

- 自动化检测命中的“模型/provider/base URL 兼容风险”来源是：`src/agent/factory.py` 新增了 `agent_max_steps` 与 `agent_orchestrator_timeout_s` 的 **数字安全兜底**（`_coerce_config_int`），因此扫描可能将其误识别为配置敏感路径；该命中属于测试与路由保护触发，不是运行时配置或兼容语义变更。
- 当数值配置存在非法值时，系统会记录 `warning` 到 `src.agent.factory` 日志（示例：`[AgentFactory] Invalid value for agent_max_steps...`），并回退到默认值；日志用于定位“参数未生效”类问题，与模型/provider/base URL 兼容性独立。
- 本轮确认无静默迁移/清空/改写：
  - `src/core/pipeline.py` 与 `src/services/analysis_service.py` 仅新增诊断记录，不修改 `Config` 中任何 `litellm_model`、`agent_litellm_model`、`openai_base_url` 或 channel `LLM_*` 字段。
  - `src/agent/factory.py` 的 `_coerce_config_int` 只在构建执行参数时计算 `max_steps` 与 `timeout_seconds`，并且不写回到 `config` 对象；`litellm_model`、`agent_litellm_model`、`openai_base_url` 原值在构造链路中完整透传。
  - 本轮不触发 `Config` 的运行时清理、持久化回写或迁移流程，因此不存在写回导致运行时配置被重写的风险。
- 回归验证：`tests/test_agent_pipeline.py::TestAgentConfig::test_build_agent_executor_does_not_mutate_llm_route_config` 与 `tests/test_agent_pipeline.py::TestAgentConfig::test_build_agent_executor_multi_arch_does_not_mutate_llm_route_config` 明确断言上述字段在 `build_agent_executor` 后保持原值。
- 回退路径：如需恢复到旧行为，移除本轮相关提交；或将 `diag_*` 字段从 `context_snapshot`/`RunDiagnosticSummary` 的反序列化链路中移除。主链路与模型/provider 配置无需额外迁移或修复。

## 新闻搜索取数与诊断口径（#2894）

- 新闻计数统一从 `context_snapshot.news_result_count` 读取；旧记录快照缺失该字段时，回退 `raw_result` 并通过 `persisted_news_result_state` 恢复，保留显式的 `0`。Agent 分析快照同步写入 `news_result_count`、`news_search_state`（`retrieved` / `empty` / `failed` / `timeout` / `skipped` / `not_configured`）与 `news_evidence_present`。
- 新闻组件按执行证据区分：未配置、跳过、检索失败、零命中、未获取到可用新闻，以及已检索但未进入分析输入。仅有 `0` 且缺少工具调用记录时显示「未获取到可用新闻」，不推断已搜索或已失败；快照、原始结果和执行记录均无证据时才显示「未知」。Agent 多维检索任一维度成功且零命中按「零命中」处理（guardrail 限制标签同为 `news: empty`），仅全部维度失败才标记「检索失败」（`news: fetch_failed` / `news: timeout`）。
- 新快照写入 `news_search_provider_phase=analysis_only` 标记分析期 provider 记录；没有阶段标记的旧快照不再把 `news_search` 记录推断为分析期结果（旧 Agent 分析后补查成功/超时显示「无法确认新闻检索结果：旧记录缺少分析期检索证据」）。旧记录的 `NoUsableNews` 即使带具体错误文本（如「请求超时」「配额已用尽」）也无法区分分析期失败与补查，统一显示无法确认；仅旧记录中显式 `ProviderError` 且带具体错误信息时按检索失败展示。
- 正常跳过抓取不再计为缺记录：日线无 provider 记录但 `daily_bars` 输入块为 `available` 时按 `skipped`（本地已有数据，未发起外部抓取）展示且 `analysis_input_used=true`；`context_snapshot.realtime_quote_disabled=true` 且无行情 provider 记录时按 `skipped`（实时行情已禁用，未发起抓取）展示且 `analysis_input_used=false`。缺少明确跳过依据时仍按未知处理。
- 会话校验剔除数值后的美股实时行情元数据（`is_stale_for_session` / `is_unverified_for_session` 且无 `price`/`change_pct`）在输入块标为 `missing`（warning `realtime_quote_ineligible_for_session`）；诊断 details 输出 `analysis_input_used=false` / `analysis_input_status=missing`，Web 使用列显示「未进入分析」而非「已进入分析/使用过期数据」，抓取列仍展示 provider run 结果。
- 是否用于本次分析以 `news_evidence_present` 等真实新闻证据为准（details 暴露 `analysis_input_used` / `analysis_input_source`）：Agent 运行期工具返回的新闻（`agent_tool_results`）即使分析前的输入数据块未预注入，也视为已进入模型输入；Legacy 零命中时的占位文本不再判为已使用。缺少 `news_evidence_present` 的旧 Legacy 载荷若输入块为 available 且内容不是纯占位文本（如本地资讯/社交情绪），按已进入分析处理。单股检索的供应商失败记录使用 `ProviderError`，与成功后过滤为空的 `NoUsableNews` 区分。
- Agent 分析结束后的新闻持久化补查不写入分析期 provider 诊断，避免补查成功/超时污染本次分析的新闻状态。
- 总体状态不再在存在未知组件时返回 `normal`：有失败或降级时为 `degraded`，仅缺少记录时为 `unknown`；正常默认原因改为「核心链路未发现异常」，避免与状态标签重复。

## 验证建议

```bash
python -m pytest tests/test_run_diagnostics_p2.py tests/test_run_diagnostics_p1.py
python -m py_compile src/services/run_diagnostics.py src/services/history_service.py api/v1/endpoints/history.py api/v1/schemas/history.py
```
