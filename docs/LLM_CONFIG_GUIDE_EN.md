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

### Native Cloud Providers (Azure / Cohere / Vertex AI / Amazon Bedrock)

- **Azure OpenAI / Azure AI Foundry** (zero extra deps; supports classic deployments, `/openai/v1`, Foundry `/models`, `api-key`, and Entra `AZURE_AD_TOKEN`):

  ```env
  AZURE_API_BASE=https://your-resource.openai.azure.com
  AZURE_API_KEY=your-azure-key
  AZURE_API_VERSION=2024-10-21
  LITELLM_MODEL=azure/your-deployment-name
  # For Azure AI Foundry models, use azure_ai/<model>
  ```

  **Automatic Entra tokens (optional):** Run `python -m pip install azure-identity` in DSA's Python environment, set `AZURE_USE_DEFAULT_CREDENTIAL=true`, and omit the API key and manual token. `azure/` uses `AZURE_API_BASE` (or `AZURE_OPENAI_ENDPOINT`); `azure_ai/` uses `AZURE_AI_API_BASE` first (then `AZURE_API_BASE`). Requests must match that exact origin on an official Azure HTTPS endpoint on port 443; redirects are not followed. For channels, use the `openai` protocol, explicitly prefix models with `azure/` or `azure_ai/`, and use a matching Base URL. Existing API keys, manual tokens, and supplied auth headers take precedence.

  Use `az login` locally or an authorized managed identity on Azure. The identity needs model inference permission on the target resource. Classic and Foundry `/models` use `https://cognitiveservices.azure.com/.default`; `/openai/v1` (including Responses) uses `https://ai.azure.com/.default`. `--doctor` checks configuration offline; the channel test can verify token acquisition and inference. Stock Docker images, packaged desktop builds, and GitHub Actions workflows do not install `azure-identity` or configure Azure sign-in. Install the dependency and configure identity in a runtime you manage.

  **Fetch Models** uses automatic tokens for eligible keyless channels. First enter an Azure-prefixed model and use a Base URL that supports `/models`, such as `/openai/v1` for Azure OpenAI. If token acquisition fails, the router records a failure for that deployment. Both non-streaming and streaming calls can switch to another deployment of the same model alias if retry attempts and time remain. To return to manual authentication, set `AZURE_USE_DEFAULT_CREDENTIAL=false` and use your existing Azure API key or `AZURE_AD_TOKEN`.

- **Cohere** (zero extra deps via Cohere's OpenAI-compatible endpoint):

  ```env
  COHERE_API_KEY=your-cohere-key
  LITELLM_MODEL=cohere/command-a-03-2025
  ```

- **Google Vertex AI** (supports Gemini and Claude on Vertex):
  - **Express API Key (zero extra deps)**: set `VERTEXAI_API_KEY=...` and `LITELLM_MODEL=vertex_ai/gemini-4-hydrogen`.
  - **GCP ADC / Service Account**: install optional `pip install google-auth`, then set `GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa.json`, `VERTEXAI_PROJECT=your-project`, `VERTEXAI_LOCATION=us-central1` (or `global`), and `LITELLM_MODEL=vertex_ai/gemini-4-hydrogen` (or `vertex_ai/claude-sonnet-4-6`).

- **Amazon Bedrock** supports Runtime and Mantle using a Bedrock API key or AWS credentials.

  ```env
  AWS_REGION=us-west-2
  AWS_BEARER_TOKEN_BEDROCK=your-bedrock-api-key
  LITELLM_MODEL=bedrock/openai.gpt-oss-20b-1:0
  ```

  The resolver checks `AWS_REGION` then `AWS_DEFAULT_REGION`. For Mantle use `bedrock_mantle/openai.gpt-oss-20b`. Check the model ID and path in the selected Region. In channel settings choose `openai`, enter the prefixed model and a channel key, and use `https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1` or `https://bedrock-mantle.us-west-2.api.aws/v1`. Some Mantle models require `/openai/v1`. Enter Runtime model IDs manually because Runtime has no OpenAI model list.
  Mantle discovery uses `/v1/models` for both base paths. Keep the returned `bedrock_mantle/` prefix when saving. Discovered Claude IDs also include `messages/`. On a Responses channel select compatible models only.
  For Runtime GPT-OSS, complete leading `<reasoning>` blocks are removed in both reply modes. Incomplete blocks and literal tags later in the answer are preserved.

  API-key calls to Chat Completions, Responses and Messages need no AWS packages.
  For IAM or streaming InvokeModel and Converse, run `pip install "botocore>=1.39"`.
  [AWS documents SigV4 for Runtime Chat Completions](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html).
  For IAM, set `AWS_REGION` and
  `BEDROCK_USE_AWS_CREDENTIALS=true`, and omit the API key. The native
  transport signs each request with SigV4 using the AWS credential chain
  (environment, profile or role). API keys take precedence. Unsaved web
  channel tests cannot use ambient IAM credentials. SageMaker still needs
  an OpenAI-compatible relay via `LLM_CHANNELS=custom`.

  For a named profile, start DSA with `AWS_PROFILE=my-profile`. For IAM Identity Center, first run `aws sso login --profile my-profile` in a terminal. DSA does not launch interactive sign-in. Restart DSA after switching profiles. Enable IAM only when everyone using the service may invoke models under that identity. Agent skills can use the same authorized role.

  Use a direct `LITELLM_MODEL` for IAM. An enabled Bedrock channel needs its own key even if the host has credentials. The configuration API masks the saved `AWS_BEARER_TOKEN_BEDROCK`. A generation-backend test uses the draft key and region without saving them. A draft cannot grant access to host IAM.

  When testing an unsaved Bedrock channel, enter its regional URL and key. The test does not inherit the server's region. If an enabled channel is rejected (for example, a Messages model was added to a Responses channel), its native aliases cannot silently switch to the host's region, API key or IAM role. Correct the channel or disable it before using those aliases directly. Independently configured fallback models remain available to the Agent.

### Bedrock API selection

Set `LITELLM_MODEL` to the service, API prefix and model ID. Without an API prefix the adapter uses Chat Completions. These examples use `us-east-1`.

| Service | API | Model setting |
| --- | --- | --- |
| Runtime | InvokeModel / InvokeModelWithResponseStream | `bedrock/invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Runtime | Converse / ConverseStream | `bedrock/converse/us.amazon.nova-lite-v1:0` |
| Runtime | Chat Completions | `bedrock/chat/openai.gpt-oss-20b-1:0` |
| Runtime | Responses | `bedrock/responses/us.openai.gpt-5.4` |
| Runtime | Messages | `bedrock/messages/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Mantle | Chat Completions | `bedrock_mantle/chat/openai.gpt-oss-20b` |
| Mantle | Responses | `bedrock_mantle/responses/openai.gpt-oss-20b` |
| Mantle | Messages | `bedrock_mantle/messages/anthropic.claude-haiku-4-5` |

For a direct regional endpoint, set `LLM_<CHANNEL>_API_SURFACE=responses` on an `openai` channel. Both `bedrock_mantle/openai.gpt-5.4` and `bedrock_mantle/responses/openai.gpt-5.4` work. Do not combine this setting with `chat/`, `messages/`, `invoke/` or `converse/`.

For a third-party OpenAI-compatible gateway, enter the full ID returned by the gateway, including any `bedrock/` or `bedrock_mantle/` prefix. For example, the gateway model `bedrock/us.amazon.nova-lite-v1:0` has the primary model alias `openai/bedrock/us.amazon.nova-lite-v1:0`. Requests send the original ID and the channel key to the gateway.

For Chat Completions and Responses, a single Mantle channel can serve both hosted GPT and GPT-OSS models. Whether the channel URL ends in `/v1` or `/openai/v1`, the client selects `/openai/v1` for hosted GPT-5 and GPT-6 models and `/v1` for GPT-OSS on each request.

For GPT-OSS 20B and [120B](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-120b.html), use Runtime Chat Completions or Mantle Responses. On Runtime, the client rejects both the `responses/` prefix and the channel setting `API_SURFACE=responses` for these models before sending a request. For example, switch from `bedrock/openai.gpt-oss-20b-1:0` to `bedrock_mantle/responses/openai.gpt-oss-20b` to use Responses.

For image input, try `us.openai.gpt-5.4` on Runtime or `openai.gpt-5.4` on Mantle. GPT-OSS accepts text only. Check the AWS model cards for [GPT-5.4](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-54.html) and [GPT-OSS 20B](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-20b.html) for supported regions, model IDs and API paths.

`bedrock/invoke/` accepts model IDs, foundation model ARNs and system-defined inference profile ARNs that identify Claude or Nova. The client rejects other targets before sending a request. For other model families or application profiles with opaque IDs, use `bedrock/converse/` followed by the model ID or ARN if the model supports Converse.

Use a model that supports the requested tools and image inputs. All eight APIs support regular or streamed generation. Responses requests set `store=false`. Usage telemetry preserves cache reads and writes when reported by Claude or Converse.

Converse delivers tool calls to the Agent only on a tool-use stop. Malformed output, malformed tool use, filtering, refusal and guardrail intervention report the service's stop reason and discard pending calls. With [Claude extended thinking](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-extended-thinking.html), Messages and Claude InvokeModel preserve the signed and redacted blocks in order when returning tool results to the same model, including after a streamed reply.

Both Responses configuration styles use the same serializer, preserve caller token limits and replay reasoning items with tool history. For [structured output](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html) on compatible Claude or Converse routes, use `response_format.type=json_schema` with an explicit schema. These routes reject plain `json_object` mode. Nova InvokeModel rejects structured output. The screening ranker can fall back to its prompt-based JSON instructions.

Run `python main.py --doctor` to check routing and credentials offline. It cannot establish AWS model access. Run `python scripts/check_env.py --llm` for a **billable** test analysis. It uses the configured model and fallback policy, requires no Google connectivity check and exits nonzero on failure.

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
VISION_MODEL=openai/gpt-6.2-sol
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

- **Automatic strict-temperature handling**: `LLM_TEMPERATURE` (default `0.7`) is never rewritten in `.env`; at request time DSA adapts `kimi-k2.6` (`1.0`/`0.6`), omits `temperature` for `GPT-5`/`GPT-6`/`o`-series and `Claude 5+` models (including YAML deployment-level default `temperature`, while preserving caller temperature when a mixed-provider alias fails over to a standard model), and repairs explicit upstream unsupported/deprecated parameter errors (e.g. `temperature`, `top_k`) once per request.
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
| `hint_code=gateway_required` | Incomplete Bedrock region or channel settings, or a direct SageMaker connection | Set the Bedrock region and supply an API key or enable `BEDROCK_USE_AWS_CREDENTIALS=true` at runtime. Unsaved channel tests require a regional endpoint and an API key. For SageMaker, use a compatible gateway via `LLM_CHANNELS=custom`. |
| `hint_code=vertex_auth_dependency_missing` | Vertex AI GCP ADC used without `google-auth` | Run `pip install google-auth`, or switch to `VERTEXAI_API_KEY` (Vertex Express). |
| Ollama returns 404 | Ollama URL placed in `OPENAI_BASE_URL` | Use `OLLAMA_API_BASE=http://127.0.0.1:11434` or `LLM_CHANNELS=ollama`. |
