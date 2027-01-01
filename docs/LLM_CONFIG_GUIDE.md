# LLM (大模型) 配置指南

本项目内置**原生 HTTPX + SSE 传输引擎**（零 `litellm` / `openai` / `orjson` SDK 依赖），统一支持主流官方 API、任意第三方中转站（One-API / New-API / 聚合代理）、原生云厂商（Azure OpenAI/Foundry、Cohere、Google Vertex AI）以及本地模型（Ollama / vLLM / LM Studio / Hermes）。

> **向前兼容说明**：既有 `.env` 中的 `LITELLM_MODEL`、`LITELLM_FALLBACK_MODELS`、`AGENT_LITELLM_MODEL`、`LITELLM_CONFIG` YAML、`LLM_CHANNELS` 及单厂商 Key 均自动生效，无需迁移。具体厂商模板与排障码见 [LLM 服务商配置指南](./llm-providers.md)，底层传输与协议规则见 [原生 HTTPX 传输说明](./llm-native-transport.md)。

---

## 1. 3 行极速上手（推荐）

### 第三方中转站 / One-API / New-API / 代理

直接填写中转站地址、Key 和原始模型 ID（无需手动加 `openai/` 前缀）：

```env
OPENAI_BASE_URL=https://your-relay.example.com/v1
OPENAI_API_KEY=sk-your-key
OPENAI_MODEL=claude-sonnet-4-6   # 或 gpt-4o-mini、Qwen/Qwen3-235B、anthropic/claude-sonnet-4-6
```

### 单一官方服务商（1 行 Key）

```env
DEEPSEEK_API_KEY=sk-xxx          # 默认使用 deepseek/deepseek-flash
# 或任选以下之一：
# GEMINI_API_KEY=AIza...
# ANTHROPIC_API_KEY=sk-ant-...
# OPENAI_API_KEY=sk-...
# MODELFLARE_KEY=sk-...          # 默认地址 https://modelflare.dev/v1，默认模型 openai/gpt-6.1-sol
# ANSPIRE_API_KEYS=sk-...        # 可同时用于搜索与 LLM 兜底
```

### Web 设置页可视化配置

启动服务后打开 **「设置 → AI 模型」**，在 **「快速添加渠道」** 选择预设，填入 Base URL（中转站/本地模型）、API Key 与模型（兼容 `/models` 的平台支持一键「获取模型」），点击 **「测试连接」** 即可验证。

---

## 2. 多渠道模式（`LLM_CHANNELS`，推荐进阶使用）

适合同时管理多个平台、多 Key 轮询与主备自动切换：

```env
LLM_CHANNELS=deepseek,custom

# 渠道 1：DeepSeek 官方
LLM_DEEPSEEK_PROTOCOL=deepseek
LLM_DEEPSEEK_BASE_URL=https://api.deepseek.com
LLM_DEEPSEEK_API_KEY=sk-deepseek-xxx
LLM_DEEPSEEK_MODELS=deepseek-flash,deepseek-v4-pro

# 渠道 2：任意自定义 OpenAI 兼容中转站（支持多 Key 逗号分隔轮询）
LLM_CUSTOM_PROTOCOL=openai
LLM_CUSTOM_BASE_URL=https://your-relay.example.com/v1
LLM_CUSTOM_API_KEYS=sk-key-1,sk-key-2
LLM_CUSTOM_MODELS=claude-sonnet-4-6,Qwen/Qwen3-235B

# 主模型 / Agent 专用主模型（可选）/ 备用模型
LITELLM_MODEL=deepseek/deepseek-flash
AGENT_LITELLM_MODEL=deepseek/deepseek-v4-pro
LITELLM_FALLBACK_MODELS=openai/claude-sonnet-4-6
```

- **OpenAI Responses API**：仅对声明为 Responses-only 的模型设置 `LLM_<CHANNEL>_API_SURFACE=responses`（默认 `chat_completions`）。同一渠道内只能使用同一种 API Surface，同一规范化模型别名不要跨渠道混用 Chat 与 Responses。
- **自定义请求头**：需要附加网关/租户头时可设置 `LLM_<CHANNEL>_EXTRA_HEADERS={"X-Tenant":"demo"}`。
- **互斥规则**：启用 `LLM_CHANNELS` 后，顶层零散的 `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `GEMINI_API_KEY` 等会被忽略（优先级：`YAML > LLM_CHANNELS > 单厂商 Key`）。

### 原生云厂商直连（Azure / Cohere / Vertex AI / Amazon Bedrock）

- **Azure OpenAI / Azure AI Foundry**（零额外依赖；支持 classic deployment、`/openai/v1` 与 Foundry `/models`，支持 `api-key` 或 `AZURE_AD_TOKEN`）：

  ```env
  AZURE_API_BASE=https://your-resource.openai.azure.com
  AZURE_API_KEY=your-azure-key
  AZURE_API_VERSION=2024-10-21
  LITELLM_MODEL=azure/your-deployment-name
  # Azure AI Foundry 模型使用 azure_ai/<model>
  ```

  **自动获取 Entra 令牌（可选）**：在运行 DSA 的 Python 环境安装 `python -m pip install azure-identity`，设置 `AZURE_USE_DEFAULT_CREDENTIAL=true`，并省略 API Key 和手动令牌。`azure/` 使用 `AZURE_API_BASE`（或 `AZURE_OPENAI_ENDPOINT`），`azure_ai/` 优先使用 `AZURE_AI_API_BASE`（否则使用 `AZURE_API_BASE`）；要求请求与相应配置严格同源，仅支持官方 Azure HTTPS 端点的 443 端口，不跟随重定向。渠道模式使用 `openai` 协议和显式 `azure/` 或 `azure_ai/` 模型前缀，Base URL 也必须同源。既有 API Key、手动令牌及请求认证头优先。

  本地可先 `az login`，Azure 上可使用已授权的托管身份；身份需要目标资源的模型推理权限。classic 和 Foundry `/models` 使用 `https://cognitiveservices.azure.com/.default`，`/openai/v1`（含 Responses）使用 `https://ai.azure.com/.default`。`--doctor` 只检查配置，渠道测试可验证实际取令牌与推理。默认 Docker 镜像、桌面发行包和 GitHub Actions 工作流不会安装 `azure-identity` 或配置 Azure 登录；如需自动认证，请在自管运行环境安装依赖并配置身份。

  设置页的「获取模型」会对符合上述条件的无 Key 渠道使用自动令牌（需先填写带 Azure 前缀的模型，并使用支持 `/models` 的 Base URL，例如 Azure OpenAI 的 `/openai/v1`）。同一模型别名配置了备用部署时，取令牌失败会计入当前部署的失败记录；普通和流式请求在剩余重试次数及总超时允许时可切换部署。若要恢复手动认证，设置 `AZURE_USE_DEFAULT_CREDENTIAL=false`，使用原有 Azure API Key 或 `AZURE_AD_TOKEN`。

- **Cohere**（零额外依赖，直连 Cohere OpenAI 兼容端点）：

  ```env
  COHERE_API_KEY=your-cohere-key
  LITELLM_MODEL=cohere/command-a-03-2025
  ```

- **Google Vertex AI**（支持 Gemini 与 Claude on Vertex）：
  - **Express API Key（零额外依赖）**：设置 `VERTEXAI_API_KEY=...` 与 `LITELLM_MODEL=vertex_ai/gemini-4-hydrogen`。
  - **GCP ADC / Service Account**：先安装可选认证包 `pip install google-auth`，再配置 `GOOGLE_APPLICATION_CREDENTIALS=/path/to/sa.json`、`VERTEXAI_PROJECT=your-project`、`VERTEXAI_LOCATION=us-central1`（或 `global`）与 `LITELLM_MODEL=vertex_ai/gemini-4-hydrogen`（Claude 模型示例：`vertex_ai/claude-sonnet-4-6`）。

- **Amazon Bedrock** 支持通过 Bedrock API 密钥或 AWS 凭据使用 Runtime 和 Mantle。

  ```env
  AWS_REGION=us-west-2
  AWS_BEARER_TOKEN_BEDROCK=your-bedrock-api-key
  LITELLM_MODEL=bedrock/openai.gpt-oss-20b-1:0
  ```

  区域优先读取 `AWS_REGION`，其次读取 `AWS_DEFAULT_REGION`。Mantle 使用 `bedrock_mantle/openai.gpt-oss-20b`。请核对目标区域支持的模型 ID 和路径。渠道模式下选择 `openai` 协议，输入带前缀的模型名、渠道密钥和区域地址（如 `https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1` 或 `https://bedrock-mantle.us-west-2.api.aws/v1`）。部分 Mantle 模型使用 `/openai/v1`。Runtime 不支持获取 OpenAI 模型列表，请手动填写模型 ID。
  Mantle 的两种区域地址都通过 `/v1/models` 获取模型。保存时请保留返回的 `bedrock_mantle/` 前缀。Claude 模型会带上 `messages/`，使用 Responses 的渠道请只选择支持该接口的模型。
  Runtime GPT-OSS 的普通和流式回复都会移除开头连续的完整 `<reasoning>` 区块，保留截断的区块和正文中的标签。

  使用 API 密钥调用 Chat Completions、Responses 和 Messages 无需额外安装 AWS 依赖。
  使用 IAM 或流式调用 InvokeModel、Converse 时，请先运行 `pip install "botocore>=1.39"`。
  [AWS 官方文档](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html)说明 Runtime Chat Completions 支持 SigV4。
  使用 IAM 时，设置 `AWS_REGION` 和
  `BEDROCK_USE_AWS_CREDENTIALS=true`，不填写 API 密钥。运行时通过 AWS 凭据链
  （环境变量、配置文件、角色等）为每次请求生成 SigV4 签名。API 密钥优先。
  网页中的临时渠道测试不会读取服务器 IAM 凭据。SageMaker 仍需 `LLM_CHANNELS=custom` 网关。

  如需指定 AWS 配置文件，可在启动 DSA 前设置 `AWS_PROFILE=my-profile`。使用 IAM Identity Center 时请先在终端执行 `aws sso login --profile my-profile`。DSA 不会自动启动交互式登录。切换配置文件后请重启 DSA。仅当所有使用者均获准使用该身份调用模型时才启用 IAM。Agent 技能也可使用已授权的角色。

  使用 IAM 时请直接设置 `LITELLM_MODEL`。启用的 Bedrock 渠道需要单独填写渠道密钥。配置接口会隐藏已保存的 `AWS_BEARER_TOKEN_BEDROCK`。生成后端测试会使用草稿中的密钥和区域，不会保存草稿，也不能通过草稿授予使用服务器 IAM 身份的权限。

  测试未保存的 Bedrock 渠道时，请填写区域地址和渠道密钥。测试不会继承服务器的区域。如果已启用的渠道配置被拒绝（例如在 Responses 渠道加入 Messages 模型），其原生模型别名不会自动改用服务器的区域、密钥或 IAM 角色。要直连这些模型，请先修正或停用该渠道。Agent 仍可使用独立配置的备选模型。

### 选择 Bedrock 接口

`LITELLM_MODEL` 由服务、接口和模型 ID 组成。省略接口时默认使用 Chat Completions。下表适用于 `us-east-1` 区域。

| 服务 | API | 模型配置 |
| --- | --- | --- |
| Runtime | InvokeModel / InvokeModelWithResponseStream | `bedrock/invoke/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Runtime | Converse / ConverseStream | `bedrock/converse/us.amazon.nova-lite-v1:0` |
| Runtime | Chat Completions | `bedrock/chat/openai.gpt-oss-20b-1:0` |
| Runtime | Responses | `bedrock/responses/us.openai.gpt-5.4` |
| Runtime | Messages | `bedrock/messages/us.anthropic.claude-haiku-4-5-20251001-v1:0` |
| Mantle | Chat Completions | `bedrock_mantle/chat/openai.gpt-oss-20b` |
| Mantle | Responses | `bedrock_mantle/responses/openai.gpt-oss-20b` |
| Mantle | Messages | `bedrock_mantle/messages/anthropic.claude-haiku-4-5` |

直连区域端点时，在 `openai` 渠道中设置 `LLM_<CHANNEL>_API_SURFACE=responses` 即可使用 Responses。模型名可写为 `bedrock_mantle/openai.gpt-5.4` 或 `bedrock_mantle/responses/openai.gpt-5.4`。请勿同时指定 `chat/`、`messages/`、`invoke/` 或 `converse/`。

使用第三方 OpenAI 兼容网关时，请按网关返回的完整 ID 填写渠道模型名，包括 `bedrock/` 或 `bedrock_mantle/` 前缀。例如，网关模型 `bedrock/us.amazon.nova-lite-v1:0` 对应的主模型别名是 `openai/bedrock/us.amazon.nova-lite-v1:0`。请求会将原始 ID 和渠道密钥发给网关。

使用 Chat Completions 或 Responses 时，可以在同一个 Mantle 渠道中配置托管的 GPT 模型和 GPT-OSS。无论渠道地址以 `/v1` 还是 `/openai/v1` 结尾，客户端都会按每次请求的模型选择路径。托管的 GPT-5 和 GPT-6 使用 `/openai/v1`，GPT-OSS 使用 `/v1`。

GPT-OSS 20B 和 [120B](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-120b.html) 可使用 Runtime Chat Completions 或 Mantle Responses。在 Runtime 上，无论使用 `responses/` 前缀还是渠道设置 `API_SURFACE=responses`，客户端都会在发送请求前拒绝这两个模型。例如，要使用 Responses，可将 `bedrock/openai.gpt-oss-20b-1:0` 改为 `bedrock_mantle/responses/openai.gpt-oss-20b`。

发送图片时，Runtime 可选 `us.openai.gpt-5.4`，Mantle 可选 `openai.gpt-5.4`。GPT-OSS 仅支持文本。请查阅 AWS 的 [GPT-5.4](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-54.html) 和 [GPT-OSS 20B](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-oss-20b.html) 模型卡，核对可用区域、模型 ID 和接口路径。

`bedrock/invoke/` 只接受能识别出 Claude 或 Nova 的模型 ID、基础模型 ARN 或系统定义的推理配置文件 ARN。客户端会在发送请求前拒绝其他目标。若使用其他模型，或应用推理配置文件的 ID 无法表明模型系列，可在模型支持 Converse 时将 `bedrock/converse/` 加在模型 ID 或 ARN 前。

请按工具调用和图像输入的需要选择模型。八种接口均支持普通和流式生成。Responses 请求设置 `store=false`。用量统计会保留 Claude 或 Converse 返回的缓存读取和写入数量。

Converse 仅在模型明确要求调用工具时将请求交给 Agent 执行。若模型输出或工具调用格式错误、内容被过滤、模型拒答或护栏介入，客户端会报告服务返回的停止原因并丢弃待执行的工具调用。启用 [Claude 扩展思考](https://docs.aws.amazon.com/bedrock/latest/userguide/claude-messages-extended-thinking.html) 时，Messages 和 Claude InvokeModel 会在向同一模型回传工具结果时按原顺序保留签名和脱敏思考块，普通和流式回复均适用。

两种 Responses 配置方式共用同一套请求和响应处理逻辑，保留调用方的输出上限，并在工具调用历史中保留推理项。支持[结构化输出](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html)的 Claude 或 Converse 路由可使用 `response_format.type=json_schema` 并提供明确的 JSON Schema。这些路由不接受普通 `json_object` 模式。Nova InvokeModel 不接受结构化输出。选股排序器可回退到提示词中的 JSON 输出要求。

运行 `python main.py --doctor` 可离线检查路由和凭据配置，无法确认 AWS 模型权限。运行 `python scripts/check_env.py --llm` 会按当前模型和回退策略发起**付费**测试分析。该命令无需预先连接 Google，测试失败时返回非零退出码。

### 本地模型（Ollama / Hermes）

- **Ollama（无需 API Key）**：

  ```env
  LLM_CHANNELS=ollama
  LLM_OLLAMA_BASE_URL=http://127.0.0.1:11434
  LLM_OLLAMA_MODELS=qwen3:8b,llama3.2
  LITELLM_MODEL=ollama/qwen3:8b
  ```

  > 单模型简写也可使用 `OLLAMA_API_BASE=http://127.0.0.1:11434` + `LITELLM_MODEL=ollama/qwen3:8b`；请勿把 Ollama 地址填入 `OPENAI_BASE_URL`。

- **Hermes 本地 HTTP Generation**（保留渠道名，仅支持本机 loopback `/v1` 普通分析/JSON，不支持 Stream/Tools/Vision）：

  ```env
  LLM_CHANNELS=hermes
  LLM_HERMES_PROTOCOL=openai
  LLM_HERMES_BASE_URL=http://127.0.0.1:8642/v1
  LLM_HERMES_API_KEY=sk-local-hermes
  LLM_HERMES_MODELS=hermes-agent
  LITELLM_MODEL=openai/hermes-agent
  ```

---

## 3. 高级 YAML 路由（`LITELLM_CONFIG`）与 GitHub Actions

需要细粒度多部署权重、环境变量密钥引用（`os.environ/VAR`）或按模型自定义 `extra_body` 时，可使用 YAML 配置（优先级最高）：

```env
LITELLM_CONFIG=./litellm_config.yaml
LITELLM_MODEL=my-smart-model
```

示例 `litellm_config.yaml`（更多样例见 `docs/examples/litellm_config.example.yaml`）：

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

**GitHub Actions**：`.github/workflows/00-daily-analysis.yml` 已内置常用渠道（含 `custom`、`modelflare`、`deepseek`、`aihubmix`、`openai`、`anthropic`、`gemini`、`x6ai`、`openrouter`、`requesty`、`dashscope`、`zhipu`、`moonshot`、`minimax`、`volcengine`、`siliconflow`、`ollama` 等）及 `AZURE_*`、`COHERE_API_KEY`、`VERTEXAI_*`、`LITELLM_CONFIG_YAML` 映射。所有 `*_API_KEY` / `*_API_KEYS` 必须放在 **Repository Secrets**，非敏感配置可放 **Variables**。

### GitHub Actions 自定义渠道迁移（以 NVIDIA 的 nv1、nv2、nv3 为例）

本地 `.env` 可以自定义渠道名。每日分析工作流只把已映射的变量传给分析进程，单独创建 `LLM_NV1_API_KEY` 等 Secret 不会自动注入。若看到 `no API key configured, skipped`，可在原 fork 的 Actions 配置中按下列方式迁移，无需改工作流。密钥仅放在 Repository Secrets，以下模型名占位符请换成账号实际可用的完整模型 ID。

**三把密钥共用同一组模型**。将三个密钥用英文逗号连接，存为一个 `LLM_CUSTOM_API_KEYS` Secret。清除同一渠道过时的单密钥配置，在 Variables 中分别设置以下值。

```dotenv
LLM_CHANNELS=custom
LLM_CUSTOM_PROTOCOL=openai
LLM_CUSTOM_BASE_URL=https://integrate.api.nvidia.com/v1
LLM_CUSTOM_MODELS=<vendor>/<model-id>
```

**各密钥使用不同模型或地址**。设置 `LLM_CHANNELS=primary,secondary,custom`，将原配置按下表迁移。若已有渠道占用这些名称，请先检查现有路由，保留仍需使用的渠道。每个渠道分别设置 `_PROTOCOL=openai`、`_BASE_URL` 和 `_MODELS`，不要只改密钥名。

| 原前缀 | 新前缀 | 新 Secret | YAML 中的 api_key |
|---|---|---|---|
| `LLM_NV1_` | `LLM_PRIMARY_` | `LLM_PRIMARY_API_KEY` | `os.environ/LLM_PRIMARY_API_KEY` |
| `LLM_NV2_` | `LLM_SECONDARY_` | `LLM_SECONDARY_API_KEY` | `os.environ/LLM_SECONDARY_API_KEY` |
| `LLM_NV3_` | `LLM_CUSTOM_` | `LLM_CUSTOM_API_KEY` | `os.environ/LLM_CUSTOM_API_KEY` |

**使用 YAML 时**，有效的 `LITELLM_CONFIG` 优先于渠道配置。若继续用 YAML，请在 `LITELLM_CONFIG_YAML` 中按表替换每个部署的密钥引用，例如将 `api_key: "os.environ/LLM_NV1_API_KEY"` 改为 `api_key: "os.environ/LLM_PRIMARY_API_KEY"`。每个部署引用一把密钥，不要把逗号连接的密钥串当成单个 `api_key`。若改用渠道模式，请清除旧的 `LITELLM_CONFIG` 和 `LITELLM_CONFIG_YAML` 设置。核对显式指定的 `LITELLM_MODEL` 和回退模型仍匹配当前路由。

**验证**。手动运行一只股票，检查“渠道 / YAML”显示加载的渠道数量或 YAML 来源，确认没有目标渠道被跳过，再看个股成功数。配置加载成功只代表本地路由可用。若仍有 404、空响应或超时，请另查模型权限、地址及服务状态。排查时不要贴密钥或完整配置。

---

## 4. 看图模型（Vision）配置

用于截图提取股票代码等视觉任务，未配置时自动复用主模型或按 `VISION_PROVIDER_PRIORITY` 匹配可用 Key：

```env
VISION_MODEL=openai/gpt-6.2-sol
VISION_PROVIDER_PRIORITY=gemini,anthropic,openai
```

---

## 5. 本地 CLI 生成后端（实验性 / Opt-in）

普通分析与大盘复盘默认使用内置原生 HTTPX 传输（`GENERATION_BACKEND=litellm`）。如需显式启用本机 CLI 后端，可选择 `codex_cli`、`claude_code_cli` 或 `opencode_cli`（`OPENCODE_CLI_MODEL` 为可选覆盖）：

```env
GENERATION_BACKEND=litellm                  # 可选：codex_cli | claude_code_cli | opencode_cli
GENERATION_FALLBACK_BACKEND=litellm         # 本地留空禁用 fallback；Actions 禁用可设为与主后端同名
GENERATION_BACKEND_TIMEOUT_SECONDS=300
GENERATION_BACKEND_MAX_OUTPUT_BYTES=1048576
LOCAL_CLI_BACKEND_MAX_CONCURRENCY=1
AGENT_BACKEND=auto                          # 问股 Agent 仅支持 auto | litellm（CLI 后端不支持工具调用）
```

> 本地 CLI 后端并非离线模型，且 Docker / GitHub-hosted runner 不自带本机登录态；DSA 采用最小子进程环境白名单并拦截常见云/API 凭证透传。

---

## 6. 参数适配、上下文压缩与遥测

- **严格 `temperature` 自动适配**：`LLM_TEMPERATURE`（默认 `0.7`）不会在 `.env` 中被改写；运行时自动为 `kimi-k2.6` 适配 `1.0`/`0.6`、为 `GPT-5`/`GPT-6`/`o` 系列及 `Claude 5+` 省略 `temperature`（含 YAML 部署级默认 `temperature`，混合供应商共享别名回退到普通模型时仍保留调用温度），遇上游明确的参数不支持/弃用报错（如 `temperature`、`top_k`）会在当前请求内自动修复重试一次。
- **Usage HMAC 与 Prompt Cache**（可选）：`LLM_USAGE_HMAC_SECRET`（留空自动生成本地 `.llm_usage_hmac_secret`）、`LLM_PROMPT_CACHE_TELEMETRY_ENABLED=true`、`LLM_PROMPT_CACHE_HINTS_ENABLED=false`、`LLM_PROMPT_CACHE_DIAGNOSTICS_LEVEL=off`。

### 问股可见对话上下文压缩

默认情况下，问股注入最近 20 条可见对话；如需为长会话节省 token，可按需开启压缩（仅压缩用户可见的 `user`/`assistant` 文本历史，不改动同轮工具调用或思考块回放）：

```env
AGENT_CONTEXT_COMPRESSION_ENABLED=true
AGENT_CONTEXT_COMPRESSION_PROFILE=balanced   # cost (6000/2) | balanced (12000/4) | long_context_raw_first (24000/6)
# 留空则跟随 profile preset；显式填写时覆盖
AGENT_CONTEXT_COMPRESSION_TRIGGER_TOKENS=
AGENT_CONTEXT_PROTECTED_TURNS=
```

---

## 7. 自检与常见排障

```bash
python main.py --doctor            # 离线诊断配置、原生路由、存储与通知渠道（不发起网络请求）
python scripts/check_env.py --llm  # 发起真实最小模型请求验证连通性与额度
```

| 常见现象 | 原因 | 处理建议 |
| --- | --- | --- |
| 提示主模型未配置 | 未填有效 Key 或 `LLM_CHANNELS` 缺少模型 | 检查 `.env` 中 Key 与 `LITELLM_MODEL` / `LLM_<CHANNEL>_MODELS`；勿同时混用单 Key 模式与 `LLM_CHANNELS`。 |
| 返回 404 或 HTML 页面（`hint_code=missing_v1`） | Base URL 缺少 `/v1` 或误拼接了 `/chat/completions` | 将 Base URL 填至兼容入口（如 `https://your-relay.example.com/v1`）。 |
| HTTP 403 被拦截（`hint_code=waf_blocked`） | Cloudflare / WAF 拦截，并非 API Key 错误 | 检查出口代理 IP 或联系中转站管理员。 |
| `hint_code=responses_unsupported` | 中转站不支持 `/responses` 接口 | 将渠道 `API Surface` 改回 `chat_completions`。 |
| `hint_code=gateway_required` | Bedrock 区域或渠道配置不完整，或尝试直连 SageMaker | Bedrock 运行时需设置区域并提供 API 密钥或启用 `BEDROCK_USE_AWS_CREDENTIALS=true`。临时渠道测试需填写区域端点和 API 密钥。SageMaker 请通过 `LLM_CHANNELS=custom` 接入兼容网关。 |
| `hint_code=vertex_auth_dependency_missing` | 使用 Vertex AI GCP ADC 但未安装 `google-auth` | 执行 `pip install google-auth`，或改用 `VERTEXAI_API_KEY`（Vertex Express）。 |
| Ollama 报 404 | 误将 Ollama 地址写进 `OPENAI_BASE_URL` | 改用 `OLLAMA_API_BASE=http://127.0.0.1:11434` 或 `LLM_CHANNELS=ollama`。 |
