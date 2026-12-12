# L2 指标平台侦察报告：L2 数据 → 主力资金类指标 → 监控看板

> 日期：2026-12-11 · 执行：data-engineer（worktree agent-a4ff708bff0be55b4，只读调研 + 网络考证，零生产代码改动）
> 任务卡：`docs/plans/2026-12-11-l2-indicator-platform-recon.md`
> 场景定调（用户 2026-12-11 原话）：L2 分钟级数据 + 自定义指标 + **监控看板辅助交易时机**是核心；回测是次要消费方。
> 证据基线：官方《iFinD HTTP API 用户手册》v2.1（2025-08-25，43 页 PDF，本报告独立下载复核）+ 官方 MCP 文档全文（mcp.51ifind.com/llms-full，2026-10-16 版，85KB）+ SuperMind 数据平台页（quant.10jqka.com.cn，含数据集目录与字段 payload）+ 迅投 QMT xtdata 文档（dict.thinktrader.net/nativeApi/xtdata.html）+ 官方门户 quantapi.51ifind.com。本机无 WebSearch 工具，网络调研经 curl 完成（cn.bing 可用，DDG/全球 Bing/百度被拦截）。

---

## 0. 结论速览（TL;DR）

1. **数据面钉死（三档假设）**：iFinD 全部**已文档化**通道（HTTP API 手册、MCP 服务、SuperMind 平台）都**没有逐笔成交/逐笔委托**——43 页 HTTP 手册「逐笔/tick/委托/queue」关键词 0 次命中（本报告独立复核）；同花顺 SuperMind 的 `get_tick()` 函数对应的是**五档快照**数据集（同花顺语境的 "tick" = 快照，非逐笔）。**逐笔在 iFinD 文档化产品线不存在；若线下定制存在，未公开（待商务确认）**。可得的 L2 面是：分钟 K（含 25 个服务端分档资金流指标，重大发现）+ 十档快照（THS_SS 历史 + THS_RQ 实时，手册 p13-20）。逐笔需换源 QMT/迅投（xtdata 文档化了 l2order 逐笔委托 / l2transaction 逐笔成交 / l2orderqueue 委托队列）。
2. **天眼族指标可以直接在最低档数据面原生计算**——THS_HF 分钟线自带 25 个资金流指标（主力净流入分时 `large_amt_timeline` + 主动/被动 × 特大/大/中单 × 量/额 24 列），无需逐笔、无需快照、无需自算近似。这把「天眼/主力资金」类从"最硬需求"降为"最低档可用"。
3. **冰山单确认不可降级**：需要逐笔委托事件流（挂单/撤单 + 委托号）。iFinD 无此数据；十档快照只能做「同价位反复补量」的启发式疑似告警，语义与冰山单不同，报告中明确区分，不硬凑。
4. **架构推荐**：湖增加 `fundflow`/`snapshots` 两个 dataset 分支；分钟级指标落**新表 `gold_l2_indicators`**（TIMESTAMP 粒度，服务看板）；日频衍生指标**复用 S2 外部指标桥**（upsert 进 `silver_external_indicators(source='l2_derived')`，零代码获得 identity factor → 物化 → sort_factor/IC/打分全链）。看板 MVP 用**分钟级轮询**（现有 react-query 栈零新依赖），SSE 作为可选增强（live.py 已有模板）。
5. **MVP 路径**：Tier A（分钟+资金流）三张卡（L2-T1 数据接入 → L2-T2 指标引擎 → L2-T3 看板）即可交付「主力资金监控看板 v1」：主力净流入分时、大单净额占比、涨跌家数比、涨停开板率 + 异动榜。冰山单独立走 QMT 换源线（L2-T5/T6），不阻塞主线。

---

## 1. iFinD L2 数据面盘点（闸门项）

### 1.1 已文档化数据面（本轮多源交叉证据）

| 数据类别 | 接口/产品 | 粒度与内容 | 证据 | 置信度 |
|---|---|---|---|---|
| 分钟 K 线 | THS_HF `/high_frequency` | Interval **1/3/5/10/15/30/60 分钟**（无秒/tick 档，省略时=1 分钟） | 手册 p8-13（本轮复核） | 高（文档明确） |
| **分档资金流（分钟）** | THS_HF 指标列 | `large_amt_timeline` 主力净流入金额(分时) + 主动/被动 × 特大(large)/大(main)/中(middle)单 × 买/卖 × 量/额 共 **25 个指标**，随分钟 bar 返回 | 手册 p10-11（本轮逐列复核） | 高（文档明确）；**单级分类阈值未文档化（待凭证验证）** |
| 十档历史快照 | THS_SS `/snap_shot` | bid1-10/ask1-10 价量 40 列 + tradeNum 成交次数 + totalBuyVolume/totalSellVolume + avgBuyPrice/avgSellPrice（共 57 列）；起止**必须同一天**（-4209）；**采样频率手册未写** | 手册 p18-20（本轮复核） | 高；采样频率**待凭证验证** |
| 十档实时行情 | THS_RQ `/real_time_quotation` | 手册 p13-14 文档化 **bid1-10/ask1-10 价量 + totalBidVol 委买十档总量/totalAskVol**（T1 调研写"五档"源自社区 skill 示例只列 5 档——**本轮修正为十档**） | 手册 p13-14 | 高 |
| 逐笔成交/逐笔委托 | **不存在于任何已文档化通道** | HTTP 手册 43 页关键词 0 命中；MCP 55 工具（2026-10-16）全是「日内快照或分钟数据」；SuperMind 股票数据目录（日/分钟行情 + 历史快照 + 资金流向 3 频率）无逐笔数据集 | 本轮三源独立复核 | 高（对"文档化产品线"而言） |
| SuperMind `get_tick` | quant.10jqka.com.cn 数据平台 | 函数名带 tick，但数据集「历史行情快照(A股)」字段为**五档**（b1-b5/a1-a5 + cjcs 成交次数）——**同花顺语境 tick=快照** | SuperMind dataplatform 页 + detail/16 字段表 + 使用代码 `get_tick(securities, start_date, end_date, fields)` | 高 |
| SuperMind 资金流向 | 数据平台「市场资金数据」 | 日频 / **半小时** / **五分钟** 三档（主动买入、大单特大单口径） | SuperMind dataplatform 目录 | 高（与 THS_HF 资金流产品线互证） |

**对用户疑问（"付费 L2 可能支持逐笔"）的直接回答**：在能公开检索到的全部同花顺官方文档（HTTP 手册 v2.1、MCP 2026-10、SuperMind 数据目录、quantapi 门户）中，逐笔成交/逐笔委托**均未出现**。SuperMind 首页「支持日/分钟/tick级别」营销语中的 tick 已证实为快照语义。同花顺体系内可能存在逐笔的线索仅剩两条，均无公开文档：①SuperMind 申请产品表单里有「同花顺数据库 DataFeed Level-2」条目（内容未公开，**待商务确认**——大概率指十档深度行情 feed 而非逐笔）；②机构定制交付（私募之家线，**待商务确认**）。**结论：逐笔按"iFinD 不可得"规划，冰山单走 QMT 换源，不做 iFinD 幻想依赖。**

### 1.2 订阅门槛 / 配额 / 延迟（承接 T1 §1.4，本轮补充）

| 维度 | 值 | 来源与状态 |
|---|---|---|
| 请求限流 | 600 请求/分钟（-4400） | 手册错误码表；T1-A connector 已内建令牌桶 |
| 行情类周配额 | 1.5 亿条/周（-4302） | 同上；QuotaTracker 已实现前后对账 |
| 单命令上限 | THS_HF/THS_SS ≤200 万条（-4304/-4306） | 同上 |
| THS_SS 约束 | 起止同一天（-4209）；回看深度**未文档化** | 试用账号 1 个月/1 年/5 年三档（-4310/09/11），正式账号快照历史起点**待凭证验证** |
| **dataVol 计量口径** | **未知**：按行还是按 指标×行 | 手册只说「数据量」；**这是 Tier A 扩列（25 资金流指标）配额成本的关键未知数，凭证后第一个实测项** |
| MCP 产品分档（参考） | 个人版三档（基础/专业/旗舰），专业+旗舰有「高频实时行情独立限流池 5 次/秒」；调用总量按月 | MCP 文档 2026-10（iFinD MCP 是独立产品，但其分档逻辑说明官方把"高频实时行情"当独立权益卖——**侧证分钟/实时数据的账户层级敏感性**） |
| 推送 vs 拉取 | HTTP API 全部请求-响应式（拉取）；无 websocket 推送文档 | 手册全篇；准实时只能轮询 THS_RQ |
| 延迟 | 文档未承诺；实时行情（THS_RQ）延迟**待凭证实测** | 未知，待验证 |

### 1.3 三档数据面假设（后续所有结论按此分档）

> 命名：**Tier A 仅分钟** / **Tier B 分钟+十档快照** / **Tier C 全量逐笔（换源 QMT）**。用户实际订阅层级决定落点；三档是增量包含关系（B ⊇ A，C ⊇ B 语义面）。

| | Tier A：仅分钟 | Tier B：分钟 + 十档快照 | Tier C：全量逐笔 |
|---|---|---|---|
| 数据集 | 全市场 1min K（已回灌）+ **25 个 THS_HF 资金流指标列** | + 监视池 ≤300 只 × 3s 十档快照（THS_SS 历史 + THS_RQ 实时轮询） | + 逐笔委托/逐笔成交/委托队列（**iFinD 无，QMT xtdata l2order/l2transaction/l2orderqueue**） |
| 覆盖 | 全市场 6,675 股 | 监视池（快照）+ 全市场（分钟/情绪） | 冰山核心池 50-100 只（委托流）+ 监视池（成交流） |
| 可算指标族 | 市场情绪全族 / 天眼（vendor 口径）/ 衍生族大部分 | + 盘口族全族 / 平均单笔（tradeNum）/ 封单强度 | + 冰山单 / 委托队列微观结构 / 自算主动成交（不依赖 vendor 口径） |
| 不可算 | 冰山单、盘口失衡、封单强度、平均单笔 | 冰山单（真语义）、自算主动买卖 | —（全部可算） |
| 前置 | iFinD 凭证（T1-A 已就绪） | + 快照回看深度商务确认 | 券商 QMT + L2 权限（换源，独立商务线） |

---

## 2. 指标目录与数据需求矩阵（核心交付）

> 每条给：语义 / 公式草案 / 数据需求（含档位）/ 刷新频率 / 量级估算 / 无该数据时的降级近似。「监视池」= 300 只，「全市场」= 6,675 只。
> 通用量级锚点（计算过程）：240 bar/日/股，244 交易日/年；全市场分钟行 = 6,675 × 240 = **1.60M 行/日**、3.91 亿行/年；监视池快照（3s 假设）= 300 × 4,800 = **1.44M 行/日**。

### 2.1 市场情绪族（全部 Tier A 可算——派生自全市场分钟湖，零额外配额）

| # | 指标 | 语义 | 公式草案 | 刷新 | 量级（存储） | 降级 |
|---|---|---|---|---|---|---|
| S1 | 涨跌家数比 | 市场宽度，情绪方向 | `AD(t) = Σ1[close_t > prev_day_close] / Σ1[close_t < prev_day_close]`，prev_day_close 取日线昨收（湖内已有） | 分钟 | 全市场衍生，每分钟 1 行 → 240 行/日，可忽略 | 日频版用日线（已有），仅损失日内节奏 |
| S2 | 涨停/炸板率 | 打板情绪温度 | `涨停家数(t) = Σ1[high_t ≥ limit_up]`；`开板率 = 当日触板后 latest < limit_up 的股数 / 触板股数`（limit_up/limit_down 已在分钟湖预计算列） | 分钟 | 同上可忽略；需逐股维护当日状态（内存态 6,675 行） | 无降级必要（Tier A 原生） |
| S3 | 成交额集中度 | 资金抱团/发散 | 每分钟按股成交额的 HHI：`HHI(t) = Σ_i (amt_i,t / Σamt_t)²`；配合 top1% 股占比 | 分钟 | 240 行/日 | 无（Tier A 原生） |
| S4 | 量能分位 | 量能异动日历钟 | `当日累计成交额 / 历史同时刻（近 N 日）分位`，如 P80 告警 | 分钟 | 240 行/日 | 无（Tier A 原生） |

### 2.2 天眼族（主力资金）——重大利好：**Tier A 原生 25 指标**，无需自算近似

| # | 指标 | 语义 | 公式草案 | 数据 | 刷新 | 量级 | 降级 |
|---|---|---|---|---|---|---|---|
| M1 | 主力净流入分时 | 特大+大单主动净买额的日内轨迹 | 直接取 THS_HF `large_amt_timeline`（vendor 口径）；自算口径：`(active_buy_large_amount + active_buy_main_amount) − (active_sell_large_amount + active_sell_main_amount)` 逐 bar 累计 | Tier A（分钟） | 分钟 | 监视池 300 × 240 = 72K 行/日；全市场 1.60M 行/日 | **若只有裸 OHLCV**（无资金流列）：按 bar 涨跌方向把 volume 全归买/卖盘的粗近似——误差大（无法区分主动被动与大单），只能叫「方向量能」，**不建议长期使用**，标注为降级 |
| M2 | 大单净额占比 | 主力参与度 | `(主力净流入额) / amount` 每 bar 与日累计两版 | Tier A | 分钟 | 同上 | 同 M1 |
| M3 | 资金流向排名/异动榜 | 池内横向对比 | 每分钟对监视池按「净流入 z-score（对 amount 归一）」排名；异动 = 排名跳变 + 净流入加速（一阶差分阈值） | Tier A | 分钟 | 300 × 240 行/日 | 同 M1 |
| M4 | 主力-价格背离 | 派生告警 | 滚动窗口 W=30min：`corr(累计净流入, close)` < 0 且 |净流入| > k·σ → 背离告警 | Tier A | 分钟 | 派生自 M1，可忽略 | 同 M1 |
| M5 | 主动买卖比（内外盘） | 订单流方向 | `buyVolume / sellVolume`（THS_HF 原生两列） | Tier A | 分钟 | 同上 | 裸 OHLCV 无法算（需每笔方向归属）——Tier A 以下无降级 |

**口径审计注意（vendor 指标的固有问题）**：特大/大/中单阈值是同花顺内部口径，**未文档化（待凭证验证）**。自带校验思路：THS_HF 只给 特大/大/中 三档（无小单档），`六档量加总 ≤ 总 volume`，差额即小单档——凭证后用抽样日验证加总关系恒定，且阈值疑似按金额或手数分级（对低价股/高价股分类不同），报告与看板需标注「同花顺口径」。

### 2.3 冰山单族（**最硬需求，明确不可降级**）

| # | 指标 | 语义 | 公式草案 | 数据 | 刷新 | 量级 | 降级 |
|---|---|---|---|---|---|---|---|
| I1 | 冰山单检测 | 隐藏大单拆分识别：同一委托方将大单拆成同价位小单陆续挂出 | 基于**逐笔委托流**（l2order：时间戳/委托号/委托价/量/方向/撤单标志）：对每档价位维护「挂撤事件序列」，检测模式 = 同价位 `挂单→部分成交→撤余→再挂` 的循环族，且循环族累计量 ≥ 大单阈值、单次挂量 < 阈值 | **Tier C 专属（QMT l2order；上交所撤单在委托方向字段区分撤买/撤卖——xtdata 文档明确）** | 实时（事件驱动） | 冰山核心池 50-100 只 | **不可降级**。十档快照（Tier B）只能做「同价位反复补量」启发式（某档量被吃后快速回补的阶跃检测）——**语义不同**（无法区分拆单冰山与正常补单、无委托号族），只能输出「疑似盘口回补」告警，不得命名为冰山单 |
| I2 | 委托队列监控 | 一档买卖队列的挂单结构变化 | l2orderqueue（level2 委买委卖一档委托队列，xtdata 文档化）→ 队列长度/大单占比/队列刷新率 | Tier C | 实时 | 监视池 | 无降级（快照无队列内部结构） |

### 2.4 盘口族（Tier B 解锁）

| # | 指标 | 语义 | 公式草案 | 数据 | 刷新 | 量级 | 降级 |
|---|---|---|---|---|---|---|---|
| P1 | 十档委买委卖比 | 买卖力量对比 | `(totalBuyVolume − totalSellVolume) / (totalBuyVolume + totalSellVolume)`（THS_SS 原生总量两列；实时走 THS_RQ totalBidVol/totalAskVol） | Tier B（历史）/ THS_RQ（实时） | 秒级（快照频率）/ 实时轮询 | 与快照同库存（不另存） | 五档近似（SuperMind 口径）或一档（akshare 实时已有 bid1/ask1）——方向信息保留、深度信息损失 |
| P2 | 盘口失衡 OIR | 微观订单流不平衡 | `(bidSize1 − askSize1) / (bidSize1 + askSize1)`，快照逐笔算 + 分钟聚合 | Tier B | 秒级 | 同上 | 分钟 bar 的 close 位置近似（(close−low)/(high−low) 类代理），噪声大，标注降级 |
| P3 | 大单压盘/托单 | 某档异常大挂单 | `max_i(bidSize_i) / totalBidVolume` 且该档量 > 全市场同档历史 P99 | Tier B | 秒级 | 同上 | 无满意降级（分钟无档内结构） |
| P4 | 封单强度 | 涨停板封单的相对强度 | 涨停时 `bidSize1 / 流通市值` 或 `/ 当日成交额`，跟踪衰减（开板前兆） | Tier B | 秒级 | 同上 | Tier A 只能给出「是否开板」（S2），无封单量 |

### 2.5 衍生族（上层组合，跨族拼装）

| # | 指标 | 公式草案 | 数据 | 刷新 |
|---|---|---|---|---|
| D1 | 大单占比时间序列 | `Σ主力买入额 / amount` 分钟与日双频 | Tier A | 分钟 |
| D2 | 平均单笔成交额（chunkiness） | `amount / tradeNum`（THS_SS 有 tradeNum 累计值，差分得每快照段增量） | Tier B（分钟 K 无 tradeNum——THS_HF 指标清单无此项，本轮复核确认） | 秒级/分钟 |
| D3 | 情绪-资金复合温度计 | S1/S4 与市场级 M1 加总（全市场主力净流入合计）的加权 z-score | Tier A | 分钟 |
| D4 | 日频衍生因子（回测消费面） | 上述指标的日聚合（日主力净流入、日大单占比、涨停开板次数……）→ **走 S2 外部指标桥进因子面**（见 §3.2） | Tier A | 日终 |

### 2.6 逐档覆盖汇总

| 族 | Tier A | Tier B | Tier C |
|---|---|---|---|
| 市场情绪（S1-S4） | 全部 | 全部 | 全部 |
| 天眼/主力资金（M1-M5） | 全部（vendor 口径） | 全部 | 全部（可自算口径替换 vendor） |
| 盘口（P1-P4） | 仅方向性代理 | 全部 | 全部 |
| 衍生（D1-D4） | 除 D2 | 全部 | 全部 |
| 冰山/委托队列（I1-I2） | **不可算** | 启发式疑似告警（语义降级，须改名） | 全部 |

---

## 3. 存储与计算架构建议

### 3.1 数据量估算（计算过程全给）

**通用锚点**：6,675 股（CLAUDE.md Phase A TDX 导入数）、244 交易日/年、240 分钟/日、3s 快照 4,800 帧/日/股（**采样频率假设，待凭证验证**）。

**Tier A 资金流扩展（新增）**：
- 行数：与 1min 分钟湖同构 = 6,675 × 240 × 244 = **3.91 亿行/年**（2 年 7.81 亿，与 T1 §3.1 一致）。
- 存储：25 指标列 × 8B ≈ 200 B/行原始；资金流列相邻 bar 大量零值/重复，zstd 估压缩 3-4× → **+50-70 B/行**；2 年全市场 ≈ 7.81 亿 × (26.8 核心 + 50-70 扩展) B ≈ **60-90 GB**（核心 20-35 GB 为 T1 既有口径）。
- 配额：**取决于 dataVol 口径（待凭证验证）**——若按行计：与纯分钟回灌相同（7.81 亿行 ≈ 5.2 周配额）；若按 指标×行 计：25 列当量 = 恶化一个数量级 → 全市场不可行，退化为「监视池 300 只拉资金流列（2 年 3,510 万行，即使 ×25 当量 = 8.8 亿 ≈ 0.06 周配额）+ 全市场只拉裸分钟」。
- **建议先按「监视池资金流 + 全市场裸分钟」设计，凭证实测 dataVol 后再决定是否升全市场**——该设计对两种口径都成立。

**Tier B 十档快照（承接 T1 §3，换算到监视池 300 只）**：
- 行数：300 × 4,800 × 488（2 年）= **7.03 亿行**；日增量 1.44M 行。
- 存储：7.03 亿 × 40-120 B（T1 真实估区间，mock 16 B 为合成下界）= **28-84 GB**。
- 配额：回灌 7.03 亿条 ≈ **4.7 周配额**（-4209 单日约束 → 300 股 × 488 日，50 股/命令 = 6 命令/日，墙钟不是瓶颈）→ 建议周末错峰分 5-8 周完成回灌。
- 实时盘口轮询：THS_RQ 300 股每 5 秒一次（假设单命令可容 300 codes，**上限未知待验证**）= 12 请求/分钟，远低于 600 限流。

**Tier C 逐笔（QMT 换源，锚点假设 + 校准方法）**：
- 锚点：A 股日均成交笔数/股 ≈ 8,000（跨度 3k-30k，小盘低/龙头高；**待凭证后用 THS_SS tradeNum 累计值抽样校准**）→ 全市场 ≈ 6,675 × 8,000 = **5,300 万笔/日**（成交）；逐笔委托（含撤单与未成交申报）按 3-5× 成交估 ≈ **1.6-2.7 亿笔/日**。
- 全市场存储（1 年）：成交 5,300 万 × 244 = 129 亿行 × 48-64 B/行（zstd：时间戳/价/量/额/成交号/买卖委托号/标志）≈ **620-830 GB**；委托 390-650 亿行 ≈ **1.9-4.2 TB** → **本地单用户不可行**。
- 冰山核心池 50-100 只（1 年）：成交 50 × 8,000 × 244 = 0.98 亿行 ≈ **5-6 GB**；委托 2.9-4.9 亿行 ≈ **14-31 GB** → **可行**。监视池 300 只成交 ≈ 28-37 GB/年也可行；委托流 85-190 GB/年 偏重，建议委托流只覆盖核心池。
- QMT 历史逐笔回补深度：**未知，待验证**——很可能只能"接入日起累积"，冰山单回测需要的前史要靠接入后自然积累（或另购历史逐笔交付，独立商务问题）。

### 3.2 湖分区扩展与指标物化层（明确推荐）

**存储层**（LakeWriter 的 dataset 维度天然支持，manifest 已有 dataset 列）：

```
data/lake/silver/
├── prices/freq=1m/year=YYYY/month=MM.parquet        # 既有（T1-A，封版不可变）
├── fundflow/freq=1m/year=YYYY/month=MM.parquet      # 新增：THS_HF 25 资金流列
│                                                     # 与 prices 分区键对齐（(asset_id, ts) join），
│                                                     # 不重写既有 prices 分区（封版纪律）
├── l2/snapshots/freq=3s/year=YYYY/month=MM/day=DD.parquet  # 新增：THS_SS 十档，日分区
│                                                     # （-4209 单日约束 → 拉取单位=分区重写单位）
└── l2/orders|trades/year=YYYY/month=MM/day=DD.parquet      # Tier C 立项后：QMT 逐笔，日分区，
                                                        # bronze 血缘 source='qmt_xtdata'
```

保留策略：分钟/资金流月分区、快照日分区**全保留**（研究价值随年限上升）；Tier C 逐笔**热存 90 天滚动 + 冷归档**（量级原因），归档策略在 L2-T5 卡定。

**指标物化层（推荐：双轨，按粒度分流）**：

1. **分钟级 → 新建 `gold_l2_indicators`**（服务看板 + 未来事件驱动回测扩展）：

```sql
CREATE TABLE IF NOT EXISTS gold_l2_indicators (
    indicator_key VARCHAR NOT NULL,   -- 'main_net_inflow_1m' / 'ad_ratio' / 'limit_bust_rate' ...
    asset_id      VARCHAR NOT NULL,   -- 市场级用 '__MARKET__'（沿用 S2 哨兵惯例）
    ts            TIMESTAMP NOT NULL, -- 分钟粒度时间戳（与外部指标表的 DATE 分野）
    value         DOUBLE NOT NULL,
    available_at  TIMESTAMPTZ NOT NULL,  -- PIT：计算完成时刻（回测消费时防未来）
    PRIMARY KEY (indicator_key, asset_id, ts)
);
-- + gold_l2_indicator_catalog（key/公式引用/依赖 dataset/刷新模式/owner 提示）
```

   **不复用 `silver_external_indicators` 的理由**（评估结论）：该表 `trade_date DATE` 粒度 + `available_date_rule` 只有交易日 A/B 规则，是「外部导入日频指标」语义；分钟 ts 塞不进、PIT 规则不匹配，硬改等于动 S2 已验证链路的 schema（回归风险 > 收益）。

2. **日频衍生 → 复用 S2 外部指标桥**（零新代码获得全链）：L2 日聚合指标（日主力净流入、日大单占比、开板次数……）由指标引擎 upsert 进 `silver_external_indicators(source='l2_derived', available_date_rule='B')` → S2-T1 identity factor 桥自动装配 → `gold_factor_values` → sort_factor / 因子评估 IC / 打分 / ML 特征 / `/factors/available` 可见。**复用的是「导入→物化→引用→回测→审计」全链模式，只是把导入源从 CSV 换成内部派生管道**——这是复用成本最低、回测侧收益最大的路径。

**计算管道**（与现有 scheduler 衔接）：
- 盘后批：`data_scheduler` 新 job `l2_indicator_refresh`，排在 `minute_ingest` 之后同窗口执行：读湖（DuckDB 视图 + polars）→ 派生 → upsert `gold_l2_indicators`（后写胜出幂等）+ 日聚合 upsert `silver_external_indicators`。**行数对账强制**：派生行数 vs 源行数（按指标语义给恒等式，如 M1 行数 = 监视池×bar 数；不符显式报错，G5）。
- 盘中准实时（L2-T4 可选项）：api_server 后台线程每 60s THS_RQ 轮询监视池十档 → 进程内短 TTL 缓存 + SSE push；不落湖（日内快照落湖仍由盘后 THS_SS 批完成，避免盘中写分区与查询争用）。与 scheduler 批路径物理分离。
- 指标定义注册：仿 `builtin_registry`（外部指标源注册表）建 `l2_indicator_registry`——每指标声明 key/公式函数/依赖数据集/族/刷新档位，看板 API 与 catalog 由此驱动（一处定义，三处消费：看板/日聚合进因子面/审计）。

### 3.3 与 R 系列撮合内核的衔接（顺手收益）

Tier B 快照给 R 系列 fill 内核的「真实可成交深度」（对 sqrt 冲击模型升级，T1 §5.4 已规划）；Tier A 资金流列给 tradability/参与率 cap 提供更准的 bar 内主动量估计。零额外接入成本（同一数据集双消费）。

---

## 4. 监控看板架构选项（与 ui-designer 衔接）

| 方案 | 数据依赖 | 工程量 | 体验 | 判定 |
|---|---|---|---|---|
| ① 日终批量 | 仅盘后批管道 | 最小 | 无盘中价值——**不满足「辅助交易时机」核心场景** | 仅作回测衍生指标刷新模式，非看板选项 |
| ② 分钟级轮询（**推荐 MVP**） | Tier A 盘后+盘中增量（或盘后重算） | 小：REST 端点 + react-query 60s refetch，**现有栈零新依赖**（27 页面/图表组件/KlineChart 均可复用） | 分钟节奏与主力资金分时天然匹配；情绪总览 + 个股资金 + 异动榜全部可交付 | **MVP 落点** |
| ③ 准实时秒级（SSE/轮询混合） | ② + THS_RQ 盘中轮询 job | 中：api_server 后台轮询 + SSE（live.py 已有 StreamingResponse 模板可复刻）；盘口族必须此方案 | 秒级盘口/封单体验；配额与限流可控（12 req/min 量级） | L2-T4/T5 增强，非 MVP |
| ④ 全流式（websocket 推送） | 需推送源——**iFinD HTTP 无推送**（全请求-响应式），只能自建轮询转推送，伪流式 | 大 | 边际收益低于 ③ | 不做 |

**推荐路径**：② 起步 → 盘口族需求出现时升 ③（SSE 通道复用 live.py 模板）。关键端点草案：`GET /l2/sentiment/overview`（S1-S4 最新值 + 当日曲线）、`GET /l2/flows/{asset_id}`（M1/M2 分时 + D1）、`GET /l2/flows/ranking`（M3 异动榜）、`GET /l2/snapshots/{asset_id}/depth`（P1-P4，Tier B）。前端新页面建议 `L2MonitorPage`（市场情绪总览区 + 监视池资金榜 + 个股分时三联：价格/主力净流入/大单占比——与 KlineChart 组件栈直接对接）。异动告警接 AlertsPage 既有告警基建。

---

## 5. 系列任务卡骨架与 MVP 路径

### 5.1 卡片骨架（每卡给 owned_files 建议与验收锚点）

| 卡 | 内容 | 数据档 | 关键 owned_files | 验收锚点 | 依赖 |
|---|---|---|---|---|---|
| **L2-T1 资金流数据集接入** | THS_HF 25 指标列 → lake `fundflow` dataset；**dataVol 口径实测**（按行 vs 指标×行——第一周内出结论决定全市场 vs 池化）；监视池配置面（watchlist 管理） | A | `ifind_http_connector.py`（fetch_fundflow 扩展）、`lake/writer.py`（dataset 维度泛化）、`pipelines/minute_ingest.py`（fundflow 管道变体）、`pipelines/watchlist.py`（新）、unit tests | mock 全绿 + 凭证实测行数对账（API dataVol vs 落湖行 vs 视图 COUNT 三方一致）；dataVol 口径结论落文档 | 凭证（T1-A 已有连接器地基） |
| **L2-T2 指标引擎 v1** | `gold_l2_indicators` + catalog + registry；首批指标 S1-S4 + M1-M5 + D1/D3；scheduler job `l2_indicator_refresh`（含行数对账断言）；日聚合 D4 → `silver_external_indicators(source='l2_derived')` 走 S2 桥 | A | 新 `datahub/pipelines/l2_indicators.py` + `sql/duckdb/gold.sql`（DDL）+ `scheduler/data_scheduler.py`（job）+ unit tests | 指标值快照测试（合成湖上黄金值断言）；S2 桥通路：`/factors/available` 出现 `l2_main_net_inflow_1d` 且 StaticTopN sort_factor 可用；PIT 断言（available_at 截断） | L2-T1 |
| **L2-T3 监控看板 v1** | `/l2/*` REST 端点 + `L2MonitorPage`（情绪总览/资金榜/个股三联）+ 分钟轮询；异动 → AlertsPage | A | `api_server/routes/l2.py`（新）、`web/src/pages/L2MonitorPage.tsx`（新）、`web/src/components/l2/`（新）、路由注册 | 端点契约快照测试 + 页面 e2e（mock 数据）；轮询 60s 无泄漏；（>30 行走 G2 质量链，ui-designer 参与信息架构） | L2-T2 |
| **L2-T4 快照接入与盘口族** | THS_SS connector（日分区）+ 回灌 job（周末错峰 4.7 周预算）+ THS_RQ 实时轮询（60s，SSE 可选）+ P1-P4/D2 指标 + 看板盘口面板 | B | connector 扩展、lake 日分区写入、scheduler job、指标引擎扩族 | 采样频率实测落档（3s 假设证实/证伪）；快照行数对账；回看深度实测（商务确认前置） | L2-T2 + 商务确认快照权益 |
| **L2-T5 QMT 逐笔接入（独立换源线）** | xtquant l2order/l2transaction/l2orderqueue 订阅 → 落湖（orders/trades 日分区，核心池 50-100 只）；热存 90 天滚动策略 | C | 新 `connectors/qmt_l2_connector.py`、lake 写入扩展、scheduler job | 逐笔行数对账（l2transaction 总量 vs THS_SS tradeNum 增量交叉校验）；单日全量落盘稳定性 | 券商 QMT + L2 权限（用户商务决策） |
| **L2-T6 冰山单引擎** | 委托事件流 → 同价位挂撤循环族检测 + 委托队列监控 → 告警；看板冰山面板 | C | 新 `datahub/pipelines/iceberg_detect.py`、`gold_l2_indicators` 扩指标、告警接线 | 合成委托流黄金用例（构造已知冰山模式 → 检出率/误报率断言）+ 实盘回放验证 | L2-T5 |

### 5.2 MVP 路径（明确推荐）

**MVP = Tier A + L2-T1/T2/T3 三卡**：监视池 300 只资金流 + 全市场裸分钟情绪指标 + 分钟轮询看板。交付即覆盖用户示例中的「市场情绪指标 + 天眼（主力资金）」两族 + 异动榜；「冰山单」明确标注等待 L2-T5/T6（换源 QMT），「盘口类」等待 L2-T4（凭证层级确认）。

理由：①天眼族在 Tier A 是**原生数据**（vendor 25 指标），性价比碾压其余各族；②市场情绪族零配额成本（纯派生）；③三卡全绿不需要任何商务新决策（快照权益/逐笔商务都延后）；④湖地基（LakeWriter/manifest/视图/调度）T1-A 全部现成。

---

## 6. 风险与待验证清单（全部标注）

| # | 项 | 状态 | 影响 | 验证方式 |
|---|---|---|---|---|
| V1 | dataVol 计量口径（行 vs 指标×行） | **未知** | 决定资金流全市场 vs 池化（配额差 25×） | 凭证后 1 股 × 1 日 × 先 1 指标再 25 指标两次调用对比 dataVol |
| V2 | THS_SS 采样频率（3s 假设） | 未文档化 | 体量估算 ±3×；schema 不敏感 | T1 原型 `--real` 间隔众数推断（已实现） |
| V3 | THS_SS 历史回看深度（正式账号） | 未文档化 | 回灌窗口可能 ≪ 2 年 | 商务确认 + 凭证实测 |
| V4 | vendor 单级分类阈值（特大/大/中） | 未文档化 | 口径不可审计、跨源不可比 | 六档加总 vs 总量差值恒定性抽验；看板标注「同花顺口径」 |
| V5 | THS_RQ 单命令 codes 上限与十档实际返回 | 上限未知（十档已文档化） | 实时轮询分片设计 | 凭证实测 |
| V6 | iFinD 线下定制是否提供逐笔 | 未公开文档 | 冰山单是否可留在 iFinD 线（当前按不可得规划） | 商务咨询（不阻塞主线） |
| V7 | QMT 历史逐笔回补深度 | 未知 | 冰山单历史回测窗口 | L2-T5 前置侦察 |
| V8 | 逐笔量级锚点（8,000 笔/股/日假设） | 估 | Tier C 存储规划 | THS_SS tradeNum 抽样校准（100 股 × 10 日） |
| V9 | -4103 锁号（回灌 4.7 周窗口的长跑风险） | 已知（T1 R4） | 快照回灌中断 | connector 已有退避+日硬帽；回灌 job 幂等可重入（日分区重写单位） |

---

## 7. data-engineer 独立判断（领域 owner 视角）

1. **指标族优先序**：天眼族（M1-M5）> 市场情绪族（S1-S4）> 盘口族（P1-P4）> 冰山族（I1-I2）。天眼族是唯一「原生数据 + 用户点名 + 零商务新决策」三者齐备的族，必须第一；情绪族是免费搭车；盘口族价值真实但被 V2/V3 两个未验证项卡住；冰山族是情怀最重、数据成本最高（换源 + 14-31 GB/年 + 无历史回补）的一项，放最后不委屈它。
2. **数据面最大风险不是逐笔，是 V1（dataVol 口径）**：逐笔缺失是已知且已规划绕行（QMT）的确定性约束；而 V1 是**当前主线（Tier A 扩列）的隐性配额悬崖**——若按指标×行计量，全市场资金流回灌的配额当量从 5.2 周涨到 >100 周，方案直接作废退回池化。所以 L2-T1 卡把 V1 实测放第一验收项，且架构按「监视池资金流 + 全市场裸分钟」的保守形态起步，实测后再升档。
3. **vendor 口径依赖是长期债**：25 个资金流指标让 MVP 极快，但阈值不公开、可能随同花顺策略调整而漂移（无版本公告）。缓解：①湖内保留原始列不预聚合口径（口径变化可重算衍生）；②日频进因子面时在 catalog 标注 `source='ifind_vendor'`，审计链可追溯到「同花顺口径 vX（实测日期）」；③中期用 Tier C 逐笔自算口径做替换接口（指标 key 不变，来源切自算）。
4. **gold_l2_indicators 的 available_at 纪律要从第一天立**：看板场景 PIT 弱敏感，但这些分钟指标一旦被回测特征引用（D4 桥天然会把它们带进因子面），`available_at` 就是防未来函数的唯一防线——回补历史时 available_at = 回补时刻而非数据 ts，消费侧按 `available_at <= as_of` 过滤（沿用 external_loader 的硬约束模式）。

---

## 附：证据索引

| 断言 | 证据 | 获取方式 |
|---|---|---|
| HTTP 手册无逐笔/tick/委托/队列端点 | 手册 v2.1（2025-08-25）43 页全文关键词计数：逐笔=0、tick=0、委托=0、queue=0；目录 18 类函数无相关项 | 本轮下载 raw.githubusercontent.com/nnquant/ifindpy（GitHub API raw），pypdf 提取 |
| THS_HF Interval 仅 1-60 分钟档 | 手册 p12 functionpara 控件表 | 同上 |
| THS_HF 25 个资金流指标 | 手册 p10-11 指标表逐列（large_amt_timeline + active/possitive × large/main/middle × buy/sell × volume/amount） | 同上 |
| THS_SS 十档 57 列 + tradeNum + 单日约束 | 手册 p18-20 指标表与 -4209 | 同上 |
| THS_RQ 十档（对 T1「五档」的修正） | 手册 p13-14：bid1-10/ask1-10 价量 + totalBidVol/totalAskVol「委买/委卖十档总量」 | 同上 |
| MCP 数据面=快照或分钟、无逐笔 | mcp.51ifind.com/llms-full.txt（2026-10-16，55 工具）：「日内快照或分钟数据」多处，逐笔=0 | 官方 CDN s.thsi.cn 直取 |
| SuperMind tick=五档快照 | quant.10jqka.com.cn/view/dataplatform（数据目录：日/分钟/历史快照/实时快照/资金流向×3 频率，无逐笔数据集）+ detail/16 历史行情快照字段表（b1-b5/a1-a5+cjcs）+ 使用代码 `get_tick(...)` | 官方站点直取 + payload 解析 |
| SuperMind「DataFeed Level-2」存在但内容未公开 | dataplatform 页申请产品表单选项 | 同上（判定为十档 feed 的可能性大，待商务确认） |
| QMT 提供逐笔委托/成交/委托队列 | dict.thinktrader.net/nativeApi/xtdata.html：l2quote/l2order/l2transaction/l2quoteaux/l2orderqueue 数据类型 + 字段（entrustNo/entrustType/entrustDirection 撤买撤卖/tradeIndex/buyNo/sellNo） | 官方文档直取 |
| 体量估算 | 计算过程内联于 §3.1（锚点：6,675 股/244 日/240 bar/4,800 快照；26.8 B/row 为 T1 mock 实测校准值） | — |
| 复用资产现状 | T1-A：`ifind_http_connector.py`（668 行，令牌桶+配额+mock）、`lake/writer.py`（月分区+manifest+视图）、`minute_ingest.py`、`scheduler/data_scheduler.py:_job_minute_ingest`；S2 桥：`factorlab/factors/_external.py` + `external_factor_loader`（materialize.py:60-77 已接线）；SSE：`api_server/routes/live.py:150-186`；告警：AlertsPage + alerts 组件 | worktree 内代码核对 |
