# Deployment Guide

This document explains how to deploy the AI Stock Analysis System to a server.

## Deployment Options Comparison

| Option | Pros | Cons | Recommended For |
|------|------|------|----------|
| **Docker Compose** ⭐ | One-click deploy, isolated environment, easy migration, easy upgrade | Requires Docker installation | **Recommended**: Most scenarios |
| **Direct Deployment** | Simple, no extra dependencies | Environment dependencies, migration difficulties | Temporary testing |
| **Systemd Service** | System-level management, auto-start on boot | Complex configuration | Long-term stable operation |
| **Supervisor** | Process management, auto-restart | Requires additional installation | Multi-process management |

**Conclusion: Docker Compose is recommended for the fastest and most convenient migration!**

---

## Option 1: Docker Compose Deployment (Recommended)

### 1. Install Docker

```bash
# Ubuntu/Debian
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER

# CentOS
sudo yum install -y docker docker-compose
sudo systemctl start docker
sudo systemctl enable docker
```

### 2. Prepare Configuration Files

```bash
# Clone code (or upload code to server)
git clone <your-repo-url> /opt/stock-analyzer
cd /opt/stock-analyzer

# Copy and edit configuration file
cp .env.example .env
vim .env  # Fill in real API Keys and configuration
```

### 3. One-Click Start

```bash
# Build and start
docker-compose -f ./docker/docker-compose.yml up -d

# View logs
docker-compose -f ./docker/docker-compose.yml logs -f

# View running status
docker-compose -f ./docker/docker-compose.yml ps
```

### 3.1 Resource Recommendations

The default `docker/docker-compose.yml` sets `limits.memory: 1G` and `reservations.memory: 512M` for each service. Treat this as the recommended starting point for full analysis workloads.

- Minimum trial: `512M`, only for lightweight Web/API usage, single-stock runs, and low concurrency. Set `MAX_WORKERS=1`.
- Recommended: `1G`, suitable for normal analysis when running either `server` or `analyzer`.
- Heavy workloads: `2G+`, suitable when running `server + analyzer` together, multi-stock analysis, default `MAX_WORKERS=3`, market review, news expansion, image reports, or screening.

If you can only use `512M`, avoid starting both `server` and `analyzer`, and disable non-essential market review, news expansion, and image report features.

### 3.2 Avoid Duplicate Scheduled Notifications

Prefer one automatic scheduler: either the standalone `analyzer`, or `server` with `SCHEDULE_ENABLED=true`. Check for old NAS `--schedule` containers and duplicate deployments. Instances with separate databases cannot deduplicate each other.

Daily CLI and Web/API jobs atomically claim their due occurrence in the same SQLite file configured by `DATABASE_PATH`. The same due instant, watchlist/portfolio source, analysis/delivery options, and report settings dispatch once, including when a second process triggers after the first finishes. Different slots, watchlists, or analysis/delivery options remain independent. Due times use the scheduler process's timezone and are normalized to UTC; keep `TZ` consistent within a deployment. Both official Compose services share `data/` by default, including the claim records.

This is at-most-once automatic dispatch, not automatic failure retry or guaranteed notification delivery. A crash, timeout, or analysis failure after claiming (possibly after partial notification delivery) does not cause another scheduler to repeat the whole run. Inspect the outcome, then use the Web “Run now” action to retry manually. Claiming happens at the actual execution boundary and freezes the watchlist snapshot, avoiding races with settings edits during asynchronous startup. Web dispatches rejected as busy never acquire a claim. Immediate startup runs, manual CLI/API analysis, and “Run now” bypass this deduplication. Records are retained for approximately seven days. An unwritable/busy database logs an error and skips that occurrence; Web scheduler status reports claim errors.

This relies on reliable SQLite file locking and covers same-host processes and containers sharing one local bind mount. It does not promise distributed deduplication across separate databases, NFS, or multiple hosts. No new setting or historical analysis-data migration is required.

### 4. Common Management Commands

```bash
# Stop services
docker-compose -f ./docker/docker-compose.yml down

# Restart services
docker-compose -f ./docker/docker-compose.yml restart

# Redeploy after code update
git pull
docker-compose -f ./docker/docker-compose.yml build --no-cache
docker-compose -f ./docker/docker-compose.yml up -d

# Enter container for debugging
docker-compose -f ./docker/docker-compose.yml exec -u dsa stock-analyzer bash

# Manually run analysis once
docker-compose -f ./docker/docker-compose.yml exec -u dsa stock-analyzer python main.py --no-notify
```

### 5. Data Persistence

Data is automatically saved to host directories:
- `./data/` - Database files
- `./logs/` - Log files
- `./reports/` - Analysis reports

### 6. Permissions

The Docker image startup entrypoint automatically creates and fixes ownership for the mounted `./data`, `./logs`, and `./reports` directories, then drops privileges to the non-root `dsa` user (UID 1000). Normal deployments do not require manual host-side `chown` / `chmod`.

If you explicitly set `--user` / Compose `user:`, or use read-only mounts, rootless Docker, NFS, or another environment that prevents the container from fixing ownership, make sure the actual runtime user can write to these directories.

---

### Deploy the published container image on Railway

If a source build fails because a cache mount lacks an ID or the builder rejects `VOLUME` (#2835), deploy the published image to skip Dockerfile parsing. This path does not include unreleased source changes.

1. Choose Docker Image when creating a [Railway service](https://docs.railway.com/services). Enter `ghcr.io/zhulinsen/daily_stock_analysis:latest`. Pin a verified image digest for production. Keep the service private during setup.
2. Mount a [Railway Volume](https://docs.railway.com/volumes/reference) at `/app/data`. Set `DATABASE_PATH=/app/data/stock_analysis.db` and `ENV_FILE=/app/data/runtime.env`. Use one replica and start with `MAX_WORKERS=1` on small instances. Set `SCHEDULE_ENABLED=true` in the same service for scheduled runs to avoid multiple services writing to the same SQLite file.
3. Set the health check path to `/health`. Railway's [custom start command](https://docs.railway.com/deployments/start-command) overrides the image entrypoint. This command expands the platform port and keeps the image's directory permission checks and privilege drop.

   ```sh
   /bin/sh -c 'exec /usr/local/bin/docker-entrypoint.sh python main.py --serve-only --host 0.0.0.0 --port "$PORT"'
   ```

4. Before enabling public access, use a private shell as the container's `dsa` user to edit `/app/data/runtime.env` on the volume. Preserve existing settings and ensure the file contains `ADMIN_AUTH_ENABLED=true`. Authentication reads this file directly. The platform variable alone has no effect. Restart the service and run `python -m src.auth reset_password` interactively as the same user. Verify that protected endpoints require authentication before adding a public domain.
5. Check `/health`, sign in, and verify that history survives a restart. Before upgrading, back up the volume and record the image digest so that you can restore the matching data and image.

## Option 2: Direct Deployment

### 1. Install Python Environment

```bash
# Install Python 3.10+
sudo apt update
sudo apt install -y python3.10 python3.10-venv python3-pip

# Create virtual environment
python3.10 -m venv /opt/stock-analyzer/venv
source /opt/stock-analyzer/venv/bin/activate
```

### 2. Install Dependencies

```bash
cd /opt/stock-analyzer
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> **LLM dependencies** — Installing `requirements.txt` enables native `httpx` access to OpenAI, Anthropic, Gemini, DeepSeek, Azure OpenAI/Foundry, Cohere, Vertex AI Express, Amazon Bedrock, Ollama and third-party relays. Run `pip install google-auth` if you use Google Vertex AI with GCP ADC or service account credentials.
>
> **AWS** — For direct Bedrock Runtime or Mantle access, set `AWS_REGION` and `AWS_BEARER_TOKEN_BEDROCK`. Install `botocore>=1.39` for IAM or streamed InvokeModel and Converse calls. To use IAM SigV4, omit the API key and set `BEDROCK_USE_AWS_CREDENTIALS=true`. SageMaker requires an OpenAI-compatible gateway via `LLM_CHANNELS=custom`.

### 3. Configure Environment Variables

```bash
cp .env.example .env
vim .env  # Fill in configuration
```

### 4. Run

In `main.py`, the legacy flags `--webui` and `--webui-only` are deprecated 1:1 aliases for `--serve` and `--serve-only`, respectively. The standalone `webui.py` launcher is a foreground ASGI compatibility entrypoint and is **not** a 1:1 equivalent of `python main.py --serve-only`: it falls back to `API_HOST`/`API_PORT` when `WEBUI_HOST`/`WEBUI_PORT` are unset, does not override `SCHEDULE_RUN_IMMEDIATELY` (`main.py --serve-only` forces it to `false` when scheduling is enabled), runs Uvicorn in the foreground so `SIGTERM` triggers lifespan shutdown cleanup (`main.py` runs Uvicorn in a daemon thread and does not forward `SIGTERM`), and still binds and listens when `GITHUB_ACTIONS=true` (`main.py` skips Web startup). Keep `webui.py` if your deployment depends on any of these behaviors.

```bash
# Single run
python main.py

# Scheduled task mode (foreground)
python main.py --schedule

# Background run (using nohup)
nohup python main.py --schedule > /dev/null 2>&1 &
```

---

## Option 3: Systemd Service

Create systemd service file for auto-start on boot and auto-restart:

### 1. Create Service File

```bash
sudo vim /etc/systemd/system/stock-analyzer.service
```

Contents:
```ini
[Unit]
Description=AI Stock Analysis System
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/stock-analyzer
Environment="PATH=/opt/stock-analyzer/venv/bin"
ExecStart=/opt/stock-analyzer/venv/bin/python main.py --schedule
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

### 2. Start Service

```bash
# Reload configuration
sudo systemctl daemon-reload

# Start service
sudo systemctl start stock-analyzer

# Enable auto-start on boot
sudo systemctl enable stock-analyzer

# View status
sudo systemctl status stock-analyzer

# View logs
journalctl -u stock-analyzer -f
```

---

## Configuration Guide

### Required Configuration

| Config Item | Description | How to Get |
|--------|------|----------|
| `MODELFLARE_KEY` / `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `AIHUBMIX_KEY` / `ANSPIRE_API_KEYS` | Configure at least one AI model key; choose a provider as needed | Provider console |
| `STOCK_LIST` | Watchlist | Comma-separated stock codes; registered-index explicit forms (e.g. `sh000016`, `930606.CSI`, `sz399365`) are supported via the one-shot `--stocks` argument or the GitHub Actions entry (local `.env`/Docker no-arg default runs keep stock semantics; use `--stocks` there for indices) — see [Index watchlist configuration](full-guide_EN.md#index-watchlist-configuration) |
| Notification channel | Configure at least one, such as WeChat Work, Feishu, Telegram, or email | Notification provider |

### Optional Configuration

| Config Item | Default | Description |
|--------|--------|------|
| `SCHEDULE_ENABLED` | `false` | Enable scheduled tasks |
| `SCHEDULE_TIME` | `18:00` | Daily execution time |
| `MARKET_REVIEW_ENABLED` | `true` | Enable market review |
| `SERPAPI_API_KEYS` | - | SerpAPI realtime financial news search (recommended) |
| `AIHUBMIX_KEY` | - | AIHubMix API key (optional) |
| `ANSPIRE_API_KEYS` | - | [Anspire](https://open.anspire.cn/dsa?share_code=QFBC0FYC) API key (optional; shared by LLM and search; availability depends on account permissions) |
| `TAVILY_API_KEYS` | - | Tavily news search (optional) |
| `MINIMAX_API_KEYS` | - | MiniMax search (optional) |

---

## Proxy Configuration

If server is in mainland China, accessing Gemini API requires proxy:

### Docker Method

Edit `docker-compose.yml`:
```yaml
environment:
  - http_proxy=http://your-proxy:port
  - https_proxy=http://your-proxy:port
```

### Direct Deployment Method

Edit top of `main.py`:
```python
os.environ["http_proxy"] = "http://your-proxy:port"
os.environ["https_proxy"] = "http://your-proxy:port"
```

---

## Monitoring & Maintenance

### View Logs

```bash
# Docker method
docker-compose -f ./docker/docker-compose.yml logs -f --tail=100

# Direct deployment
tail -f /opt/stock-analyzer/logs/stock_analysis_*.log
```

### Health Check

```bash
# Check process
ps aux | grep main.py

# Check recent reports
ls -la /opt/stock-analyzer/reports/
```

### Routine Maintenance

```bash
# Clean old logs (keep 7 days)
find /opt/stock-analyzer/logs -mtime +7 -delete

# Clean old reports (keep 30 days)
find /opt/stock-analyzer/reports -mtime +30 -delete
```

---

## FAQ

### 1. Docker build failed

```bash
# Clear cache and rebuild
docker-compose -f ./docker/docker-compose.yml build --no-cache
```

### 2. API access timeout

Check proxy configuration, ensure server can access Gemini API.

### 3. Database locked

```bash
# Stop service then delete lock file
rm /opt/stock-analyzer/data/*.lock
```

### 4. Insufficient memory

The default Compose recommendation is already `1G`. If the container still hits OOM or is killed by the platform, raise the memory limit in `docker-compose.yml`; use `2G+` when running `server + analyzer` together, multi-stock analysis, market review, image reports, or screening:
```yaml
deploy:
  resources:
    limits:
      memory: 1G
    reservations:
      memory: 512M
```

For a constrained `512M` deployment, set `MAX_WORKERS=1`, start only one of `server` or `analyzer`, and reduce non-essential market review, news expansion, and image report tasks.

### 5. `Exited (132)` or `Illegal instruction` on Apple Silicon / ARM64 Linux VMs

**Symptom**: On newer-kernel `aarch64` Linux VMs running on Apple Silicon (e.g. M4 Ubuntu 26.04 VM), containers exit immediately with `Exited (132)` or `docker build` fails with `Illegal instruction (core dumped)`.

**Root Cause**: Newer ARM64 VM kernels expose `HWCAP2_SME`, causing NumPy's bundled OpenBLAS dynamic dispatch to execute SME instructions unsupported in non-streaming mode.

**Resolution**:

- **Docker deployment**: Current `Dockerfile` and `entrypoint.sh` automatically default `OPENBLAS_CORETYPE=ARMV8` on `aarch64`/`arm64` (leaving `x86_64` untouched). If using an older image or running commands via `docker-compose exec`, add `OPENBLAS_CORETYPE=ARMV8` to `.env` (or pass `-e OPENBLAS_CORETYPE=ARMV8` to `docker run`).
- **Direct deployment (pip + python)**: On bleeding-edge Linux distributions that default to Python 3.14 (such as Ubuntu 26.04), create your virtual environment with **Python 3.11 or 3.12** so pinned dependencies resolve prebuilt `aarch64` wheels instead of compiling C/Rust extensions from source, and `export OPENBLAS_CORETYPE=ARMV8` before starting if `Illegal instruction` occurs.

---

## Quick Migration

Migrate from one server to another:

```bash
# Source server: Package
cd /opt/stock-analyzer
tar -czvf stock-analyzer-backup.tar.gz .env data/ logs/ reports/

# Target server: Deploy
mkdir -p /opt/stock-analyzer
cd /opt/stock-analyzer
git clone <your-repo-url> .
tar -xzvf stock-analyzer-backup.tar.gz
docker-compose -f ./docker/docker-compose.yml up -d
```

---

## Option 4: GitHub Actions Deployment (Serverless)

**The simplest option!** No server needed, leverages GitHub's free compute resources.

### Advantages
- ✅ **Completely free** (2000 minutes/month)
- ✅ **No server needed**
- ✅ **Auto-scheduled execution**
- ✅ **Zero maintenance cost**

### Limitations
- ⚠️ Stateless (fresh environment each run)
- ⚠️ Scheduled timing may have few minutes delay
- ⚠️ Cannot provide HTTP API

### Deployment Steps

#### 1. Create GitHub Repository

```bash
# Initialize git (if not already)
cd /path/to/daily_stock_analysis
git init
git add .
git commit -m "Initial commit"

# Create GitHub repo and push
# After creating new repo on GitHub web:
git remote add origin https://github.com/your-username/daily_stock_analysis.git
git branch -M main
git push -u origin main
```

#### 2. Configure Secrets (Important!)

Go to repo page → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**

Add these Secrets:

| Secret Name | Description | Required |
|------------|------|------|
| `ANTHROPIC_API_KEY` | Anthropic API Key | Optional |
| `GEMINI_API_KEY` | Gemini AI API Key | Optional |
| `OPENAI_API_KEY` | OpenAI-compatible API Key | Optional |
| `AIHUBMIX_KEY` | AIHubMix API key | Optional |
| `WECHAT_WEBHOOK_URL` | WeChat Work Bot Webhook | Optional* |
| `FEISHU_WEBHOOK_URL` | Feishu Bot Webhook | Optional* |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token | Optional* |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID | Optional* |
| `TELEGRAM_MESSAGE_THREAD_ID` | Telegram Topic ID | Optional* |
| `EMAIL_SENDER` | Sender email | Optional* |
| `EMAIL_PASSWORD` | Email authorization code | Optional* |
| `SERVERCHAN3_SENDKEY` | ServerChan SendKey (supports Max `scx-`, SC3 `sctp`, and Turbo `SCT`) | Optional* |
| `CUSTOM_WEBHOOK_URLS` | Custom Webhook (comma-separated for multiple) | Optional* |
| `STOCK_LIST` | Watchlist, e.g., `600519,300750` | ✅ |
| `SERPAPI_API_KEYS` | SerpAPI Key | Recommended |
| `ANSPIRE_API_KEYS` | [Anspire](https://open.anspire.cn/dsa?share_code=QFBC0FYC) API key (optional; shared by LLM and search; availability depends on account permissions) | Optional |
| `TAVILY_API_KEYS` | Tavily Search API Key | Optional |
| `BOCHA_API_KEYS` | Bocha Search API Key | Optional |
| `BRAVE_API_KEYS` | Brave Search API Key | Optional |
| `MINIMAX_API_KEYS` | MiniMax Coding Plan Web Search | Optional |
| `TUSHARE_TOKEN` | Tushare Token | Optional |
| `FINNHUB_API_KEY` | Finnhub US stock data source API key (for symbol lookup and supplementing existing US realtime quotes; daily candles require a compatible plan and automatically fall back to other enabled daily sources when unavailable) | Optional |
| `GEMINI_MODEL` | Model name (default gemini-4-hydrogen) | Optional |

> *Note: Configure at least one notification channel, multiple channels supported for simultaneous push

##### Amazon Bedrock example

The default workflow does not pass `AWS_REGION` or `AWS_BEARER_TOKEN_BEDROCK` to the analysis job. Use the existing `custom` channel. Save the Bedrock API key as a repository **Secret** named `LLM_CUSTOM_API_KEY`. Under **Variables**, add each of the following as a separate repository variable.

```dotenv
LLM_CHANNELS=custom
LLM_CUSTOM_PROTOCOL=openai
LLM_CUSTOM_API_SURFACE=responses
LLM_CUSTOM_BASE_URL=https://bedrock-mantle.us-east-1.api.aws/v1
LLM_CUSTOM_MODELS=bedrock_mantle/openai.gpt-5.4
LITELLM_MODEL=bedrock_mantle/openai.gpt-5.4
```

This example uses Responses on Mantle. Choose a region and model available to your account and keep `LITELLM_MODEL` identical to the channel model. If you already use other channels, append `custom` to the `LLM_CHANNELS` list.

#### 3. Verify Workflow File

Ensure `.github/workflows/00-daily-analysis.yml` file exists and is committed:

```bash
git add .github/workflows/00-daily-analysis.yml
git commit -m "Add GitHub Actions workflow"
git push
```

#### 4. Manual Test Run

1. Go to repo page → **Actions** tab
2. Select **"Daily Stock Analysis"** workflow
3. Click **"Run workflow"** button
4. Select run mode:
   - `full` - Full analysis (stocks + market)
   - `market-only` - Market review only
   - `stocks-only` - Stock analysis only
5. Click green **"Run workflow"** button

#### 5. View Execution Logs

- Actions page shows run history
- Click specific run record to view detailed logs
- Analysis reports are saved as Artifacts for 30 days

### Schedule Details

Default configuration: **Monday to Friday, 18:00 Beijing Time** auto-execution

Modify time: Edit cron expression in `.github/workflows/00-daily-analysis.yml`:

```yaml
schedule:
  - cron: '0 10 * * 1-5'  # UTC time, +8 = Beijing time
```

Common cron examples:
| Expression | Description |
|--------|------|
| `'0 10 * * 1-5'` | Mon-Fri 18:00 (Beijing) |
| `'30 7 * * 1-5'` | Mon-Fri 15:30 (Beijing) |
| `'0 10 * * *'` | Daily 18:00 (Beijing) |
| `'0 2 * * 1-5'` | Mon-Fri 10:00 (Beijing) |

### Modify Watchlist

Method 1: Modify repo Secret `STOCK_LIST`

Method 2: Modify code directly then push:
```bash
# Modify .env.example or set default value in code
git commit -am "Update stock list"
git push
```

### FAQ

**Q: Why isn't the scheduled task running?**
A: GitHub Actions scheduled tasks may have 5-15 minute delays, and only trigger when repo has activity. Long periods without commits may cause workflow to be disabled.

**Q: How to view historical reports?**
A: Actions → Select run record → Artifacts → Download `analysis-reports-xxx`

**Q: Is the free quota enough?**
A: Each run takes about 2-5 minutes, 22 workdays per month = 44-110 minutes, well below the 2000 minute limit.

---

**Wishing you a smooth deployment!**
