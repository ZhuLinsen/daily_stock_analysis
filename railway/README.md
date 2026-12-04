# DSA Railway 源码

`railway/` 包含这套部署的 Dockerfile、启动配置和定制代码。Dockerfile 基于固定摘要的官方镜像构建，安装 Codex CLI 0.144.3，并在构建时应用定制。

## 下载

Releases 提供完整源码 ZIP 和 Railway 定制代码 ZIP。完整包随附上游许可证。

## 目录

- `railway/Dockerfile` 配置 Codex CLI、美股资讯刷新和分析上下文。
- `railway/codex_ask.py` 和 `railway/patch_codex_ask.py` 将原有「问股」界面接到只读的 Codex CLI 分析流程。
- `railway/report_news.py` 和 `railway/patch_report_news.py` 在报告的相关资讯区展示该报告保存的 RSS 条目。
- `railway/patch_codex_usage.py` 从 Codex CLI 的结构化事件读取实际 Token 计数。

## 部署

在 Railway 中以 `railway/` 为 Docker 构建目录，将持久卷挂载至 `/app/data`。首次部署时在 Railway 变量中设置 `DSA_BOOTSTRAP_PASSWORD`，并为 Codex CLI 完成账号登录。问股默认使用 Railway 注入的公开域名校验来源。若使用自定义域名，可将 `DSA_CODEX_ASK_ORIGIN` 设为对应的 HTTPS 来源。

持仓、自选、资讯源、历史研报和登录数据由服务的持久卷保存。本压缩包包含 Railway 定制源码。官方完整源码可从下方链接下载。

官方源码版本 https://github.com/ZhuLinsen/daily_stock_analysis/tree/v3.35.0
