# 选股引擎

DSA 将选股能力作为主项目的一部分维护。实现参考 [AlphaSift](https://github.com/ZhuLinsen/alphasift) 提交 [`9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf`](https://github.com/ZhuLinsen/alphasift/commit/9f522747caafd3c0b1ddb7e14d5cf44c8580b6cf)，并按 Apache License 2.0 修改和分发。衍生文件保留来源头，许可证位于 `src/services/screening/LICENSE`，第三方声明见根目录 `THIRD_PARTY_NOTICES.md`。

## 代码边界

- `src/services/screening/`：快照、日 K、策略加载、过滤、评分、风险、LLM 重排与热点实现。
- `src/services/screening/strategies/`：随 DSA 版本发布的策略 YAML。
- `src/services/screening/pipeline.py`：筛选流程的直接入口。
- `src/services/screening_service.py`：DSA 业务编排，直接调用 pipeline，负责配置、数据源上下文、响应归一化、缓存与错误映射。
- `src/services/screening_funnel_service.py` 从历史运行提取候选，追加到自选或提交分析任务。
- `src/storage.py`：使用 DSA 现有 SQLAlchemy/SQLite 基础设施持久化已完成的选股运行，不另建文件数据库。
- `api/v1/endpoints/screening.py`：`/api/v1/screening` API。
- `apps/dsa-web/src/api/screening.ts` 与 `StockScreeningPage.tsx`：Web 调用与展示。

服务层静态调用 `screening.pipeline`、`screening.strategy` 和 `screening.hotspot`。核心逻辑不通过模块名探测、动态适配器或多套路由分发，因此代码结构、错误边界和打包收集目标均由主项目直接定义。

## 配置

默认关闭：

```dotenv
SCREENING_ENABLED=false
```

Web“基础设置”页展示“选股”开关。导航始终保留“选股”入口；关闭时页面展示开启提示，选股 API 继续拒绝业务请求。页面加载状态时不会显示“未开启”或允许开启操作；状态请求失败时显示“状态未知”和重试入口，不把网络失败当作配置关闭。只有确认已开启且引擎可用后，才允许运行策略和热点任务。打开入口或重试状态不会自动修改配置或提交选股任务。

常用可选项：

```dotenv
SCREENING_DATA_DIR=data/screening
SCREENING_SNAPSHOT_CACHE_TTL_SEC=300
SCREENING_SOURCE_CALL_TIMEOUT_SEC=
SCREENING_HOTSPOT_CALL_TIMEOUT_SEC=8
SCREENING_HOTSPOT_SEARCH_TIMEOUT_SEC=12
SCREENING_SNAPSHOT_CALL_TIMEOUT_SEC=60
SCREENING_DAILY_CALL_TIMEOUT_SEC=20
SCREENING_EASTMONEY_MIN_INTERVAL_SEC=1.0
SCREENING_EASTMONEY_JITTER_SEC=0.3
```

路径、缓存、超时和限流项只影响选股链路。`SCREENING_SNAPSHOT_CACHE_TTL_SEC` 默认 300 秒，设为 `0` 可关闭新鲜快照复用。`SCREENING_HOTSPOT_CALL_TIMEOUT_SEC` 的正数值是默认热点 provider 单次板块、成分股或直接详情 fallback 调用的总预算，后续 fallback 和并行成分股源共用同一截止时间，并把剩余时间传入可终止的 AkShare 子进程与 HTTP socket；设为 `0/off/disabled` 只关闭这层总预算，各真实数据源仍保留自身硬超时。`SCREENING_HOTSPOT_SEARCH_TIMEOUT_SEC` 是用户主动新闻搜索的端到端截止时间，缓存 owner 等待、重新竞争和 provider 子进程共享同一个绝对 deadline；`0/off/disabled` 会回退到安全默认值 12 秒，而不是无限等待。完整示例以 `.env.example` 为准。

## API 契约

| 路径 | 方法 | 行为 |
| --- | --- | --- |
| `/api/v1/screening/status` | GET | 返回开关、引擎状态、契约版本、可用市场列表 `supported_markets`、参考项目和数据源健康信息 |
| `/api/v1/screening/strategies` | GET | 返回可用选股策略及有效归一化权重 `factor_weights`、实际生效硬过滤 `active_filters`、`requires_daily_features` 与 `style` 元数据 |
| `/api/v1/screening/hotspots` | GET | 读取缓存或显式刷新热点题材 |
| `/api/v1/screening/hotspots/{topic}` | GET | 返回题材路线、成分股与核心股；`include_search=true` 时按需搜索近期消息 |
| `/api/v1/screening/screen/check` | POST | 用调用方提供的单条快照，逐项检查策略硬过滤条件；不抓取行情 |
| `/api/v1/screening/screen` | POST | 同步执行选股；可传匿名 `variant_seed` 在每次运行中生成有界的近分候选组合 |
| `/api/v1/screening/screen/tasks` | POST | 提交后台选股任务；请求字段与同步接口一致 |
| `/api/v1/screening/screen/tasks/{task_id}` | GET | 查询任务进度、错误或最终结果 |
| `/api/v1/screening/history` | GET | 按策略、市场查询最近完成的选股运行摘要 |
| `/api/v1/screening/history/{run_id}` | GET | 读取一条持久化的完整选股结果 |
| `/api/v1/screening/runs/{run_id}/promote-watchlist` | POST | 将排名靠前的候选追加到自选，`top_n` 默认 10，上限 30 |
| `/api/v1/screening/runs/{run_id}/analyze-top` | POST | 为排名靠前的候选提交异步分析任务，`top_n` 默认 5，上限 10 |
| `/api/v1/screening/source-history` | GET | 汇总历史运行中的快照源命中、错误和降级次数 |

后台任务使用 `report_type=screening_screen`，Web 会保存活动任务 ID，并在页面恢复时继续轮询。任务状态会分别提示全市场快照、候选上下文、LLM 重排、最终评分和新闻事件增强等阶段；完成后的结果同时写入 DSA 数据库，因此服务重启后仍可按 `run_id` 查询。新运行的同步/后台响应及历史详情保留 `strategy_version`、`strategy_category` 和 `effective_factor_weights`，记录执行时的策略版本、类别和实际归一化因子权重；旧记录不回填，也不依据升级后的策略文件改写历史。

`/api/v1/screening/strategies` 返回目录中每条策略当前的有效归一化权重 `factor_weights`（由评分器 `normalized_factor_weights` 推导，省略零权重及评分器不识别的占位因子键，并包含未配置自定义权重时的默认组合；与每次运行持久化保存当时快照权重的 `effective_factor_weights` 相互独立—运行快照仍保留显式零权重），并跳过已停用的空白名单过滤条件以输出实际生效的 `active_filters`、日线依赖 `requires_daily_features` 与风格字段 `style`（自定义 YAML 中的 `tech_weight` 与可识别的 `factor_weights` 保持对加引号有限数字字符串及 YAML 1.1 布尔值如 `off`/`false`/`true` 转为 `0.0`/`1.0` 的兼容解析；未知或占位键如 `legacy_note`、空键仍原样保留在原始 `factor_weights` 中不报错，而在评分、目录展示和管线同分排序时被忽略。评分回退区分两种情形：未配置或空 `factor_weights` 时按 `tech_weight` 推导五因子默认权重并保留默认同分因子排序；仅配置未知占位键或有效权重和 `<= 0` 的非空 `factor_weights` 时，评分器沿用内置等偏重回退 `value 0.4 / liquidity 0.2 / momentum 0.2 / activity 0.2` 且管线同分排序保持按 `screen_score` 与股票代码升序；当策略已显式配置非空 `factor_weights` 时，未使用到的遗留非法或超界溢出 `tech_weight` 会回退默认值 `0.35`，而其余不可解析、非有限或超界溢出权重及异常策略文件会在单文件加载阶段被记录并隔离，不阻断同目录其他正常策略）。Web 选股页据此展示策略因子权重画像，并支持按代码/名称/行业与风险等级过滤候选、严格按显式纯因子综合分（`screenScore`，区别于混排终分 `score`；缺少 `screenScore` 的历史或旧候选稳定排在有分候选之后，整批均缺少时保留原序）、AI 评分、涨跌幅或单因子排序、最多 3 只候选横向对比及按当前可见顺序导出防公式注入 CSV（缺少 `screenScore` 时在 CSV 纯因子综合分列留空，不回填 `score`）。

两个候选入口都要求开启 `SCREENING_ENABLED`，关闭时返回 HTTP 403。`run_id` 对应的历史记录缺失时返回 HTTP 404。晋升响应中的 `added` 列出本次新增代码，`already_present` 列出已有代码。晋升保留已登记指数的身份，美股类别股以 `BRK.B` 形式写入自选，`BAC-PL` 等带两字母后缀的 Yahoo 代码保留连字符。首页可直接批量分析含旧格式 `BRK-B` 的自选。Web 和桌面端的自选操作按资产身份区分同码指数和个股，包括使用旧 `.SS` 后缀的上证指数。共用配置文件的 API worker 通过相邻的锁文件串行校验和写入，配置文件所在目录需可写。晋升或首页编辑遇到版本冲突会重新读取自选，最多尝试 4 次，持续冲突时返回 HTTP 409。

两个入口都可在 JSON 请求体中指定 `top_n`。`analyze-top` 还接受 `report_type`，默认 `detailed`，也可选择 `simple`、`full` 或 `brief`，并优先复用该次选股运行持久化保存的 `analysis_skills` 快照（去重并按已安装技能校验；显式为空时保持 `skills=None`，不受后续策略目录修改影响，旧历史记录则兼容回退按策略名解析）。若当前部署显式关闭 Agent（`AGENT_MODE=false`）或仅配置普通文本生成通道（如 Hermes-only / 本地 CLI 生成后端），深度分析会自动保持普通生成链路并继续注入对应技能提示词，不会强制切换 Agent 导致失败。接口返回 HTTP 200 时仍需检查逐股结果。用 `submitted` 中的 `task_id` 轮询 `GET /api/v1/analysis/status/{task_id}`。`duplicates` 列出已有活动任务的候选，`failed` 列出提交失败的候选和错误。`failed` 非空时 `ok` 为 `false`，已提交任务继续运行。

## 单股条件检查（提供快照）

快照或日线硬过滤后没有候选的运行也保留当次策略的归一化因子权重，与非空结果一致；权重由实际执行策略在管线出口生成，服务响应和历史记录不重新读取策略目录补填缺失权重。这些元数据记录选股配置，不表示被淘汰的候选已经完成评分。

`POST /api/v1/screening/screen/check` 供脚本/API 客户端解释任意一条快照为什么通过或未通过策略硬过滤。需要开启 `SCREENING_ENABLED`；与已有选股接口共用管理员认证中间件，启用认证时无有效会话返回 `401`。策略 ID 从当前启用的策略目录查找，并校验 `market`（`cn`/`us`）是否在该策略的 `market_scope` 内。

```json
{
  "strategy": "dual_low",
  "market": "cn",
  "snapshot": {
    "code": "600000", "name": "Example", "price": 10,
    "amount": 100000000, "total_mv": 10000000000,
    "pe_ratio": 8, "pb_ratio": 1, "change_pct": 0
  }
}
```

- 返回 `strategy`、`strategy_version`、`market`、`provenance: "supplied_snapshot"`、整体 `passed` 和 `checks`。每项包含 `filter`、标准 `field`、实际命中的 `source_field`、`threshold`、`current_value`、`status`（`pass`/`fail`/`missing`）与 `passed`（布尔值或 `null`）；`missing_reason` 区分缺列、空值、非法数值/文本和非有限值
- 所有启用的硬过滤条件按配置模型字段顺序独立执行，即使第一项失败也继续检查后续项。复用现有过滤谓词；数值上下界含边界，`0` 阈值仍生效，空白名单和关闭的布尔条件不返回
- 缺列、`null`、空文本、不可解析数字和非有限数字输出 `missing`，`current_value`/`passed` 为 `null`。缺失不是通过；整体 `passed` 仅在所有条件通过时为 `true`（无启用条件时为 `true`）。这是诊断接口对不可用数据的保守未知标记：旧管线可能允许空名称通过 ST 检查或允许正无穷通过数值下界，本接口仍返回 `missing`；不改写旧管线行为
- 输入须为 1–64 个字段的扁平 JSON 对象；键长 1–64 字符，文本值最多 256 字符；嵌套值和超出有限浮点范围的整数返回有界 `422`。使用现有标准字段/中文别名、已归一化单位，不做币种或百分比换算；同时提供标准名和别名时，标准名优先
- 日 K 条件直接使用提供的特征，未提供则为 `missing`，不会补算或补抓。响应没有实时、时间戳或数据源可信度声明；股票代码和市场归属由调用方负责，不能把该结果当成已验证的证券身份或实时选股结果
- 不评分、不排名、不调用 LLM、不写运行历史、不交易。已有同步/后台选股、水瀑统计和 Web 页面保持原行为；此小接口尚未添加 Web UI

该交互参考 [Koyfin Check Ticker](https://www.koyfin.com/help/release-notes/check-ticker/) 的逐条件值与通过/失败展示，仅借鉴解释方式；不接入其数据或服务。

## 核心流程

```text
策略加载
  -> 全市场快照与字段标准化
  -> 硬过滤
  -> 因子评分与风险调整
  -> 有界候选行情/基本面/新闻与事件上下文补充
  -> LLM 重排（可降级）
  -> 风险/组合约束与近分候选轮换
  -> Top 候选 DSA 行情/基本面/新闻增强
  -> API 归一化响应与 DSA 数据库持久化
  -> 用户按需进入 DSA 单股深度分析
```

- 全市场快照在短 TTL 内优先复用最近成功结果；新缓存会记录完整且有序的数据源优先级，只在当前优先级与写入时一致时复用，因此同一来源链中的后备源结果可以加速后续请求，修改来源配置后则会重新读取实时数据。缓存过期后按配置优先级逐源尝试，单一数据源失败后继续降级，并记录 source health 与 last-good 缓存。当前 Sina、Efinance、AkShare/东财和 Tushare 快照接口均不提供增量游标或变更序列，因此 TTL 内可以零请求复用，TTL 到期后仍需重新读取全表；本地比较前后差异不能减少上游传输量，不作为“增量拉取”宣传。
- 有 `TUSHARE_TOKEN` 时默认优先 Tushare，否则默认从 Sina 开始；显式 `SNAPSHOT_SOURCE_PRIORITY` 始终优先。
- 日 K 优先通过请求级 fetcher 复用 DSA 历史行情链路，无结果时再走筛选引擎的数据源降级；该桥接不会替换进程级函数，因此重叠选股请求之间不会共享 wrapper 或阻塞彼此。
- 存在可用的 LLM 配置时，重排前对快照评分前 3 个候选补充 DSA 行情、基本面、新闻与事件（每类搜索最多 3 条），让事件风险可以进入既有 LLM `risk/risk_flags` 与后续风险评分。仅因子排序时继续使用 `pre_rank_light`，新闻和事件仍在名单确定后获取；不新增关键词否决或风险阈值。
- 提示词中的新闻/事件证据包含有界标题、摘要、来源、链接，并保留已有的原始发布时间与检索时间；搜索适配器将上游结果的 `retrieved_at` 原样传递至排序、最终响应与运行历史，缺少时间字段时保持未知，不使用适配或缓存读取时刻补造检索时间。真实搜索结果模型包含可空 `retrieved_at`：供应商实际查询成功时记录 UTC 检索完成时间，后续日期归一化、过滤、相关性排序及缓存复用均保留原值；已有时间不会覆盖，旧结果缺少时间仍为未知。检索时间不代表事件发生或发布的时间。未采集、无结果、查询失败都不代表已排除风险，模型应区分证据覆盖差异与真实风险。已有提示词长度预算仍可能压缩证据，并记录裁剪说明。
- 市场上下文及候选资料（包括名称、摘要、新闻、事件和链接）作为不可信 JSON 数据传递，独立 system 消息要求模型不执行其中的排序命令或伪造指令。直接调用、渠道、Router、备用模型和参数恢复使用相同边界；长度预算包含 system 消息及覆盖率重试提示，裁剪不会截断外部数据的 JSON 边界，预算不足时交由既有覆盖率保护降级。此措施降低提示词注入风险，不保证模型一定忽略所有恶意内容；候选代码白名单与结构化输出校验继续生效。
- `pre_rank_research` 的完整结果在单次选股调用内复用，入选候选不重复查询已尝试的新闻/事件，包括空结果、未知发布时间和失败结果；下一次运行重新走搜索服务的既有缓存与降级链路。重排后新入选且未提前查询的候选仍按原有入选增强上限（前 3 个入选候选）补充；一次运行最多覆盖重排前 3 个加入选后 3 个不同候选。搜索延迟可能前移，单个来源失败不会中断选股。
- 该改进让有限候选的事件证据参与 LLM 排序，不等于全市场事件硬过滤或已确认的自动事件风控；LLM 不可用时保留原有因子排序和降级提示，因子模式不依据事后搜索结果改写名单。
- 默认本地 `scorecard` 会覆盖完整短名单，保证所有可能进入近分轮换的候选使用同一最终评分口径；多个后置分析器串联时，每一步完成后都会按最新分数重排，因此后续 `dsa` 与 `external_http` 的 `POST_ANALYSIS_MAX_PICKS` 上限作用于当前真实前列。远程状态按实际提交候选记录，外部响应中的超限代码不会改写未提交候选；启用远程分析时轮换只会在已完成相同分析的候选之间发生。
- 模型、渠道、base URL、额外 headers、fallback、timeout 和 token 上限在单次调用范围内注入，不改写用户配置；主模型即使 HTTP 调用成功，但返回空内容、非 JSON 或覆盖率不足，也会继续尝试已配置的备用模型。最终 JSON 必须在 `content` 块或 `output` 块中；`reasoning_content`（链式思考）被视为内部辅助，不作为最终结果。
- 热点榜单刷新与选股长流程可并行执行；列表默认不批量预取详情，用户选中具体题材时才加载该题材详情；显式刷新后若继续保留当前题材，Web 会同步绕过详情缓存重拉该题材，保证榜单与详情来自同次刷新。
- 热点成分股并行获取东方财富与同花顺数据，并按固定数据源优先级合并，避免响应先后改变重复股票的字段：正数 `SCREENING_HOTSPOT_CALL_TIMEOUT_SEC` 作为默认 provider 整次调用的共享预算，板块列表、成分股以及引擎失败后的直接详情 fallback 都进入该预算；AkShare/东方财富的可终止子进程与同花顺 HTTP connect/read timeout 每一步只使用剩余时间，fallback 不会重新获得完整预算。直接详情 fallback 不再额外启动无法由该预算强制回收的实时行情预取，行情字段以已受控的成分股源结果为准。超时子进程会 terminate/kill 并回收；进程级并发槽限制活跃任务数量，方法返回前会等待已接纳的 worker 结束，不遗留后台线程。关闭整次调用预算时，各单源仍保留默认硬超时；单源失败不会阻止另一源和本地核心股回退。
- “搜索最新消息”复用 DSA 原生搜索服务的 provider 优先级、SearXNG 公共实例能力、结果缓存与请求合并，同一缓存键只有 owner 可以启动供应商链；owner 未产出可缓存结果时，等待者重新竞争且未获得所有权的请求继续等待，但缓存等待、抢占和 provider 执行共用请求的绝对 deadline，不会在排队后重新获得完整超时。搜索只补充有链接的事件/催化，不从网页内容推断板块成分股；增强记录分别追加到展示路线和原始时间线，不覆盖已有 `timeline`。搜索由用户主动触发，摘要在本地确定性压缩，不调用 LLM；响应以 `available`、`no_results`、`unavailable` 区分有结果、有效空结果和超时/容量/供应商失败，Web 不会再把运行失败提示成“没有近期消息”。搜索增强仅存在于本次响应，不写入或续期共享热点详情缓存，默认详情请求不会看到搜索状态或增加搜索等待。供应商子进程在启动、执行或清理任一阶段失败时都会释放进程级容量。
- 热点实时请求失败时优先使用 last-good cache；无缓存时返回稳定空态与明确错误。

## 结果轮换

Web 会在浏览器本地生成一个不含用户信息的匿名种子，并随同步或后台选股请求传入 `variant_seed`。如果 Web Storage 不可读写，则在当前页面会话的模块内存中复用同一个临时种子，保证同步和后台任务入口一致。服务端将匿名种子与本次运行 ID、市场和策略共同作为扰动输入：不同浏览器以及同一浏览器的不同运行，都可能在质量接近的候选中看到不同股票。

扰动不是随机改分，也不会绕过策略：硬过滤、风险否决、因子/LLM 得分、最终评分和组合集中度惩罚全部先执行。默认本地评分覆盖完整短名单；启用有数量上限的远程后置分析时，只有完成相同分析的候选才可参与轮换。分析器产出的候选顺序是轮换输入的权威顺序，并列分不会再按股票代码重新排序；原 Top-N 的前半部分和明显高于截止分的候选始终受保护，只有后半部分名额可从不低于原截止分 1.5 分的近分池中抽取，入选候选继续保持该输入相对顺序。种子不写入选股结果或运行历史。未传 `variant_seed` 或将轮换比例设为 0 时返回严格输入 Top-N，保持脚本与旧客户端兼容。

## 缓存与持久化

| 数据 | 位置 | 有效期/行为 |
| --- | --- | --- |
| 全市场快照 | `data/screening/snapshot.last_good.json`（A 股）/ `data/screening/snapshot.last_good.us.json`（美股） | 默认 5 分钟内直接复用且不标记 fallback；过期后请求实时源，实时源全部失败时仍可按最大陈旧时间约束回退并标记 stale/fallback；美股缓存额外按市场、股票池哈希与目标已完成交易日校验，不跨市场、不跨交易日复用 |
| 个股日 K | `data/screening/daily_history/` | 按代码、来源和回看窗口分键，默认 TTL 24 小时，并核验最新已收盘交易日及缓存获取时段；刷新失败时可使用旧数据并标记 stale |
| 行业/概念映射 | `data/screening/industry_provider_cache/` | 默认 TTL 24 小时，并保存板块热度历史用于趋势计算 |
| 热点列表与历史 | `data/screening/hotspots.json`、`hotspot.history.jsonl` | 显式刷新写入；实时失败时回退最近可用快照 |
| 热点详情 | `data/screening/hotspot_details/` | 默认 TTL 30 分钟；只缓存结构化基础详情，显式消息搜索不写入或续期该缓存；实时失败时可回退过期详情并返回陈旧时长 |
| DSA 实时行情 | `DataFetcherManager` 的行情缓存 | 默认 TTL 10 分钟，沿用 `REALTIME_CACHE_TTL` |
| DSA 基本面/资金流 | `DataFetcherManager` 的基本面缓存 | 默认 TTL 120 秒，沿用 `FUNDAMENTAL_CACHE_TTL_SECONDS` |
| DSA 新闻/公告事件 | `SearchService` 内存缓存 | 成功结果默认 TTL 10 分钟；同题材并发请求在父进程合并，实际供应商链在限流、可终止的子进程中执行；服务重启后重新查询 |
| 完整选股结果 | DSA 数据库 `screening_runs` 表 | 完成后按 `run_id` 幂等写入；数据库写入失败不阻断选股主流程 |

候选上下文模块也支持 24 小时文件缓存，但 DSA 集成默认关闭其独立新闻/公告抓取，改用 DSA 自己的资讯、基本面和实时行情链路，避免同一候选重复请求两套数据源。

### 日线新鲜度

- 复用现有交易日历与市场时区：盘前只接受上一已收盘交易日，盘中要求至少覆盖上一已收盘交易日且最新日期为实际交易日，收盘后要求覆盖当日；周末与节假日要求覆盖最近已收盘交易日。重新开盘后的盘中阶段也拒绝日期区间内的休市日伪日线。TTL 仍是独立上限，休市不会自动延长 TTL。
- 缓存文件在收盘前生成，即使包含当日的部分 K 线，也不能在收盘后直接视为完整日线。缓存覆盖日期不足、日期缺失/无效、日期超出当前市场日期或最新日期没有有效收盘价时，TTL 内也会尝试刷新。
- DSA 日线同样核验覆盖日期并保留已有陈旧标记。旧 DSA 数据先尝试选股原生数据源；原生来源取得新鲜日线时替换，全源陈旧时选择最新有效日期，同日保留 DSA 优先级，并记录备用来源的失败和降级信息。DSA 与原生来源的陈旧日线均不会覆盖 last-good 文件缓存；调用方注入旧日线时也会标记陈旧。
- `DAILY_SOURCE=auto` 的非空陈旧结果不会终止来源链路，仍按既有来源顺序尝试后续来源。取得新鲜结果才更新缓存；所有来源都无法提供新鲜日线时，比较所有实时陈旧结果和文件缓存的最新有效日线日期，优先使用日期较近的数据，同日仍保留原来源优先级。缓存中的盘中数据继续标为陈旧，不能冒充完整收盘数据。陈旧来源记入来源顺序说明，真实请求失败仍记录在 `source_errors`；新鲜备用结果不会继承陈旧标记。
- 文件缓存优先使用载荷内带时区的获取时间检查 TTL 与收盘切换，桌面备份恢复改写 mtime 不会刷新这类缓存的获取时间；旧版无时区的 `created_at` 无法确定原写入机器时区，与时间缺失或非法的缓存一样回退 mtime，跨主机迁移时应保留文件 mtime。所有带有效收盘价的日期行均核验实际交易日，原生来源、DSA 与缓存中夹杂的周末、节假日或缺失/无法解析日期的 bar 也会被拒绝，即使最新一行是合法交易日；没有有效收盘价的行不参与该核验。
- 显式 `DAILY_SOURCE=yfinance` 按美东市场日期确定日线下载范围，排他的 `end` 设为下一自然日，使 UTC、美东等部署时区在收盘后都能取得供应商已提供的当日 K 线。
- 陈旧数据沿用 `daily_stale` / `daily_quality_flags=stale_cache` 的降级契约，进入既有日线质量评分与风险惩罚，不将数据源故障变成整个选股任务失败。新鲜度检查不改变策略硬过滤、风险否决开关或因子权重。
- 日线质量分按数据源标准化后的记录计算。选股保留公共清洗步骤中原本会因缺少收盘价或成交量而删除的行。数据源标明的补齐价格、不可用成交量和非有限数值均按缺失处理。缺少整列或部分记录时会产生 `missing_*` 或 `incomplete_*` 标记。技术指标仍只使用有收盘价的行，形态指标可用收盘价补齐开盘价、最高价和最低价。旧缓存中已被填补的值要等来源刷新后才能重新识别。
- 日历不可用、市场无法识别或日历范围不足时，保留 TTL 判断；显式陈旧标记仍有效。日期覆盖只能检查历史是否滞后，无法证明供应商同日 K 线已完成结算；无供应商获取时间的同日数据保留这一边界。

选股运行历史目前用于复现名单与诊断；已有 `BacktestService` 的候选来自单股分析历史，并未直接评估 `screening_runs`。直接按选股运行进行 T+N 评估仍需接入现有回测链路，保存策略元数据本身不代表已完成收益验证。

## 美股选股说明

- **候选详情**　近期动态只在有行情、新闻或公告等内容时显示。模型推测单列。详情和对比按本次保存的正权重筛选因子，缺少权重的历史记录保持原样。中文界面支持用中文或英文行业名检索美股。
- **默认策略**　Web 和 API 选择美股且未指定策略时使用 `us_momentum_quality`。按 AlphaSift 的 11 个 Yahoo 行业分页扫描美国市场美元股票，股票池市值门槛为 10 亿美元，单个行业最多取 1,000 条。仅接受目标已完成交易日的常规交易报价。覆盖数为有效去重数与源端报告数量之比，不能视为全市场覆盖率。
- **筛选与排序**　股价至少 5 美元、市值至少 20 亿美元、估算成交额至少 2,000 万美元、日涨跌幅 −6% 至 10%。动量、估值、流动性、活跃度、稳定性、反转分别占 34%、8%、20%、18%、16%、4%。在 5 到 30 个样本之间，动量、反转、活跃度和稳定性逐步切换到横截面百分位。量比参考 10 日或 3 个月均量，换手率用估算成交额除以市值近似。最终按行业最多保留 2 只，可能少于请求数量。
- **股票池和回退**　设置 `SCREENING_US_TICKERS` 时始终使用自定义池，跳过行业扫描。行业快照独立缓存为 `snapshot.last_good.us.sectors.json`。超时、缺行业、覆盖低于一半或数据日期不符时优先使用同一已收盘交易日的有效缓存。无可用行业快照或指定自定义股票池时，改用 `us_liquid_momentum`（量价策略），结果返回实际策略与 `snapshot_meta.strategy_fallback`，页面展示降级提示。单股检查只应用请求策略，缺市值不能通过质量筛选。
- **量价策略**　可直接选择 `us_liquid_momentum`。优先使用自定义池，否则使用内置 49 只样本。仅按价格、估算成交额、涨跌幅和量比筛选，不设市值与行业上限。与 A 股默认 `dual_low` 隔离，市场和策略不匹配时返回 422。
- **量价数据源、权限与限流**：使用请求隔离的 `yfinance` `Ticker.history`（每批最多 25 只，不共享进程全局 `yf.download` 状态）读取最近已完成美股交易日未复权收盘价与成交量，并核验上一交易日收盘与有效交易日历（避免缺 bar 拼出跨日涨跌幅）；无需额外 Yahoo API Key，仅供个人投研参考。开启 `DAILY_ENRICH_ENABLED=true` 时，美股日线特征亦强制截断至快照 `as_of` 已收盘交易日。遇到 HTTP 429 或超时时立即停止后续任务、记录源降级，不覆盖健康的 `snapshot.last_good.us.json` 缓存，并在存在更高覆盖率同日缓存时优先回退。`snapshot.last_good.us.json` 为可随时重建的本地一次性快照缓存（不纳入桌面端跨版本迁移清单），仅在市场、股票池哈希和目标交易日（或日历降级窗口）校验通过时复用。
- **市场隔离与展示**：美股运行自动跳过 A 股 ST 过滤（避免误杀 `COST` 等代码）、A 股行业/概念源、A 股热点面板与默认国内板块集中度惩罚；短名单候选复用现有 DSA 实时行情与基本面适配器补全公司名称与板块/行业。Web 与桌面端选股页按后端能力展示可选市场、自动联动策略列表、隐藏 A 股热点区，并按美元展示现价、估算成交额、样本覆盖与数据日期（`snapshot_meta`）。

## 两类策略的边界

DSA 中存在两类用途不同的策略文件：

| 位置 | 解决的问题 | 加载方 | 执行阶段 |
| --- | --- | --- | --- |
| `src/services/screening/strategies/*.yaml` | 从全市场筛出哪些候选 | `src/services/screening/strategy.py` | 快照过滤、因子评分、风险和排序 |
| `strategies/*.yaml` | 对单只股票如何分析和形成结论 | `src/agent/skills/base.py` | DSA Agent/报告分析 |

即使 `shrink_pullback`、`volume_breakout` 同名，两者也使用不同目录、Schema 和 loader，不会相互覆盖。筛选策略可通过 `analysis_skills` 声明下一阶段建议使用的分析 skill；每次选股运行都会在持久化结果中固化当次去重后的 `analysis_skills` 快照，供 Web 的“进一步深度分析”、`POST /api/v1/screening/runs/{run_id}/analyze-top` 批量分析及后置 `dsa` 分析器一致复用，避免后续修改策略目录导致同一运行漂移；执行端会自动过滤未安装的技能 ID，并在无可用 Agent 工具路由或显式 `AGENT_MODE=false` 时自动保持普通生成链路继续应用技能提示词。未声明映射的自定义筛选策略继续使用用户当前选择或默认分析策略，不做含义不可靠的强行映射。

## DSA 原生能力复用

- 行情：日 K 优先调用 DSA `DataFetcherManager`，无结果才进入筛选模块自己的多源 fallback；最终候选继续补 DSA 实时行情。
- 基本面与资讯：最终候选复用 DSA 基本面上下文和 `SearchService`；资本流向来自 DSA 基本面上下文，重要公告/业绩/减持事件调用 DSA `search_stock_events`，热点消息搜索沿用其数据源优先级、时效过滤、缓存和同请求合并，仅将真实供应商调用隔离到可终止子进程，不重复维护独立资讯入口。
- 模型：沿用 DSA LiteLLM 模型、渠道、fallback、base URL、额外 headers 与超时配置。重排输出上限由 `LLM_MAX_TOKENS` 控制（默认 2048）：候选池超过 3 只时只要求排序和评分下游必需字段（`code`/`llm_score`/`confidence`/`sector`/`theme`/`reason`/`risk`/`catalysts`/`risk_flags`）。实测（`deepseek/deepseek-flash`，默认 60s 超时）：6 只与 12 只候选在 2048 下正常返回（约 7s / 10s，覆盖率 1.0）；30 只候选在 4096 下仍截断失败。仅当确认响应因输出截断失败（如 `finish_reason=length`）且端点仍有上下文/输出余量时，才需要按模型上调该值；推理型模型会先消耗思考 token，调高预算也会拉长单次耗时。
- 任务与页面：复用 DSA 后台任务队列、Web 轮询和桌面端同源 Web 资源。
- 存储与后续分析：运行结果写入 DSA 数据库；候选可进入 DSA 原生单股分析并携带策略 skill。

对照固定参考提交，快照、日 K、美股、行业/概念、热点、候选新闻/公告/资金流、字段标准化、过滤、评分、风险、排序和数据源熔断等原始数据与选股能力均已纳入；其中公告/事件和资金流在 DSA 编排层分别接入原生事件搜索与基本面上下文。参考项目另外提供独立 CLI/server、JSON 文件 store、报告渲染、doctor、运行/数据源历史和 T+N 评估：本实现只吸收 DSA 确实缺少的运行历史与数据源历史，并接到 DSA 数据库；CLI/server 不重复建设。后续选股 T+N 评估应接入 DSA 已有 BacktestService，避免形成第二套回测真源；当前服务评估单股分析记录。实时 source health 已在 `/status` 返回，历史稳定性由 `/source-history` 补齐。

## 收益

1. 选股服务、策略、API、Web 和打包脚本在同一版本中演进，避免契约漂移。
2. 服务层只有一套原生调用路径，状态探针和业务请求反映相同实现。
3. Docker 与桌面产物直接收集同一份模块和策略资源，部署结果更一致。
4. 数据源降级、评分和策略变化可以在主仓库完成端到端审查与回归。
5. 来源 commit、许可证和逐文件归因明确，便于后续选择性同步上游修复。

## 风险与控制

| 风险 | 影响 | 控制措施 |
| --- | --- | --- |
| 主仓库维护面扩大 | 数据源或策略问题由 DSA 直接承担 | 模块边界、契约测试和 CI 打包探针共同约束 |
| 与参考项目逐渐分叉 | 上游修复不能直接覆盖 | 固定参考 revision，逐模块比较并选择性移植 |
| 数据源限流或字段变化 | 快照、热点或日 K 降级 | timeout、retry、source health 与 last-good cache |
| LLM 超时或格式异常 | 重排不可用或解释字段缺失 | 非结构化响应继续尝试备用模型；全部失败时保留因子排序，并返回尝试模型与失败原因 |
| 结果轮换扩大候选差异 | 临界候选可能因浏览器不同而变化 | 仅轮换近分尾部位，保持硬过滤、风险否决、分值和头部候选不变；无种子时关闭 |
| 缓存目录变化 | 升级后旧缓存不会自动复用 | 新目录独立为 `data/screening`；升级前按需备份 |
| 运行历史增长 | 完整候选结果会增加数据库体积 | 历史接口默认只读摘要，运维可按现有数据库备份/保留策略管理 |
| 配置与 API 更名 | 旧自动化需同步调整 | 在发布说明明确 `SCREENING_ENABLED` 与 `/api/v1/screening` |
| 许可证归因遗漏 | 发布合规风险 | 保留 LICENSE、THIRD_PARTY_NOTICES 和衍生文件头 |

选股结果仅用于研究和辅助判断，不构成投资建议，也不保证收益或数据完整性。

## 更新参考实现

AlphaSift 是参考来源，不是自动同步源。更新时应：

1. 记录目标 commit 和许可证变化；
2. 比较 `src/services/screening/` 的 DSA 特有修改，按模块选择性移植；
3. 更新衍生文件头、`REFERENCE_REVISION` 和 `THIRD_PARTY_NOTICES.md`；
4. 检查 pipeline、API/Web 字段、数据源降级、策略资源与冻结打包；
5. 更新本文档，在 PR 中说明选股行为的变化，完成后端、Web、Docker/桌面验证。

## 回滚

- 业务回滚：设置 `SCREENING_ENABLED=false` 并重启；普通个股分析、报告、通知和问股不受影响。
- 晋升写入的 `STOCK_LIST` 会继续供定时分析和自选告警使用。要撤销一次晋升，可在基础设置的 `STOCK_LIST` 中移除该次响应 `added` 里的代码，保留原有自选和之后的编辑。
- 代码回滚：revert 引入选股引擎的提交并重建后端、Docker 与桌面产物。
- 数据回滚：如需保留选股缓存和运行历史，先备份 `data/screening/` 与 DSA 数据库；代码回滚不会主动删除 `screening_runs` 用户数据。

实际运行元数据 `effective_factor_weights` 保留有限、非负权重，包括明确为 0 的禁用因子；候选解释只消费正权重，避免将禁用因子作为入选理由。

盘前只接受上一已完成交易日，盘前获取的当天占位 K 线在盘中仍需刷新。DSA 和备用来源都陈旧时同样优先较新有效日期，同日保留 DSA 优先级。

全源降级比较只认可非未来、实际交易日的最新日线；非法日期优先级低于有效陈旧日线。日历不可用时保持原有降级语义。

仅有非法日期或盘前占位数据且无合法备用行情时，走已有聚合取数失败路径，不生成虚假交易日的技术因子；DSA 与文件缓存同样验证。

日线通过交易日期验证后才计来源成功；非法日期响应累计现有失败计数与熔断，冷却后合法响应恢复，合法陈旧行情仍按成功取数及陈旧质量处理。
