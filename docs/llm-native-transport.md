# Native HTTPX + SSE Transport Architecture

`daily_stock_analysis` routes **all** LLM calls—stock analysis, Ask-Stock Agent, stock screening, Vision extraction, market review, and Channel Test—directly over a built-in native `httpx` + SSE transport engine (`src/llm/transport.py`, `src/llm/native_engine.py`, `src/llm/native_resolve.py`).

There is **zero** `litellm`, `openai`, or `orjson` SDK dependency in `requirements.txt`, Docker images, GitHub Actions, or desktop builds (`tiktoken<0.12` remains pinned in `requirements.txt` solely as a transitive dependency of `tavily-python`, Issue #537, with zero direct imports in repository code).

> **Backward compatibility**: Existing `.env` files (`LLM_CHANNELS`, `LITELLM_MODEL`, `LITELLM_FALLBACK_MODELS`, `LITELLM_CONFIG` YAML, legacy provider keys, and `GENERATION_BACKEND=litellm`) continue working automatically without migration. Legacy `LLM_TRANSPORT_MODE` is deprecated, emits a one-time warning if set to a non-native value, and is ignored.

## Supported Protocols & Cloud Providers

| Protocol / Provider | Wire Contract & Auth | Extra Dependencies |
| --- | --- | --- |
| **OpenAI Chat (`openai_chat`)** | `POST /chat/completions`; `Authorization: Bearer <key>`; JSON + SSE ending with `[DONE]`. Works with OpenAI, DeepSeek, OpenRouter, AIHubmix, Modelflare, x6.ai, SiliconFlow, Requesty, DashScope, Zhipu, Moonshot, MiniMax, Volcengine, Groq, xAI, Mistral, Together, Fireworks, Perplexity, Cerebras, DeepInfra, Hugging Face Inference Providers (`HF_TOKEN`, including `huggingface/<provider>/<org>/<model>`), SambaNova, Novita, Nebius, NVIDIA NIM, Hyperbolic, Featherless, Friendli, Chutes, Ollama, vLLM, LM Studio, Hermes, and any One-API / New-API relay. | None |
| **OpenAI Responses (`openai_responses`)** | `POST /responses`; `Authorization: Bearer <key>`; `store=false` default + `include: ["reasoning.encrypted_content"]`; SSE ending with `response.completed` / `response.incomplete`. | None |
| **Anthropic Messages (`anthropic`)** | `POST /v1/messages`; `x-api-key` + `anthropic-version: 2023-06-01` (overrideable to Bearer via `EXTRA_HEADERS`); ordered `thinking` + `text` + `tool_use` blocks; SSE ending with `message_stop`. | None |
| **Google Gemini REST (`gemini`)** | `POST /v1beta/models/{model}:generateContent` / `:streamGenerateContent?alt=sse`; `x-goog-api-key`; `systemInstruction`, `contents`, `inlineData`, `thoughtSignature`. | None |
| **Azure OpenAI & Azure AI Foundry (`azure/`, `azure_ai/`)** | Classic Azure OpenAI (`{base}/openai/deployments/{deployment}/chat/completions?api-version=...`), Azure v1 (`{base}/openai/v1/chat/completions`), Azure Responses (`{base}/openai/v1/responses`), and Azure AI Foundry (`{base}/models/chat/completions`). Supports `api-key`, origin-bound Entra tokens, and opt-in `AZURE_USE_DEFAULT_CREDENTIAL` for the configured official HTTPS origin. | `azure-identity` only for automatic Entra tokens |
| **Cohere (`cohere/`, `cohere_chat/`)** | Native OpenAI-compatible endpoint `https://api.cohere.ai/compatibility/v1/chat/completions` with `Authorization: Bearer <COHERE_API_KEY>`. | None |
| **Google Vertex AI (`vertex_ai/`, `vertex_ai_beta/`)** | Gemini models (`:generateContent` / `:streamGenerateContent?alt=sse`), Claude on Vertex (`:rawPredict` / `:streamRawPredict` with `anthropic_version: "vertex-2023-10-16"`), and `/endpoints/openapi` OpenAI-compatible models. Supports **Vertex Express API Key** (`VERTEXAI_API_KEY`, zero extra deps) and **GCP ADC / Service Account** (`VERTEXAI_PROJECT` + `VERTEXAI_LOCATION` + `GOOGLE_APPLICATION_CREDENTIALS`). Ambient ADC / `VERTEXAI_API_KEY` are strictly bound to official `*.aiplatform.googleapis.com` HTTPS origins. | None for Express API key; optional `pip install google-auth` for GCP ADC |
| **AWS Bedrock, SageMaker & Retired Proprietary SDK Providers** | Direct AWS IAM SigV4 (`bedrock*`, `sagemaker*`) and legacy proprietary non-OpenAI-compatible providers (`replicate`, `watsonx*`, `aleph_alpha`, `nlp_cloud`, `palm`, `ai21`, `azure_text`) are **not** built in. Connect via an OpenAI-compatible endpoint or relay using `LLM_CHANNELS=custom` (`LLM_CUSTOM_BASE_URL`, `LLM_CUSTOM_API_KEY`, `LLM_CUSTOM_MODELS`). Direct `bedrock/` or `sagemaker/` prefixes fail closed with `NativeConfigError(error_code="unsupported_provider_requires_gateway")`. | None |

## Deterministic Protocol Precedence & Opaque Wire Models

`src/llm/native_resolve.py` (`resolve_deployment()`) is the single shared resolver used across analyzer, Agent, Vision, screening, Doctor, and Test Channel:

1. **Gateway-only providers (`bedrock*`, `sagemaker*`) & unsupported text-only endpoints (`azure_text`)**: fail closed with actionable `NativeConfigError` (`unsupported_provider_requires_gateway` / `unsupported_text_completions`).
2. **Native cloud providers**: `vertex_ai` / `vertex_ai_beta` (Express API key or GCP ADC), `azure` / `azure_ai` (classic deployment, `/openai/v1`, Foundry `/models`), and `cohere` / `cohere_chat`.
3. **Explicit `wire_protocol`**: `openai_chat`, `openai_responses`, `anthropic`, `gemini`.
4. **Explicit API surface**: `model_info.dsa_api_surface` / `api_surface` (`chat_completions` → `openai_chat`; `responses` → `openai_responses`).
5. **Responses encoding or path**: `responses/<model>`, `openai/responses/<model>`, or `api_base` ending in `/responses` → `openai_responses`.
6. **Canonical wire prefix**: strips **at most one** leading canonical provider prefix (`openai/`, `anthropic/`, `gemini/`, `deepseek/`, `openrouter/`, `ollama/`, `groq/`, `xai/`, `together_ai/`, `fireworks_ai/`, `mistral/`, `perplexity/`, `moonshot/`, `dashscope/`, `minimax/`, `volcengine/`, `zai/`). Organization/vendor namespaces (`Qwen/...`, `deepseek-ai/...`, `anthropic/...` behind an OpenAI relay) are **never** stripped.
7. **`api_base` host/path rules**: `/v1beta/openai` or `/openai` → `openai_chat`; `api.anthropic.com` or `.../messages` → `anthropic`; `generativelanguage.googleapis.com` or `:generateContent` → `gemini`; any other custom URL → `openai_chat`.
8. **No model-name Responses auto-hijack**: `gpt-5`, `o3`, `o4`, and `codex` default to `openai_chat` unless `responses` is explicitly selected via surface, encoding, or `/responses` URL.

Fail-closed & origin-bound credential guarantees:
- Non-`openai` providers without a verified default base URL (`custom`, `openai_compatible`, `vllm`, `hosted_vllm`, `lm_studio`, unknown prefixes) fail closed with **zero HTTP requests** instead of defaulting to `api.openai.com`.
- `os.environ/VAR` references in `api_key`, `api_base`, `base_url`, and `extra_headers` are expanded centrally; unset endpoint env vars fail closed.
- Provider env keys and `extra_headers` stay strictly origin-bound (`scheme + host + port`), and cross-origin HTTP 302 redirects are blocked with `follow_redirects=False`.

### MiniMax M4

Select `MiniMax-M4` in the MiniMax channel for text, images and tools. In a `LITELLM_CONFIG` YAML deployment, set `litellm_params.reasoning_effort` to `low`, `medium`, `high`, `xhigh` or `max`. Omitting the parameter uses MiniMax's `max` default. M4 always uses adaptive thinking, including when reusing a Messages configuration that previously disabled thinking. For Messages, set the base URL to `https://api.minimax.io/anthropic` (international) or `https://api.minimax.cn/anthropic` (mainland). The native transport sends this level as `reasoning_effort` for Chat Completions, `output_config.effort` for Messages, or `reasoning.effort` for Responses. The context window is 1,000,000 tokens and the maximum output is 262,144 tokens. [MiniMax API reference](https://platform.minimax.io/docs/api-reference/text-anthropic-api)

## Three Third-Party Relay Modes

1. **OpenAI-Compatible Relay (`openai_chat` / `openai_responses`)**: works with One-API, New-API, OpenRouter, AIHubmix, Modelflare, x6.ai, SiliconFlow, Requesty, Cloudflare/Vercel AI Gateway, Ollama (`http://127.0.0.1:11434` auto-normalizes to `/v1/chat/completions`), vLLM, LM Studio, and Hermes no-proxy loopback. Preserves custom paths (`/v1`, `/api/v3`, `/api/paas/v4`, `/v6`, `/compatible-mode/v1`) and passes opaque model IDs (`claude-sonnet-4-6`, `Qwen/Qwen3-235B`, `anthropic/claude-sonnet-4`) verbatim.
2. **Anthropic Messages Proxy (`anthropic`)**: set `PROTOCOL=anthropic` with any custom `BASE_URL` (normalized cleanly to `/v1/messages` or `/messages` without duplicating `/v1`), preserving ordered `provider_blocks` (`thinking` + `text`) across multi-turn tool replay.
3. **Gemini REST Proxy (`gemini`)**: set `PROTOCOL=gemini` with any custom `BASE_URL` (auto-appends `/v1beta` when absent and merges `alt=sse` query-safely while preserving existing query parameters), preserving `functionCall.id` and `thoughtSignature`.

## Pool, SSE, Per-Alias Isolation & Diagnostics

- **Pool & Per-Alias Isolation (`src/llm/native_pool.py`, `src/llm/transport.py`)**: exact alias matching, equal-priority round-robin rotation (`priority=0` default), cooldown skip honoring numeric and HTTP-date `Retry-After`, total attempts capped at `1 + num_retries`, fail-fast on HTTP 400/413/422/404 and HTTP 200 HTML, and WAF/model-disabled HTTP 403 classified separately from bad API keys. An invalid deployment in one alias is isolated in `alias_errors` and never prevents sibling healthy aliases from running.
- **Deadline & Stream Ownership**: single monotonic deadline per logical call (respecting stock cancellation), cancellation checks inside the SSE chunk loop, closeable `NativeStreamWrapper` even when never iterated, BOM stripping, rejection of truncated EOF frames, and pooled `httpx.Client` cleanup on `reset_transport_cache()`.
- **Diagnostics**: `python main.py --doctor` validates all configured native routes (including Azure/Cohere/Vertex/Vision), reports `transport=native`, and emits a deprecation warning if legacy `LLM_TRANSPORT_MODE` is set. Usage audit records report `transport="native"`.
