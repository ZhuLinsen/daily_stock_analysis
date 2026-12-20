# 数据源稳定性与故障处理图示

本文面向用户、部署者和维护者，说明 DSA 已接入的数据源如何参与分析、选股和大盘复盘，以及当数据源失败时系统会怎么降级。

核心原则：先用项目已经接入并验证过的数据源，把失败路径讲清楚；新增外部数据源应放在第二阶段，避免先扩大维护面。

## 基本面报告期与股票范围

AkShare 的业绩预告、快报是按 `date=YYYYMMDD` 查询的全市场表，机构持股按“年份+季度”查询；适配器依次尝试最近两个已结束季度，并在返回前筛选当前股票。表中没有目标股票或缺少代码列时继续尝试前一期，不会用其他股票的首行，也不会退回接口内置的多年以前默认日期。十大股东查询复用现有沪/深/北代码转换，明确传入带市场前缀的股票和报告期。

机构推荐不代表机构持仓变化，普通股东户数也不代表十大股东持仓变化；这些不同含义的数据不会再作为对应字段的备用来源。业绩报表也不再替代业绩预告。未披露、缺数据或上游解析失败时保留局部数据和错误诊断；`partial` 本身不代表全部取数失败。此修复不改变超时预算、普通日 K 数据源优先级、API/报告字段或用户配置，也不保证上游东财返回结构始终可用。

业绩快报摘要只从实际返回的营收、净利润、同比、每股收益和净资产收益率生成，保留零值与负值；公告日期不作为快报内容。业绩预告按明确的披露文本字段提取，不把日期或变动幅度数值当作摘要。只有日期或指标全部缺失时不生成有效摘要，避免缓存及 Agent 输出把元数据误当作业绩信息。

## 一句话答复用户

如果遇到“数据源失败”，通常不是系统只能用一个源，而是免费源被限流、上游接口临时变更、网络抖动或当前市场/标的不支持。DSA 已经内置多数据源 fallback，会按场景自动尝试下一个源；如果你希望更稳定，建议至少配置一个 token 型稳定源：

- A 股个股 / ETF 行情：首选推荐 [TickPlus](http://www.tickplus.org/register?reg=5433cf922395)，配置 `TICKPLUS_API_KEY`；选股全市场快照仍可配 `TUSHARE_TOKEN`，保留免费源和其他商业源兜底。普通个股日线按 priority 配置排序。配置 `HITHINK_FINANCE_API_KEY` 后，HiThink 以固定优先级 `100` 加入这条链，默认排在腾讯之后；其他源优先级大于 `100` 时排到 HiThink 前面。未配置则不注册。它只提供普通 A 股不复权日 K，并且不覆盖库里已有的其他来源日线。
- 已登记 A 股指数：固定按 Tencent → AkShare → TickFlow → YFinance 降级，不读取普通日 K 的 `*_PRIORITY` 配置。
- A 股大盘复盘：配置 `TICKFLOW_API_KEY` 后，复盘聚合所需的指数和市场宽度会优先尝试 TickFlow，失败后回退现有免费源；这与单标的指数日线的 Tencent-first 固定链是不同入口。
- 港股：配置 `FUTU_OPEND_HOST` 后，Futu 可作为港股实时与基本面主源；`FUTU_HK_REALTIME_SOURCE_PRIORITY` 控制港股实时行情顺序，Longbridge、AkShare、YFinance 保留为 fallback；OpenD 未运行或 5 秒内未完成协议就绪时本次请求直接回退，并在 5 分钟内跳过 Futu，避免整轮分析阻塞。
- 美股：配置 `LONGBRIDGE_*` 后可优先使用 Longbridge，YFinance 保留实时主链 fallback；Finnhub、AlphaVantage 只在已有主源报价后补充字段或参与日线链，不能在 Longbridge/YFinance 全部失败时独立返回实时报价。
- 热点题材：选股的热点实现参考 AlphaSift，默认走 EastMoney provider，并使用本地 last-good cache 降低实时接口失败影响。

## 已接入数据源矩阵

| 场景 | 已接入源 | 默认使用方式 | 失败处理 |
| --- | --- | --- | --- |
| A 股个股日线 / 技术面 | TickPlus（首选推荐）、Efinance、Tencent、AkShare、Tushare、TickFlow、Pytdx、Baostock、YFinance、HiThink | `DataFetcherManager` 按 priority 尝试；配置 `TUSHARE_TOKEN` 后 Tushare 自动进入候选源。配置 `HITHINK_FINANCE_API_KEY` 后，HiThink 以固定优先级 `100` 作为可选不复权兜底，默认排在腾讯之后；未配置则不注册 | 单源失败后尝试下一个源；连续失败会短期熔断该源。HiThink 对 ETF 等不支持标的的拒绝不计入熔断 |
| 已登记 A 股指数日线 / 技术面 | Tencent、AkShare、TickFlow、YFinance | 当前 5 个 `IndexRegistry` 标的固定按 Tencent → AkShare → TickFlow → YFinance 尝试，不读取普通日 K 的 `*_PRIORITY` 配置 | 未配置、熔断、异常或空结果均继续下一源；全部失败返回空结果并记录汇总告警 |
| A 股实时行情 | TickPlus（首选推荐）、Tencent、AkShare Sina、Efinance、AkShare EM、Tushare、TickFlow | `REALTIME_SOURCE_PRIORITY` 控制顺序，未显式设置顺序且配置 TickPlus Key 时自动首选 TickPlus；无 Key 时默认使用 Tencent / Sina 轻量源 | 失败源记录 `fallback_from`，成功源继续返回 |
| A 股大盘复盘 | TickFlow、AkShare、Tushare、Efinance、Tencent | 配置 `TICKFLOW_API_KEY` 后，复盘聚合的主指数和市场宽度优先尝试 TickFlow；不等同于单标的指数日线链 | 沿现有链路取数失败后，市场宽度最后尝试腾讯行情 |
| 选股快照 | Tushare、Sina、Efinance、AkShare EM、EastMoney Datacenter | 有 `TUSHARE_TOKEN` 时自动把 `tushare` 放入快照优先级；否则使用免费源链路 | 选股引擎维护 source health；状态接口透出 snapshot/daily health |
| 选股日线补特征 | `DataFetcherManager` | 选股引擎优先复用现有日线与缓存链路 | 现有链路失败后才回到引擎自身的日线源 |
| 选股热点题材 | EastMoney provider、参考 AlphaSift 的 hotspot 实现、last-good cache | 未指定 provider 时默认使用 EastMoney provider | 实时失败时回退热点缓存；无缓存时返回稳定空态和可读错误 |
| 港股 | Futu、Longbridge、YFinance、AkShare、Tushare | 配置 `FUTU_OPEND_HOST` 后 Futu 作为实时与基本面主源，按 `FUTU_HK_REALTIME_SOURCE_PRIORITY` 顺序尝试 | Futu 失败时回退 Longbridge / AkShare / YFinance；Longbridge 冷却或失败时继续回退 YFinance / 其他可用源 |
| 美股 | Longbridge、YFinance、AkShare、Tushare、Finnhub、AlphaVantage、Stooq | 配置 Longbridge 凭证后参与美股日线/实时主链；YFinance 保持实时基础 fallback；Finnhub/AlphaVantage 可补充已有报价字段并参与日线链 | Longbridge 冷却或失败时实时主链回退 YFinance；两者都失败时不把补充源伪装成可独立返回报价的 fallback |

Stooq 兜底报价使用报价日期之前最近一条日线的收盘价计算涨跌额、涨跌幅和振幅。如果报价日期缺失或无法取得有效昨收，Stooq 仍返回最新价格，其自身的衍生字段留空。行情管理器随后可能从已配置的其他美股行情源补充振幅。

## 统一数据能力只读契约

Web/API 提供 `GET /api/v1/data/overview` 和等价别名 `GET /api/v1/data/capabilities`，用于把数据源能力、数据集质量和场景优先级以同一个只读结构暴露给首页看板、数据中心、个股详情、自选和选股页面。

首版契约只读取配置和 `DataFetcherManager` 的 fetcher 快照，不触发外部行情请求，也不返回任何原始密钥。响应分三层：

- `providers`：每个 provider 的 `enabled`、`configured`、`status`、`markets`、`datasets`、精确的 `dataset_markets` 和非敏感 warning。`markets` 与 `datasets` 只是聚合索引，不能推断为笛卡尔积；例如 YFinance 可参与 A 股行情，但 A 股基本面固定走 AkShare，因此 `dataset_markets.financial.snapshot` 不包含 `cn`。Finnhub/AlphaVantage 的美股报价 handler 当前只在 Longbridge/YFinance 已返回主报价后补字段，因此不声明 `quote.realtime` 独立路由能力。
- `datasets`：`quote.realtime`、`kline.daily`、`index.daily`、`market.overview`、`financial.snapshot`、`news.events`、`strategy.screening`、`alert.monitor`、`portfolio.account` 的 `status/source/fallback_from/stale/warnings`；其中 `quote.realtime`、`kline.daily`、`market.overview` 和 `financial.snapshot` 都聚合市场级 coverage，避免把单市场健康度误报成全局可用。A 股实时额外拆分 `cn` 股票优先级、`cn.index.exchange` 固定指数链和 `cn.index.csi` Efinance-only 链；美股实时拆分 `us` 个股动态优先级与 `us.index` 固定 YFinance-only 链。AkShare Tencent/Sina/EM、AkShare HK 双子源、Efinance 股票/指数子源级熔断及日线 breaker 会先于 provider-wide unknown 判定，使 overview 与运行时跳过行为一致。YFinance 的港股实时声明对应其实际 `.HK` 执行路径；未配置 OpenD 时 HK priority 与运行时一致地跳过 Futu；美股个股实时也按当前请求可用性跳过处于连接冷却的 Longbridge，使 YFinance 成为实际主源而不是伪 fallback。PyTDX 不声明未接入统一 route 的实时能力，YFinance 指数日线只声明实际可执行的 CN/US route。任何按运行时顺序尝试的数据集在首个优先源尚未探测且没有更具体的 open breaker 证据时保持 `unknown`，不会越过它宣称后续源已被选中。`alert.monitor` 只有在开关启用且当前 API 进程的 scheduler 已实际注册并运行 `agent_event_monitor` 时才为 `ok`；开关关闭返回 `agent_event_monitor_disabled`，scheduler 未运行则返回 `agent_event_monitor_not_running`。
- `priorities`：`cn.realtime`、`hk.realtime`、`us.realtime`、`daily.generic`、`cn.index.daily`、`market.overview`、`screening.snapshot`、`news.events` 的当前 source order；`daily.generic` 与运行时一样先排除当前请求不可用或处于连接冷却的 fetcher，不把已跳过的数据源记录成 fallback。
- `index.daily` 额外区分 `cn.exchange`、`cn.csi` 与 `us` coverage：沪深交易所指数使用 Tencent、AkShare、TickFlow、YFinance 固定多源链，CSI 指数按运行时契约只认 AkShare，美股指数只声明当前能够接收指数 symbol 的 YFinance；Finnhub 当前 fetcher 会拒绝指数 symbol，因此不作为伪 fallback。Tushare 不声明指数日线能力。CN/HK realtime 都只接受对应运行时实际有 handler 的 source token，Tushare realtime 能力仅声明 A 股。

其中 `unknown` 表示尚未执行运行态探测，`unconfigured` 表示缺少必要配置，`degraded` 表示前置优先源不可用但后续源仍可消费。选股 source health 在冷启动、成功数和失败数都为 0 时保持 `unknown`，不会把尚未调用的数据源提前标成 `ok`。后续 Data Center 可以在同一结构上追加 last_success、coverage、cooldown 和运行历史，不需要各页面各自维护数据质量口径。

## 总体链路图

```mermaid
flowchart TD
    Q[用户触发分析/选股/大盘复盘] --> S{场景}

    S --> D[个股日线与技术面]
    S --> R[实时行情]
    S --> A[选股/热点]
    S --> M[大盘复盘]

    D --> C[本地 stock_daily 缓存]
    C -->|命中且新鲜| COK[复用缓存]
    C -->|缺失或过期| DM{市场}
    DM -->|A 股个股/未登记标的| CN[按 priority 动态排序: TickPlus/Efinance/AkShare/Tushare/TickFlow/Pytdx/Baostock/YFinance/Tencent/HiThink]
    DM -->|已登记沪深指数| CNI[Tencent -> AkShare -> TickFlow -> YFinance]
    DM -->|港股| HK[Futu if configured -> Longbridge/AkShare/YFinance fallback]
    DM -->|美股| US[Longbridge/YFinance -> Finnhub/AlphaVantage -> Stooq]

    R --> RP[REALTIME_SOURCE_PRIORITY]
    RP --> RS[Tencent -> AkShare Sina -> Efinance -> AkShare EM]
    RP --> RT[Tushare can be placed first when token/points are available]

    A --> AS[Snapshot: Tushare/Sina/Efinance/AkShare EM/EM Datacenter]
    A --> AD[Daily features: DSA DataFetcherManager]
    A --> AH[Hotspots: DSA EastMoney provider]
    AH --> AC[hotspots.json / hotspot_details last-good cache]

    M --> TF{TICKFLOW_API_KEY configured?}
    TF -->|yes| TFM[TickFlow indices and market breadth]
    TF -->|no or failed| MF[AkShare/Tushare/Efinance fallback]

    CN --> QL[质量标记: source/fallback/stale/fetch_failed]
    CNI --> QL
    HK --> QL
    US --> QL
    RS --> QL
    RT --> QL
    AS --> QL
    AD --> QL
    AC --> QL
    TFM --> QL
    MF --> QL
```

## 失败与降级图

```mermaid
flowchart LR
    A[请求某个数据块] --> B{当前源成功且数据有效?}
    B -->|是| OK[返回数据并记录 source]
    B -->|否| E[记录失败原因]
    E --> F{还有下一个可用源?}
    F -->|有| N[切换到下一源]
    N --> B
    F -->|没有| C{有 last-good cache?}
    C -->|有| STALE[返回 stale/fallback 数据并提示降级]
    C -->|没有| FAIL[返回 fetch_failed/稳定空态]

    E --> H{同源连续失败达到阈值?}
    H -->|是| CB[短期熔断该源]
    H -->|否| KEEP[保留在候选链中]
    CB --> SKIP[后续请求先跳过该源]
    SKIP --> RECOVER[冷却后半开探测恢复]
```

当前日线源熔断策略为连续失败 3 次后短期冷却约 5 分钟。它的目的不是永久禁用数据源，而是避免一个短时间不可用的源拖慢整批分析。

对于需要按积分档位授权的 Tushare Pro（及 `TUSHARE_HTTP_URL` 兼容网关），系统额外提供**按接口（`api_name`）粒度的权限熔断跳过**：当某个高门槛接口（如 `cyq_chips`、`moneyflow_ind_ths`、`daily_basic`、`hk_daily` 等）返回 `40203` 或“没有访问该接口的权限 / 积分不足”时，不再重试且在当前 Token 作用域内自动冷却跳过该接口（默认 6 小时，更换 Token 立即刷新），后续股票不消耗每分钟配额直接回退备用源，同时保留同一 Token 下已有权限接口（如 `daily`、`trade_cal`、`stock_basic`）正常使用；“每分钟/每天最多访问”频次限流仍按配额限流处理，不会被误判为无权限。

权限作用域同时区分接入地址：只统一 URL 协议和主机名的大小写，保留路径、查询参数及尾部斜杠。切换到大小写不同的网关路由后，Fetcher、选股快照及日线链路不会继承旧路由的权限冷却；选股日线同时重置连续失败计数，使 `source="auto"` 能重新优先尝试 Tushare。格式错误的接入地址由请求链路报告失败，权限作用域计算不会阻断备用源回退。

日线管理器将上述权限拒绝（包括缓存命中）视为接口不可用，不计入整源的连续故障次数，也不清除此前的网络故障记录。因此连续查询无权限的 ETF `fund_daily` 不会禁用仍有权限的 A 股 `daily`，反向亦然。如果整源已因网络故障进入半开探测，权限拒绝会释放该次探测并回到原有短期冷却，避免半开名额被占用而无法恢复。HTTP 服务故障等仍按原有连续失败策略熔断。

## 选股与热点链路

```mermaid
flowchart TD
    UI[Web 选股/热点入口] --> API[/api/v1/screening/]

    API --> SCREEN{screen}
    SCREEN --> ENV[注入 DSA LLM 与数据源运行环境]
    ENV --> CACHE{5 分钟内有成功快照?}
    CACHE -->|yes| RESULT
    CACHE -->|no| SNAP[内建 snapshot 源优先级]
    SNAP --> TS{TUSHARE_TOKEN?}
    TS -->|yes| SP1[tushare -> sina -> efinance -> akshare_em -> em_datacenter]
    TS -->|no| SP2[sina -> efinance -> akshare_em -> em_datacenter]
    ENV --> DAILY[DSA provider context]
    DAILY --> DFM[DataFetcherManager: TickPlus/Tushare/Efinance/Tencent/AkShare/TickFlow/Pytdx/Baostock/YFinance/HiThink]
    DFM --> RESULT[候选股 + source_errors/warnings/llm_parse_errors]

    API --> HOT{hotspots，与 screen 并行}
    HOT --> HP{provider specified?}
    HP -->|no| EM[DSA EastMoney provider]
    HP -->|yes| CUSTOM[指定 provider/env provider]
    EM --> LIVE[实时热点榜单，详情按需加载]
    LIVE -->|成功| HCACHE[写入热点 last-good cache]
    LIVE -->|失败| OLD[读取 hotspots.json / hotspot_details]
    OLD -->|无缓存| EMPTY[稳定空态 + eastmoney_hotspot_unavailable]
```

## 推荐配置档

### 免费模式

适合个人试用，依赖免费源自动 fallback。优点是不需要 token；缺点是更容易遇到上游限流或临时接口变化。

```env
REALTIME_SOURCE_PRIORITY=tencent,akshare_sina,efinance,akshare_em
ENABLE_EASTMONEY_PATCH=true
```

### A 股稳定模式

适合经常跑选股、批量分析或对外服务。A 股 / ETF 行情首选推荐 [TickPlus](http://www.tickplus.org/register?reg=5433cf922395)；ETF 轮动使用独立前复权实例。Tushare 用于增强普通 A 股日线与快照稳定性；TickFlow 可增强普通 A 股日 K、已登记指数固定 fallback、实时行情和大盘复盘（实时行情需显式加入 `REALTIME_SOURCE_PRIORITY`）；免费源继续作为兜底。

```env
TICKPLUS_API_KEY=your_tickplus_key
TUSHARE_TOKEN=your_tushare_token
# 可选：指数及大盘复盘增强
# TICKFLOW_API_KEY=your_tickflow_key

REALTIME_SOURCE_PRIORITY=tickplus,tushare,tencent,akshare_sina,efinance,akshare_em
SNAPSHOT_SOURCE_PRIORITY=tushare,sina,efinance,akshare_em,em_datacenter

# 选股运行期默认值；显式配置时会保留你的值
DAILY_FETCH_RETRIES=3
DAILY_FETCH_MAX_WORKERS=1
```

注意：TickFlow 能力按套餐权限分层；权限不足或请求失败时会 fail-open 回退到现有免费源，不建议把它当成所有市场行情的唯一来源。

### 港股 / 美股稳定模式

适合港美股组合、持仓和个股分析。Longbridge 配置后优先参与港美股链路；YFinance、Finnhub、AlphaVantage 作为兜底。

```env
LONGBRIDGE_OAUTH_CLIENT_ID=your_client_id
LONGBRIDGE_OAUTH_TOKEN_CACHE_B64=your_token_cache_base64

FINNHUB_API_KEY=your_finnhub_key
ALPHAVANTAGE_API_KEY=your_alphavantage_key
```

如果仍使用 Legacy Longbridge 凭证，也可以继续配置：

```env
LONGBRIDGE_APP_KEY=your_app_key
LONGBRIDGE_APP_SECRET=your_app_secret
LONGBRIDGE_ACCESS_TOKEN=your_access_token
```

## 用户可见提示建议

对外沟通时建议区分三类情况：

| 情况 | 建议提示 |
| --- | --- |
| 单个源失败但 fallback 成功 | 本次使用了降级数据源，分析仍可继续；报告中会标记实际成功源。 |
| 多个源失败但有缓存 | 实时源不可用，本次使用上一次成功缓存；结论会降低置信度。 |
| 全部源失败且无缓存 | 当前数据不可用，请稍后重试。普通 A 股 / ETF 可优先检查 TickPlus，再检查 Tushare/TickFlow；已登记指数应检查 Tencent/AkShare 连通性或配置 TickFlow；港美股可检查 Longbridge。 |

普通 A 股日线使用 `cn` 健康度命名空间，已登记指数固定链使用独立的 `cn_index` 命名空间；任一链的连续失败不会熔断另一条链。指数源返回空结果时会继续 fallback 并记录诊断，四源全部失败则返回空结果和空来源；普通股票保留既有最终异常语义。

### 新闻面证据缺失的报告标注（已实现）

报告会区分新闻检索**未执行**和**执行后零命中**，分别渲染对应提示：

> ⚠️ 未配置搜索渠道，本次分析未纳入新闻面证据。

> ⚠️ 本次未获取到可用的新闻面数据，以下结论未纳入新闻维度证据。

覆盖 dashboard、brief、个股与日报四个渲染路径，以及历史 Markdown、分享图片和 Web
报告详情；中文、英文、韩文报告使用各自的披露文案。该提示的判定独立于模型输出：
即使 LLM 按 schema 写出了 `market_sentiment` / `hot_topics`，只要检索零命中就照常提示，
避免出现「展示模型生成的情绪判断、却隐瞒无新闻证据」这一组合。

判定依据是 `AnalysisResult.news_result_count`：

| 取值 | 含义 | 是否提示 |
| --- | --- | --- |
| `None` | 未执行检索（未配置搜索渠道） | **是**——明确说明本次分析没有新闻面证据 |
| `0` | 执行了检索但零命中（搜索源限流、全部失败等） | **是** |
| `> 0` | 正常拿到新闻 | 否 |

新记录会把该三态值随分析结果持久化，保证实时报告和历史报告一致。旧记录若没有保存
`news_result_count`，其新闻检索状态只能视为未知，历史展示保持原样，不会倒推为“未配置搜索渠道”。

## 资金流数据边界

个股资金流通过 AkShare `stock_individual_fund_flow` 显式传入股票代码和沪深北市场，按有效日期选择最新交易日，读取 `主力净流入-净额`（元）。不把净占比、排名、默认股票或其他股票的数据当成目标股票的资金流。当前日线接口不提供 5 日 / 10 日累计金额，这两个字段保持缺失。

行业排名只读取 `stock_sector_fund_flow_rank` 的 `今日主力净流入-净额`，不降级到某个行业的个股明细表。行业金额中的缺失值及正负无穷值被过滤，零值和负值保留；全部金额无效时返回空排名，仍保留已取得的个股金额及来源链。个股源失败时仍可返回行业排名；没有有效日期或有限金额时不标记个股资金流成功。上述边界遵循 [AkShare 官方接口契约](https://akshare.akfamily.xyz/data/stock/stock.html)。本节为中文专题说明，没有对应英文文档。

## 后续可做的产品化增强

1. 数据源 Doctor 页面：展示每个源最近成功时间、失败原因、熔断状态和下一次恢复探测时间。
2. 一键推荐配置：根据市场选择生成 `.env` 片段，例如“A 股稳定模式”“港美股稳定模式”“免费模式”。
3. 选股状态面板：直接展示 snapshot/daily source health，让用户知道是 Sina、Efinance、AkShare 还是 Tushare 出问题。
4. 批量任务限速策略：对免费源自动降低并发，优先复用本地日线缓存，减少触发上游限流。
5. 可选商业源接入：只有在现有 Tushare / TickFlow / Longbridge / Finnhub / AlphaVantage 仍不能覆盖需求时，再考虑新增 Twelve Data、Massive/Polygon、Nasdaq Data Link 等源。

## 财务摘要表结构

新浪当前还使用 `营业总收入增长率`、`归属母公司净利润增长率`、`净资产收益率(ROE)` 和 `经营现金流量净额`。这些标签与已有规范字段作明确映射，不通过模糊匹配把金额和增长率混用；原有带单位标签继续支持。

AkShare `stock_financial_abstract` 返回“指标行 + 报告期列”的宽表。适配层选取最新有效报告期列，以明确的指标名读取收入、归母净利润、经营现金流、同比增长率、ROE 和毛利率。同比百分比不能填入金额字段；缺失值保持缺失，不跨报告期补值。仅有报告日期或全部指标为空时，不标记财务数据成功。普通行表仍沿用现有解析路径。

指标别名兼容上游带单位的名称，包括 `营业总收入(元)`、`归属净利润(元)`、`营业总收入同比增长(%)`、`归属净利润同比增长(%)`、`经营现金流量净额(元)`、`净资产收益率(加权)(%)` 和 `销售毛利率(%)`；仍按完整名称精确匹配，避免混淆金额、百分比与不同口径的指标。

接口形状参考 [AkShare 官方文档](https://akshare.akfamily.xyz/data/stock/stock.html)。本节为中文专题说明，没有对应英文文档。

## 基本面耗时诊断

基本面调用的 `duration_ms` 表示本次调用实际等待的毫秒数，使用单调时钟计时，包括成功、异常、等待超时和线程池拒绝。它不表示配置的超时预算；线程池已满时通常会快速返回。超时只停止当前等待，不证明后台请求已退出，因此不能单凭耗时是否等于预算判断请求“挂死”。本次诊断修复不改变线程槽位和取消语义。本说明没有对应英文专题文档。

## 基本面超时与后台任务

基本面 fetch 超时只结束本轮等待，Python 线程中的第三方调用仍可能继续运行。每个管理器的 8 个后台槽位只在真实任务结束后释放，不能把“返回 timeout”当作取消成功。

对于 AkShare 财务包、资金流、龙虎榜三个独立操作，首次超时后，只要该操作仍有超时任务在后台运行，当前进程内的后续请求（包括其他股票、重新创建的分析管理器）就会快速返回 `timeout: previous request still running`，不再重复启动相同操作。真实任务成功或异常退出后自动解除保护；若同批并发中已有多个任务超时，需要全部退出。健康调用的并发不变，实时估值、板块多源 fallback 及其他提供方的路径不受此保护键影响。

这是重复请求抑制，不是后台取消或全进程线程上限。保护生效前已经并发进入的请求不会被中止；未接入保护键的操作仍受原来的每管理器槽位限制。某操作永久挂起时，该操作在当前进程中持续降级，其他操作仍可继续；彻底回收永久挂起的第三方调用仍需底层网络 timeout 或单独设计进程隔离，并验证桌面冻结包和跨平台兼容。保护不跨进程共享，不缓存迟到的结果，也不改变既有基本面缓存 TTL。没有新增配置或 API 字段。本节为中文专题说明，没有对应英文文档。

## 官方资料

- Tushare: https://tushare.pro/document/2
- TickPlus（A 股 / ETF 首选推荐）: http://www.tickplus.org/register?reg=5433cf922395
- TickFlow: https://tickflow.org/
- AkShare: https://akshare.akfamily.xyz/
- Longbridge OpenAPI: https://open.longportapp.com/
- Finnhub API: https://finnhub.io/docs/api
- Alpha Vantage API: https://www.alphavantage.co/documentation/
