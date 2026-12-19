<div align="center">

# AI Stock Analysis System

[![GitHub stars](https://img.shields.io/github/stars/ZhuLinsen/daily_stock_analysis?style=social)](https://github.com/ZhuLinsen/daily_stock_analysis/stargazers)
[![arXiv](https://img.shields.io/badge/arXiv-2608.26990-b31b1b.svg)](https://arxiv.org/abs/2608.26990)
[![CI](https://github.com/ZhuLinsen/daily_stock_analysis/actions/workflows/ci.yml/badge.svg)](https://github.com/ZhuLinsen/daily_stock_analysis/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Ready-2088FF?logo=github-actions&logoColor=white)](https://github.com/features/actions)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/zhulinsen/daily_stock_analysis)

<p align="center">
  <a href="https://trendshift.io/repositories/18527?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-18527" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/18527" alt="ZhuLinsen%2Fdaily_stock_analysis | Trendshift" width="250" height="55"/></a>&nbsp;
  <a href="https://www.star-history.com/zhulinsen/daily_stock_analysis">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/badge?repo=ZhuLinsen/daily_stock_analysis&amp;type=rank&amp;theme=dark" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/badge?repo=ZhuLinsen/daily_stock_analysis&amp;type=rank" />
      <img alt="Star History Rank" src="https://api.star-history.com/badge?repo=ZhuLinsen/daily_stock_analysis&amp;type=rank" height="55" />
    </picture>
  </a>
</p>

**AI-powered stock analysis system for A-shares / Hong Kong / US / Japanese / Korean / Taiwan / Australian (ASX) stocks**

Analyze your watchlist daily -> generate a decision dashboard -> push to Telegram / Discord / Slack / Email / WeChat Work / Feishu.

[**Website & Live Demo**](https://dsa.zhulinsen.tech) · [**Download Desktop (Win/macOS)**](https://github.com/ZhuLinsen/daily_stock_analysis/releases/latest) · [**Product Preview**](#-product-preview) · [**Key Features**](#-key-features) · [**Quick Start**](#-quick-start) · [**Sample Output**](#-sample-output) · [**Documentation Index**](./INDEX_EN.md) · [**Full Guide**](./full-guide_EN.md)

English | [简体中文](../README.md) | [繁體中文](README_CHT.md)

</div>

> [!TIP]
> 🔎 **Need stock ideas?** Open-source [AlphaSift](https://github.com/ZhuLinsen/alphasift): daily picks + strategy tracking → [**Today's picks (no install)**](https://alphasift.zhulinsen.tech/?lang=en&utm_source=dsa_readme)

<details open>
<summary><strong>💖 Sponsors</strong></summary>
<table>
  <tr><td align="center"><a href="https://modelflare.dev/sign-up?utm_source=github&amp;utm_campaign=daily_stock_analysis"><img src="assets/modelflare_banner_en.png" alt="Modelflare" width="720"></a><br>Thanks to <strong>Modelflare</strong> for sponsoring this project! Operated by US-based Havenbyte LLC, it offers full-strength, stable GPT, Claude, Gemini, Grok and 40+ image/video models at lower cost. Selected OpenAI groups offer <strong>65% / 75% / 85% daily cache-hit guarantees</strong>; a single <strong>US$20 top-up unlocks GPT at 0.015x</strong>, and <strong>US$50 unlocks Claude at 0.03x</strong>. <a href="https://modelflare.dev/sign-up?utm_source=github&amp;utm_campaign=daily_stock_analysis">Register via this exclusive link</a></td></tr>
  <tr><td align="center"><a href="https://console.x6pro.io/register?code=zJ2qSdns"><img src="./assets/x6ai_banner.png" alt="x6.ai" width="720" height="187"></a><br>100+ models from $5/month. Claude 81% off, GPT 91% off, DeepSeek 42% off, plus 20% off your first top-up. <a href="https://console.x6pro.io/register?code=zJ2qSdns">Register</a></td></tr>
  <tr><td align="center"><a href="https://serpapi.com/github-daily-stock-analysis" target="_blank"><img src="assets/serpapi_banner_en.png" alt="Easily scrape real-time financial news data from search engines - SerpApi" width="300" height="141" style="width: 300px; height: 141px; object-fit: contain;"></a></td></tr>
</table>
</details>

## 🖥️ Product Preview

<p align="center">
  <a href="assets/readme_workspace_tour_20260510.gif"><img src="assets/readme_workspace_preview.gif" alt="DSA Web workspace demo" width="640"></a><br>
  <sub>Click the GIF to view the full demo</sub>
</p>

## ✨ Key Features

| Capability | Coverage |
|------------|----------|
| AI decision reports | Core conclusion, score, trend, entry/exit levels, risk alerts, catalysts, and action checklist |
| Multi-market data | Covers A-shares, Hong Kong, US, Japanese, Korean, Taiwan, Australian (ASX) stocks, and ETFs, with quotes, K-lines, technical indicators, news, announcements, fundamentals, and report context. Data-source coverage and market boundaries are documented in [market boundaries](./market-support_EN.md) |
| Web / desktop workspace | Manual analysis, task progress, history, full Markdown reports, backtest, portfolio, settings, and light/dark themes |
| Agent strategy chat | Multi-turn Q&A with 20 built-in strategies across Web/Bot/API |
| Smart import & autocomplete | Image, CSV/Excel, clipboard import; code/name/pinyin/alias autocomplete |
| Automation & notifications | GitHub Actions, Docker, local scheduler, FastAPI service, and WeChat Work / Feishu / Telegram / Discord / Slack / Email delivery |

> Detailed fields, fundamental P0 timeout semantics, trading rules, data-source priority, Web/API behavior, and troubleshooting live in the [Full Guide](./full-guide_EN.md).

### Tech Stack & Data Sources

| Type | Supported |
|------|-----------|
| AI Models | [Modelflare](https://modelflare.dev/sign-up?utm_source=github&utm_campaign=daily_stock_analysis), [x6.ai](https://console.x6pro.io/register?code=zJ2qSdns), Gemini, OpenAI-compatible providers, DeepSeek, Qwen, Claude, Ollama |
| Market Data | AkShare, Tushare, Pytdx, Baostock, YFinance, Longbridge |
| News Search | [SerpAPI](https://serpapi.com/github-daily-stock-analysis), Tavily, Bocha, Brave, MiniMax, SearXNG |
| Social Sentiment | Stock Sentiment API for Reddit / X / Polymarket, US stocks only |

> The project includes free market-data sources such as AkShare, Baostock, and YFinance and can run without extra data-source credentials. These free sources can be rate-limited, change upstream contracts, or fluctuate by network condition, so stability is not guaranteed. For scheduled runs, batch analysis, or steadier quotes, configure token-based sources such as Tushare or Longbridge; market coverage, Actions mappings, and fallback rules are documented in [Data Source Configuration](./full-guide_EN.md#data-source-configuration).

## 🚀 Quick Start

### Option 1: GitHub Actions (Recommended)

> Deploy in about 5 minutes, with no server and no infrastructure cost.

#### 1. Fork this repository

Click `Fork` in the upper-right corner. A star is very welcome if this project helps you.

#### 2. Configure Secrets

Open your forked repository, then go to `Settings` -> `Secrets and variables` -> `Actions` -> `New repository secret`.

**AI model configuration (configure at least one)**

Start with one provider and one API key. For multi-model routing, image recognition, local models, or advanced routing, see the [LLM Config Guide](./LLM_CONFIG_GUIDE_EN.md).

| Secret Name | Description | Required |
|-------------|-------------|:--------:|
| `MODELFLARE_KEY` | [Modelflare](https://modelflare.dev/sign-up?utm_source=github&utm_campaign=daily_stock_analysis) single-key API key for leading global models at lower cost | **Recommended** |
| `GEMINI_API_KEY` | Google Gemini API key | Optional |
| `DEEPSEEK_API_KEY` | Official DeepSeek API key | Optional |
| `ANTHROPIC_API_KEY` | Anthropic Claude API key | Optional |
| `OPENAI_API_KEY` | OpenAI-compatible relay or official OpenAI API key | Optional |
| `OPENAI_BASE_URL` / `OPENAI_MODEL` | Fill these when using an OpenAI-compatible relay (accepts raw model IDs directly; if an upstream ID starts with `openai/` such as `openai/gpt-4o`, write `openai/openai/gpt-4o`) | Optional |

> **Using [x6.ai](https://console.x6pro.io/register?code=zJ2qSdns) (Recommended multi-model aggregator for Claude, GPT & 100+ models)**: x6.ai uses channel mode—besides adding `LLM_X6AI_API_KEY` in **Secrets**, also set `LLM_CHANNELS=x6ai`, `LLM_X6AI_PROTOCOL=openai`, `LLM_X6AI_BASE_URL=https://api.x6.ai/v1`, and `LLM_X6AI_MODELS=<model-id>` in **Variables** (`LLM_X6AI_API_KEY` alone does not activate a route; if a console model ID starts with `openai/` such as `openai/gpt-4o`, write `openai/openai/gpt-4o` so the upstream prefix is preserved—verify available models via the [x6.ai Models API docs](https://x6.ai/en/docs/api/models) and your account connection test). Ollama is better suited for local or Docker deployment.

**Notification channels (configure at least one)**

| Secret Name | Description |
|-------------|-------------|
| `WECHAT_WEBHOOK_URL` | WeChat Work bot |
| `FEISHU_WEBHOOK_URL` | Feishu bot |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | Telegram |
| `DISCORD_WEBHOOK_URL` | Discord webhook |
| `SLACK_BOT_TOKEN` + `SLACK_CHANNEL_ID` | Slack bot |
| `EMAIL_SENDER` + `EMAIL_PASSWORD` | Email push |

More channels, signatures, email groups, and Markdown-to-image settings are in [Notification Configuration](./full-guide_EN.md#notification-channel-configuration).

**Watchlist (required)**

| Secret Name | Description | Required |
|-------------|-------------|:--------:|
| `STOCK_LIST` | Watchlist codes, such as `600519,hk00700,AAPL,7203.T,005930.KS,2330.TW,BHP.AX`; registered-index explicit codes (e.g. `sh000016`, `930606.CSI`) are supported via the one-shot `--stocks` argument or the GitHub Actions entry — see [Index watchlist configuration](./full-guide_EN.md#index-watchlist-configuration) | ✅ |

**News sources (recommended)**

News search strongly improves sentiment, announcements, events, and catalyst quality. Configure at least one search provider if possible.

| Secret Name | Description | Required |
|-------------|-------------|:--------:|
| `SERPAPI_API_KEYS` | [SerpAPI](https://serpapi.com/github-daily-stock-analysis), search-engine results for realtime financial news | **Recommended** |
| `TAVILY_API_KEYS` | Tavily, general news search API | Optional |
| `BOCHA_API_KEYS` | Bocha, Chinese search with AI summaries | Optional |
| `BRAVE_API_KEYS` | Brave Search, privacy-first search and US-stock news enrichment | Optional |
| `MINIMAX_API_KEYS` | MiniMax, structured search results | Optional |
| `SEARXNG_BASE_URLS` | Self-hosted SearXNG instances for quota-free fallback | Optional |

More search providers, social sentiment, and fallback behavior are in [Search Configuration](./full-guide_EN.md#search-service-configuration).

**Market data sources (optional)**

> Free sources like AkShare, Baostock, and YFinance are used by default. "Not configured" messages in the logs are informational and do not affect execution.
> For more stable data, configure the following secrets per market:

| Secret Name | Market | Description |
|-------------|:------:|-------------|
| `TUSHARE_TOKEN` | A-shares | Improves historical data stability |
| `LONGBRIDGE_OAUTH_CLIENT_ID` + `LONGBRIDGE_OAUTH_TOKEN_CACHE_B64` | HK/US stocks | Fills in volume ratio, turnover rate, P/E, and other fields |

> See [Data Source Configuration](./full-guide_EN.md#data-source-configuration).

#### 3. Enable Actions

Open the `Actions` tab and click `I understand my workflows, go ahead and enable them`.

#### 4. Manual Test

`Actions` -> `每日股票分析` (daily analysis workflow, titled in Chinese; `.github/workflows/00-daily-analysis.yml`) -> `Run workflow` -> `Run workflow`.

#### Done

By default, the workflow runs every weekday at 18:00 Beijing time and skips non-trading days. Forced runs, trading-day checks, and resume rules are covered in the [Full Guide](./full-guide_EN.md#scheduled-task-configuration).

### Option 2: Local / Docker Deployment

For a Windows source install, use a short project path such as `C:\dsa`. See [installation troubleshooting](./FAQ_EN.md#windows-dependency-installation-fails-on-long-paths) if pip reports a path-length error.

```bash
# Clone the project
git clone https://github.com/ZhuLinsen/daily_stock_analysis.git && cd daily_stock_analysis

# Install dependencies
pip install -r requirements.txt

# Configure environment variables
cp .env.example .env && vim .env

# Offline config & environment self-check (optional)
python main.py --doctor

# Run analysis
python main.py
```

Common commands:

```bash
python main.py --debug --no-notify   # verbose debug logs (runs full analysis and market review; suppresses notifications only)
python main.py --dry-run --no-market-review --no-notify   # stock-pipeline dry-run without market review or push
python main.py --stocks 600519,hk00700,AAPL,2330.TW,BHP.AX --no-market-review  # specific tickers only (skip default market review)
python main.py --market-review
python main.py --schedule
python main.py --serve-only
```

> Docker deployment, scheduling, and cloud-server WebUI access are documented in the [Full Guide](./full-guide_EN.md). Pre-built desktop installers are available on [GitHub Releases](https://github.com/ZhuLinsen/daily_stock_analysis/releases/latest); see [desktop packaging](./desktop-package.md) to build from source.

### Install as an agent plugin

This repo ships an agent-agnostic marketplace at [`.agents/plugins/marketplace.json`](../.agents/plugins/marketplace.json). The plugin lives in [`plugin/`](../plugin/). The `stock_analyzer` skill **drives an already deployed and configured DSA checkout** (or a running DSA service); it does not ship the `src/` runtime. Marketplace installs typically cache only `plugin/`. The skill body is at `plugin/skills/stock_analyzer/SKILL.md`; repo-root `SKILL.md` is a plain-file copy for OpenClaw/docs and `core.symlinks=false` checkouts. Repo-maintenance skills (`analyze-issue`, etc.) are not shipped in the plugin.

**Codex:**

```bash
codex plugin marketplace add ZhuLinsen/daily_stock_analysis
codex plugin add daily-stock-analysis@daily-stock-analysis
```

**Claude Code:**

```bash
/plugin marketplace add ZhuLinsen/daily_stock_analysis
/plugin install daily-stock-analysis@daily-stock-analysis
```

**Read-only MCP server (3-line setup, requires a full repo checkout):**

```bash
pip install "mcp>=1.0.0,<2"
python -m src.mcp_server
# MCP client config: {"mcpServers":{"dsa":{"command":"python","args":["-m","src.mcp_server"]}}}
```

Local checkout: `codex plugin marketplace add /path/to/daily_stock_analysis`. Before using the skill, deploy and configure DSA per the [Full Guide](./full-guide_EN.md), or point the agent at an existing checkout via `DSA_REPO_ROOT` / asking the user (examples `chdir` into that root so relative `DATABASE_PATH` / market-review locks match the Web process). In-chat market review with `send_notification=False` requires a checkout that supports that parameter; older checkouts such as v3.35.0 should be updated first to avoid `TypeError` or accidental pushes. For HTTP, see [OpenClaw integration](./openclaw-skill-integration.md) / [Grok Bot integration](./grok-bot-integration.md): in-chat stock analysis must send `"notify": false`, and market review must send `"send_notification": false`. Read-only MCP safety boundaries, batch `resolve_stock`, and optional `--include-macro` are documented in the [Full Guide](./full-guide_EN.md#read-only-mcp-stdio-server-optional); the MCP server is not bundled in the plugin package.

## 📱 Sample Output

> Rendered directly with the repository's built-in `share_image.py` and `email_card_renderer.py` using sanitized demo data from [`apps/dsa-site/src/data/daily_signals.us.json`](../apps/dsa-site/src/data/daily_signals.us.json) (browse interactively at [dsa.zhulinsen.tech](https://dsa.zhulinsen.tech)). Not live market data or investment advice.

<p align="center">
  <img src="assets/preview_share_poster_en.png" alt="English Stock Decision Card Poster (NVDA demo)" width="420">&nbsp;&nbsp;
  <img src="assets/preview_email_card_us.png" alt="Institutional HTML Email Report Card (US demo)" width="320">
</p>

<details>
<summary>View compact text output format (expand)</summary>

### Decision Dashboard

```markdown
🎯 Decision Dashboard (Illustrative US Watchlist)
Analyzed 4 stocks | 🟢 Buy:1 🟡 Hold/Watch:2 🔴 Reduce:1

📊 Summary
🟡 NVDA (NVIDIA): Hold | Score 76 | Strong Bullish | Entry 118.50 / Stop 102.00
🟡 MSFT (Microsoft): Watch | Score 68 | Bullish | Entry 392.00 / Stop 360.00
🟢 AAPL (Apple): Buy | Score 63 | Bullish | Entry 218.00 / Target 245.00 / Stop 198.00
🔴 TSLA (Tesla): Reduce | Score 44 | Sideways | Stop 240.00

🚨 Risk Alerts (NVDA):
- RSI is extended; crowded long positioning amplifies any pullback.
- Valuation is sensitive to any growth re-rating from hyperscaler capex commentary.

✨ Positive Catalysts (NVDA):
- Hyperscaler AI capex guidance remains strong into the next cycle.
- Data-center GPU demand visibility extends through next-gen platform ramp.
```

### Market Review (Structure)

```markdown
🎯 Market Review (Supports US / HK / A-shares / JP / KR / TW / AU)

📊 Major Indices      — Benchmark closes, daily %, and session status
📈 Market Breadth     — Advancers / decliners (honestly marks missing feeds)
🔥 Sector Performance — Leading vs. lagging themes and sector rotation
🧭 Tomorrow's Plan    — Signal breakdown, catalysts, and risk boundaries
```

</details>

## ⚙️ Configuration

Full environment variables, model routing, notification channels, data-source priority, trading rules, fundamental P0 semantics, and deployment details are in the [Full Guide](./full-guide_EN.md).

## 🖥️ Web UI

The Web workspace supports settings, task monitoring, manual analysis, history reports, full Markdown reports, Agent strategy chat, backtest, portfolio management, smart import, and light/dark themes.

```bash
python main.py --serve
python main.py --serve-only
```

Visit `http://127.0.0.1:8000`. Authentication, smart import, autocomplete, report copying, and cloud-server access are documented in [Local WebUI Management](./full-guide_EN.md#local-webui-management-interface).

## 🤖 Agent Strategy Chat

After configuring any available AI API key, the Web `/chat` page can use strategy chat. Set `AGENT_MODE=false` only if you want to disable it explicitly.

- Built-in strategies include moving-average crossovers, Chan theory, Elliott wave, bull trend, hot themes, event-driven, growth quality, expectation repricing, and more
- Calls realtime quotes, K-line data, technical indicators, news, and risk context
- Supports follow-up questions, session export, notification sending, and background execution
- Supports custom strategy files and experimental multi-agent orchestration

> Agent parameters, `skill` naming compatibility, multi-agent mode, and budget guards are covered in the [Full Guide](./full-guide_EN.md#local-webui-management-interface) and [LLM Config Guide](./LLM_CONFIG_GUIDE_EN.md).

## 📞 Contact

<table>
  <tr>
    <td width="92" valign="top"><strong>Email</strong></td>
    <td valign="top">
      <a href="mailto:zhuls345@gmail.com">zhuls345@gmail.com</a><br>
      Project consulting, deployment support, and feature extensions
    </td>
  </tr>
  <tr>
    <td width="92" valign="top"><strong>Feedback</strong></td>
    <td valign="top"><a href="https://github.com/ZhuLinsen/daily_stock_analysis/issues">GitHub Issues</a></td>
  </tr>
</table>

## 📄 License

[MIT License](../LICENSE) © 2026 ZhuLinsen

If you use or build on this project, attribution with a link back to this repository is appreciated.

## ⚠️ Disclaimer

This project is for informational and educational purposes only. AI-generated analysis is not investment advice. Stock market investing involves risk; do your own research and consult a licensed financial advisor when needed.
