# 桌面端打包说明 (Electron + React UI)

本项目可打包为桌面应用，使用 Electron 作为桌面壳，`apps/dsa-web` 的 React UI 作为界面。

## 桌面菜单

- Windows 和 Linux 主窗口默认收起菜单栏，单按 `Alt` 可显示“编辑 / 视图 / 帮助”。收起时仍可用 `Ctrl+C`、`Ctrl+V`、`Ctrl+R`、`Ctrl+0` 和 `F11` 复制、粘贴、刷新、重置缩放和切换全屏。
- 在“帮助 → 关于 DSA”查看当前客户端版本。macOS 保留系统菜单栏，从应用菜单的“关于”查看版本。
- 选择“帮助 → 检查更新”可手动检查新版本。Windows 安装版下载完成后，若曾选择“稍后”，再次点击可重新打开重启安装确认框。其他版本按提示前往 GitHub 发布页手动下载。
- “帮助”也可打开使用指南、当前客户端的日志目录和 GitHub 问题反馈页。中文系统使用中文指南，其他语言使用英文指南。反馈页面需手动提交，客户端不会自动上传日志。

## 架构说明

- React UI（Vite 构建）由本地 FastAPI 服务托管
- Electron 启动时自动拉起后端服务，等待 `/api/health` 就绪后加载 UI
- Windows 便携/安装模式下，用户配置文件 `.env` 和数据库放在 exe 同级目录；macOS 打包版使用 Electron 用户数据目录保存运行时配置
- 桌面端会自动从本机 `8000-8100` 选择可用端口，并把实际选择的端口同步给内置后端；桌面端不依赖 `.env` 里的 `WEBUI_PORT` 来决定窗口连接地址，避免用户改端口后 Electron 仍等待旧端口导致启动超时
- Desktop backend 默认随 `requirements.txt` 安装并冻结 `futu-api==10.8.6808`；Windows/macOS 构建脚本会在源码环境和 PyInstaller 产物中分别执行 `import futu`，防止发布包只安装但未携带 SDK。
- 筹码分布依赖的 `py_mini_racer` 按构建环境实际安装版本完整收集 Python 模块、原生库和运行数据；不跨版本手工拼接 DLL、ICU 或 snapshot 文件。Windows/macOS 明确要求 `mini-racer>=0.13.2`，避免旧版冻结加载器从 bundle 根目录寻找原生库、与包目录收集布局不一致；Linux 继续沿用 AkShare 原有依赖。Windows/macOS 构建脚本会在源码环境和冻结后的后端中执行 `MiniRacer().eval('1 + 1')`，原生库缺失或版本不匹配会阻断打包。仅成功 `import py_mini_racer` 不足以验收；这一离线检查不代表在线东财接口一定可用。
- 报告“分享”按钮使用 Electron 自带的隐藏 Chromium 窗口渲染本地后端输出的受限 HTML，并保存为 PNG；桌面安装包无需额外携带 `wkhtmltoimage`、`markdown-to-file` 或 Playwright 浏览器。
- 启动加载页（`apps/dsa-desktop/renderer/loading.html`）按系统语言展示中英双语启动进度；若本地后端启动超时或失败，页面直接提供**重试启动**、**打开日志目录**与**复制脱敏诊断信息**按钮，方便排查和提交 Issue。

## macOS 一键安装（推荐）

由于当前 macOS DMG 尚未接入 Apple Developer 公证，通过浏览器直接下载 DMG 会被 macOS 写入 `com.apple.quarantine` 隔离属性并弹出拦截提示。在“终端”执行官方安装脚本通过 `curl` 直接下载官方 GitHub Release，可**自动识别 Apple 芯片（`arm64`，含 Rosetta 2 终端识别）或 Intel（`x64`）**、**强制校验 SHA-256（优先 `SHA256SUMS.txt`，旧版如 `v3.35.0` 无独立清单时自动回退校验 GitHub Release API 官方 `sha256:` 摘要）**、在替换旧 `.app` 前自动保留旧包内尚未迁移的 `.env` 与数据库到 macOS 用户数据目录（保留已有数据），并通过安装目录互斥锁与中断回滚安全安装到 `/Applications`（不触发浏览器下载隔离）：

```bash
curl -fsSL https://raw.githubusercontent.com/ZhuLinsen/daily_stock_analysis/main/scripts/install-macos.sh | bash
```

常用参数（通过 `bash -s --` 传入）：

- 指定版本：`curl -fsSL https://raw.githubusercontent.com/ZhuLinsen/daily_stock_analysis/main/scripts/install-macos.sh | bash -s -- --version v3.36.0`
- 安装到当前用户目录（无 `/Applications` 写权限时）：`... | bash -s -- --dir "$HOME/Applications"`
- 仅查看解析后的架构、版本与下载地址（不下载不写入）：`... | bash -s -- --dry-run`
- 安装后不自动启动：`... | bash -s -- --no-open`

## 本地开发

一键启动（开发模式）：

```bash
powershell -ExecutionPolicy Bypass -File scripts\run-desktop.ps1
```

或手动执行：

1) 构建 React UI（输出到 `static/`）

```bash
cd apps/dsa-web
npm install
npm run build
```

2) 启动 Electron 应用（自动拉起后端）

```bash
cd apps/dsa-desktop
npm install
npm run dev
```

首次运行时会自动从 `.env.example` 复制生成 `.env`。

## 打包 (Windows)

### 前置条件

- Node.js 18+
- Python 3.10+
- 开启 Windows 开发者模式（electron-builder 需要创建符号链接）
  - 设置 -> 隐私和安全性 -> 开发者选项 -> 开发者模式

### 一键打包

```bash
powershell -ExecutionPolicy Bypass -File scripts\build-all.ps1
```

该脚本会依次执行：
1. 构建 React UI
2. 安装 Python 依赖
3. PyInstaller 打包后端
4. electron-builder 打包桌面应用

当前 Windows 安装包使用 NSIS 向导式安装流程，仅支持当前用户安装且已禁用管理员提权，安装时可手动选择目标目录（例如非 C 盘）。安装器通过 NSIS `.onVerifyInstDir` 回调在安装器层面阻止选择 `Program Files`、`Windows` 等系统保护目录——选择这些路径时"下一步"按钮会被自动禁用。安装完成后，桌面端仍会按现有逻辑在安装目录旁生成/读取 `.env`、`data/stock_analysis.db`（含 `data/stock_analysis.db-wal` / `data/stock_analysis.db-shm`）和 `logs/desktop.log`。推荐使用默认的 per-user 安装目录。如果不想安装，仍可继续分发 `win-unpacked` 免安装包。

## GitHub CI 自动打包并发布 Release

仓库已支持通过 GitHub Actions 自动构建桌面端并上传到 GitHub Releases：

- 工作流：`.github/workflows/desktop-release.yml`
- 触发方式：
  - 推送语义化 tag（如 `v3.2.12`）后自动触发
  - 在 Actions 页面手动触发并指定 `release_tag`
- 产物：
  - Windows 安装包：Release 附件和本地 `apps/dsa-desktop/dist/` 中统一为 `daily-stock-analysis-windows-installer-<tag>.exe`
  - Windows 自动更新元数据：Release 附件会额外保留 `latest.yml` 和 `*.blockmap`，供安装版桌面端后台下载与校验更新；普通用户无需手动下载这些元数据。下载完成后用户确认“重启安装”时，桌面端会先停止内置后端、备份运行时文件，并以静默模式执行安装器。
  - Windows 免安装包：`daily-stock-analysis-windows-noinstall-<tag>.zip`
  - macOS Intel：`daily-stock-analysis-macos-x64-<tag>.dmg`
  - macOS Apple Silicon：`daily-stock-analysis-macos-arm64-<tag>.dmg`

### macOS 提示“应用已损坏，无法打开”

当前 macOS DMG 尚未使用 Apple Developer 证书签名和公证。由于 Apple Silicon（arm64）强制要求 Mach-O 可执行文件具备有效代码签名（否则会被内核直接终止，点击图标无反应），构建配置会在禁用外部开发者证书的前提下（`identity: null`、`hardenedRuntime: false`），在 PyInstaller 冻结后端完成后、以及 electron-builder `afterPack` hook 创建 DMG 前，通过 `scripts/macos-signature-audit.sh normalize` 由内向外统一补齐一致的 **ad-hoc 签名（`codesign --force --sign - --timestamp=none`）**（包括重签遗留的第三方非 ad-hoc 证书签名，避免混合签名）；CI 还会审计 Electron 原始 `.app`、DMG 挂载后的 `.app`（要求全部 Mach-O 与 bundle 均为统一 `Signature=adhoc` 且通过 `codesign --verify --deep --strict`），并在本机架构上模拟从 DMG 安装后实际启动桌面端直到内置后端通过 `/api/health` 且主界面加载完成。该处理可解决无签名与残缺/混合签名导致的启动失败，但**不会让应用获得 Apple 公证信任**；通过浏览器下载后，macOS Gatekeeper 仍会给 `.dmg`/`.app` 添加 `com.apple.quarantine` 隔离属性，用户首次打开仍需在“隐私与安全性”点击“仍要打开”或执行一次 `xattr -dr com.apple.quarantine` 放行。

请按以下顺序排查：

1. 只从项目的 [GitHub Releases](https://github.com/ZhuLinsen/daily_stock_analysis/releases) 下载附件，并确认安装包架构与 Mac 一致：Apple 芯片（M1/M2/M3/M4 等）使用 `daily-stock-analysis-macos-arm64-<tag>.dmg`，Intel 芯片使用 `daily-stock-analysis-macos-x64-<tag>.dmg`。不要对第三方转载或来源不明的安装包绕过 Gatekeeper。
2. 打开 DMG，将 `Daily Stock Analysis` 拖入“应用程序”后尝试启动一次。若被拦截，进入“系统设置 -> 隐私与安全性”，在安全性提示处确认应用名称，然后点击“仍要打开”，按系统提示再次确认。较旧 macOS 的对应入口为“系统偏好设置 -> 安全性与隐私 -> 通用”。
3. 仅当安装包确认来自上述官方 Release、且“仍要打开”仍无法放行时，打开“终端”清除该应用的下载隔离属性，然后重新启动：

```bash
xattr -dr com.apple.quarantine "/Applications/Daily Stock Analysis.app"
open "/Applications/Daily Stock Analysis.app"
```

如果仍使用未补齐 ad-hoc 签名的历史版本（如 `v3.35.0` 的 Apple Silicon arm64 打包产物）且清除了 quarantine 后点击依然无反应，**建议优先升级到已包含 `macos-signature-audit.sh` ad-hoc 签名修复的新版本 DMG**；如需就地临时修复，因 `codesign --deep` 不会递归处理放在 `Contents/Resources/backend` 中的冻结后端，须先补签后端 Mach-O 再重签外层 `.app`：

```bash
find "/Applications/Daily Stock Analysis.app/Contents/Resources/backend" -type f -exec sh -c 'file -b "$1" | grep -q "Mach-O" && codesign --force --sign - --timestamp=none "$1"' _ {} \;
codesign --force --deep --sign - --timestamp=none "/Applications/Daily Stock Analysis.app"
open "/Applications/Daily Stock Analysis.app"
```

如果应用不在 `/Applications`，请将命令中的路径替换为实际 `.app` 路径。不要对整个“应用程序”目录执行 `xattr`，也不要对来源不明的应用执行上述命令。长期彻底消除 Gatekeeper 提示仍需要在发布流程中接入 Apple Developer 签名与 notarization（公证），不属于上述临时放行步骤。

维护者可用以下命令区分“正常的 ad-hoc 未公证拒绝”和“不可发布的残缺/缺失签名”：

```bash
codesign -d --verbose=4 "/Applications/Daily Stock Analysis.app"
codesign --verify --deep --strict --verbose=4 "/Applications/Daily Stock Analysis.app"
spctl --assess --type execute --verbose=4 "/Applications/Daily Stock Analysis.app"
```

当前 ad-hoc 签名产物的 `codesign -d --verbose=4` 与 `codesign --verify --deep --strict --verbose=4` 必须成功，允许 `spctl` 因缺少 Apple Developer 公证而拒绝；如果输出 `code object is not signed at all` 或 `code has no resources but signature indicates they must be present` 等签名损坏信息，应视为发布阻断。

建议发布流程：

1. 合并代码到 `main`
2. 由自动打 tag 工作流生成版本（或手动创建 tag）
3. `desktop-release` 工作流自动构建并把两个平台安装包附加到对应 GitHub Release

## 发版前可复现验证（桌面更新链路）

桌面端自动更新链路依赖 Windows NSIS 安装产物、`latest.yml` 与 `*.blockmap` 元数据。当前桌面 CI 不覆盖 `desktop-release` 打包产物可发布链路，提交前建议补充如下本地验证：

说明：该清单专注于 Windows NSIS 安装版与 `electron-updater` 发布元数据。当前 Linux 环境无法直接产出 Windows 安装包和 updater 元数据（`latest.yml` / `*.blockmap`），此类链路需在 Windows 发布执行器或 Windows 本机环境复核。

若在非 Windows 环境无法完成上述验证，请在 PR 验收说明中明确补齐 Windows 发布链路复核人、复核时间窗及 `desktop-release` 产物检查结果（release/tag 与 `daily-stock-analysis-windows-installer-<tag>.exe`、`latest.yml`、`*.blockmap` 版本一致性与可下载性）。

1. 先构建 Web 静态产物（桌面端主窗口与设置页入口依赖）

```bash
cd apps/dsa-web
npm ci
npm run lint
npm run build
```

2. 回到桌面端，补齐依赖、运行 preload 单测、再执行 Electron 打包

```bash
cd ../dsa-desktop
npm ci
npm test
npm run build
```

在 Windows 发布复核环境，还可额外执行：

```powershell
./scripts/verify-desktop-updater-artifacts.ps1 -ReleaseTag v$(node -p "require('./apps/dsa-desktop/package.json').version")
```

> 预期当前执行环境不支持生成 Windows NSIS 安装器时，请在交付说明中明确注明平台限制，并要求指定的 Windows 发布链路复核人补齐该项验证。

3. 检查更新元数据是否产出

```bash
ls -1 dist | sort
ls -1 dist/*.yml dist/*.blockmap 2>/dev/null || true
```

4. 强制对齐版本与发布附件（可在 Windows 环境或能产出 NSIS 产物的执行器上复核）

```bash
RELEASE_TAG="v$(node -p \"require('./package.json').version\")"
REPO="ZhuLinsen/daily_stock_analysis"

for f in dist/*latest.yml dist/*.blockmap dist/daily-stock-analysis-windows-installer-*.exe; do
  [ -f \"$f\" ] && echo \"[FOUND] $f\"
done

if [ -f dist/latest.yml ]; then
  echo \"---- latest.yml 版本片段 ----\"
  grep -E \"^version:|^files:|^sha512:\" dist/latest.yml
fi

echo \"---- Release 清单（人工核对）----\"
echo \"Release Tag: $RELEASE_TAG\"
echo \"Release 地址: https://github.com/$REPO/releases/tag/$RELEASE_TAG\"
echo \"应核对附件是否包含:\"
echo \"- daily-stock-analysis-windows-installer-*.exe\"
echo \"- latest.yml\"
echo \"- *.blockmap\"
echo \"并确保 latest.yml 中 version 与 tag 的语义化版本一致，path/url 与安装包附件名一致\"
```

5a. 建议在 PR 描述里记录的“可复核输出”（Windows）：

```bash
echo "release-tag=${RELEASE_TAG}"
echo "latest.yml version:"
grep -E "^version:" dist/latest.yml
echo "latest.yml files:"
sed -n '1,80p' dist/latest.yml
echo "packaging artifacts:"
ls -1 dist/*.yml dist/*.blockmap dist/*installer*.exe 2>/dev/null | sort
```

Windows 发布链路复核清单（在 PR 后由发布团队/维护者执行）：

- release/tag 与 `daily-stock-analysis-windows-installer-<tag>.exe` 的版本号一致；
- `latest.yml`、`daily-stock-analysis-windows-installer-<tag>.exe`、`*.blockmap` 同 tag 同步出现且可下载；
- `latest.yml` 中 `version` 与 Release tag 语义一致（去掉 `v` 前缀后比对），且 `path` / `files.url` 与安装包附件名一致；
- 如缺少上述文件或 `release-tag` 不匹配，需标注阻断并补齐 `desktop-release` 打包流程。

5. Windows/NSIS 产物与发布附件一致性请在 Windows 环境手动验证（可人工触发发布流程），并在升级后核对运行时文件留存：

   1. 安装前后分别记录安装目录中的 `.env`、`data/stock_analysis.db`、`data/stock_analysis.db-wal`、`data/stock_analysis.db-shm`、`logs/desktop.log` 的 SHA256；
   2. 确认桌面端下一次启动后，上述文件仍存在且与安装前记录一致；
   3. 如不一致，可在应用退出后检查用户数据目录中的 `.dsa-desktop-update-backup` 是否清理完整，并结合最新日志串联排查。

Windows 平台建议使用 PowerShell 执行：

```bash
Get-FileHash .env,data\\stock_analysis.db,data\\stock_analysis.db-wal,data\\stock_analysis.db-shm,logs\\desktop.log -Algorithm SHA256
```

说明：应用已在 Windows NSIS 安装版的“重启安装”前停止内置后端、备份安装目录旁上述运行时文件，并以静默模式运行更新安装器，目的是避免安装向导抢先覆盖仍在运行的桌面端进程，同时降低更新过程中文件丢失风险；若恢复失败，桌面端会显示更新安装错误并保留手动下载路径供回退处理。此次修复仅改动 Windows 更新安装链路与内置后端进程生命周期处理，不涉及设置保存语义、模型运行时清理策略或配置迁移行为。

数据库恢复后，桌面端先将已用备份移出恢复入口，再清理备份文件；清理失败不会让旧备份在下次启动时重新覆盖数据库。若无法安全标记恢复已完成，应用会保留备份并暂停启动内置后端。请关闭占用备份目录的程序，再点启动错误页上的重试；不要先删除备份。

### 分步打包

1) 构建 React UI

```bash
cd apps/dsa-web
npm install
npm run build
```

2) 按现有脚本打包 Python 后端（脚本会收集 DSA 选股引擎、Futu SDK 与 AkShare 数据文件）

- Windows：

```bash
powershell -ExecutionPolicy Bypass -File scripts\build-backend.ps1
```

- macOS：

```bash
bash scripts/build-backend-macos.sh
```

macOS 后端打包会显式加入 `src/services/screening/strategies` YAML 资源目录；PyInstaller 参数数组回归测试通过真实 Bash 验证隐藏导入与独立 `main.py` 入口。

该脚本会在安装依赖后执行 `--collect-all src.services.screening`、`--collect-all futu` 和 `--collect-data akshare`。构建完成后会通过冻结可执行文件校验 `src.services.screening.pipeline`、`futu`、`orjson` 均可导入，核对选股策略数量，并确认 AkShare 的 `file_fold/calendar.json` 已进入冻结产物，避免发行包在选股、热点题材、Futu 持仓导入或日线增强路径中因缺少模块/package data 降级。选股实现参考 AlphaSift。PR 主 CI 在 `requirements.txt`、Futu broker、Desktop 打包入口或相关 workflow 变化时，会分别运行 `desktop-futu-package-windows` 与 `desktop-futu-package-macos` 阻断检查。

3) 打包 Electron 桌面应用

```bash
cd apps/dsa-desktop
npm install
npm run build
```

打包产物位于 `apps/dsa-desktop/dist/`。Windows 安装器会生成 `daily-stock-analysis-windows-installer-<tag>.exe`，安装向导中可选择安装目录。

## 目录结构

Windows 安装包模式下，安装器仅支持当前用户安装且已禁用管理员提权，用户可在安装向导中选择安装目录；安装器会在安装器层面阻止选择 `Program Files`、`Windows` 等系统保护目录（选择时"下一步"按钮自动禁用），安装完成后，应用会在安装目录旁生成/读取 `.env`、`data/stock_analysis.db`（含 `data/stock_analysis.db-wal` / `data/stock_analysis.db-shm`）和 `logs/desktop.log`。请保留默认的 per-user 安装位置或选择其他用户可写目录。

`win-unpacked` 免安装模式下，目录结构如下：

```
win-unpacked/
  Daily Stock Analysis.exe    <- 双击启动
  .env                        <- 用户配置文件（首次启动自动生成）
  data/
    stock_analysis.db         <- 数据库主文件
    stock_analysis.db-wal     <- WAL 日志文件（更新备份/恢复）
    stock_analysis.db-shm     <- WAL 共享元文件（更新备份/恢复）
  logs/
    desktop.log               <- 运行日志
  resources/
    .env.example              <- 配置模板
    backend/
      stock_analysis.exe      <- 后端服务
```

## 配置文件说明

- Windows 桌面端的 `.env` 放在 exe 同目录下
- macOS 打包版的 `.env`、`data/` 和 `logs/` 放在 Electron 用户数据目录，避免替换 `.app` 时丢失
- 首次启动时自动从 `.env.example` 复制生成
- 从旧版本升级时，如果旧 `.app` 包内部的 `.env`、`data/stock_analysis.db` 或日志文件仍可访问，新版本会在目标文件不存在时自动迁移到用户数据目录；已有目标文件不会被覆盖
- 用户需要编辑 `.env` 配置以下内容：
  - `GEMINI_API_KEY` 或 `OPENAI_API_KEY`：AI 分析必需
  - `STOCK_LIST`：自选股列表（逗号分隔）
  - 其他可选配置参考 `.env.example`

### 配置备份 / 恢复 `.env`

- WebUI 与桌面端都可以从 `系统设置 -> 配置备份` 看到 `导出 .env` 和 `导入 .env` 按钮
- WebUI 非桌面运行时需要先开启管理员认证并完成登录；未开启认证时按钮会禁用，API 返回 `403`
- `导出 .env` 会导出当前**已保存**的 `.env` 备份文件；页面上尚未点击“保存配置”的本地草稿不会被导出
- `导入 .env` 会读取备份文件中的键值并合并到当前配置中，导入后会立即触发配置重载
- 导入是“键级覆盖”而不是整文件替换：备份文件中出现的键会覆盖当前值，未出现的键保持不变
- 如果当前页面还有未保存草稿，导入前会先提示确认，避免把本地草稿和已保存配置混在一起
- Web 端默认 `ADMIN_AUTH_ENABLED=false` 时，设置页会展示按钮为禁用态并提示先启用管理员鉴权；桌面应用内嵌窗口由 Electron 在确认内置后端身份后自动注入按次轮换的 `HttpOnly`、`sameSite=strict` 会话 Cookie（`dsa_desktop_session`），因此桌面应用内可直接完成配置备份/恢复。若通过普通外部浏览器访问桌面端本地后端，须先开启管理员认证（`ADMIN_AUTH_ENABLED=true`）并完成管理员登录后方可执行导出/导入。

> 建议：从旧版本升级的 macOS 用户仍可在升级前执行一次 `导出 .env` 作为保险；如果一键安装在数据库迁移期间中断，请关闭桌面应用并重跑安装脚本。如果脚本提示存在中断遗留的安装锁，请确认先前的安装进程已经结束，再按提示清理锁目录。安装器会恢复仍在暂存的旧库，或在确认用户数据目录的目标库没有任何记录后用旧库恢复。如果目标库已有数据、无法确认是否为空，或存在孤立的 SQLite 伴生文件，安装器会停止并在错误信息中给出暂存快照的位置。两份数据都应保留，直到确认恢复方案。

如果旧 `.app` 已经被整体替换，包内旧文件无法凭空恢复，只能通过备份导入。

### 设置页版本信息

- `系统设置 -> 版本信息` 中的“桌面端版本”由 Electron 主进程的 `app.getVersion()` 提供，并通过 preload bridge 暴露给前端
- 开发态 `npm run dev` 与打包态 `npm run build` / 安装包都会复用同一条版本注入链路，不再在 `preload.js` 里维护独立硬编码版本号
- `README.md` 继续保留安装和运行入口说明；这类桌面端运行时细节统一落在本专题文档维护，避免入门文档膨胀

### 局域网访问 Windows 桌面端 WebUI

- 桌面端默认仍按 `WEBUI_HOST=127.0.0.1` 只允许本机访问，避免安装后无意暴露后端服务
- 如需让同一局域网内其他设备访问，在桌面端 `.env` 或 `系统设置 -> WebUI 监听地址` 中设置 `WEBUI_HOST=0.0.0.0`，保存后重启桌面端
- 桌面端会自动选择 `8000-8100` 中可用端口并传给后端；常见情况下仍是 `8000`，若端口被占用，可在 `logs/desktop.log` 查看 `Using port ...` 和 `Backend launch command=...`
- Windows 防火墙或服务器安全组仍需放行实际监听端口；对外暴露前建议同时启用 `ADMIN_AUTH_ENABLED`
- 即使后端绑定 `0.0.0.0`，桌面窗口自身仍会使用本机可访问地址完成健康检查和页面加载

### 桌面端更新提醒

- 应用在主界面加载完成后会后台检查 GitHub Releases 的最新正式版，并与当前 `app.getVersion()` 做语义化版本比较
- Windows NSIS 安装版会通过内置 GitHub 更新源自动下载新版本；下载完成后弹出一次性提醒，用户确认后静默重启并安装
- 自动更新静默安装会复用当前安装目录；如果用户安装时选择了非默认目录或带空格目录，后续自动更新仍会覆盖同一目录
- 桌面运行时会在全局右上角显示更新入口，可查看状态、手动检查、打开 Release 页或在更新已下载后执行“重启安装”；普通浏览器 WebUI 不显示该入口
- `系统设置 -> 版本信息` 中的“桌面端更新”区域仍可作为详细入口和兜底；全局入口与设置页共用同一套更新状态，检查中、下载中或安装中时两侧入口都会禁用，不会重复发起手动检查
- 菜单、右上角入口和设置页共用主进程的更新状态。正在检查时不会重复请求，正在自动下载、等待重启或安装时也不会因再次检查而丢失进度。
- Windows 免安装包、开发态和 macOS DMG 仍保持“提醒 + 跳转下载页”的兼容路径，不会因为网络失败而阻断桌面端启动
- 版本检查失败、GitHub API 超时、更新元数据缺失或下载安装异常时，会记录到 `logs/desktop.log`，设置页或右上角入口手动检查时会展示错误状态

## 常见问题

### 启动后一直显示 "Preparing backend..."

1. 检查 `logs/desktop.log` 查看错误信息
2. 确认 `.env` 文件存在且配置正确
3. 确认端口 8000-8100 内有可用端口；桌面端会先通过回环连接探测跳过已有活跃监听（包含通配符 `0.0.0.0` / `::` 监听）再做绑定检查，若后端启动期间仍遇到端口占用冲突（如 `FastAPI port is not available`、`Address already in use` 或 `WinError 10048`）会自动顺延重试下一个端口（最多 5 次尝试，即首次启动 + 4 次顺延重试），无需通过 `.env` 手动改 `WEBUI_PORT`。Windows 返回 10013 时，Python 后端会确认本机是否已有监听。若其他进程独占绑定通配符地址但尚未监听，后端会试绑同一地址族的通配符地址，确认端口占用后再重试。单纯的权限错误不会触发重试。通配符地址通过回环地址探测，具体网卡地址先通过临时端口验证属于本机，再探测该地址。主机名解析到多个地址时，Python 后端会沿用已绑定成功的地址，跳过不可用地址。Electron 选端口时按主机名试绑单个地址，首选地址不可用时可能在启动 Python 前退出。此时可将 WEBUI_HOST 设为本机可用的具体地址。
4. 如果日志里显示 Electron 等待的端口和后端实际监听端口不一致，优先升级到包含桌面端端口同步修复的版本

### 后端启动报 ModuleNotFoundError

PyInstaller 打包时缺少模块，需要在 Windows 与 macOS 后端构建脚本中同步增加 `--hidden-import`，并对冻结产物执行运行时导入校验。当前脚本会显式安装、冻结并探测 LiteLLM 运行路径需要的 `orjson`；若日志包含 `No module named 'orjson'`，请升级到修复版本并重新构建，不能只在已发布目录中手工安装依赖。

如果日志提示缺少 `akshare/file_fold/calendar.json`，说明后端冻结产物没有完整收集 AkShare package data。请使用仓库当前的 `scripts/build-backend.ps1` 或 `scripts/build-backend-macos.sh` 重新构建；脚本会在生成桌面包前检查该文件，缺失时直接终止构建。

### UI 加载空白

确认 `static/index.html` 存在，如不存在需重新构建 React UI。

### macOS 升级后配置迁移

旧版本曾把运行时 `.env`、数据库和日志写在 `.app` 包内部。新版本改为使用 Electron 用户数据目录，并在旧 `.app` 包内文件仍可访问时做一次性迁移。常规迁移只在目标文件不存在时复制，避免覆盖用户已经在新版本中保存的配置。

如果旧 `.app` 已经被整体替换，旧包内 `.env` 无法由新版本自动恢复。此时可使用升级前导出的 `.env` 在 `系统设置 -> 配置备份` 中手动导入；完成一次迁移或重新配置后，后续版本会继续复用用户数据目录，不再随 `.app` 替换丢失。

## 分发给用户

Windows 分发现在有两种方式：

1. 安装包：分发 `apps/dsa-desktop/dist/` 下的 `daily-stock-analysis-windows-installer-<tag>.exe`，用户安装时可自行选择目标目录
2. 免安装包：将 `apps/dsa-desktop/dist/win-unpacked/` 整个文件夹打包发给用户

使用 `win-unpacked` 免安装包时，用户只需：

1. 解压文件夹
2. 编辑 `.env` 配置 API Key 和股票列表
3. 双击 `Daily Stock Analysis.exe` 启动
