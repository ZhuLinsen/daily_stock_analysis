# LLM Configuration Guide

`daily_stock_analysis` runs on a built-in **native HTTPX + SSE transport engine** with **zero** `litellm`, `openai`, or `orjson` SDK dependencies. It natively supports official APIs, arbitrary third-party relays (One-API / New-API / aggregators), cloud providers (Azure OpenAI / Foundry, Cohere, Google Vertex AI), and local servers (Ollama / vLLM / LM Studio / Hermes).

> **Backward compatibility**: Existing `.env` files (`LITELLM_MODEL`, `LITELLM_FALLBACK_MODELS`, `AGENT_LITELLM_MODEL`, `LITELLM_CONFIG` YAML, `LLM_CHANNELS`, and legacy provider keys) continue to work automatically without migration. See [Provider Configuration Guide](./llm-providers.md) for provider presets and diagnostics, and [Native HTTPX Transport](./llm-native-transport.md) for wire-level protocol details.

---

## 1. 3-Line Quick Start (Recommended)

### Any Third-Party Relay / One-API / New-API / Proxy

Paste your relay URL, API key, and raw model ID directly (no `openai/` prefix needed):

```env
OPENAI_BASE_URL=https://your-relay.example.com/v1
OPENAI_API_KEY=sk-your-key
OPENAI_MODEL=claude-sonnet-4-6   # or gpt-4o-mini, Qwen/Qwen3-235B, anthropic/claude-sonnet-4-6
```

### Single Official Provider (1 Line)

```env
DEEPSEEK_API_KEY=sk-xxx          # defaults to deepseek/deepseek-flash
# Or pick one:
# GEMINI_API_KEY=AIza...
# ANTHROPIC_API_KEY=sk-ant-...
# OPENAI_API_KEY=sk-...
# MODELFLARE_KEY=sk-...          # defaults to https://modelflare.dev/v1 + openai/gpt-6.1-sol
# ANSPIRE_API_KEYS=sk-...        # shared search + fallback LLM key
```

### Web Settings UI

Open **Settings → AI Model**, choose a preset under **Quick Add Channel**, enter your Base URL (for relays/local servers), API key, and models (OpenAI-compatible providers support one-click **Discover Models**), then click **Test Connection**.

---

## Use a ChatGPT plan for single-stock reports and Ask Stock

1. On macOS, run `python -m pip install -r requirements-chatgpt.txt` in the DSA Python environment. Set `ADMIN_AUTH_ENABLED=true`, start `python main.py --serve-only --host 127.0.0.1`, open the local address shown in the terminal, and sign in to DSA. Restart DSA after installing the optional dependency or enabling administrator authentication while DSA is running.
2. In Settings → AI Models, connect ChatGPT and grant permission to use your plan in the browser. If the page asks for plan permission after sign-in, complete that authorization first.
3. On Home or Ask Stock, choose **ChatGPT plan** as the model source. Use the adjacent selector to pick or switch models from the current account. The browser restores your last choice when the connection still matches and its model list still contains that model.
4. Ask Stock previews the target account and up to 20 visible messages above the input. **Confirm and send** approves that preview for the current turn. If the conversation or connection changes, review the refreshed preview before sending again. Opening Ask Stock from a report carries over the stock shown on the page. The previous report text stays out of the request.

ChatGPT Ask Stock tools use public quotes, fundamentals, technical indicators and news for the confirmed stock. Portfolio and account tools are available under **Current configuration**.

The ChatGPT source uses your plan allowance and reports failures on the page. Choose **Current configuration** for your existing API keys. This release supports local, manually submitted single-stock reports and single-agent Ask Stock. It sends no external notifications for ChatGPT reports.

To use both ChatGPT single-stock reports and Ask Stock, remove or comment out `AGENT_MODE`. Setting it to `true` or selecting a report strategy enables Agent reports and makes the ordinary ChatGPT report unavailable for that request. Setting `AGENT_MODE=false` or `AGENT_MODE=` disables Ask Stock.

If usage is paused, check it in ChatGPT and choose **I checked usage. Try again** in DSA model settings. Resubmit any request that was paused before it was sent. For credential storage errors, follow the prompt to check the local directory or restart DSA. **Recheck connection** contacts the local DSA service and can finish local recovery. Use **Refresh models** after recovery. Disconnect in Settings before disabling the integration. If remote revocation is unconfirmed, check that account's authorization in ChatGPT settings. Reauthorizing a verified account reuses its registration on the same host.

If ChatGPT renewal is unavailable, check the connection status. If it still shows as authorized, try again later. If DSA cannot confirm the renewal outcome, reauthorize or disconnect that account.

---

## 2. Multi-Channel Mode (`LLM_CHANNELS`, Recommended for Multiple Models)

Configure multiple providers, key rotation, and automatic fallbacks:

```env
LLM_CHANNELS=deepseek,custom

# Channel 1: Official DeepSeek
LLM_DEEPSEEK_PROTOCOL=deepseek
LLM_DEEPSEEK_BASE_URL=https://api.deepseek.com
LLM_DEEPSEEK_API_KEY=sk-deepseek-xxx
LLM_DEEPSEEK_MODELS=deepseek-flash,deepseek-v4-pro

# Channel 2: Any OpenAI-compatible relay (comma-separated keys rotate evenly)
LLM_CUSTOM_PROTOCOL=openai
LLM_CUSTOM_BASE_URL=https://your-relay.example.com/v1
LLM_CUSTOM_API_KEYS=sk-key-1,sk-key-2
LLM_CUSTOM_MODELS=claude-sonnet-4-6,Qwen/Qwen3-235B

# Primary / optional Agent-only primary / fallback models
LITELLM_MODEL=deepseek/deepseek-flash
AGENT_LITELLM_MODEL=deepseek/deepseek-v4-pro
LITELLM_FALLBACK_MODELS=openai/claude-sonnet-4-6
```

- **OpenAI Responses API**: set `LLM_<CHANNEL>_API_SURFACE=responses` only for models requiring `/responses` (default is `chat_completions`). Keep Chat and Responses in separate channels with distinct aliases.
- **Custom headers**: pass gateway/tenant headers via `LLM_<CHANNEL>_EXTRA_HEADERS={"X-Tenant":"demo"}`.
- **Priority rule**: `YAML > LLM_CHANNELS > single-provider keys`. When `LLM_CHANNELS` is set, standalone keys such as `OPENAI_API_KEY` or `DEEPSEEK_API_KEY` are ignored.

### Native Cloud Providers (Azure / Cohere / Vertex AI) & Bedrock Gateway

- **Azure OpenAI / Azure AI Foundry** (zero extra deps; supports classic deployments, `/openai/v1`, Foundry `/models`, `api-key`, and Entra `AZURE_AD_TOKEN`):

  ```env
  AZURE_API_BASE=https://your-resource.openai.azure.com
  AZURE_API_KEY=your-azure-key
  AZURE_API_VERSION=2024-10-21
  LITELLM_MODEL=azure/your-deployment-name
  # For Azure AI Foundry models, use azure_ai/<model>
  ```

- **Cohere** (zero extra deps via Cohere's OpenAI-compatible endpoint):

  ```env
  COHERE_API_KEY=your-cohere-key
  LITELLM_MODEL=cohere/command-a-03-2025
  ```

- **Google Vertex AI** (supports Gemini and Claude on Vertex):
  - **Express API Key (zero extra deps)**: set `VERTEXAI_API_KEY=...` and `LITELLM_MODEL=vertex_ai/gemini-2.5-pro`.
  - **GCP ADC / Service Account**: install optional `pip install google-auth`, then set `GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa.json`, `VERTEXAI_PROJECT=your-project`, `VERTEXAI_LOCATION=us-central1` (or `global`), and `LITELLM_MODEL=vertex_ai/gemini-2.5-pro` (or `vertex_ai/claude-sonnet-4-6`).

- **AWS Bedrock / SageMaker**: direct AWS IAM SigV4 is not built in. Connect via an OpenAI-compatible endpoint or relay using `LLM_CHANNELS=custom` (`LLM_CUSTOM_BASE_URL`, `LLM_CUSTOM_API_KEY`, `LLM_CUSTOM_MODELS`).

### Local Models (Ollama / Hermes)

- **Ollama (no API key required)**:

  ```env
  LLM_CHANNELS=ollama
  LLM_OLLAMA_BASE_URL=http://127.0.0.1:11434
  LLM_OLLAMA_MODELS=qwen3:8b,llama3.2
  LITELLM_MODEL=ollama/qwen3:8b
  ```

  > Single-model shorthand: `OLLAMA_API_BASE=http://127.0.0.1:11434` + `LITELLM_MODEL=ollama/qwen3:8b`. Do not put Ollama's URL in `OPENAI_BASE_URL`.

- **Hermes Local HTTP Generation** (reserved channel name; loopback `/v1` regular analysis/JSON only; no streaming, tools, or Vision):

  ```env
  LLM_CHANNELS=hermes
  LLM_HERMES_PROTOCOL=openai
  LLM_HERMES_BASE_URL=http://127.0.0.1:8642/v1
  LLM_HERMES_API_KEY=sk-local-hermes
  LLM_HERMES_MODELS=hermes-agent
  LITELLM_MODEL=openai/hermes-agent
  ```

---

## 3. Advanced YAML Routing (`LITELLM_CONFIG`) & GitHub Actions

For fine-grained multi-deployment routing, `os.environ/VAR` secret expansion, or per-model `extra_body`, configure a YAML file (highest priority):

```env
LITELLM_CONFIG=./litellm_config.yaml
LITELLM_MODEL=my-smart-model
```

Example `litellm_config.yaml` (see `docs/examples/litellm_config.example.yaml` for more):

```yaml
model_list:
  - model_name: my-smart-model
    litellm_params:
      model: deepseek/deepseek-flash
      api_base: https://api.deepseek.com
      api_key: "os.environ/DEEPSEEK_API_KEY"
  - model_name: ollama/qwen3:8b
    litellm_params:
      model: ollama/qwen3:8b
      api_base: http://127.0.0.1:11434
```

**GitHub Actions**: `.github/workflows/00-daily-analysis.yml` forwards all standard channel slots (including `custom`, `modelflare`, `deepseek`, `aihubmix`, `openai`, `anthropic`, `gemini`, `x6ai`, `openrouter`, `requesty`, `dashscope`, `zhipu`, `moonshot`, `minimax`, `volcengine`, `siliconflow`, `ollama`), native cloud env vars (`AZURE_*`, `COHERE_API_KEY`, `VERTEXAI_*`), and `LITELLM_CONFIG_YAML`. Store all `*_API_KEY` / `*_API_KEYS` values in **Repository Secrets**; non-sensitive fields can live in **Variables**.

---

## 4. Vision Model Configuration

Used for extracting stock codes from uploaded screenshots (falls back to the primary model or `VISION_PROVIDER_PRIORITY` if unset):

```env
VISION_MODEL=openai/gpt-6.1-sol
VISION_PROVIDER_PRIORITY=gemini,anthropic,openai
```

---

## 5. Local CLI Generation Backends (Experimental / Opt-in)

Regular analysis and market review default to the built-in native HTTPX transport (`GENERATION_BACKEND=litellm`). You may explicitly opt into `codex_cli`, `claude_code_cli`, or `opencode_cli` (`OPENCODE_CLI_MODEL` is optional):

```env
GENERATION_BACKEND=litellm                  # optional: codex_cli | claude_code_cli | opencode_cli
GENERATION_FALLBACK_BACKEND=litellm         # blank locally disables fallback; in Actions set equal to primary
GENERATION_BACKEND_TIMEOUT_SECONDS=300
GENERATION_BACKEND_MAX_OUTPUT_BYTES=1048576
LOCAL_CLI_BACKEND_MAX_CONCURRENCY=1
AGENT_BACKEND=auto                          # Ask-Stock Agent supports auto | litellm only (CLIs are generation-only)
```

> Local CLI backends are not offline models, and Docker / GitHub-hosted runners do not include your local CLI login state. DSA enforces a minimal subprocess environment allowlist and strips provider credentials.

---

## 6. Parameter Adaptation, Context Compression & Telemetry

- **Automatic strict-temperature handling**: `LLM_TEMPERATURE` (default `0.7`) is never rewritten in `.env`; at request time DSA adapts `kimi-k2.6` (`1.0`/`0.6`), omits `temperature` for `GPT-5`/`o`-series models, and repairs explicit upstream unsupported-parameter errors once per request.
- **Usage HMAC & Prompt Cache** (optional): `LLM_USAGE_HMAC_SECRET` (auto-generates `.llm_usage_hmac_secret` locally when unset), `LLM_PROMPT_CACHE_TELEMETRY_ENABLED=true`, `LLM_PROMPT_CACHE_HINTS_ENABLED=false`, `LLM_PROMPT_CACHE_DIAGNOSTICS_LEVEL=off`.

### Ask-Stock Visible Context Compression

By default, Ask-Stock injects the latest 20 visible messages. To reduce token usage on long sessions (compressing only visible `user`/`assistant` text turns without altering in-turn tool calls or thinking-block replay), enable:

```env
AGENT_CONTEXT_COMPRESSION_ENABLED=true
AGENT_CONTEXT_COMPRESSION_PROFILE=balanced   # cost (6000/2) | balanced (12000/4) | long_context_raw_first (24000/6)
# Leave blank to inherit the profile preset; set explicitly to override
AGENT_CONTEXT_COMPRESSION_TRIGGER_TOKENS=
AGENT_CONTEXT_PROTECTED_TURNS=
```

---

## 7. Diagnostics & Troubleshooting

```bash
python main.py --doctor            # Offline check of config, native routes, storage, and notifications
python scripts/check_env.py --llm  # Live minimal LLM request to verify connectivity and quota
```

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| Primary model not configured | Missing API key or empty `LLM_CHANNELS` model list | Verify API key and `LITELLM_MODEL` / `LLM_<CHANNEL>_MODELS`; do not mix single-key mode with `LLM_CHANNELS`. |
| HTTP 404 or HTML body (`hint_code=missing_v1`) | Missing `/v1` in Base URL or extra `/chat/completions` | Set Base URL to the provider root (e.g. `https://your-relay.example.com/v1`). |
| HTTP 403 blocked (`hint_code=waf_blocked`) | Blocked by Cloudflare / WAF, not an invalid key | Check egress proxy IP or contact your relay administrator. |
| `hint_code=responses_unsupported` | Relay does not expose `/responses` | Switch channel `API Surface` back to `chat_completions`. |
| `hint_code=gateway_required` | Direct `bedrock/` or `sagemaker/` prefix used | Connect via an OpenAI-compatible endpoint or relay using `LLM_CHANNELS=custom`. |
| `hint_code=vertex_auth_dependency_missing` | Vertex AI GCP ADC used without `google-auth` | Run `pip install google-auth`, or switch to `VERTEXAI_API_KEY` (Vertex Express). |
| Ollama returns 404 | Ollama URL placed in `OPENAI_BASE_URL` | Use `OLLAMA_API_BASE=http://127.0.0.1:11434` or `LLM_CHANNELS=ollama`. |
