# LLM 服务商配置指南

本文提供主流 LLM 服务商与中转站的配置预设、GitHub Actions 环境变量映射及连接测试排障参考。本项目全链路采用内置**原生 HTTPX + SSE 传输引擎**（仅依赖 `requirements.txt` 中的 `httpx[socks]`，零 `litellm`/`openai`/`orjson` 依赖），架构细节见 [原生 HTTPX 传输说明](./llm-native-transport.md)，快速上手见 [LLM 配置指南](./LLM_CONFIG_GUIDE.md)。

> **向前兼容**：既有 `.env` 中的 `LITELLM_MODEL`、`LITELLM_CONFIG` YAML、`LLM_CHANNELS` 及单厂商 Key 均自动兼容。实际可用模型、额度与权限请以服务商控制台及 Web 设置页「测试连接」结果为准。

## 配置层级与优先级

| 方式 | 适用场景 | 主要变量 |
| --- | --- | --- |
| 3 行极速 / 单 Key | 快速跑通单一官方 API 或第三方中转站 | `OPENAI_BASE_URL` + `OPENAI_API_KEY` + `OPENAI_MODEL`，或单行 `DEEPSEEK_API_KEY` / `MODELFLARE_KEY` |
| Channels 渠道模式（推荐） | 多服务商、多 Key 轮询、主备 fallback、Web 可视化管理 | `LLM_CHANNELS` + `LLM_<CHANNEL>_*` |
| YAML 高级路由 | 企业级多部署路由、`os.environ/VAR` 引用、按模型 `extra_body` | `LITELLM_CONFIG` / `LITELLM_CONFIG_YAML` |

优先级固定为：`YAML > LLM_CHANNELS > 单厂商 Key`。本地 CLI 生成后端（`GENERATION_BACKEND=codex_cli|claude_code_cli|opencode_cli`）为独立外层生成开关，仅用于普通分析与大盘复盘，问股 Agent 固定使用 `AGENT_BACKEND=auto|litellm`。

## 常用服务商预设速查

| 服务商 | 渠道名 | 协议 | Base URL | 模型示例 |
| --- | --- | --- | --- | --- |
| Modelflare | `modelflare` | `openai` | `https://modelflare.dev/v1` | `gpt-6.1-sol`（只需 `MODELFLARE_KEY` 即可启用） |
| OpenAI | `openai` | `openai` | `https://api.openai.com/v1` | `gpt-6.2-sol,gpt-6.3-astra` |
| DeepSeek | `deepseek` | `deepseek` | `https://api.deepseek.com` | `deepseek-flash,deepseek-v4-pro` |
| Gemini | `gemini` | `gemini` | 留空 | `gemini-4-hydrogen,gemini-4-neon,gemini-3.5-flash-lite` |
| Anthropic Claude | `anthropic` | `anthropic` | 留空 | `claude-sonnet-5-5,claude-opus-5-5,claude-haiku-5-5,claude-fable-5-2` |
| Azure OpenAI / Foundry | —（环境变量直连） | `azure` / `azure_ai` | `AZURE_API_BASE` | `azure/<deployment>`、`azure_ai/<model>` |
| Cohere | —（环境变量直连） | `cohere` | 默认官方兼容入口 | `cohere/command-a-03-2025` |
| Google Vertex AI | —（Express Key 或 ADC） | `vertex_ai` | 自动按区域拼接 | `vertex_ai/gemini-4-hydrogen`、`vertex_ai/claude-sonnet-4-6` |
| Amazon Bedrock Runtime | 环境变量直连或自定义渠道 | `openai` | `https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1` | `bedrock/openai.gpt-oss-20b-1:0` |
| Amazon Bedrock Mantle | 环境变量直连或自定义渠道 | `openai` | `https://bedrock-mantle.us-west-2.api.aws/v1` | `bedrock_mantle/openai.gpt-oss-20b` |
| Amazon SageMaker | `custom`（网关模式） | `openai` | 填写 OpenAI 兼容网关 `/v1` | 填网关返回的模型 ID |
| Kimi / Moonshot | `moonshot` | `openai` | `https://api.moonshot.cn/v1` | `kimi-k3.1-pro,kimi-k3` |
| 通义千问 / DashScope | `dashscope` | `openai` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen3.7-plus,qwen4-max,qwen3.7-flash` |
| 智谱 GLM | `zhipu` | `openai` | `https://open.bigmodel.cn/api/paas/v4` | `glm-5.4,glm-5.3-flash` |
| MiniMax | `minimax` | `openai` | `https://api.minimax.io/v1` | `MiniMax-M3.1-Flash,MiniMax-M3,MiniMax-M4` |
| 火山方舟 / 豆包 | `volcengine` | `openai` | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-seed-2-1-lite-260915` |
| 硅基流动 / SiliconFlow | `siliconflow` | `openai` | `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-V3.2,Qwen/Qwen3-235B-A22B-Thinking-2507` |
| OpenRouter | `openrouter` | `openai` | `https://openrouter.ai/api/v1` | `~anthropic/claude-sonnet-latest,~openai/gpt-latest` |
| Requesty | `requesty` | `openai` | `https://router.requesty.ai/v1` | `claude-sonnet-4-6,gpt-6.1-sol` |
| AIHubmix | `aihubmix` | `openai` | `https://aihubmix.com/v1` | `gpt-6.1-sol,claude-sonnet-4-6,gemini-3.6-flash` |
| Anspire Open | `anspire` | `openai` | `https://open-gateway.anspire.cn/v6` | `Doubao-Seed-2.0-lite`（Responses 模型设 `API_SURFACE=responses`） |
| Ollama（本地） | `ollama` | `ollama` | `http://127.0.0.1:11434` | `qwen3:8b,llama3.2` |

### 典型中转站与聚合平台

#### Modelflare

[注册 Modelflare](https://modelflare.dev/sign-up?utm_source=github&utm_campaign=daily_stock_analysis) 后，只需在 `.env` 或 GitHub Secrets 填写单行 `MODELFLARE_KEY=sk-xxx`（默认地址 `https://modelflare.dev/v1`，默认模型 `openai/gpt-6.1-sol`）。

#### x6.ai 聚合平台

[x6.ai 专属注册](https://console.x6pro.io/register?code=zJ2qSdns) · [API 文档](https://x6.ai/zh/docs) · [模型列表](https://x6.ai/zh/models)

```env
LLM_CHANNELS=x6ai
LLM_X6AI_PROTOCOL=openai
LLM_X6AI_BASE_URL=https://api.x6.ai/v1
LLM_X6AI_API_KEY=sk-your-own-key
LLM_X6AI_MODELS=anthropic/claude-haiku-5-5-discount
```

#### 任意自定义中转站（One-API / New-API / 自建代理）

任意带自定义 `Base URL` 的 OpenAI 兼容网关均自动支持直接填写原始模型 ID（如 `claude-sonnet-4-6`、`Qwen/Qwen3-235B`、`anthropic/claude-sonnet-4-6`），无需加 `openai/` 前缀（既有 `openai/<model>` 写法继续 100% 兼容）；Base URL 只填到 `/v1` 等入口路径，不要多拼 `/chat/completions`。

```env
LLM_CHANNELS=custom
LLM_CUSTOM_PROTOCOL=openai
LLM_CUSTOM_BASE_URL=https://your-relay.example.com/v1
LLM_CUSTOM_API_KEY=sk-your-key
LLM_CUSTOM_MODELS=claude-sonnet-4-6,Qwen/Qwen3-235B
```

## GitHub Actions 环境变量映射

`.github/workflows/00-daily-analysis.yml` 仅透传显式声明的字段：

- **必须放 Secrets**：`MODELFLARE_KEY`、`*_API_KEY`、`*_API_KEYS`、`LLM_<CHANNEL>_API_KEY`、`LLM_<CHANNEL>_API_KEYS`、`AZURE_API_KEY`、`AZURE_AD_TOKEN`、`COHERE_API_KEY`、`HF_TOKEN`、`VERTEXAI_API_KEY`、`LLM_USAGE_HMAC_SECRET`（含敏感值的 `LLM_<CHANNEL>_EXTRA_HEADERS` / `LITELLM_CONFIG_YAML` 也建议放 Secrets）。
- **可放 Variables 或 Secrets**：`LLM_CHANNELS`、`LLM_<CHANNEL>_PROTOCOL`、`LLM_<CHANNEL>_API_SURFACE`、`LLM_<CHANNEL>_BASE_URL`、`LLM_<CHANNEL>_MODELS`、`LLM_<CHANNEL>_ENABLED`、`LITELLM_MODEL`、`LITELLM_FALLBACK_MODELS`、`AGENT_LITELLM_MODEL`、`VISION_MODEL`、`AZURE_API_BASE`、`AZURE_API_VERSION`、`VERTEXAI_PROJECT`、`VERTEXAI_LOCATION`。
- **内置渠道槽位**：`custom`、`modelflare`、`primary`、`secondary`、`x6ai`、`aihubmix`、`anspire`、`deepseek`、`dashscope`、`zhipu`、`moonshot`、`minimax`、`volcengine`、`siliconflow`、`openrouter`、`requesty`、`gemini`、`anthropic`、`openai`、`ollama`、`hermes`。任意自定义中转站直接使用 `LLM_CHANNELS=custom` 即可免改 workflow。

## 连接测试诊断与常见错误

| `details.reason` / `hint_code` | 常见原因 | 建议处理 |
| --- | --- | --- |
| `missing_api_key` | API Key 为空 | 填入有效 Key（本地 Ollama 除外）。 |
| `api_key_rejected` | 上游返回 401 / 403 | 重新核对 API Key、项目权限与模型开通状态。 |
| `insufficient_balance` / `quota_exceeded` / `rate_limit` | 余额不足、配额耗尽或触发 RPM/TPM 限流 | 检查账单/配额，降低并发或配置备用模型。 |
| `hint_code=missing_v1` | 返回 HTML 或 404，通常 Base URL 缺少 `/v1` | 修正 Base URL 至兼容入口（如 `https://.../v1`），勿多拼 `/chat/completions`。 |
| `hint_code=responses_unsupported` | 网关不支持 `/responses` 或路径冲突 | 将 `API Surface` 改回 `chat_completions`。 |
| `hint_code=waf_blocked` | Cloudflare / WAF 拦截（403），非 Key 错误 | 检查代理出口 IP 或联系中转站管理员。 |
| `hint_code=unknown_model` / `model_access_denied` | 模型 ID 错误、被禁用或当前 Key 无权访问 | 点击「获取模型」核对精确名称，或在控制台开通该模型。 |
| `hint_code=missing_base_url` | 自定义渠道或兼容协议未填 Base URL | 补齐 Base URL 后重试。 |
| `hint_code=gateway_required` | Bedrock 区域或渠道配置不完整，或尝试直连 SageMaker | Bedrock 支持 [API 密钥或 IAM SigV4](LLM_CONFIG_GUIDE.md#选择-bedrock-接口)。临时渠道测试需填写区域端点和 API 密钥。SageMaker 请通过 `LLM_CHANNELS=custom` 接入兼容网关。 |
| `hint_code=vertex_auth_dependency_missing` | Vertex AI GCP ADC 缺少可选依赖 `google-auth` | 执行 `pip install google-auth`，或改用 `VERTEXAI_API_KEY`。 |
| `hint_code=missing_vertex_project` | Vertex AI ADC 模式缺少 `VERTEXAI_PROJECT` | 设置 `VERTEXAI_PROJECT`（或改用 `VERTEXAI_API_KEY`）。 |
| `capability_unsupported` | 当前模型/网关不支持所勾选的 JSON / tools / stream / vision 探针 | 换用支持对应能力的模型；检测结果不写回 `.env`，也不阻止保存。 |
| `timeout` / `dns_error` / `tls_error` / `connection_refused` | 网络连通性、代理或本地服务未启动 | 检查网络/代理设置、HTTPS 证书或本机服务端口。 |

## 运行时能力检测边界

- JSON / tools / stream / vision 能力检测需在 Web 设置页手动勾选触发，会产生真实 LLM 请求与相应费用。
- 检测结果仅代表当前账号、模型与端点的单次 best-effort 探测，不会写回 `.env`，也不会阻止保存配置。
