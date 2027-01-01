# 贡献指南

感谢你对本项目的关注！欢迎任何形式的贡献。

## 🐛 报告 Bug

1. 先搜索 [Issues](https://github.com/ZhuLinsen/daily_stock_analysis/issues) 确认问题未被报告
2. 使用 Bug Report 模板创建新 Issue
3. 提供详细的复现步骤和环境信息

## 💡 功能建议

1. 先搜索 Issues 确认建议未被提出
2. 使用 Feature Request 模板创建新 Issue
3. 详细描述你的使用场景和期望功能

### Issue 跟进与自动清理

普通 Issue 连续 30 天无活动后会收到提醒，再过 14 天仍无进展才会自动关闭。补充正文、回复或更新评论均可继续跟进。
在 GitHub 上置顶的 Issue、带有 `bug`、`enhancement`、`help wanted`、`good first issue`、`security` 或 `pinned` 标签的 Issue，以及开放 PR 在标题或正文中引用的同仓 Issue，均豁免。请在 PR 中写明关联编号，例如 `Refs #123`。

维护者手动运行 **Stale Issues & PRs** 时默认只预览。选中 `apply_changes` 才会写入。每日定时任务会实际执行。日志分别列出置顶、开放 PR 关联及需要检查活跃度的 Issue。

如需给自动打标启用前的 PR 补标签，请在默认分支手动运行 **PR Labeler**，填写一个开放 PR 的编号 `pr_number`。先在运行摘要确认拟增删的标签，再勾选 `apply_changes` 重新计算并应用。工作流只管理 `size/S`、`size/M`、`size/L` 和 `size/XL` 四档规模，保留自定义规模标签。

## 🔧 提交代码

### 开发环境

```bash
# 克隆仓库
git clone https://github.com/ZhuLinsen/daily_stock_analysis.git
cd daily_stock_analysis

# 创建虚拟环境
python -m venv venv
source venv/bin/activate  # Linux/Mac
# venv\Scripts\activate   # Windows

# 安装依赖
pip install -r requirements.txt

# 配置环境变量
cp .env.example .env
```

### 提交流程

1. Fork 本仓库
2. 创建特性分支：`git checkout -b feature/your-feature`
3. 提交改动：`git commit -m 'feat: add some feature'`
4. 推送分支：`git push origin feature/your-feature`
5. 创建 Pull Request

用 PR 标题描述合入后发生的变化，在正文写清谁受益、哪些入口受影响，以及如何验证。Web、桌面端或报告有展示变化时，附上对应页面或报告的截图。发布说明按合入 PR 的标题和标签自动汇总，维护者确认分类并归档，贡献者无需手写 `docs/CHANGELOG.md`。

### AI 辅助与真人核验规范

参考 Ghostty、LLVM、curl、Rust 等主流开源社区实践，本项目对 AI 辅助贡献坚持 **「欢迎辅助、真人负责、轻量不折腾」**：

- **必须由真人读懂并把关**：允许使用 AI 辅助写代码或补测试，但提交者必须**逐行阅读并理解全部 `git diff`**、亲自核验关键路径，能够脱离 AI 独立解释改动并对代码正确性与后续维护负责。
- **作者豁免**：仅 ZhuLinsen 本人创建的 PR 免勾选、免打标、免自动关闭。按 GitHub 返回的 PR 作者账号 ID 判断。维护者编辑他人 PR 不会触发豁免。同一提交关联多个面向 main 的开放 PR 时，其他作者仍需逐一完成声明。
- **其他作者提交前必填**：真人核验后，在 PR 正文将模板中的真人核验项从 `- [ ]` 改为 `- [x]`。请保留原文。缺失、未勾选或重复声明会使 `human-review` 失败。编辑正文保存即可复查，无须新提交。勾选 AI 使用情况不能替代真人核验。更新代码后请重新核对。请勿添加 AI `Co-Authored-By`。
- **直接关闭**。面向 `main` 的非豁免 PR（包括已有 PR 和草稿）缺少有效声明时，检查会尝试添加 `needs-human-review` 标签，重新读取作者、目标分支、提交和正文，确认仍不合格后立即关闭。无需等待，也不会转成草稿。关闭不删除分支。完成核验并修改正文后可重开，复查通过后移除标签。此规则不适用于 Issue。
- **复查时机**。PR 事件触发无写权限的 `Human review signal`，默认分支上的 `Human review declaration` 读取 GitHub 元数据并写入 `human-review` 状态。合并冲突或首次贡献等待批准可能延迟事件检查。每日 UTC 02:17 巡检和在 `main` 上手动运行都会检查所有面向 `main` 的开放 PR，执行同样的关闭规则。
- **以下情况维护者可直接关闭（不消耗深度评审带宽）**：
  1. 未经真人审阅的纯 AI 自动 PR，或无人值守脚本/Agent 批量扫 Issue 连续提交的 PR；
  2. 第三方商业服务推广、含 `utm_` 等引流链接，或未明确披露即向第三方外传用户数据的 PR；
  3. 涉及外部券商结单/第三方格式解析等较大新功能，但缺乏真实脱敏样本或真实运行验证的 PR。
- **先议后做**：新增外部数据源、搜索引擎、券商解析器、三方依赖或较大新功能，建议先开 Issue 对齐必要性与样本（避免白做功）；常规 Bug 修复、文档纠偏与小改进可直接提 PR。

### Commit 规范

使用 [Conventional Commits](https://www.conventionalcommits.org/) 规范：

```
feat: 新功能
fix: Bug 修复
docs: 文档更新
style: 代码格式（不影响功能）
refactor: 重构
perf: 性能优化
test: 测试相关
chore: 构建/工具相关
```

示例：
```
feat: 添加钉钉机器人支持
fix: 修复 429 限流重试逻辑
docs: 更新 README 部署说明
```

### 代码规范

- Python 代码遵循 PEP 8
- 运行日志（`logger.*` / `logging.*`）统一使用简洁英文；用户可见报告、推送通知与机器人回复保留多语言配置
- 函数和类需要添加 docstring
- 重要逻辑添加注释
- 涉及用户可见契约、配置项或部署步骤的新功能/变更需更新对应模块文档；常规小 bugfix 与非契约改动无需往 `docs/full-guide.md` / `docs/full-guide_EN.md` 追加说明（避免多 PR 冲突，可在发布时汇总）

### CI 自动检查

提交 PR 后，CI 会自动运行以下检查：

仅修改普通 `docs/**`、非治理类 Markdown 或 `LICENSE` 时，CI 保留轻量的变更检测、治理校验和门禁汇总，但跳过 3 个后端测试 shard、Docker、Web 与桌面打包。被离线测试直接读取的契约文档、静态 API 规格与 Markdown fixture 仍会触发后端测试。`AGENTS.md`、`.github/instructions/**`、`.agents/skills/**` 等治理资产仍会由 `ai-governance` 校验；配置、依赖、工作流等会影响运行的文本文件仍执行对应完整检查。

| 检查项 | 说明 | 必须通过 |
|--------|------|:--------:|
| backend-gate | `scripts/ci_gate.sh`（py_compile + flake8 严重错误 + 英文日志检查 + 离线 pytest（含代码识别和 YFinance 转换）） | ✅ |
| docker-build | Docker 镜像构建与关键模块导入 smoke | ✅ |
| web-gate | 按路径执行前端 lint、构建、测试与 Playwright 截图，产物名为 `web-ui-evidence-<head SHA>` | ✅（触发时） |
| pr-review | 暂停 PR 自动触发，仅保留维护者通过 `workflow_dispatch` 按 PR 编号手动运行；通过 GitHub API 读取 PR 元数据和 diff，不检出或执行 fork PR 代码 | ❌（辅助项） |
| pr-labeler | 通过 GitHub API 在 PR 创建/更新时自动按路径与变更规模打标（不检出或执行 fork PR 代码） | ❌（辅助项） |
| network-smoke | 定时/手动执行 `pytest -m network` + `scripts/test.sh quick`（非阻断） | ❌（观测项） |

`./scripts/test.sh code` 和 `./scripts/test.sh yfinance` 仍可单独运行，与离线 CI 使用同一套 pytest 用例；请先安装 `.github/requirements-ci.txt` 中的测试依赖。

**本地运行检查：**

```bash
# backend gate（推荐）
python -m pip install -r .github/requirements-ci.txt
./scripts/ci_gate.sh

# 单独检查运行时日志是否为英文
python scripts/check_english_logs.py

# 前端 gate（如修改了 apps/dsa-web）
cd apps/dsa-web
npm ci
npm run lint
npm run build
```

### 版本发布

发布工作流先将版本标签解析为完整提交 SHA，后端分片门禁、镜像和桌面构建使用同一个提交。公开镜像发布前，工作流检查当前运行的发布说明及 Windows、macOS 附件是否齐全且未过期。若发布附件过期，重新运行整个发布工作流以生成附件。

## 📋 产品演进原则与优先贡献方向

项目已具备完整核心主链路，后续坚持 **「做减法、重核心、做简单」** 原则：优先把核心功能做稳做深，克制新增边角料功能、重复模板、平行入口或低频开关。**开发较大新功能前，建议先开 Issue 对齐必要性（避免白做功）；常规 Bug 修复、体验优化和小改进可直接提 PR。**

优先欢迎的贡献方向（按优先级排序，核心入口见 [README](../README.md)）：

- 🐛 **核心链路 Bug 修复与稳定性提升**（数据抓取、分析准确率、容错超时、推送可靠）
- ✨ **做减法与体验简化**（精简复杂配置、收敛重复代码与交互噪音、提升排障效率）
- ⚡ **性能优化与测试补强**（覆盖真实风险路径的确定性测试）
- 📖 **文档纠偏与精简**（保持与实际代码一致，不堆叠重复说明）
- 🧩 **经 Issue 对齐的高价值核心能力**（明确解决高频刚需且不破坏现有简洁性）

## ❓ 问题解答

如有任何问题，欢迎：
- 创建 Issue 讨论
- 查看已有 Issue

再次感谢你的贡献！ 🎉
