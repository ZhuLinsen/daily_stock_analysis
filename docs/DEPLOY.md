# 🚀 部署指南

本文档介绍如何将 A股自选股智能分析系统部署到服务器。

## 📋 部署方案对比

| 方案 | 优点 | 缺点 | 推荐场景 |
|------|------|------|----------|
| **Docker Compose** ⭐ | 一键部署、环境隔离、易迁移、易升级 | 需要安装 Docker | **推荐**：大多数场景 |
| **直接部署** | 简单直接、无额外依赖 | 环境依赖、迁移麻烦 | 临时测试 |
| **Systemd 服务** | 系统级管理、开机自启 | 配置繁琐 | 长期稳定运行 |
| **Supervisor** | 进程管理、自动重启 | 需要额外安装 | 多进程管理 |

**结论：推荐使用 Docker Compose，迁移最快最方便！**

---

## 🐳 方案一：Docker Compose 部署（推荐）

### 1. 安装 Docker

```bash
# Ubuntu/Debian
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER

# CentOS
sudo yum install -y docker docker-compose
sudo systemctl start docker
sudo systemctl enable docker
```

### 2. 准备配置文件

```bash
# 克隆代码（或上传代码到服务器）
git clone <your-repo-url> /opt/stock-analyzer
cd /opt/stock-analyzer

# 复制并编辑配置文件
cp .env.example .env
vim .env  # 填入真实的 API Key 等配置
```

### 3. 一键启动

```bash
# 构建并启动（同时包含定时分析和 Web 界面服务）
docker-compose -f ./docker/docker-compose.yml up -d

# 查看日志
docker-compose -f ./docker/docker-compose.yml logs -f

# 查看运行状态
docker-compose -f ./docker/docker-compose.yml ps
```

启动成功后，在浏览器输入 `http://服务器公网IP:8000` 即可打开 Web 管理界面。如果打不开，记得先在云服务器控制台的「安全组」里放行 8000 端口。

> 不知道怎么访问？→ [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

### 3.1 资源建议

默认 `docker/docker-compose.yml` 为每个服务设置 `limits.memory: 1G`、`reservations.memory: 512M`，这是完整分析场景的推荐起点。

- 最低可尝试：`512M`，仅适合轻量 Web/API、单股、低并发场景，建议设置 `MAX_WORKERS=1`。
- 推荐：`1G`，适合单独运行 `server` 或 `analyzer` 的常规分析。
- 高负载：`2G+`，适合同时启动 `server + analyzer`、多股票、默认 `MAX_WORKERS=3`、大盘复盘、新闻扩展、图片报告或选股。

如果只能使用 `512M`，请避免同时启动 `server` 和 `analyzer`，并关闭非必要的大盘复盘、新闻扩展和图片报告能力。

### 3.2 避免重复定时推送

建议只保留一个自动调度入口：独立 `analyzer`，或开启 `SCHEDULE_ENABLED=true` 的 `server`。排查 NAS 上遗留的 `--schedule` 容器及重复部署；两个实例使用独立数据库时无法去重。

CLI 与 Web/API 的每日定时任务会在 `DATABASE_PATH` 指向的同一个 SQLite 文件中原子认领本次计划时间。相同到期时刻、自选股/持仓来源、分析/推送选项和报告口径只自动派发一次，即使第二个进程在第一个结束后才触发。不同时间点、不同自选股或不同分析/推送选项仍独立执行。到期时间按调度器所在进程的时区换算为 UTC；同一部署应保持 `TZ` 一致。官方 Compose 的两个服务默认共享 `data/`，因此共享认领记录。

这是“自动派发至多一次”，不是失败自动重试或通知送达保证。认领后进程退出、超时、分析失败（可能已发出部分通知）都不会让另一个定时器重复整轮任务；确认结果后可用 Web 的“立即运行”手动补跑。认领发生在实际执行边界，并固定自选股快照，避免保存设置与异步启动之间的竞态；因忙碌而未启动的 Web 任务不会认领。启动时立即运行、手动 CLI/API 分析及“立即运行”不参与此去重，也不会被它阻止。记录自动保留约 7 天；数据库不可写或锁超时会记录错误并跳过本轮，Web 调度状态会显示认领错误。

本机制依赖共享 SQLite 文件的可靠文件锁，仅覆盖同主机进程及使用同一个本地 bind mount 的容器；不承诺独立数据库、NFS 或跨主机部署的分布式去重。无需新增配置或修改历史分析数据。

### 4. 常用管理命令

```bash
# 停止服务
docker-compose -f ./docker/docker-compose.yml down

# 重启服务
docker-compose -f ./docker/docker-compose.yml restart

# 更新代码后重新部署
git pull
docker-compose -f ./docker/docker-compose.yml build --no-cache
docker-compose -f ./docker/docker-compose.yml up -d

# 进入容器调试
docker-compose -f ./docker/docker-compose.yml exec -u dsa stock-analyzer bash

# 手动执行一次分析
docker-compose -f ./docker/docker-compose.yml exec -u dsa stock-analyzer python main.py --no-notify
```

### 5. 数据持久化

数据自动保存在宿主机目录：
- `./data/` - 数据库文件
- `./logs/` - 日志文件
- `./reports/` - 分析报告

### 6. 权限说明

Docker 镜像启动入口会自动创建并修复 `./data`、`./logs`、`./reports` 对应挂载目录的权限，然后降权为非 root 用户 (`dsa`, UID 1000) 运行应用。普通部署不需要手动 `chown` / `chmod`。

如果你显式指定了 `--user` / Compose `user:`，或使用只读挂载、rootless Docker、NFS 等不允许容器修复属主的环境，请确保实际运行用户对这些目录具备写入权限。

---

### 镜像发布失败后的恢复

发布 CI 先使用按版本与运行实例隔离的暂存标签（`stage-<tag>-<run_id>-<attempt>`）合并多架构 Docker 清单并校验子架构摘要一致，完成溯源校验及桌面产物后发布 GitHub Release。新版本不再额外生成 `sha-<revision>` 标签，固定镜像版本请直接使用正式版本标签（`docker pull <repo>:<tag>`）或不可变清单摘要（`docker pull <repo>@sha256:...`）。随后分为两个独立阶段推进公开标签：

1. **版本标签推广（`promote-docker-version`）**：按版本独立并发，直接校验并写入各启用仓库的 `:<tag>` 标签，不依赖也不在锁外预读 `latest`，避免并发发布排队取消或 `latest` 查询/回滚竞态阻断版本镜像。
2. **`latest` 推广（`promote-docker-latest`）**：仅由正式发布工作流（`.github/workflows/release.yml`）独占 `release-docker-latest` 串行并发组，并启用 `queue: max`（`cancel-in-progress: false`），使多个并发正式发布按序排队而不取消等待中的推广任务；所有 `latest` 读取、决策与写入均在该串行临界区内完成。手动镜像发布工作流（`.github/workflows/ghcr-dockerhub.yml`）使用独立的按分支与标签隔离的并发组，严格校验自定义标签格式（仅允许 `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`，拒绝 `latest`、正式 SemVer 标签 `vX.Y.Z` / `X.Y.Z` 与 `stage-` 前缀），并核对 `metadata-action` 实际解析结果，确保手动构建无法写入 `latest` 或篡改正式版本标签。推广前会**按启用仓库分别**以 SemVer 降序核对所有更高稳定版 GitHub Release 在该仓库的实际版本标签：某仓库尚未发布更高版本镜像时，不会阻断该仓库推进当前就绪版本，也不会导致已发布更高版本的其他仓库（如启用 Docker Hub 前已更新的 GHCR）被降级；若某仓库存在镜像已就绪的更高稳定版，则在该仓库 `latest` 已指向该版本时跳过，否则自动收敛到该仓库最高已就绪版本。

失败后的核对与恢复步骤（先区分**仅重跑失败的推广任务**、**补齐版本标签**、**首次发布无旧摘要**与**按旧摘要恢复 `latest`**）：

1. **先按版本标签核对两仓库摘要**：重跑前先检查 GHCR 与 Docker Hub 对应版本标签及摘要（如 `docker buildx imagetools inspect <repo>:<tag>` 或按版本拉取 `docker pull <repo>:<tag>`），确认缺失的是版本标签还是 `latest`。
2. **优先仅重跑失败的推广任务（复用原发布摘要）**：若 `docker-merge-manifest` 与 `publish-release` 已成功、仅 `promote-docker-version` 或 `promote-docker-latest` 失败，请在 GitHub Actions 原发布运行页面点击 **Re-run failed jobs**，直接复用该次运行已暂存的多架构清单摘要推进标签，避免重新构建镜像或重复上传桌面产物。若原运行已过期无法仅重跑失败任务，再通过 `workflow_dispatch` 触发对应标签的 Release 工作流。
3. **仅补齐版本标签**：若任一启用仓库缺少 `:<tag>` 或摘要不一致，仅重跑失败任务（或重跑该标签的 Release 工作流）即可；对于已存在更高稳定版镜像且 `latest` 已指向该版本的仓库，重跑会跳过该仓库的 `latest` 更新，不会造成降级。
4. **首次发布（无旧 `latest` 摘要）的核对与重跑**：若任务摘要显示 `has no previous latest` 或 `skipped restore (first release; no previous latest digest existed)`，说明仓库此前不存在旧 `latest`，不要执行按旧摘要回滚命令；先用 `docker buildx imagetools inspect <repo>:latest` 核对两仓库实际状态，确认镜像版本标签完好后重跑失败的推广任务以补齐 `latest`。
5. **存在旧摘要时检查或恢复 `latest`**：`latest` 推广失败时，工作流仅恢复本次实际尝试更新且仍指向本次目标摘要的仓库 `latest`，并使用 `--prefer-index=false` 保持单架构/多架构原清单摘要不变，同时在任务摘要中逐仓库记录查询失败、跳过恢复、恢复成功及需要人工核对（`manual check required`）的结果。仅当任务摘要明确记录了旧摘要 `<old_digest>` 且提示需人工核对时，按摘要中的 `docker buildx imagetools create --prefer-index=false -t <repo>:latest <repo>@<old_digest>` 命令恢复，或在确认无更新镜像已就绪版本后重跑失败的推广任务。

## 🖥️ 方案二：直接部署

### 1. 安装 Python 环境

```bash
# 安装 Python 3.10+
sudo apt update
sudo apt install -y python3.10 python3.10-venv python3-pip

# 创建虚拟环境
python3.10 -m venv /opt/stock-analyzer/venv
source /opt/stock-analyzer/venv/bin/activate
```

### 2. 安装依赖

```bash
cd /opt/stock-analyzer
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> **零额外 LLM SDK 依赖**：OpenAI、Anthropic、Gemini、DeepSeek、Azure OpenAI/Foundry、Cohere、Vertex AI Express、Ollama 及任意第三方中转站均通过原生 `httpx` 运行，仅安装 `requirements.txt` 即可。仅当使用 Google Vertex AI 的 GCP ADC / Service Account 认证时，需额外安装 `pip install google-auth`；AWS Bedrock / SageMaker 请通过 OpenAI 兼容端点或中转网关接入（`LLM_CHANNELS=custom`）。

### 3. 配置环境变量

```bash
cp .env.example .env
vim .env  # 填入配置
```

### 4. 运行

```bash
# 单次运行
python main.py

# 定时任务模式（前台运行）
python main.py --schedule

# 后台运行（使用 nohup）
nohup python main.py --schedule > /dev/null 2>&1 &

# 启动 Web 管理界面（云服务器需先在 .env 中设置 WEBUI_HOST=0.0.0.0）
python main.py --webui-only

# 启动 Web 界面（启动时执行一次分析；需每日定时请加 --schedule 或设 SCHEDULE_ENABLED=true）
python main.py --webui
```

> 不知道怎么访问？→ [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

---

## 🔧 方案三：Systemd 服务

创建 systemd 服务文件实现开机自启和自动重启：

### 1. 创建服务文件

```bash
sudo vim /etc/systemd/system/stock-analyzer.service
```

内容：
```ini
[Unit]
Description=A股自选股智能分析系统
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

### 2. 启动服务

```bash
# 重载配置
sudo systemctl daemon-reload

# 启动服务
sudo systemctl start stock-analyzer

# 开机自启
sudo systemctl enable stock-analyzer

# 查看状态
sudo systemctl status stock-analyzer

# 查看日志
journalctl -u stock-analyzer -f
```

---

## ⚙️ 配置说明

### 必须配置项

| 配置项 | 说明 | 获取方式 |
|--------|------|----------|
| `MODELFLARE_KEY` / `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `AIHUBMIX_KEY` / `ANSPIRE_API_KEYS` | AI 模型至少配置一个；按需选择服务商 | 对应服务商控制台 |
| `STOCK_LIST` | 自选股列表 | 逗号分隔的股票代码；已登记指数显式形态（如 `sh000016`、`930606.CSI`、`sz399365`）经一次性 `--stocks` 或 GitHub Actions 入口支持（本地 `.env`/Docker 无参数默认运行保持股票语义，指数需配 `--stocks`），规则见 [指数自选股配置](full-guide.md#指数自选股配置) |
| 通知渠道 | 至少配置一个，如企业微信、飞书、Telegram 或邮件 | 对应通知平台 |

### 可选配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `SCHEDULE_ENABLED` | `false` | 是否启用定时任务 |
| `SCHEDULE_TIME` | `18:00` | 每日执行时间 |
| `MARKET_REVIEW_ENABLED` | `true` | 是否启用大盘复盘 |
| `SERPAPI_API_KEYS` | - | SerpAPI 实时金融新闻搜索（推荐） |
| `AIHUBMIX_KEY` | - | AIHubMix API Key（可选） |
| `ANSPIRE_API_KEYS` | - | [Anspire](https://open.anspire.cn/dsa?share_code=QFBC0FYC) API Key（可选，模型与搜索共用；可用性以账号权限为准） |
| `TAVILY_API_KEYS` | - | Tavily 新闻搜索（可选） |
| `MINIMAX_API_KEYS` | - | MiniMax 搜索（可选） |

---

## 🌐 代理配置

如果服务器在国内，访问 Gemini API 需要代理：

### Docker 方式

编辑 `docker-compose.yml`：
```yaml
environment:
  - http_proxy=http://your-proxy:port
  - https_proxy=http://your-proxy:port
```

### 直接部署方式

编辑 `main.py` 顶部：
```python
os.environ["http_proxy"] = "http://your-proxy:port"
os.environ["https_proxy"] = "http://your-proxy:port"
```

---

## 📊 监控与维护

### 日志查看

```bash
# Docker 方式
docker-compose -f ./docker/docker-compose.yml logs -f --tail=100

# 直接部署
tail -f /opt/stock-analyzer/logs/stock_analysis_*.log
```

### 健康检查

```bash
# 检查进程
ps aux | grep main.py

# 检查最近的报告
ls -la /opt/stock-analyzer/reports/
```

### 定期维护

```bash
# 清理旧日志（保留7天）
find /opt/stock-analyzer/logs -mtime +7 -delete

# 清理旧报告（保留30天）
find /opt/stock-analyzer/reports -mtime +30 -delete
```

---

## ❓ 常见问题

### 1. Docker 构建失败

```bash
# 清理缓存重新构建
docker-compose -f ./docker/docker-compose.yml build --no-cache
```

### 2. API 访问超时

检查代理配置，确保服务器能访问 Gemini API。

### 3. 数据库锁定

```bash
# 停止服务后删除 lock 文件
rm /opt/stock-analyzer/data/*.lock
```

### 4. 内存不足

默认 Compose 已推荐 `1G`。如果仍出现 OOM 或平台杀掉容器，请提高 `docker-compose.yml` 中的内存限制；同时跑 `server + analyzer`、多股票、大盘复盘、图片报告或选股时建议 `2G+`：
```yaml
deploy:
  resources:
    limits:
      memory: 1G
    reservations:
      memory: 512M
```

低配环境只能使用 `512M` 时，建议设置 `MAX_WORKERS=1`，只启动 `server` 或 `analyzer` 其中一个服务，并减少非必要的大盘复盘、新闻扩展和图片报告任务。

### 5. WebUI 打开后 UI 元素异常变大 / 布局错乱

**症状**：能访问 8000 端口，但页面上的文字、按钮、卡片异常放大，没有正常布局。

**根因**：`static/index.html` 存在，但 CSS/JS 资源文件缺失（`static/assets/` 为空或不存在），浏览器无法加载样式与脚本，导致裸 HTML 渲染。

**解决方法**：

- **Docker 部署**：执行以下命令重新构建镜像（确保前端已正确打包进镜像）：
  ```bash
  docker-compose -f ./docker/docker-compose.yml down
  docker-compose -f ./docker/docker-compose.yml build --no-cache
  docker-compose -f ./docker/docker-compose.yml up -d
  ```
  构建完成后刷新浏览器缓存（`Ctrl+Shift+R`）再访问。

- **直接部署（pip + python）**：先构建前端，再启动服务：
  ```bash
  # 安装 Node.js 18+（推荐 20+，如尚未安装）
  # 构建前端
  cd apps/dsa-web
  npm ci
  npm run build
  cd ../..
  # 启动服务
  python main.py --webui-only
  ```

**验证**：用浏览器开发者工具（F12 → Network）检查是否有 `/assets/index-*.js` 和 `/assets/index-*.css` 的 404 错误；如有，说明资源缺失，按上述步骤重新构建即可。

### 6. Apple Silicon / ARM64 Linux 虚拟机报 `Exited (132)` 或 `Illegal instruction`

**症状**：在 Apple Silicon（如 M4）宿主机上的新内核 Linux 虚拟机（`aarch64`，如 Ubuntu 26.04 VM）中，运行容器立即以 `Exited (132)` 退出，或本地 `docker build` 在 Python 冒烟步骤报 `Illegal instruction (core dumped)`。

**根因**：部分新内核 ARM64 虚拟机向客户机暴露了 `HWCAP2_SME`，触发 NumPy 内置 OpenBLAS 分发到当前非 streaming 模式不支持的 SME 指令集。

**解决方法**：

- **Docker 部署**：新版 `Dockerfile` 与启动入口已在 `aarch64`/`arm64` 下默认注入 `OPENBLAS_CORETYPE=ARMV8`（不影响 `x86_64`）；若使用旧镜像或通过 `docker-compose exec` 直接执行命令，可在 `.env` 中显式添加 `OPENBLAS_CORETYPE=ARMV8`（单次 `docker run` 加 `-e OPENBLAS_CORETYPE=ARMV8`）。
- **直接部署（pip + python）**：在较新的 Linux 发行版（如默认携带 Python 3.14 的 Ubuntu 26.04）上，建议使用 **Python 3.11 或 3.12** 创建虚拟环境，以直接命中 `requirements.txt` 锁定版本的 `aarch64` 预编译 wheel、避免源码编译失败；若运行时仍出现 `Illegal instruction`，启动前设置 `export OPENBLAS_CORETYPE=ARMV8`。

---

## 🔄 快速迁移

从一台服务器迁移到另一台：

```bash
# 源服务器：打包
cd /opt/stock-analyzer
tar -czvf stock-analyzer-backup.tar.gz .env data/ logs/ reports/

# 目标服务器：部署
mkdir -p /opt/stock-analyzer
cd /opt/stock-analyzer
git clone <your-repo-url> .
tar -xzvf stock-analyzer-backup.tar.gz
docker-compose -f ./docker/docker-compose.yml up -d
```

---

## ☁️ 方案四：GitHub Actions 部署（免服务器）

**最简单的方案！** 无需服务器，利用 GitHub 免费计算资源。

### 优势
- ✅ **完全免费**（每月 2000 分钟）
- ✅ **无需服务器**
- ✅ **自动定时执行**
- ✅ **零维护成本**

### 限制
- ⚠️ 无状态（每次运行是新环境）
- ⚠️ 定时可能有几分钟延迟
- ⚠️ 无法提供 HTTP API

### 部署步骤

#### 1. 创建 GitHub 仓库

```bash
# 初始化 git（如果还没有）
cd /path/to/daily_stock_analysis
git init
git add .
git commit -m "Initial commit"

# 创建 GitHub 仓库并推送
# 在 GitHub 网页上创建新仓库后：
git remote add origin https://github.com/你的用户名/daily_stock_analysis.git
git branch -M main
git push -u origin main
```

#### 2. 配置 Secrets（重要！）

打开仓库页面 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**

添加以下 Secrets：

| Secret 名称 | 说明 | 必填 |
|------------|------|------|
| `ANTHROPIC_API_KEY` | Anthropic API Key | 可选 |
| `GEMINI_API_KEY` | Gemini AI API Key | 可选 |
| `OPENAI_API_KEY` | OpenAI 兼容 API Key | 可选 |
| `AIHUBMIX_KEY` | AIHubMix API Key | 可选 |
| `WECHAT_WEBHOOK_URL` | 企业微信机器人 Webhook | 可选* |
| `FEISHU_WEBHOOK_URL` | 飞书机器人 Webhook | 可选* |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token | 可选* |
| `TELEGRAM_CHAT_ID` | Telegram Chat ID | 可选* |
| `TELEGRAM_MESSAGE_THREAD_ID` | Telegram Topic ID | 可选* |
| `EMAIL_SENDER` | 发件人邮箱 | 可选* |
| `EMAIL_PASSWORD` | 邮箱授权码 | 可选* |
| `SERVERCHAN3_SENDKEY` | Server酱³ Sendkey | 可选* |
| `CUSTOM_WEBHOOK_URLS` | 自定义 Webhook（多个逗号分隔） | 可选* |
| `STOCK_LIST` | 自选股列表，如 `600519,300750` | ✅ |
| `SERPAPI_API_KEYS` | SerpAPI Key | 推荐 |
| `ANSPIRE_API_KEYS` | [Anspire](https://open.anspire.cn/dsa?share_code=QFBC0FYC) API Key（可选，模型与搜索共用；可用性以账号权限为准） | 可选 |
| `TAVILY_API_KEYS` | Tavily 搜索 API Key | 可选 |
| `BOCHA_API_KEYS` | 博查搜索 API Key | 可选 |
| `BRAVE_API_KEYS` | Brave Search API Key | 可选 |
| `MINIMAX_API_KEYS` | MiniMax Coding Plan Web Search | 可选 |
| `SEARXNG_BASE_URLS` | SearXNG 自建实例（无配额兜底，需在 settings.yml 启用 format: json）；留空时仅在显式启用公共实例发现后使用 `searx.space` | 可选 |
| `SEARXNG_PUBLIC_INSTANCES_ENABLED` | 是否在 `SEARXNG_BASE_URLS` 为空时自动从 `searx.space` 获取公共实例（默认 `false`） | 可选 |
| `TUSHARE_TOKEN` | Tushare Token | 可选 |
| `GEMINI_MODEL` | 模型名称（默认 gemini-4-hydrogen） | 可选 |

> *注：通知渠道至少配置一个，支持多渠道同时推送

#### 3. 验证 Workflow 文件

确保 `.github/workflows/00-daily-analysis.yml` 文件存在且已提交：

```bash
git add .github/workflows/00-daily-analysis.yml
git commit -m "Add GitHub Actions workflow"
git push
```

#### 4. 手动测试运行

1. 打开仓库页面 → **Actions** 标签
2. 选择 **"每日股票分析"** workflow
3. 点击 **"Run workflow"** 按钮
4. 选择运行模式：
   - `full` - 完整分析（股票+大盘）
   - `market-only` - 仅大盘复盘
   - `stocks-only` - 仅股票分析
5. 点击绿色 **"Run workflow"** 按钮

#### 5. 查看执行日志

- Actions 页面可以看到运行历史
- 点击具体的运行记录查看详细日志
- 分析报告会作为 Artifact 保存 30 天

### 定时说明

默认配置：**周一到周五，北京时间 18:00** 自动执行

修改时间：编辑 `.github/workflows/00-daily-analysis.yml` 中的 cron 表达式：

```yaml
schedule:
  - cron: '0 10 * * 1-5'  # UTC 时间，+8 = 北京时间
```

常用 cron 示例：
| 表达式 | 说明 |
|--------|------|
| `'0 10 * * 1-5'` | 周一到周五 18:00（北京时间） |
| `'30 7 * * 1-5'` | 周一到周五 15:30（北京时间） |
| `'0 10 * * *'` | 每天 18:00（北京时间） |
| `'0 2 * * 1-5'` | 周一到周五 10:00（北京时间） |

### 修改自选股

方法一：修改仓库 Secret `STOCK_LIST`

方法二：直接修改代码后推送：
```bash
# 修改 .env.example 或在代码中设置默认值
git commit -am "Update stock list"
git push
```

### 常见问题

**Q: 为什么定时任务没有执行？**
A: GitHub Actions 定时任务可能有 5-15 分钟延迟，且仅在仓库有活动时才触发。长时间无 commit 可能导致 workflow 被禁用。

**Q: 如何查看历史报告？**
A: Actions → 选择运行记录 → Artifacts → 下载 `analysis-reports-xxx`

**Q: 免费额度够用吗？**
A: 每次运行约 2-5 分钟，一个月 22 个工作日 = 44-110 分钟，远低于 2000 分钟限制。

---

## 🌐 云服务器上部署了，但不知道怎么用浏览器访问？

详见 → [云服务器 Web 界面访问指南](deploy-webui-cloud.md)

涵盖：直接部署和 Docker 两种方式的启动与访问、安全组/防火墙配置、常见问题排查、Nginx 反向代理（可选）。

---

**祝部署顺利！🎉**
