# 环境变量完整参考（Full Environment Reference）

> **快速上手请优先使用根目录的 [.env.example](../.env.example)**（仅保留 5 步最小必需配置，约 94 行）。
> 本文件汇总全部进阶配置、所有 LLM 渠道示例、多通知渠道、数据源与运维参数；未配置的项均会使用代码内置的合理默认值。
> **向后兼容说明**：老用户的 .env、GitHub Actions Secrets 和 Docker 配置无需改动即可继续运行；GitHub Actions 可用 `DSA_ENV_FILE` Secret 保存多行配置（单次运行工作流会强制 `SCHEDULE_ENABLED=false` 与 `RUN_IMMEDIATELY=true`，防止本地定时配置挂起或静默跳过；`LITELLM_CONFIG_YAML` 仅写入 runner 临时文件，不进入上传产物）。非空单项设置优先，自选股还会优先使用 runner 已注入的 `STOCK_LIST`。最后才应用工作流默认值。含密钥时请勿使用 Variables。

`main.py` 与 `webui.py` 均以进程显式端口优先于 `.env` 文件；同层级同时设置两个端口时，Docker Compose、健康检查、`main.py`、`server.py` 与 `webui.py` 一致以旧版 `API_PORT` 为准（缺省 `8000`），且 Compose `server` 健康检查也会跟随 `command` 覆盖的 `--port`。直接启动 `server.py` 仅使用进程中的 `WEBUI_HOST` 和 `WEBUI_PORT` 或旧版 `API_HOST` 和 `API_PORT`，缺省仍为全网卡监听；`webui.py` 默认仅监听本机；桌面端保留监听地址设置。

```dotenv
# ===================================
# A股自选股智能分析系统 - 环境变量配置模板
# 复制此文件为 .env 并填入真实配置
# ===================================

# 自选股列表（逗号分隔，支持沪深两市代码）
# 沪市：600xxx, 601xxx, 603xxx
# 深市：000xxx, 002xxx, 300xxx
STOCK_LIST=600519,300750,002594

# Futu OpenD（行情源 + 持仓导入）
# 配置后 Futu 同时可作为港股、沪深 A 股、美股的实时行情与日 K 数据源；
# --portfolio futu 只读取 ACTIVE REAL NORMAL / MASTER 账户中的沪深 A 股、港股、美股 LONG 正股持仓。
# futu-api 10.8 仅支持 IPv4；Docker 连接宿主机 OpenD 时请勿使用容器内的 127.0.0.1，详见 docs/full-guide.md。
# FUTU_OPEND_HOST=127.0.0.1
# FUTU_OPEND_PORT=11111
# FUTU_PRIORITY=2                   # 美股日 K 与美股实时共用该数值优先级；调大(如 99)可让 Futu 退到末位
# FUTU_HK_REALTIME_SOURCE_PRIORITY=futu,longbridge,akshare,yfinance
# 注意：A 股实时行情由 REALTIME_SOURCE_PRIORITY 的字符串顺序控制，
# 需要 Futu 参与时必须把 futu 显式写进该列表（如 REALTIME_SOURCE_PRIORITY=futu,efinance,akshare_em）。
# FUTU_SECURITY_FIRM=NONE          # 可选；默认由 OpenD 自动识别，也可显式指定券商
# FUTU_ACC_ID=                    # 可选；正整数，指定后只读取该真实账户

# IBKR Flex Web Service（持仓导入）
# --portfolio ibkr 从 Flex Query 的 Open Positions 分区读取美股 / 港股 / 日股 LONG 正股持仓（只读报表，无法交易）。
# IBKR_FLEX_TOKEN=                 # Flex Web Service token，按密钥处理，不要提交到仓库
# IBKR_FLEX_QUERY_ID=              # Activity Flex Query 的数字 ID（需勾选 Open Positions 分区）
# IBKR_FLEX_STATEMENT_QUERY_ID=    # 账本同步用的完整报表查询 ID（含 Trades / CashTransactions 等），未设置时回退到 IBKR_FLEX_QUERY_ID

# 数据源配置
# Tushare Pro Token（可选，从 https://tushare.pro/weborder/#/login?reg=834638 获取）
TUSHARE_TOKEN=
# Tushare Pro 自定义接入地址（可选，默认 http://api.tushare.pro）
# 适用场景：网络无法直达官方接口时指向自建网关或第三方兼容镜像
# 注意：使用非官方接入地址时，Token 与全部请求内容会经过该第三方服务器，请自行评估数据安全风险
# 必须以 http:// 或 https:// 开头；留空则保持官方默认地址不变
# TUSHARE_HTTP_URL=http://api.tushare.pro
# TickPlus API Key（可选；A 股/ETF 首选日 K 和实时行情，失败自动回退）
# 注册：http://www.tickplus.org/register?reg=5433cf922395
# TICKPLUS_API_KEY=
# TICKPLUS_PRIORITY=0

# TickFlow API Key（可选；用于 A 股日 K、实时行情、股票列表/名称与大盘复盘增强，权限不足自动回退）
# TICKFLOW_API_KEY=
# TICKFLOW_KLINE_ADJUST=none          # none/forward/backward/forward_additive/backward_additive
# TICKFLOW_BATCH_DAILY_ENABLED=true   # 有权限时通过 TickFlow 批量预取日 K
# TICKFLOW_BATCH_SIZE=100             # TickFlow 单次批量请求的最大标的数
# HiThink Finance（可选；普通 A 股股票不复权历史日 K，固定优先级 100，默认排在腾讯之后。其他源优先级大于 100 时排到它前面。指数、ETF、港股、美股仍走原路由，不覆盖已有其他来源日线，无其他开关）
# HITHINK_FINANCE_API_KEY=
# 妙想（东方财富 MX_API）API Key —— 严格 opt-in 的第三方能力：需用户自备 Key（妙想 Skills 页面获取），
# 当前限时免费/会员配额策略可能调整，不承诺长期免费；未配置时系统行为完全不变。
# 配置后：在东财公开接口被限流时兜底获取筹码分布与个股资金流。
# MX_APIKEY=
# MX_PRIORITY=6                       # 妙想数据源优先级，默认 6（位于内置数据源之后）

# 选股（参考 AlphaSift 实现，默认关闭；通常由 Web“基础设置”中的选股开关维护）
SCREENING_ENABLED=false
# 全市场快照源优先级；未配置时 DSA 会按是否配置 TUSHARE_TOKEN 自动注入：
# - 有 TUSHARE_TOKEN：tushare,sina,efinance,akshare_em,em_datacenter
# - 无 TUSHARE_TOKEN：sina,efinance,akshare_em,em_datacenter
# SNAPSHOT_SOURCE_PRIORITY=tushare,sina,efinance,akshare_em,em_datacenter
# （若希望保持与运行时自动注入一致，建议仅留空，不在该文件中固定值）
# 选股第三方数据源调用超时护栏。
# - SCREENING_SOURCE_CALL_TIMEOUT_SEC 为全局兜底；设为 0/off/disabled 可关闭 caller-side timeout。
# - Hotspot/SNAPSHOT/Daily 专项值优先于全局值；默认分别为 8s / 60s / 20s。
# - 热点默认 provider 会把正数值作为单次板块/成分股/详情 fallback 调用预算，并将剩余时间传入可终止的
#   AkShare 子进程和 HTTP socket；0/off 只关闭整次调用预算，单源硬超时仍保留。
# SCREENING_SOURCE_CALL_TIMEOUT_SEC=
# SCREENING_HOTSPOT_CALL_TIMEOUT_SEC=8
# 用户主动搜索热点消息时的端到端等待上限，覆盖缓存 owner 等待和 provider 执行。
# 该路径必须有可终止子进程硬截止，0/off 会回退到安全默认值 12 秒。
# SCREENING_HOTSPOT_SEARCH_TIMEOUT_SEC=12
# SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC=60
# SCREENING_DAILY_CALL_TIMEOUT_SEC=20
# 选股的东财直连请求限速与随机抖动。
# SCREENING_EASTMONEY_MIN_INTERVAL_SEC=1.0
# SCREENING_EASTMONEY_JITTER_SEC=0.3
# 选股支持 last-good 快照、日线历史和行业/概念 provider 缓存，默认目录为 data/screening。
# 如需自定义，可覆盖以下路径；留空不会改写既有 DSA 配置。
# 美股默认按 11 个行业扫描，无可用行业快照时回退到 49 只量价样本。设置 SCREENING_US_TICKERS 后只对指定代码执行量价策略（如 AAPL,MSFT,NVDA,BRK.B）。
# 美股缓存与 A 股隔离存储（默认相邻文件 data/screening/snapshot.last_good.us.json）。
# SCREENING_US_TICKERS=
# SCREENING_DATA_DIR=data/screening
# SCREENING_FALLBACK_SNAPSHOT_PATH=data/screening/snapshot.last_good.json
# 5 分钟内重复选股默认复用最近一次成功的全市场快照；设为 0 可关闭。
# SCREENING_SNAPSHOT_CACHE_TTL_SEC=300
# SCREENING_DAILY_HISTORY_CACHE_DIR=data/screening/daily_history
# 日线缓存默认 TTL 24 小时，且须覆盖最新已收盘交易日；收盘前缓存跨收盘时会刷新。
# 日历不可用时保持 TTL 判断；刷新失败时旧日线会进入质量评分与风险惩罚。
# SCREENING_INDUSTRY_PROVIDER_CACHE_DIR=data/screening/industry_provider_cache
# 选股的行业/概念 provider 默认关闭；开启 akshare 后可为 theme_heat、行业热度和 LLM 上下文提供更多板块信息。
# INDUSTRY_PROVIDER=none
# INDUSTRY_PROVIDER_MAX_BOARDS=80
# 单次 LLM 请求超时秒数；选股会复用该配置，超时后降级返回非 LLM 排序结果。
# LLM_TIMEOUT_SEC=60
# 选股 LLM 重排请求输出上限，默认 2048。
# 候选池超过 3 只时只要求排序必需字段（code/llm_score/confidence/sector/theme/reason/
# risk/catalysts/risk_flags）。实测（deepseek/deepseek-flash，默认 60s 超时）：6 只与 12 只
# 候选在 2048 下正常返回（约 7s / 10s，覆盖率 1.0）；30 只候选在 4096 下仍截断失败。
# 仅当确认响应因输出截断失败（如 finish_reason=length），且端点仍有上下文/输出余量时，
# 才需要按模型调整该值；推理型模型会先消耗思考 token，调高预算也会拉长单次耗时。
# LLM_MAX_TOKENS=2048

# Finnhub（可选，美股数据源，免费 tier 60 calls/min）
# 获取: https://finnhub.io/register
# FINNHUB_API_KEY=

# AlphaVantage（可选，美股数据源，免费 tier 25 calls/day）
# 获取: https://www.alphavantage.co/support/#api-key
# ALPHAVANTAGE_API_KEY=

# Longbridge OpenAPI（可选，美股/港股量比、换手率、PE 等字段兜底）
# 从 https://open.longbridge.com/ 获取
# OAuth 2.0（推荐）：先运行 scripts/generate_longbridge_oauth_token.py 生成本机 SDK token 缓存
# client_id 优先取 LONGBRIDGE_OAUTH_CLIENT_ID；留空且没有 Legacy Access Token 时兼容使用 LONGBRIDGE_APP_KEY
# GitHub Actions / Docker 可把 token 缓存文件 base64 后填入 LONGBRIDGE_OAUTH_TOKEN_CACHE_B64
# LONGBRIDGE_OAUTH_CLIENT_ID=
# LONGBRIDGE_OAUTH_TOKEN_CACHE_B64=
# Legacy API Key（兼容旧账号；Access Token 不是 OAuth access token）
# LONGBRIDGE_APP_KEY=
# LONGBRIDGE_APP_SECRET=
# LONGBRIDGE_ACCESS_TOKEN=
# static_info 进程内缓存秒数，默认 86400；0=每次请求拉取
# LONGBRIDGE_STATIC_INFO_TTL_SECONDS=86400
# 连接关闭类异常后的冷却秒数，默认 15；冷却期内会临时跳过 Longbridge，避免请求级频繁重连
# LONGBRIDGE_CONNECTION_COOLDOWN_SECONDS=15
# Longbridge SDK 语言与 REPORT_LANGUAGE（zh/en）一致；SDK 日志写入 LOG_DIR/longbridge_sdk.log
# 接入点（与 REPORT_LANGUAGE 无关；留空则用下列默认值）：
# LONGBRIDGE_HTTP_URL=https://openapi.longbridge.com
# LONGBRIDGE_QUOTE_WS_URL=wss://openapi-quote.longbridge.com/v2
# LONGBRIDGE_TRADE_WS_URL=wss://openapi-trade.longbridge.com/v2
# LONGBRIDGE_REGION=hk
# 覆盖接入点；SDK 内部用 LONGPORT_REGION（不带 BRIDGE）自动选择，
# 代码会自动同步 LONGBRIDGE_REGION → LONGPORT_REGION。
# hk → *.longbridge.com  |  cn → *.longbridge.cn
# 其余见：https://open.longbridge.com/zh-CN/docs/getting-started#环境变量
# 夜盘行情 true/false，默认 false
# LONGBRIDGE_ENABLE_OVERNIGHT=false
# K 线推送 realtime 或 confirmed，默认 realtime
# LONGBRIDGE_PUSH_CANDLESTICK_MODE=realtime
# 连接时是否打印行情包（与 README / full-guide 一致：未设置时应用侧默认为关闭，等同 false）
# 设为 1 / true / yes 开启 SDK 详细行情包日志（调试长桥连接时使用）
# LONGBRIDGE_PRINT_QUOTE_PACKAGES=false

# 股票自动补全索引远程更新（默认开启；GitHub 不可访问时自动降级到本地内置索引）
STOCK_INDEX_REMOTE_UPDATE_ENABLED=true

# ===================================
# AI 模型配置
# ===================================
# 完整说明：docs/LLM_CONFIG_GUIDE.md
#
# 【3 行极速上手】（任选其一，无需任何复杂配置；也可在 Web 设置页「AI 模型」可视化配置）
#   1) 任意第三方中转站 / One-API / New-API / 代理（3 行即可，模型名直接填原始 ID，无需加 openai/ 前缀）：
#      OPENAI_BASE_URL=https://your-relay.example.com/v1
#      OPENAI_API_KEY=sk-your-key
#      OPENAI_MODEL=claude-sonnet-4-6
#   2) 单一官方服务商（1 行即可）：
#      DEEPSEEK_API_KEY=sk-xxx        # 或 GEMINI_API_KEY= / ANTHROPIC_API_KEY= / OPENAI_API_KEY= / MODELFLARE_KEY=
#   3) GitHub Actions 自定义中转站渠道（内置 LLM_CUSTOM_* 槽位，直接可用）：
#      LLM_CHANNELS=custom
#      LLM_CUSTOM_BASE_URL=https://your-relay.example.com/v1
#      LLM_CUSTOM_API_KEY=sk-your-key
#      LLM_CUSTOM_MODELS=claude-sonnet-4-6,Qwen/Qwen3-235B
#
# 【进阶】需要多模型 / 多平台 fallback → 配置下方「多渠道」或在 Web 设置页可视化管理。
# 每个渠道可通过 LLM_<CHANNEL>_API_SURFACE 显式选择 chat_completions（默认）或 responses。
# responses 要求 PROTOCOL=openai，官方端点不能混用 anthropic/、gemini/、xai/ 等 LiteLLM 直连前缀；
# 任意自定义 Base URL 的 OpenAI 兼容中转站均自动支持原始带斜杠模型 ID（如 Qwen/Qwen3-235B、anthropic/claude-sonnet-4-6），
# 同时 100% 兼容已保存的 openai/<model> 写法。
# 同一个规范化模型别名不能同时出现在 chat_completions 和 responses 渠道；需要两种 Surface 时请使用不同别名。
# 同一渠道中的模型必须使用同一种 API Surface；不要依赖失败后自动切换 endpoint。
# 若 Anspire `/models` 与连接测试确认目标模型走 Responses（例如当前观测到的 GPT-5.6 sol/terra/luna），使用渠道模式并设置 LLM_ANSPIRE_API_SURFACE=responses。
# ===================================

# 生成后端：默认 litellm（内置原生 HTTPX+SSE 传输，零 LiteLLM/OpenAI SDK 依赖）；
# codex_cli / claude_code_cli / opencode_cli 为显式 opt-in 的本地 CLI backend（experimental/limited）。
# 既有 .env 中的 LITELLM_MODEL / LITELLM_CONFIG / LLM_CHANNELS / 各厂商 Key 均自动向前兼容。
GENERATION_BACKEND=litellm
# OPENCODE_CLI_MODEL=provider/model
# 后端级 fallback；本地 .env 空值禁用 backend-level fallback，litellm -> litellm 会被解析为 no-op。
# 默认 GitHub Actions workflow 未配置该变量时会显式使用 litellm；Actions 中要禁用 fallback 时可设为 primary backend 实现 self no-op。
GENERATION_FALLBACK_BACKEND=litellm
# 本地 CLI backend 执行上限；timeout 最大 3600，输出最大 33554432 bytes，并发最大分别为 16 / 4。
GENERATION_BACKEND_TIMEOUT_SECONDS=300
GENERATION_BACKEND_MAX_OUTPUT_BYTES=1048576
GENERATION_BACKEND_MAX_CONCURRENCY=1
LOCAL_CLI_BACKEND_MAX_CONCURRENCY=1
# 问股 Chat 运行方式；auto（推荐）和 litellm 保持默认 LiteLLM。旧 codex_app_server 已移除，须主动改为合法值；独立 codex_cli 普通报告不受影响。
AGENT_BACKEND=auto
# 旧的 Agent 模型路由兼容项；普通用户请在 Web 设置页使用 AGENT_BACKEND。
AGENT_GENERATION_BACKEND=auto

# --- API Key（填一个即可）---

# Gemini（https://aistudio.google.com）
GEMINI_API_KEY=
# 多 Key 负载均衡：GEMINI_API_KEYS=key1,key2,key3

# DeepSeek（https://platform.deepseek.com）
# 默认：仅填 DEEPSEEK_API_KEY 时使用 deepseek-flash（旧别名 deepseek-v4-flash 仅临时兼容）
# DEEPSEEK_API_KEY=

# Anthropic Claude（https://console.anthropic.com）
# ANTHROPIC_API_KEY=

# OpenAI / 兼容 API
# OPENAI_API_KEY=
# OPENAI_BASE_URL=                     # 第三方 API 地址（中转站/代理），留空用官方

# AIHubmix（https://inferera.com/?aff=CfMq，自动适配 https://aihubmix.com/v1）
# AIHUBMIX_KEY=

# 原生云厂商直连（API Key/手动令牌无需额外依赖；自动云身份认证需可选 SDK）
# Azure OpenAI / Foundry:
# AZURE_API_BASE=https://your-resource.openai.azure.com
# AZURE_API_KEY=your-azure-key
# AZURE_AD_TOKEN=                        # 可选：手动 Entra Bearer 令牌
# AZURE_USE_DEFAULT_CREDENTIAL=false     # 可选：设为 true 并安装 azure-identity 自动取令牌
# AZURE_API_VERSION=2024-10-21
# LITELLM_MODEL=azure/your-deployment-name
# Cohere:
# COHERE_API_KEY=your-cohere-key
# LITELLM_MODEL=cohere/command-a-03-2025
# Vertex AI（Express API Key 或 GCP ADC）:
# VERTEXAI_API_KEY=your-vertex-express-key   # 或配置 GOOGLE_APPLICATION_CREDENTIALS + VERTEXAI_PROJECT + VERTEXAI_LOCATION
# LITELLM_MODEL=vertex_ai/gemini-2.5-pro
# Amazon Bedrock Chat Completions（API 密钥，按可用区域选择模型）：
# AWS_REGION=us-west-2
# AWS_BEARER_TOKEN_BEDROCK=your-bedrock-api-key
# IAM SigV4 或流式 InvokeModel、Converse 需先安装 pip install "botocore>=1.39"。
# 使用 AWS 凭据链时启用 IAM SigV4，不填上面的 API 密钥：
# BEDROCK_USE_AWS_CREDENTIALS=true
# 可选：为运行 DSA 的进程指定凭据配置文件。使用 SSO 时请先在终端登录。
# AWS_PROFILE=my-profile
# IAM 请直接设置 LITELLM_MODEL。已启用的 Bedrock 渠道必须单独配置渠道密钥。
# LITELLM_MODEL=bedrock/openai.gpt-oss-20b-1:0
# Mantle 可改用 LITELLM_MODEL=bedrock_mantle/openai.gpt-oss-20b
# GPT-OSS 的 Responses 仅支持 Mantle，例如 bedrock_mantle/responses/openai.gpt-oss-20b。
# 测试未保存的 Bedrock 渠道时，必须填写区域地址和渠道密钥。
# 直连区域端点的 openai 渠道可设置 LLM_<CHANNEL>_API_SURFACE=responses，模型名可省略 responses/。
# 使用第三方 OpenAI 兼容网关时，LLM_<CHANNEL>_MODELS 中保留网关返回的 bedrock/ 或 bedrock_mantle/ 前缀。
# 接口前缀可选 chat/、responses/、messages/，Runtime 还支持 converse/、invoke/。
# LITELLM_MODEL=bedrock/converse/us.amazon.nova-lite-v1:0
# SageMaker 请通过下方 LLM_CHANNELS=custom 接入 OpenAI 兼容网关。

# Ollama 本地模型（无需 API Key，推荐）
# OLLAMA_API_BASE=http://localhost:11434
# LITELLM_MODEL=ollama/qwen3:8b
#
# 或使用渠道模式：
# LLM_CHANNELS=ollama
# LLM_OLLAMA_BASE_URL=http://localhost:11434
# LLM_OLLAMA_MODELS=qwen3:8b

# 采样温度（0.0-2.0，默认 0.7；0 确定性最高，2 随机性最高）
# 运行时自动适配 kimi-k2.6（thinking=1.0 / non-thinking=0.6）与 GPT-5/6/o 系列、Claude 5+（省略 temperature，包括 YAML 部署默认 temperature），
# 遇上游明确的参数不支持/弃用错误会在当前请求内自动修正重试一次（不改写 .env 中的 LLM_TEMPERATURE）。
# LLM_TEMPERATURE=0.7

# LLM 用量遥测 message HMAC 配置（可选）
# 默认留空时，系统会在数据目录生成 .llm_usage_hmac_secret，本地部署内可稳定比较。
# 只有需要跨部署比较 usage message HMAC 时才显式配置同一个随机密钥；轮换时同步更新版本标签。
# 显式配置时请使用高熵随机值（例如 openssl rand -hex 32），不要把真实密钥提交到版本控制。
# LLM_USAGE_HMAC_SECRET=
# LLM_USAGE_HMAC_KEY_VERSION=local-v1

# Provider prompt cache 配置（可选）
# TELEMETRY 只控制 provider cache usage / diagnostics 记录；不控制 provider implicit cache。
# HINTS 控制是否主动发送 prompt_cache_key、cache_control、user_id 等已验证 provider-specific hint；默认关闭。
# DIAGNOSTICS_LEVEL 可选 off/basic/debug；debug 也只输出脱敏诊断，不记录 raw prompt 或 request body。
# LLM_PROMPT_CACHE_TELEMETRY_ENABLED=true
# LLM_PROMPT_CACHE_HINTS_ENABLED=false
# LLM_PROMPT_CACHE_DIAGNOSTICS_LEVEL=off

# --- 多渠道配置（可选，也可在 Web 设置页配置）---
# 每个渠道独立配置 base_url / api_key / models，支持多 Key 轮询与自动 fallback。
#
# 示例：DeepSeek + Gemini 双渠道
# LLM_CHANNELS=deepseek,gemini
# LLM_DEEPSEEK_API_KEY=sk-xxx
# LLM_DEEPSEEK_BASE_URL=https://api.deepseek.com
# LLM_DEEPSEEK_MODELS=deepseek-flash,deepseek-v4-pro
# LLM_GEMINI_API_KEYS=key1,key2
# LLM_GEMINI_MODELS=gemini-4-hydrogen
#
# 示例：自定义 API 端点（第三方代理 / 聚合平台 / 转发站）
# LLM_CHANNELS=my_proxy
# LLM_MY_PROXY_BASE_URL=https://your-proxy.example.com/v1
# LLM_MY_PROXY_API_KEY=sk-xxx
# LLM_MY_PROXY_MODELS=gpt-6.1-sol,claude-sonnet-4-6
# LLM_MY_PROXY_PROTOCOL=openai
#
# 示例：Ollama 本地模型（无需 API Key）
# LLM_CHANNELS=ollama
# LLM_OLLAMA_BASE_URL=http://localhost:11434
# LLM_OLLAMA_MODELS=qwen3:8b,llama3.2
#
# 示例：Hermes 本地 HTTP generation（Phase 3，仅普通分析/JSON；不支持 Agent tools、Stream、Vision）
# LLM_CHANNELS=hermes
# LLM_HERMES_PROTOCOL=openai
# LLM_HERMES_BASE_URL=http://127.0.0.1:8642/v1
# LLM_HERMES_API_KEY=sk-local-hermes
# LLM_HERMES_MODELS=hermes-agent
# LITELLM_MODEL=openai/hermes-agent
#
# 常用厂商模板（任选其一复制到 .env；完整说明见 docs/llm-providers.md）
#
# Modelflare（OpenAI Compatible）
# 注册: https://modelflare.dev/sign-up?utm_source=github&utm_campaign=daily_stock_analysis
# 单渠道默认模型 gpt-6.1-sol；实际可用性以账号权限、控制台和连接测试为准。
# 只需配置此 Key，无需填写渠道名、地址或模型：
MODELFLARE_KEY=
# 高级覆盖（可选）：
# LLM_CHANNELS=modelflare
# LLM_MODELFLARE_API_KEY=sk-xxx
# 高级可选：LLM_MODELFLARE_MODELS=  # 显式渠道列表优先，多渠道需分别声明模型
# 可选覆盖：LLM_MODELFLARE_BASE_URL=https://modelflare.dev/v1
# 可选协议：LLM_MODELFLARE_PROTOCOL=openai
# 默认协议 openai、接口 chat_completions；单渠道未配置主模型和模型列表时默认 gpt-6.1-sol。
#
# x6.ai（OpenAI Compatible；使用“获取模型”返回的完整路由）
# LLM_CHANNELS=x6ai
# LLM_X6AI_PROTOCOL=openai
# LLM_X6AI_BASE_URL=https://api.x6.ai/v1
# LLM_X6AI_API_KEY=sk-your-own-key
# LLM_X6AI_MODELS=openai/anthropic/claude-haiku-5-5-discount
# 模型仅为示例，以账号模型列表及测试连接结果为准。
#
# OpenAI 官方
# LLM_CHANNELS=openai
# LLM_OPENAI_PROTOCOL=openai
# LLM_OPENAI_BASE_URL=https://api.openai.com/v1
# LLM_OPENAI_API_KEY=sk-xxx
# LLM_OPENAI_MODELS=gpt-6.2-sol,gpt-6.3-astra
# LITELLM_MODEL=openai/gpt-6.2-sol
#
# DeepSeek 官方
# LLM_CHANNELS=deepseek
# LLM_DEEPSEEK_PROTOCOL=deepseek
# LLM_DEEPSEEK_BASE_URL=https://api.deepseek.com
# LLM_DEEPSEEK_API_KEY=sk-xxx
# LLM_DEEPSEEK_MODELS=deepseek-flash,deepseek-v4-pro
# LITELLM_MODEL=deepseek/deepseek-flash
#
# Gemini 官方（官方协议，Base URL 留空）
# LLM_CHANNELS=gemini
# LLM_GEMINI_PROTOCOL=gemini
# LLM_GEMINI_API_KEY=xxx
# LLM_GEMINI_MODELS=gemini-4-hydrogen,gemini-4-neon,gemini-3.5-flash-lite
# LITELLM_MODEL=gemini/gemini-4-hydrogen
#
# Anthropic Claude 官方（官方协议，Base URL 留空）
# LLM_CHANNELS=anthropic
# LLM_ANTHROPIC_PROTOCOL=anthropic
# LLM_ANTHROPIC_API_KEY=sk-ant-xxx
# LLM_ANTHROPIC_MODELS=claude-sonnet-5-5,claude-opus-5-5,claude-haiku-5-5,claude-fable-5-2
# LITELLM_MODEL=anthropic/claude-sonnet-5-5
#
# Kimi / Moonshot（OpenAI Compatible）
# LLM_CHANNELS=moonshot
# LLM_MOONSHOT_PROTOCOL=openai
# LLM_MOONSHOT_BASE_URL=https://api.moonshot.cn/v1
# LLM_MOONSHOT_API_KEY=sk-xxx
# LLM_MOONSHOT_MODELS=kimi-k3.1-pro,kimi-k3
# LITELLM_MODEL=openai/kimi-k3.1-pro
#
# 通义千问 DashScope（OpenAI Compatible）
# LLM_CHANNELS=dashscope
# LLM_DASHSCOPE_PROTOCOL=openai
# LLM_DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
# LLM_DASHSCOPE_API_KEY=sk-xxx
# LLM_DASHSCOPE_MODELS=qwen3.7-plus,qwen4-max,qwen3.7-flash
# LITELLM_MODEL=openai/qwen3.7-plus
#
# 智谱 GLM（OpenAI Compatible）
# LLM_CHANNELS=zhipu
# LLM_ZHIPU_PROTOCOL=openai
# LLM_ZHIPU_BASE_URL=https://open.bigmodel.cn/api/paas/v4
# LLM_ZHIPU_API_KEY=xxx
# LLM_ZHIPU_MODELS=glm-5.4,glm-5.3-flash
# LITELLM_MODEL=openai/glm-5.4
#
# MiniMax（OpenAI Compatible）
# 来源：官方 OpenAI API 兼容文档 https://platform.minimax.io/docs/api-reference/text-chat
# LiteLLM 通过 openai/<model> 路由到兼容 Chat Completions 的 Base URL。
# LLM_CHANNELS=minimax
# LLM_MINIMAX_PROTOCOL=openai
# LLM_MINIMAX_BASE_URL=https://api.minimax.io/v1
# LLM_MINIMAX_API_KEY=xxx
# LLM_MINIMAX_MODELS=MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4
# LITELLM_MODEL=openai/MiniMax-M3.1-Flash
#
# 小米 MiMo（OpenAI Compatible）
# Base URL 与模型名请以 MiMo 官方文档/控制台为准。
# LLM_CHANNELS=mimo
# LLM_MIMO_PROTOCOL=openai
# LLM_MIMO_BASE_URL=
# LLM_MIMO_API_KEY=sk-xxx
# LLM_MIMO_MODELS=mimo-xxx
# LITELLM_MODEL=openai/mimo-xxx
# 注：仓库默认 daily_analysis workflow 未显式透传 LLM_MIMO_*，该示例默认适用于本地 .env、Docker 或自托管脚本；Actions 使用请同步补齐 workflow 映射。
#
# 火山方舟 / 豆包（OpenAI Compatible，按实际开通地域调整 endpoint）
# 来源：火山方舟在线推理 / Responses API 文档 https://www.volcengine.com/docs/82379/2121998
# LiteLLM 通过 openai/<model> 路由到兼容 Chat Completions 的 Base URL。
# LLM_CHANNELS=volcengine
# LLM_VOLCENGINE_PROTOCOL=openai
# LLM_VOLCENGINE_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
# LLM_VOLCENGINE_API_KEY=xxx
# LLM_VOLCENGINE_MODELS=doubao-seed-2-1-lite-260915,doubao-seed-2-1-pro-260915
# LITELLM_MODEL=openai/doubao-seed-2-1-lite-260915
#
# 硅基流动 SiliconFlow（OpenAI Compatible）
# 来源：官方模型列表 https://docs.siliconflow.cn/quickstart/models
# LLM_CHANNELS=siliconflow
# LLM_SILICONFLOW_PROTOCOL=openai
# LLM_SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
# LLM_SILICONFLOW_API_KEY=sk-xxx
# LLM_SILICONFLOW_MODELS=deepseek-ai/DeepSeek-V3.2,Qwen/Qwen3-235B-A22B-Thinking-2507
# LITELLM_MODEL=openai/deepseek-ai/DeepSeek-V3.2
#
# OpenRouter（OpenAI Compatible）
# 来源：官方 Models API https://openrouter.ai/docs/api/api-reference/models/get-models
# LLM_CHANNELS=openrouter
# LLM_OPENROUTER_PROTOCOL=openai
# LLM_OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
# LLM_OPENROUTER_API_KEY=sk-or-xxx
# LLM_OPENROUTER_MODELS=~anthropic/claude-sonnet-latest,~openai/gpt-latest
# LITELLM_MODEL=openai/~anthropic/claude-sonnet-latest
#
# Requesty（OpenAI Compatible）
# 来源：官方 Models API https://docs.requesty.ai/api-reference/endpoint/models-list
# 示例模型为无斜杠的 managed 模型 ID；任意自定义 OpenAI 兼容中转站（PROTOCOL=openai）填写 vendor/model ID（如 anthropic/claude-sonnet-4-6、Qwen/Qwen3-235B）时会自动补上 openai/ 路由并原样发送到中转站，Web「获取模型」直接保留原始模型 ID（仅 openai/ 开头的重名 ID 补前缀为 openai/openai/<model>）。
# openai/ 开头的 ID 与路由前缀重名，手动填写时需写成 openai/openai/gpt-6.2-sol。
# EU 区域可将 Base URL 改为 https://router.eu.requesty.ai/v1。
# LLM_CHANNELS=requesty
# LLM_REQUESTY_PROTOCOL=openai
# LLM_REQUESTY_BASE_URL=https://router.requesty.ai/v1
# LLM_REQUESTY_API_KEY=xxx
# LLM_REQUESTY_MODELS=claude-sonnet-4-6,gpt-6.1-sol
# LITELLM_MODEL=openai/claude-sonnet-4-6

# AIHubmix（OpenAI Compatible）
# LLM_CHANNELS=aihubmix
# LLM_AIHUBMIX_PROTOCOL=openai
# LLM_AIHUBMIX_BASE_URL=https://aihubmix.com/v1
# LLM_AIHUBMIX_API_KEY=sk-xxx
# LLM_AIHUBMIX_MODELS=gpt-6.1-sol,claude-sonnet-4-6,gemini-3.6-flash
# LITELLM_MODEL=openai/gpt-6.1-sol

# Anspire Open（共享搜索与 LLM Key，OpenAI Compatible）
# LLM_CHANNELS=anspire
# LLM_ANSPIRE_PROTOCOL=openai
# LLM_ANSPIRE_BASE_URL=https://open-gateway.anspire.cn/v6  # 示例网关
# LLM_ANSPIRE_API_KEY=sk-xxx
# LLM_ANSPIRE_MODELS=Doubao-Seed-2.0-lite,Doubao-Seed-2.0-pro  # 示例模型
# LITELLM_MODEL=openai/Doubao-Seed-2.0-lite  # 示例主模型

# 高级：模型路由 YAML 配置（可选，参考 docs/examples/litellm_config.example.yaml）
# LITELLM_CONFIG=./litellm_config.yaml

# ===================================
# 搜索引擎配置（用于获取股票新闻）
# ===================================
# Bocha API Keys（中文搜索优化，支持AI摘要，支持多个，逗号分隔）
# 获取: https://open.bocha.cn/
# BOCHA_API_KEYS=your_bocha_key_here
# MiniMax API Key（Coding Plan Web Search，支持多个，逗号分隔）
# 获取: https://platform.minimax.io/
# MINIMAX_API_KEYS=your_minimax_key_here
# Tavily API Keys（支持多个，逗号分隔）
TAVILY_API_KEYS=
# SerpAPI Keys（支持多个，逗号分隔）
SERPAPI_API_KEYS=

# Anspire Open（可选兼容服务；已有 Key 可继续使用，搜索顺序位于 SerpAPI 之后）
# 获取: https://open.anspire.cn/?share_code=QFBC0FYC
# 在未配置更高优先级 OpenAI-compatible 来源时，满足条件可复用该 key 给 Anspire 大模型网关与新闻搜索。
# 下列网关与模型为当前项目示例配置；是否可用请以 Anspire 控制台与官方文档为准：
# 示例网关： https://open-gateway.anspire.cn/v6
# 示例模型：Doubao-Seed-2.0-lite（可覆盖为 ANSPIRE_LLM_MODEL=Doubao-Seed-2.0-pro）
# 若网关有区域/版本差异，可覆盖为 ANSPIRE_LLM_BASE_URL=https://open-gateway.anspire.ai/v6
ANSPIRE_API_KEYS=
# ANSPIRE_LLM_MODEL=Doubao-Seed-2.0-lite
# ANSPIRE_LLM_BASE_URL=https://open-gateway.anspire.cn/v6
# ANSPIRE_LLM_ENABLED=true

# Brave Search API Keys（支持多个，逗号分隔）
# 获取: https://brave.com/search/api/
BRAVE_API_KEYS=
# SearXNG 实例地址（逗号分隔，私有部署无配额，需在 settings.yml 启用 format: json）
# GitHub Actions 每日分析工作流支持同名 Variables 优先、Secrets 回退；公网地址可配置为 Variable。
# 留空且下方开关为 true 时，会自动从 searx.space 拉取公共实例。公共实例普遍存在限流（429）、
# 下线（503）或未开启 JSON 输出的情况，逐个重试会让每次分析多耗 30~60 秒且新闻面最终为空，
# 因此默认关闭。推荐配置自建实例地址（SEARXNG_BASE_URLS），或使用上方任一带 key 的搜索渠道。
SEARXNG_BASE_URLS=
SEARXNG_PUBLIC_INSTANCES_ENABLED=false
# 自建 SearXNG 单次搜索超时（秒，默认 10，最小 1）；公共实例不受此配置影响
SEARXNG_TIMEOUT_SECONDS=10

# ===================================
# Social Sentiment Intelligence (US stocks only)
# ===================================
# Reddit / X (Twitter) / Polymarket sentiment data from api.adanos.org
# Only activates for US stock tickers (AAPL, TSLA, etc.), ignored for A-shares/HK stocks
# Free tier: 250 requests/month | Register: https://api.adanos.org
# SOCIAL_SENTIMENT_API_KEY=sk_live_your_key_here
# SOCIAL_SENTIMENT_API_URL=https://api.adanos.org

# ===================================
# 新闻时效与分析筛选配置
# ===================================
# 新闻策略窗口档位：ultra_short(1天) / short(3天) / medium(7天) / long(30天)
# 实际窗口 = min(策略窗口, NEWS_MAX_AGE_DAYS)
# NEWS_STRATEGY_PROFILE=short
# 新闻最大时效（天），搜索时限制结果在近期内，避免使用过时信息
# NEWS_MAX_AGE_DAYS=3
# 本地资讯/情报池保留天数；只清理资讯池 intelligence_items，不影响历史报告
# NEWS_INTEL_RETENTION_DAYS=30
# 单个 RSS/Atom 资讯源拉取超时（秒）
# NEWS_INTEL_FETCH_TIMEOUT_SEC=8
# 单次每个资讯源最多采集条数
# NEWS_INTEL_MAX_ITEMS_PER_SOURCE=50
# 开启后在个股分析、Agent 分析和大盘复盘读取本地资讯池前，自动初始化内置资讯源并拉取启用源；
# 默认关闭，避免未确认的外部请求和分析输入变化
# 注：仓库默认 daily_analysis workflow 未显式透传该变量，Actions 使用请同步补齐 workflow 映射
# NEWS_INTEL_AUTO_FETCH_ENABLED=false
# NewsNow HTTP API 基地址 —— 外部依赖配置
# - 官方项目及部署指南：https://github.com/qqhann/newsnow
# - 当前默认值 https://newsnow.busiyi.world 是公开示例实例，存在以下风险：
#   * 可能因官方维护或限流而不可用
#   * 不保证稳定性或数据可靠性，仅用于演示和测试
# - 生产环境强烈建议改为自建 NewsNow 实例，确保可控和稳定性
# - 部署前建议验证 API 契约兼容性（参见 docs/intelligence-sources.md）：
#   curl -sS "https://newsnow.busiyi.world/api/s?id=cls-hot" | python -c "import sys, json; data=json.load(sys.stdin); assert isinstance(data.get('items'), list)"
# - 本配置仅控制资讯源采集与清理行为，不会改变 LLM / provider / base URL / 兼容回退语义
# NEWSNOW_BASE_URL=https://newsnow.busiyi.world
# 乖离率阈值（%），偏离 MA5 超过此值提示不追高；强势趋势股自动放宽到 1.5 倍
# BIAS_THRESHOLD=5.0

# ===================================
# Agent 策略对话与个股 Agent 分析配置
# ===================================
# Agent 模式开关（内部策略统一命名为 skill）：
# - 留空/不设置（默认）：普通个股分析走标准生成链路；若传入特定策略 skill 或配置非 all 的 AGENT_SKILLS 且存在可用的 Agent 安全工具路由，会自动启用 Agent 模式
# - 显式设为 true：强制为个股分析启用 Agent 模式
# - 显式设为 false：明确关闭 Agent 模式；此时传入或配置的策略 skill 仅注入标准生成链路提示词，不切换 Agent（适用于仅普通生成通道或希望保留标准分析链路的部署）
# AGENT_MODE=true
# 默认模型问股的主模型（可选）：留空时继承主模型；无 provider 前缀会按 openai/<model> 解析；Codex 不使用此项
# AGENT_LITELLM_MODEL=
# Agent 资源上限：默认模型用作推理步数上限（默认 10 时各子 Agent 按自身预设运行）；Codex 用作单次问股的工具调用次数上限
# AGENT_MAX_STEPS=10
# 默认启用策略（逗号分隔），不配置时使用以下内置默认值
#
# 内置策略技能列表（可任意组合）：
#   bull_trend          — 多头趋势（MA5>MA10>MA20 排列 + 低乖离率）
#   ma_golden_cross     — 均线金叉（MA5 上穿 MA10/MA20）
#   volume_breakout     — 放量突破（价格突破近期高点 + 成交量放大）
#   hot_theme           — 热点题材（政策/产业热点、板块扩散与个股相关性）
#   event_driven        — 事件驱动（业绩、政策、订单、并购等催化事件）
#   growth_quality      — 成长质量（收入利润、ROE、现金流与成长持续性）
#   expectation_repricing — 预期重估（业绩/政策/估值预期差修复或落空）
#   shrink_pullback     — 缩量回踩（回踩均线 + 量能萎缩，低吸点）
#   bottom_volume       — 底部放量（地量见地价，底部反转信号）
#   dragon_head         — 龙头策略（强势龙头，趋势延续追涨）
#   one_yang_three_yin  — 一阳夹三阴（主力洗盘后强势反包形态）
#   box_oscillation     — 箱体震荡（区间高抛低吸）
#   chan_theory          — 缠论（缠中说禅理论：笔/线段/中枢）
#   wave_theory         — 波浪理论（艾略特波浪计数）
#   emotion_cycle       — 情绪周期（市场情绪高低点轮动）
#
# 留空时，系统会使用 metadata 里声明的主默认策略 skill（内置默认是 bull_trend）
# AGENT_SKILLS=
#
# 也可以手动指定一组策略：
# AGENT_SKILLS=bull_trend,ma_golden_cross,shrink_pullback
#
# 完整启用所有内置策略（两种写法等效）：
# AGENT_SKILLS=all
# AGENT_SKILLS=bull_trend,ma_golden_cross,volume_breakout,hot_theme,event_driven,growth_quality,expectation_repricing,shrink_pullback,bottom_volume,dragon_head,one_yang_three_yin,box_oscillation,chan_theory,wave_theory,emotion_cycle
#
AGENT_SKILLS=
# 自定义策略目录（可选，放置自定义 YAML 策略文件；环境变量名沿用内部 skill 命名）
# AGENT_SKILL_DIR=./strategies

# Agent 架构模式（默认 single；multi 为多 Agent 编排模式）
# AGENT_ARCH=single

# Multi-Agent 编排模式（仅 AGENT_ARCH=multi 时有效）
# quick: 技术分析→决策（最快，约 2 次 LLM 调用）
# standard: 技术→情报→决策（默认）
# full: 技术→情报→风控→决策
# specialist: 技术→情报→风控→策略专家评估→决策
# AGENT_ORCHESTRATOR_MODE=standard

# Agent 执行超时预算（秒；默认 LiteLLM 路径可用 0 关闭；Codex 必须大于 0，确保每次问股都会结束；默认 600）
# AGENT_ORCHESTRATOR_TIMEOUT_S=600

# 子 Agent 独立超时上限（秒，0=关闭；设为正值如 180 可为该 Agent 启用独立硬上限）
# 生效规则：
#   - Pipeline 总预算关闭（AGENT_ORCHESTRATOR_TIMEOUT_S=0）时：子 Agent 上限独立生效，作为该 Agent 的绝对超时
#   - Pipeline 总预算开启时：实际上限 = min(Pipeline 剩余预算, 子 Agent 上限)，取两者中较小值
#   - 未配置（默认 0）时：无独立上限，仅受 Pipeline 剩余预算约束
# AGENT_TECHNICAL_AGENT_TIMEOUT_S=0
# AGENT_INTEL_AGENT_TIMEOUT_S=0
# AGENT_RISK_AGENT_TIMEOUT_S=0
# AGENT_DECISION_AGENT_TIMEOUT_S=0
# AGENT_PORTFOLIO_AGENT_TIMEOUT_S=0
# AGENT_SKILL_AGENT_TIMEOUT_S=0

# Agent 工具按类别默认超时（秒，0=关闭；未配置时回退到全局 tool_call_timeout_seconds 预算）
# 有效超时按 first-wins 解析：显式 per-run tool_call_timeout_seconds > 单工具显式 timeout_seconds > 类别默认值 > 无限制；
# 剩余 wall-clock 预算仅作不可突破的外层 cap；inf/nan/负数视为无限制。
# market 类工具（get_market_indices / get_sector_rankings 等网络数据调用）复用 AGENT_DATA_TOOL_TIMEOUT_S，无独立开关。
# AGENT_DATA_TOOL_TIMEOUT_S=0
# AGENT_SEARCH_TOOL_TIMEOUT_S=0
# AGENT_ANALYSIS_TOOL_TIMEOUT_S=0
# AGENT_ACTION_TOOL_TIMEOUT_S=0

# 策略专家并发数（仅 specialist 模式生效；范围 1-4，默认 3）
# AGENT_SKILL_CONCURRENCY=3

# 风控 Agent 是否可以否决买入信号（默认开启）
# AGENT_RISK_OVERRIDE=true
# 条件触发多空证据辩论（默认关闭；AGENT_ARCH=multi 时在方向分歧或买入置信度达到 0.75 时触发）
# AGENT_DEBATE_ENABLED=false

# 记忆与校准系统（追踪历史准确率，自动调节置信度）
# AGENT_MEMORY_ENABLED=false

# 基于样本充足的真实 Skill Outcome 保守加权策略意见
# AGENT_SKILL_AUTOWEIGHT=true

# 策略路由模式（auto=根据市场状态自动选择 / manual=使用 AGENT_SKILLS 列表）
# AGENT_SKILL_ROUTING=auto

# 问股可见对话上下文压缩（默认关闭）。开启后仅压缩用户可见的 user/assistant 历史，不影响同轮 tool/thinking 透传。
# AGENT_CONTEXT_COMPRESSION_ENABLED=false
# 压缩策略：cost=更省 token / balanced=均衡 / long_context_raw_first=优先保留更多原文
# AGENT_CONTEXT_COMPRESSION_PROFILE=balanced
# 触发压缩的历史 token 阈值；留空则跟随当前 profile preset
# AGENT_CONTEXT_COMPRESSION_TRIGGER_TOKENS=
# 压缩时最近 N 个用户轮次及其后的回复保持原文；留空则跟随当前 profile preset
# AGENT_CONTEXT_PROTECTED_TURNS=

# 事件告警监控（schedule 模式后台轮询；触发后复用已配置通知渠道）
# 兼容性说明：本节仅新增告警规则配置，不会修改模型名、provider、Base URL、LiteLLM 或 LLM 配置语义；回退只需关闭/移除事件监控配置。
# legacy JSON 仅支持三类 single-symbol 基础规则；技术指标、自选股、持仓/账户、大盘红绿灯规则请使用 Web/API 告警中心配置。
# legacy JSON 支持规则：
#   price_cross          — 价格突破阈值，direction: above / below，字段: price
#   price_change_percent — 涨跌幅阈值，direction: up / down，字段: change_pct（单位：%）
#   volume_spike         — 成交量放大，字段: multiplier（相对近 20 日均量倍数）
# AGENT_EVENT_MONITOR_ENABLED=false
# AGENT_EVENT_MONITOR_INTERVAL_MINUTES=5
# AGENT_EVENT_ALERT_RULES_JSON=[{"stock_code":"600519","alert_type":"price_cross","direction":"above","price":1800},{"stock_code":"300750","alert_type":"price_change_percent","direction":"down","change_pct":3.0},{"stock_code":"000858","alert_type":"volume_spike","multiplier":2.5}]
# ====== 钉钉机器人 (DingTalk) ======
# 钉钉群机器人的 Webhook URL
DINGTALK_WEBHOOK_URL=
# 钉钉机器人的加签密钥 (SEC 开头的字符串)，如果未开启加签可为空
DINGTALK_SECRET=
# ===================================
# 通知渠道配置（可同时配置多个，全部推送）
# ===================================
#
# 【方式一】企业微信机器人
# 在企业微信群 -> 设置 -> 群机器人 -> 添加 -> 复制 Webhook 地址
#
# WECHAT_WEBHOOK_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=your_key_here
#
# 【方式二】飞书机器人（二选一）
#
# 方式 2a — 群自定义机器人 Webhook
# 在飞书群 -> 设置 -> 群机器人 -> 添加机器人 -> 自定义机器人 -> 复制 Webhook 地址
#
# FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/your_key_here
# 如果机器人安全设置开启了“签名校验”，需同步填写 secret
# FEISHU_WEBHOOK_SECRET=your_feishu_webhook_secret
# 如果机器人安全设置开启了“关键词”，需填写同一个关键词；系统会自动在每条消息前补上
# FEISHU_WEBHOOK_KEYWORD=股票日报
#
# 方式 2b — 飞书应用机器人（App Bot）推送
# 在飞书开放平台创建应用，开启 im:message 权限并发布。
#
# 群聊模式（推荐）：将机器人拉入目标群，从群设置中获取 chat_id
# FEISHU_APP_ID=cli_xxxxxxxxxxxxx
# FEISHU_APP_SECRET=your_app_secret
# FEISHU_CHAT_ID=oc_xxxxxxxxxxxxx
# FEISHU_RECEIVE_ID_TYPE=chat_id
#
# 私聊模式：直接给指定用户发私信。用户的 open_id 从机器人事件或联系人 API 获取。
# FEISHU_APP_ID=cli_xxxxxxxxxxxxx
# FEISHU_APP_SECRET=your_app_secret
# FEISHU_CHAT_ID=ou_xxxxxxxxxxxxx
# FEISHU_RECEIVE_ID_TYPE=open_id
# FEISHU_DOMAIN=feishu  # 域名: feishu(飞书国内) / lark(国际版 larksuite.com)
# Webhook 和 App Bot 交互卡片的工作台按钮使用 FEISHU_CARD_WEB_URL，留空时使用 DSA_WEB_URL；两项均留空可停用按钮。
# FEISHU_CARD_WEB_URL=
# DSA_WEB_URL=
#
# 【方式三】Telegram 机器人（需同时配置两项）
# 1. 在 Telegram 找 @BotFather -> /newbot -> 获取 Bot Token
# 2. 获取 Chat ID：发消息给 @userinfobot 或访问 https://api.telegram.org/bot<token>/getUpdates
#
# TELEGRAM_BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrsTUVwxyz
# TELEGRAM_CHAT_ID=123456789
# TELEGRAM_MESSAGE_THREAD_ID=2780
#
# 【方式四】邮件推送（只需 2 项配置，SMTP 自动识别）
# 支持 QQ邮箱、163邮箱、Gmail 等支持 SMTP 授权码/基础认证的邮箱
# Outlook / Exchange 若租户强制 OAuth2，当前版本暂不支持
# 1. 获取授权码（以QQ邮箱为例）：设置 -> 账户 -> POP3/SMTP服务 -> 开启 -> 获取授权码
# 2. 填写下面两项即可：
#
# EMAIL_SENDER=
# EMAIL_PASSWORD=
# EMAIL_RECEIVERS=receiver@example.com  # 可选，留空则发给自己
#
# 【方式四扩展】股票分组发往不同邮箱（Issue #268，可选）
# STOCK_LIST 决定实际分析范围；STOCK_GROUP_N 仅决定邮件发给谁，建议始终写成 STOCK_LIST 的子集
# Telegram / 企业微信 / Webhook 等其他渠道仍会按完整 STOCK_LIST 推送，不会因为分组而拆分
# 当前仓库默认 GitHub Actions daily_analysis workflow 不会自动注入任意编号的 STOCK_GROUP_N / EMAIL_GROUP_N
# 因此该能力适用于本地 .env、Docker，或其他已显式注入这些变量的运行环境
# STOCK_GROUP_1=600519,300750
# EMAIL_GROUP_1=user1@example.com
# STOCK_GROUP_2=002594,AAPL
# EMAIL_GROUP_2=user2@example.com
#
# 【方式五】自定义 Webhook（支持多个，逗号分隔）
# 适用于：钉钉、Discord、Slack、Bark、自建服务等任意支持 POST JSON 的 Webhook
# 系统会自动识别常见服务并使用对应格式
#
# CUSTOM_WEBHOOK_URLS=https://oapi.dingtalk.com/robot/send?access_token=xxx,https://hooks.slack.com/services/xxx
# CUSTOM_WEBHOOK_BEARER_TOKEN=  # 可选，用于需要认证的 Webhook (Header Authorization: Bearer <token>)
# CUSTOM_WEBHOOK_BODY_TEMPLATE=  # 可选，全局 JSON body 模板，会覆盖 Bark/Slack/Discord 等自动 payload；推荐 $content_json/$title_json
# Docker Compose 手写 .env 时请写成 $$content_json/$$title_json；Web 设置页会自动转义，运行时仍还原为单个 $
# WEBHOOK_VERIFY_SSL=true   # 默认校验；影响读取该配置的 webhook-style HTTPS 通知请求。设为 false 可支持自签名证书。警告：禁用后存在 MITM 劫持风险，仅限可信内网
#
# 【方式六】Pushover 配置
# 注册Pushover账号，并创建应用Token https://pushover.net/apps/build
# PUSHOVER_USER_KEY=
# PUSHOVER_API_TOKEN=
#
# 【方式六扩展】ntfy 配置
# NTFY_URL 必须包含 topic path，例如 https://ntfy.sh/my-topic 或 https://self-hosted:port/my-topic
# 系统会解析 topic，并使用 ntfy JSON publish API 发送 Markdown 文本。
# NTFY_URL=
# NTFY_TOKEN=  # 可选，用于需要 Bearer Token 的 topic 或自建 ntfy server
#
# 【方式六扩展】Gotify 配置
# GOTIFY_URL 是 Gotify server base URL，不包含 /message；系统会拼接 /message 并用 X-Gotify-Key Header 发送 token。
# GOTIFY_URL=
# GOTIFY_TOKEN=  # Gotify application token
#
# 【方式七】PushPlus 配置（国内推送服务，推荐）
# 注册PushPlus账号并获取Token https://www.pushplus.plus
# PUSHPLUS_TOKEN=
# 群组推送：填写群组编码后，消息推送给群组所有订阅用户（一对多）
# PUSHPLUS_TOPIC=
#
# 【方式八】Discord 配置
# 支持两种方式：Webhook（推荐，配置简单）和 Bot API（权限高）
#
# 方式1：Discord Webhook（推荐，无需 Bot 账号）
# 在 Discord 频道设置 -> 集成 -> Webhook -> 新建 Webhook -> 复制 URL
# DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/your_webhook_id/your_webhook_token
#
# 方式2：Discord Bot API（需要 Bot 账号和频道 ID）
# 1. 创建 Bot：https://discord.com/developers/applications -> 新建应用 -> Bot -> 创建 Bot
# 2. 获取 Bot Token：Bot 页面 -> 重置 Token
# 3. 获取频道 ID：Discord 开启开发者模式 -> 右键频道 -> 复制 ID
# DISCORD_BOT_TOKEN=
# DISCORD_MAIN_CHANNEL_ID=
# DISCORD_CHANNEL_ID=   # 兼容旧变量名，推荐改用 DISCORD_MAIN_CHANNEL_ID
# DISCORD_MAX_WORDS=2000 # Discord 单条 content 上限为 2000；运行时会自动截到不超过 2000 并分片发送长报告
# 如果你要接收 Discord Interaction / Webhook 回调，必须配置公钥用于验签
# 获取方式：Discord Developer Portal -> General Information -> Public Key
# DISCORD_INTERACTIONS_PUBLIC_KEY=
#
# 【方式九】Slack 配置
# 支持两种方式：Bot API（推荐）和 Incoming Webhook
# 同时配置时优先使用 Bot API，确保文本与图片发送到同一频道。
#
# 方式1：Slack Bot API（推荐，支持图片上传）
# 1. 创建 Slack App：https://api.slack.com/apps -> Create New App
# 2. 添加 Bot Token Scopes：chat:write, files:write
# 3. 安装到工作区并获取 Bot Token (xoxb-...)
# 4. 获取频道 ID：频道详情 -> 底部复制频道 ID
# SLACK_BOT_TOKEN=xoxb-...
# SLACK_CHANNEL_ID=C01234567
#
# 方式2：Slack Incoming Webhook（配置简单，不支持图片上传）
# 在 Slack App 管理页面创建 Incoming Webhook -> 复制 URL
# SLACK_WEBHOOK_URL=https://hooks.slack.com/services/T.../B.../xxx
#
# 【方式十】Server酱 配置（支持 Server酱 Max / Server酱³ / Turbo，按 SendKey 前缀自动路由）
# 获取 SendKey：Server酱 Max (scx-) https://doc.max.ft07.com/ | Server酱³ (sctp) https://sc3.ft07.com/
# SERVERCHAN3_SENDKEY=
#
# 【方式十一】AstrBot 配置
# ASTRBOT_URL=
# ASTRBOT_TOKEN=  # 可选，用于需要 Bearer Token 的 AstrBot Webhook
#
# 【高级配置】消息长度限制（字节）
# 超过限制会自动分批发送，一般无需修改
# FEISHU_MAX_BYTES=20000    # 格式化正文预算；完整 JSON 请求体预算为 Webhook 20000 字节、App Bot 30000 字节
# FEISHU_SEND_AS_FILE=false # 设为 true 时，飞书以文件形式发送报告（App Bot 模式），默认文字消息
# WECHAT_MAX_BYTES=4000     # 企业微信限制 4096 字节，默认 4000 字节
#
# 【Markdown 转图片】(Issue #455)
# 对不支持 Markdown 的渠道，将报告转为图片发送，提升可读性
# 单股推送 + 图片：需同时配置 MARKDOWN_TO_IMAGE_CHANNELS 且安装转图工具
# MARKDOWN_TO_IMAGE_CHANNELS=telegram,wechat,custom,email,slack   # 逗号分隔
# MARKDOWN_TO_IMAGE_MAX_CHARS=15000   # 超过此长度不转换，避免超大图片
# MD2IMG_ENGINE=wkhtmltoimage   # wkhtmltoimage(默认) | markdown-to-file | playwright（需 Web 依赖和 npx playwright install chromium）
# 分享图默认展示仓库内置小红书二维码和昵称 @霸天土小豆；以下配置可整体替换品牌信息
# SHARE_IMAGE_XIAOHONGSHU_URL=
# SHARE_IMAGE_XIAOHONGSHU_HANDLE=@霸天土小豆  # 全部配置留空时显示内置昵称
# SHARE_IMAGE_XIAOHONGSHU_QR_PATH=assets/my-xiaohongshu-qr.png  # 全部配置留空时使用内置二维码
# 转图工具：wkhtmltopdf (apt install wkhtmltopdf / brew install wkhtmltopdf)，或 markdown-to-file
#
# 【通知路由策略】(Issue #1200 P3)
# 默认留空：该类型通知发送到所有已配置渠道。填写后仅发送到列出的已配置渠道。
# 允许值：wechat,dingtalk,feishu,telegram,email,pushover,ntfy,gotify,pushplus,serverchan3,custom,discord,slack,astrbot
# NOTIFICATION_REPORT_CHANNELS=
# NOTIFICATION_ALERT_CHANNELS=
# NOTIFICATION_SYSTEM_ERROR_CHANNELS=
#
# 【通知降噪机制】(Issue #1200 P4)
# 默认全部关闭；仅影响静态通知渠道，不影响机器人触发会话回执。
# NOTIFICATION_DEDUP_TTL_SECONDS=0      # 同一稳定去重 key 在 TTL 内只发送一次；0 关闭
# NOTIFICATION_COOLDOWN_SECONDS=0       # 同一冷却 key 在窗口内限频；0 关闭
# NOTIFICATION_QUIET_HOURS=             # 静默时段，格式 HH:MM-HH:MM，支持跨午夜
# NOTIFICATION_TIMEZONE=                # 静默时段时区，如 Asia/Shanghai；留空跟随 TZ/系统本地时区
# NOTIFICATION_MIN_SEVERITY=            # info,warning,error,critical；留空保持现状
# NOTIFICATION_DAILY_DIGEST_ENABLED=false  # 预留配置；当前不会发送每日摘要
#
# 【实时行情预取】(Issue #455)
# PREFETCH_REALTIME_QUOTES=true   # 设为 false 可禁用，避免 efinance/akshare_em 全市场拉取；tushare 为单股接口，预取仅拉首股

# ===================================
# 单股推送配置（可选）
# ===================================
# 单股推送模式：每分析完一只股票立即推送，而不是汇总后推送
# SINGLE_STOCK_NOTIFY=false
#
# 报告类型：simple(精简)、full(完整)、brief(3-5句概括)
# Docker环境下如果推送内容不完整，可以设置为 full
# REPORT_TYPE=simple
# 报告输出语言：zh(中文，默认) / en(英文) / ko(韩文)
# REPORT_LANGUAGE=zh
# 仅分析结果摘要：设为 true 时只推送汇总，不含个股详情
# REPORT_SUMMARY_ONLY=false
# 通知报告底部显示本次分析使用的 LLM 模型名称；设为 false 可隐藏
# REPORT_SHOW_LLM_MODEL=true
#
# Report Engine P0 (Jinja2 / 完整性校验 / 历史对比)
# REPORT_TEMPLATES_DIR=templates
# REPORT_RENDERER_ENABLED=false
# REPORT_INTEGRITY_ENABLED=true
# REPORT_INTEGRITY_RETRY=1
# REPORT_HISTORY_COMPARE_N=0

# 个股分析与大盘复盘合并推送（默认 false），减少邮件数量、降低垃圾邮件风险
# MERGE_EMAIL_NOTIFICATION=false

# ===================================
# 分析间隔配置（可选）
# ===================================
# 个股分析和大盘分析之间的延迟时间（秒）
# 用于避免触发 Gemini 等 AI API 的限流
# ANALYSIS_DELAY=0

# ===================================
# 钉钉 / 飞书应用机器人配置（可选，Stream Bot / 主动推送）
# ===================================
# 钉钉应用 AppKey / AppSecret（与 Webhook 模式共用；留空表示未启用）
DINGTALK_APP_KEY=
DINGTALK_APP_SECRET=
# 启用钉钉 Stream 模式
DINGTALK_STREAM_ENABLED=false

# 飞书应用配置（用于 App Bot 主动推送 / Stream Bot / 云文档；不会直接开启群 Webhook 推送）
# App Bot 主动推送还需 FEISHU_CHAT_ID；简单群推送优先使用 FEISHU_WEBHOOK_URL
FEISHU_APP_ID=
FEISHU_APP_SECRET=
# App Bot 主动推送目标；Stream Bot 或云文档不需要此项
# FEISHU_CHAT_ID=oc_xxxxxxxxxxxxx
# FEISHU_RECEIVE_ID_TYPE=chat_id
# 启用长连接模式
FEISHU_STREAM_ENABLED=false
# 飞书群机器人 Webhook 安全配置（仅 Webhook 推送模式使用）
# FEISHU_WEBHOOK_SECRET=your_feishu_webhook_secret
# FEISHU_WEBHOOK_KEYWORD=股票日报

# 企业微信智能机器人（WebSocket 长连接模式，Issue #755，默认关）
# 对话式机器人命令通道；与企业微信群 Webhook 推送（WECHAT_WEBHOOK_URL）相互独立、互不影响
# 长连接无需公网 IP；依赖 wecom-aibot-python-sdk（pip install wecom-aibot-python-sdk）
WECOM_AIBOT_ENABLED=false
# 企业微信后台智能机器人的 Bot ID（长连接认证用）
WECOM_AIBOT_BOT_ID=
# 智能机器人长连接专用 Secret（与群机器人 Token/EncodingAESKey 是不同凭据）
WECOM_AIBOT_SECRET=
# 回复是否使用 stream 流式消息（默认 false，一次性 markdown 回复）
WECOM_AIBOT_REPLY_STREAM=false
# 主动推送渠道（Issue #755 Phase 2，默认关）：分析报告经通知体系推送到指定会话
# 需 WECOM_AIBOT_ENABLED=true 且凭据齐备；目标会话须先与机器人建过会话
WECOM_AIBOT_PUSH_ENABLED=false
# 推送目标会话 chatid（单聊=用户 userid；群聊=群 ID）
WECOM_AIBOT_PUSH_CHAT_ID=

# 数据库路径
DATABASE_PATH=./data/stock_analysis.db
# SQLite 写入优化：文件库默认启用 WAL，降低批量写入和并发回写时的锁竞争
SQLITE_WAL_ENABLED=true
# SQLite 等锁超时（毫秒）
SQLITE_BUSY_TIMEOUT_MS=5000
# SQLite 遇到 database is locked / database table is locked 时的最大重试次数
SQLITE_WRITE_RETRY_MAX=3
# SQLite 写入重试基础退避时间（秒，按指数退避递增）
SQLITE_WRITE_RETRY_BASE_DELAY=0.1

# 分析历史快照：设为 false 时不持久化整份 context_snapshot
# 包括 enhanced_context、market_phase_summary、AnalysisContextPack overview、diagnostics 和 raw snapshot 字段
SAVE_CONTEXT_SNAPSHOT=true

# ===================================
# 回测配置（可选）
# ===================================
# 是否启用回测（true/false）
BACKTEST_ENABLED=true
# 回测评估窗口（交易日数）
BACKTEST_EVAL_WINDOW_DAYS=10
# 仅回测 N 天前的分析记录（避免当天/最近数据不完整）
BACKTEST_MIN_AGE_DAYS=14
# 回测引擎版本（默认 v1.2；与旧版 v1.1/v1 结果隔离，显式使用 v1 保留旧的盘中 T-1 起点）
BACKTEST_ENGINE_VERSION=v1.2
# 中性区间阈值（%），例如 2 表示 -2%~+2% 视为震荡
BACKTEST_NEUTRAL_BAND_PCT=2.0

# ===================================
# ETF 轮动配置（可选，仅 python main.py --etf-rotation 使用）
# 规则说明见 docs/etf-rotation.md；以下均为默认值
# ===================================
# 风险池（逗号分隔）：沪深300/中证500/创业板/红利低波/纳指/黄金
# ETF_ROTATION_POOL=510300,510500,159915,512890,513100,518880
# 防守资产（货币 ETF），留空表示持有现金
# ETF_ROTATION_SAFE_ASSET=511880
# 动量窗口（交易日）
# ETF_ROTATION_LOOKBACK_DAYS=60
# 调仓频率：weekly / monthly
# ETF_ROTATION_REBALANCE=weekly
# 最多同时持有几只
# ETF_ROTATION_TOP_N=2
# 换仓缓冲（百分点），已持有标的落后不超过该值时继续持有
# ETF_ROTATION_SWITCH_BUFFER_PCT=2.0
# 单边交易成本（bp）
# ETF_ROTATION_COST_BPS=10
# 回测历史年数
# ETF_ROTATION_BACKTEST_YEARS=8
# 量化打分模式：return（区间收益，默认）/ vol_adjusted / composite / trend_r2
# ETF_ROTATION_SCORING_MODE=return
# 仓位配权方式：equal（等权，默认）/ inverse_vol（反波动率风险平价）
# ETF_ROTATION_WEIGHTING=equal
# 波动率回看窗口（交易日），用于 vol_adjusted 与 inverse_vol
# ETF_ROTATION_VOL_LOOKBACK_DAYS=20

# === 定时任务配置 ===
# 建议仅保留一个调度入口；共享 DATABASE_PATH 的 CLI/Web 每日任务按计划时刻去重
# 启动立即执行和手动补跑不去重；认领后失败需手动重试，详见 docs/DEPLOY.md
# 是否启用定时任务（true/false）
SCHEDULE_ENABLED=false
# 每日执行时间（HH:MM 格式，24小时制）
SCHEDULE_TIME=18:00
# 多时间执行列表（逗号分隔，留空时使用 SCHEDULE_TIME）
SCHEDULE_TIMES=
# Web/API runtime scheduler 单次分析硬超时（秒，最小 60 秒）
DSA_RUNTIME_SCHEDULER_TIMEOUT_SECONDS=2700
# 硬超时后是否推送已落库个股的部分完成通知（true/false；默认 true，未设置即开启，此前超时不推送）
DSA_TIMEOUT_PARTIAL_NOTIFY=true
# 定时模式启动时是否立即执行一次分析（true/false）
# 若未显式设置，定时模式会沿用 RUN_IMMEDIATELY 的运行时覆盖语义以兼容旧配置
SCHEDULE_RUN_IMMEDIATELY=true
# 定时模式启动立即执行的当日去重（true/false，默认 true）
# 启动补跑前检查标记文件（DATABASE_PATH 所在目录，默认 data/analysis_run_state.json）：
# 当天已有成功且覆盖当前应分析清单的全量分析（日期 + scope=full + 覆盖面子集判定）则跳过，
# 否则照常执行；每日定时任务与手动/API 触发永不去重；
# 标记缺失、损坏、schema 未知或覆盖不全一律放行执行（绝不漏跑）；大盘复盘完成度仅记录、不参与判定
SCHEDULE_STARTUP_DEDUP=true
# 非定时模式启动时是否立即执行一次分析（true/false）
RUN_IMMEDIATELY=true
# 是否启用大盘复盘（true/false）
MARKET_REVIEW_ENABLED=true
# 是否将大盘环境摘要注入个股分析 Prompt 并启用保守护栏（true/false，默认开启）
DAILY_MARKET_CONTEXT_ENABLED=true
# 大盘复盘市场区域：cn(A股)、hk(港股)、us(美股)、jp(日股)、kr(韩股)、tw(台股)、au(澳股)、both(全部七市场)。
# 支持逗号子集（如 cn,us,au）；非法值/空值会回退为 cn。默认仍为 cn。
# both 会增加请求与耗时；保留旧六市场请设为 cn,hk,us,jp,kr,tw。澳股/台股仅含指数与新闻，不含市场宽度/Market Light。
# MARKET_REVIEW_REGION=cn
# Australian ASX: MARKET_REVIEW_REGION=au; use explicit .AX stock symbols.
# both includes AU alongside CN/HK/US/JP/KR/TW; see docs/asx_support.md.
# 大盘复盘指数涨跌颜色：green_up=绿涨红跌（默认），red_up=红涨绿跌
# MARKET_REVIEW_COLOR_SCHEME=green_up
# 跨资产外围上下文（Issue #1910 / #2823）：是否注入“外围环境与跨资产”低敏摘要（指数/汇率/VIX/美债10Y/商品期货：铜、黄金、白银、WTI 原油）。
# 默认关闭（opt-in）：不配置时主分析流程零行为差异；显式开启后，商品仅提供背景行情证据（不参与风险偏好投票），数据源失败自动降级为 unknown 最小上下文，不中断主分析。
CROSS_ASSET_CONTEXT_ENABLED=false
# A股收盘情绪快照 LLM 叙述层（Issue #1939）：开启后可通过
# POST /api/v1/market-sentiment/narratives 手动生成 analysis/next_day_watch/risk_notes 叙述字段。
# 默认关闭（opt-in）：不配置时零额外 LLM 调用；开启本身也不会自动调用——
# 仅在手动触发叙述生成时产生一次 LLM 调用（读取一份快照指标，消耗相应 token）。
# LLM 只解释规则指标、不修改数值，叙述存独立侧表，生成失败不影响规则快照。
# 详见 docs/market-sentiment-snapshot.md。
MARKET_SENTIMENT_NARRATIVE_ENABLED=false
# 进阶调优（一般无需修改）：跨资产上下文单次组装总预算（秒，默认 8；条目间协作式软上限：
# 超时的资产组标记 timeout，不影响主分析）；收盘数据 stale 判定天数（默认 2；指数/利率按交易日+1 自然日判定）
# CROSS_ASSET_CONTEXT_TIMEOUT_SECONDS=8
# CROSS_ASSET_CONTEXT_STALE_DAYS=2

# ===================================
# 代理配置（可选）
# ===================================
# 是否启用代理（true/false，默认 false）
# 仅在本地开发环境生效，GitHub Actions 环境自动跳过
USE_PROXY=false
# 代理服务器地址（默认 127.0.0.1）
PROXY_HOST=127.0.0.1
# 代理服务器端口（默认 10809）
PROXY_PORT=10809

# 系统配置
# 日志目录
LOG_DIR=./logs
# 日志级别（DEBUG/INFO/WARNING/ERROR）
LOG_LEVEL=INFO
# 最大并发线程数（建议保持低并发防封禁）
MAX_WORKERS=3
# 批量分析的单股超时（秒，默认 300，设为 0 关闭）
# 超时任务标记取消，工作线程及其在途调用退出后释放并发槽位
# PER_STOCK_TIMEOUT_SECONDS=300
# 是否启用调试日志
DEBUG=false

# ===================================
# WebUI 配置（可选）
# ===================================
# 是否默认启动 WebUI（true/false，默认 false）
WEBUI_ENABLED=false
# WebUI 监听地址（默认 127.0.0.1；Docker/云服务器需设为 0.0.0.0 才能外网访问，详见 docs/deploy-webui-cloud.md）
WEBUI_HOST=127.0.0.1
# WebUI 监听端口（默认 8000）
WEBUI_PORT=8000
# 启动 Web 服务前是否自动构建前端（npm install && npm run build，默认 true）
WEBUI_AUTO_BUILD=true
# 单层可信反向代理（如 Nginx → App）下信任 X-Forwarded-For 获取真实 IP，取最右值用于登录限流；多级代理/CDN 场景限流 key 可能退化为边缘代理 IP，需额外评估；直连公网时保持 false 防伪造
# TRUST_X_FORWARDED_FOR=false

# ===================================
# Web 登录认证（可选）
# ===================================
# 设为 true 启用密码保护；首次访问时在网页设置初始密码，可在「系统设置 > 修改密码」中修改
# 忘记密码可在服务器执行: python -m src.auth reset_password
ADMIN_AUTH_ENABLED=false
# ADMIN_SESSION_MAX_AGE_HOURS=24  # Session 有效期（小时）

# ===================================
# 安全中间件 fastapi-guard（可选，默认关闭，修改后需重启服务）
# ===================================
# 设为 true 后为 API/WebUI 增加按 IP 限流、IP 白/黑名单、请求特征拦截与扫描器自动封禁；不替代上面的登录失败限流，二者叠加
# Set to true to add per-IP rate limiting, an IP allow/block list, request screening and automatic scanner bans.
# It complements (does not replace) the login failure limiter above. State is in memory, per process; no Redis needed.
# GUARD_ENABLED=false
# 每个 IP 在窗口内的最大请求数（含静态资源与健康检查）/ Max requests per IP per window (static assets and health checks count)
# GUARD_RATE_LIMIT=300
# GUARD_RATE_LIMIT_WINDOW=60
# IP 白名单（逗号分隔，支持 CIDR）；非空时只放行名单内 IP，其余返回 403 / Allowlist (comma separated, CIDR ok); when set, every other IP gets 403 and listed IPs are exempt from the rate limit
# GUARD_WHITELIST=
# IP 黑名单（逗号分隔，支持 CIDR）/ Blocklist (comma separated, CIDR ok)
# GUARD_BLACKLIST=
# 仅当 TRUST_X_FORWARDED_FOR=true 时生效：可信反向代理地址，默认仅本机回环；只有来自这些地址的连接才会采信 X-Forwarded-For 最右值，其它来源的该首部被忽略（登录限流同样取最右值，但不校验代理来源）。启用后内置启动入口让 Uvicorn 只信任同一组代理，TRUST_X_FORWARDED_FOR=false 时关闭 Uvicorn 的代理头处理；反向代理后部署请设 TRUST_X_FORWARDED_FOR=true；自行用 uvicorn 命令启动时请让 FORWARDED_ALLOW_IPS 与此一致或加 --no-proxy-headers
# Only used when TRUST_X_FORWARDED_FOR=true: proxies allowed to set X-Forwarded-For (default loopback only). Only their rightmost entry is used; the header from any other peer is ignored (the login limiter also takes the rightmost entry but does not check the peer). With the guard on, the built-in entry points make Uvicorn trust the same proxies, or none when TRUST_X_FORWARDED_FOR=false; behind a reverse proxy set TRUST_X_FORWARDED_FOR=true; if you start uvicorn yourself, match FORWARDED_ALLOW_IPS to this list or pass --no-proxy-headers.
# GUARD_TRUSTED_PROXIES=127.0.0.1,::1
# 是否扫描请求体（默认 false，仅检查路径、查询参数与请求头）/ Also scan request bodies (default false: path, query and headers only)
# GUARD_SCAN_BODY=false
# 只记录日志不拦截，便于先观察再启用 / Log only, never block; useful for a trial run
# GUARD_PASSIVE_MODE=false

# ===========================================
# 图片识别股票代码（设置页「从图片添加」）
# ===========================================
# 单次请求超时 60 秒；图片最大 5MB
# 需配置 GEMINI_API_KEY、ANTHROPIC_API_KEY 或 OPENAI_API_KEY 中至少一个（Vision 能力模型）

# ===========================================
# Data Fetcher Priority Configuration
# ===========================================
# Lower number = higher priority (tried first)
# With TICKPLUS_API_KEY, tickplus(0) is tried before built-in sources at the same priority.
# Default priorities without TickPlus: efinance(0) > akshare(1) > tushare/pytdx(2) > baostock(3) > yfinance(4) > tencent(5)
# 上述优先级仅控制普通 A 股日 K 通用链路。
# IndexRegistry 已登记的沪深指数（当前为 sh000016、sh000688、sz399001、sz399006、sh000300）
# 固定按 Tencent > AkShare > TickFlow > YFinance 尝试，不读取这些 *_PRIORITY 配置；未配置或不可用的来源会跳过。
# 只有显式市场输入（如 sh000016 或 000016.SH）会触发指数链；裸 000016 仍按股票处理。
# For US stocks, set YFINANCE_PRIORITY=0 to use Yahoo Finance first

# EFINANCE_PRIORITY=0      # EastMoney (China) - default: 0
# EFINANCE_CALL_TIMEOUT=30 # Timeout (seconds) for efinance API calls; prevents indefinite hangs
#                          # when eastmoney hosts are unreachable. Default: 30
# AKSHARE_PRIORITY=1       # AkShare (China) - default: 1
# TUSHARE_PRIORITY=2       # Tushare Pro (China) - default: 2
# TICKFLOW_PRIORITY=2      # TickFlow（普通 A 股日 K）- 默认：2；可选，需配置 TICKFLOW_API_KEY
# PYTDX_PRIORITY=2         # Tongdaxin (China) - default: 2
#
# Pytdx custom server (for intranet/deploy): use custom host instead of built-in public servers
# PYTDX_HOST=192.168.1.100
# PYTDX_PORT=7709
# Or multiple servers: PYTDX_SERVERS=ip1:port1,ip2:port2
# BAOSTOCK_PRIORITY=3      # Baostock (China) - default: 3
# YFINANCE_PRIORITY=4      # Yahoo Finance (Global) - default: 4
# TENCENT_PRIORITY=5       # Tencent direct daily K-line - ordinary A-share last-resort
#                          # fallback. Registered indices ignore this value. Default: 5

# Example: Prioritize Yahoo Finance for US stocks
# YFINANCE_PRIORITY=0
# EFINANCE_PRIORITY=99

# ===========================================
# 实时行情数据源优先级配置
# ===========================================
# 用于获取量比、换手率、市盈率等实时数据
# 可选数据源（逗号分隔，按顺序尝试）：
#   - tickplus: TickPlus（A 股 / ETF 首选推荐），含量比/换手率，支持按自选股分组批量预取
#   - tencent: 腾讯财经，有量比/换手率/PE/PB，单股查询，免费源首选
#   - akshare_sina: 新浪财经，基本行情，无量比，但非常稳定
#   - efinance: 东财(efinance库)，有量比，全量拉取易被封
#   - akshare_em: 东财(akshare库)，数据最全，全量拉取易被封
#   - tickflow: TickFlow，可选；排在优先级前两位时支持按当前标的批量预取
#   - tushare: Tushare Pro，需要2000积分，数据全面（付费用户推荐）
#
# 未配置 Key 时默认：tencent > akshare_sina > efinance > akshare_em
# 配置 TICKPLUS_API_KEY 且未显式设置 REALTIME_SOURCE_PRIORITY 时，自动首选 tickplus。
# 如果有 Tushare Pro 高积分账号，可将 tushare 放在首位：
# 推荐配置 TickPlus：
# REALTIME_SOURCE_PRIORITY=tickplus,tencent,akshare_sina,efinance,akshare_em
# TickFlow 可按实际套餐需要显式追加 tickflow。
# REALTIME_SOURCE_PRIORITY=tushare,tencent,akshare_sina,efinance,akshare_em
# REALTIME_SOURCE_PRIORITY=tencent,akshare_sina,efinance,akshare_em

# 是否启用实时行情（关闭后使用历史收盘价分析）
# ENABLE_REALTIME_QUOTE=true

# 盘中实时技术面：启用时用实时价计算 MA/多头排列（Issue #234）；关闭则用昨日收盘
# ENABLE_REALTIME_TECHNICAL_INDICATORS=true

# 是否启用筹码分布（该接口不稳定，云端部署建议关闭）
# ENABLE_CHIP_DISTRIBUTION=true
# 可选。开启筹码分析且直接来源都失败后，补查 BaoStock 沪深 A 股日线和换手率，按目标交易日本地估算。
# ENABLE_CHIP_ESTIMATE=false

# 是否启用基本面聚合（新增 P0 能力）
# ENABLE_FUNDAMENTAL_PIPELINE=true

# 基本面聚合性能与稳定性参数（单位：秒）
# FUNDAMENTAL_STAGE_TIMEOUT_SECONDS=8.0
# FUNDAMENTAL_FETCH_TIMEOUT_SECONDS=8.0
# FUNDAMENTAL_RETRY_MAX=1
# FUNDAMENTAL_CACHE_TTL_SECONDS=120
# FUNDAMENTAL_CACHE_MAX_ENTRIES=256

# ===========================================
# Portfolio P0: 导入 / 风险 / 汇率降级配置
# ===========================================
# PORTFOLIO_RISK_CONCENTRATION_ALERT_PCT=35.0
# PORTFOLIO_RISK_DRAWDOWN_ALERT_PCT=15.0
# PORTFOLIO_RISK_STOP_LOSS_ALERT_PCT=10.0
# PORTFOLIO_RISK_STOP_LOSS_NEAR_RATIO=0.8
# PORTFOLIO_RISK_LOOKBACK_DAYS=180
# PORTFOLIO_FX_UPDATE_ENABLED=true

# 东财接口补丁：东财/Efinance/Akshare 东方财富接口频繁失败（RemoteDisconnected、连接被关闭）时建议开启
# 开启后会注入 NID 令牌与随机 User-Agent，降低被东财限流概率
# ENABLE_EASTMONEY_PATCH=false

# Optional FXMacroData authorization; public USD data works without a key.
FXMACRODATA_API_KEY=
```
