# cQuant 数据库现状综合评估（设计 / 性能 / 分钟级扩展性）

> 评估日期：2026-12-03 · 执行：db-scout（只读代码 + 文件系统观察，未触碰生产库——评估期间 PID 20325 持有 RW 连接）
> 所有断言附 `file:line` 或推算过程。生产库精确数字待 §3.5 体检脚本在停服窗口校准。

---

## 结论速览（TL;DR）

1. **设计合理性总评：日频研究平台架构健全，gold 层是体积大头**。三层职责清晰（bronze 只存血缘元数据 + parquet 文件、silver 规范化行情、gold 研究产出），连接治理（WAL 自愈 + 周期 checkpoint + schema 自愈）在单用户本地场景是恰当的工程投入。生产库 3.93GiB（`data/catalog.duckdb`，lsof 实测 4,213,977,088 B）中，行情表本身（~330 万行日线）估计只占数百 MB，**体积大头推断为 gold_factor_values / valuation_daily / 回测产出**（待 §3.5 脚本实测确认）。
2. **当前性能无虞的边界**：日频 × 全市场（6675 股）× ≤2 年窗口内，读路径（DuckDB 扫描 + Polars 全窗口加载 + pivot）和撮合路径都有 2026-10-06 性能批的 canonical 基线背书（5000×500 引擎循环 wall 29.5s / peak 404MB）。**日线拉长到 5-10 年时第一个倒下的是引擎逐日 tradability 扫描（O(D×N)）**，推算 5 年全市场 ≈ 8 分钟、10 年 ≈ 32 分钟——有一个明确的 O(N) 修复（§2.2.3）。gold_factor_values 在 5 年 × 多因子版本下将达数亿-数十亿行，先于行情表撞墙。
3. **分钟级推荐路线：B（分钟级走 Parquet 分区湖 + DuckDB 视图统一查询）**。1 分钟全市场 2 年 ≈ 7.8 亿行（约 240-260 倍于现有日线），现架构四处同时崩（内存全量加载 / executemany 写入吞吐 / 单文件体积与备份 / 引擎逐日扫描），修任何一处都不够。B 复用已有 bronze-parquet 惯例与 Polars 栈，零新服务依赖，备份从「压缩 4GB 单文件」变为增量文件拷贝，且视图层保留未来换引擎的自由。1d 链路零风险不动。**无论选哪条路线，消费者从「全窗口加载」改为「窗口化/分块加载」都是必做项**——这是最大的一块工程，应最先排期。

---

## 第一部分：设计现状盘点

### 1.1 三层职责与实际表清单

DDL 全集 `sql/duckdb/*.sql`，由 `Catalog.initialize()` 按 `_DDL_FILES` 顺序执行（catalog.py:29-38, 278-293）。**无分区策略**——所有表是普通行存表 + ART 索引，DuckDB 单文件。

| 层 | 文件 | 表 | 键/索引要点 |
|---|---|---|---|
| bronze | bronze.sql | `bronze_ingestions`（1 表） | 摄取血缘：source/dataset/storage_uri(parquet 路径)/content_hash；(source, fetch_start, fetch_end) 索引。**原始字节不进库，落 parquet 文件**（bronze.sql:2, bronze_writer.py:55-63） |
| silver | silver.sql | `silver_assets`、`silver_prices_1d`、`silver_corporate_actions`、`silver_trading_calendar`、`silver_dataset_versions`、`silver_fundamentals`、`silver_valuation_daily`、`silver_external_indicators`(+catalog+refresh_log)、`silver_news_events`（news.sql）共 10 表 | 行情主表 `silver_prices_1d` PK=(asset_id, trade_date)，trade_date 二级索引（silver.sql:26-46）；DECIMAL(18,6)/DECIMAL(24,2) 定价精度；fundamentals 有 PIT announce_date 索引（silver.sql:122-123），market_cap 列已标记 DEPRECATED（PIT 不正确，改用 valuation_daily，silver.sql:126） |
| gold | gold.sql + analysis.sql + factors.sql | `gold_universe_membership`、`gold_factor_values`、`gold_factor_cache_meta`、`gold_signals`、`gold_predictions`、`gold_backtest_runs`、`gold_pretrade_decisions`、`gold_risk_snapshots`、`gold_risk_budgets`、`gold_fills`、`gold_portfolio_snapshots`、`gold_positions`、`gold_bt_signal_details`、`shares`、`gold_research_reports` + 分析侧 `gold_bt_analysis_runs/tca/validation_windows/multiple_testing/validation_suites/risk_rolling/drawdown_periods/attribution` + `gold_factor_ic_summary` 共 24 表 | **`gold_factor_values` 是长表**：PK=(feature_set_version, factor_name, trade_date, asset_id)（gold.sql:14-25），物化即 N_factors × N_dates × N_assets 行；带指纹缓存 meta 自动失效（gold.sql:27-39）；fills 列集与 run.py `_GOLD_FILLS_COLUMNS` 双处同步 + 运行时 diff 自愈（gold.sql:134-137, S1-T8） |
| meta | meta.sql | `meta_strategy_configs`、`meta_factor_analytics`、`meta_ml_jobs`、`meta_factor_descriptions`、`meta_model_registry` + 运行时建的 `meta_index_constituents`（backtest_vector/universe.py:37-45）、`meta_custom_universes` | 策略配置/因子分析缓存/ML 任务追踪 |
| 其他 | knowledge.sql（12 表，RAG）、bootstrap.sql（.read 聚合脚本） | | |

生产 DB 3.93GiB（lsof PID 20325 SIZE/OFF=4,213,977,088）。各表精确行数/体积待 §3.5 脚本。

### 1.2 catalog.py 连接治理与单文件运维面

**治理机制**（catalog.py）：
- **WAL 损坏自愈**：连接失败时按窄特征串匹配（writeaheadlog / wal file / replaying wal 等，catalog.py:48-54）→ 隔离 `.wal` 为 `.wal.corrupt-<ts>` → 重连一次（catalog.py:203-225）。特征串刻意收窄避免误隔离健康 WAL（catalog.py:40-47 注释）。**生产目录现存 4 个隔离残留**：`data/catalog.duckdb.wal.corrupt-1789792502`（149K，9-19）等 4 个（ls 实测，2026-09-19/09-20/09-22/10-02），与「WAL 损坏×4」历史吻合。
- **周期 CHECKPOINT**：后台 daemon 线程默认 600s（`CQUANT_CHECKPOINT_INTERVAL_SEC` 可调/可关，catalog.py:231-276）；close() 最多等 5s，超时宁可泄漏连接也不打断 in-flight CHECKPOINT（catalog.py:554-580）。
- **schema 漂移自愈**：DDL 执行遇 "does not have a column named" 自动 ALTER 补列重试（catalog.py:123-157）；gold_fills 有专门的全量列 diff 版本（S1-T8，gold.sql:134-137 注释）。
- **单写者模型**：整个进程共享一个 DuckDB 连接（DuckDBBackend 持单 `_conn`，duckdb_backend.py:15-17）；跨进程互斥由 DuckDB 文件锁保证——评估期间 API server（PID 20325）持锁即为实证。
- 备用 Postgres 后端存在（backends/postgres_backend.py，`CQUANT_DB_BACKEND=postgresql`，catalog.py:608-620）但 DDL/生产路径均按 DuckDB 为主。

**单文件运维面**：
- 备份 = 压缩整文件快照：`scheduler/catalog_backup.py` gzip 到 `data/backups/catalog-YYYYMMDD.duckdb.gz`，保留 7 日 + 4 周（catalog_backup.py:57-96）。**实测仅存 1 份：catalog-20261007.duckdb.gz（1.1G，10-07）——近两个月备份空窗**（F3 演练后调度未持续跑，或产物被清理；建议核查 scheduler 单例锁 `data/scheduler.lock` 是否阻塞了后续运行）。
- WAL 损坏 ×4 的根因面（进程被杀/崩溃时未 checkpoint 的 WAL 回放失败）已被自愈兜住，但每次自愈可能丢最后一段写入（catalog.py:87-93 日志明示）。分钟级写入量下该风险面线性放大。

### 1.3 connectors 现状

| 连接器 | 覆盖 | 增量策略 | 备注 |
|---|---|---|---|
| tdx_connector.py | CN 日线（本地 TDX DuckDB 文件） | `fetch_all` 按年分块（chunk_days=365，tdx_connector.py:74-86；ingest.py:296 注释「21M+ 行分块防内存耗尽」） | **主力路径**（Phase A：6675 股 3M+ 行由此入库）；supported_frequencies=[D1]（tdx_connector.py:53-54） |
| akshare_connector.py | CN 日线/估值等 | `_get_existing_date_boundaries` 查库内每资产边界，从断点续抓（ingest.py:168-188） | 免费源，速率受限 |
| tushare_connector.py | 日线/复权因子/日历/估值/分红/基本面（tushare_connector.py:101-194） | 同上 + 各 fetch_* 按端点 | adj_factor/估值/PIT 基本面的来源 |
| realtime_connector.py | 实时行情 QuoteFeed（**非 DataConnector 接口**，realtime_connector.py:271-274） | n/a | 分钟级实时可参考其会话/订阅模式，但不落库 |
| csv_parquet / yfinance | 文件导入 / 美股 | 全量 | 辅助 |

**频率面**：`core/enums.py:53-61` 的 Frequency 枚举已含 TICK/S1/M1/M5/M15/M30/H1/H4——**枚举已为分钟级预留，但全部连接器只支持 D1**，管线（表名硬编码 `silver_prices_1d`）与消费链路均为日频假设。

### 1.4 ingest / quality 管道

- **主入库**：`MarketIngestionOrchestrator.ingest_bulk_tdx`（ingest.py:291-374）——bronze parquet 血迹 → normalize → `_write_prices`（**executemany INSERT OR REPLACE 逐行 upsert**，见 §2.2.4）→ 质量门（非阻塞 warning）→ `silver_dataset_versions` 注册 → 自动 bootstrap silver_assets。
- **日常增量**：`scheduler/data_scheduler.py` 十个定时 job（价格摄取/基本面/估值/警报/日度预测/健康检查/gold 清理/策略优化/备份/外部指标刷新/周度再训练，data_scheduler.py:105-437）。
- **质量**：`quality_scorer.py` 三维（completeness/consistency/freshness）+ overall_score 阈值门（ingest.py:334-350 消费，低于阈值仅 warning 不阻断）。
- **PIT 管线**：corporate_actions_updater / fundamentals_updater（announce_date PIT）/ valuation_daily_updater / announce_backfill（pipelines/，A1 财务 PIT 收口批次产物）。

**小结**：数据面设计成熟（血缘/PIT/质量/版本四要素齐备）。风险集中在两处：① 写路径逐行 executemany（量级敏感）；② 单文件体积随 gold 层产出无界增长（cleanup job 存在但策略待体检数据确认）。

---

## 第二部分：性能画像

### 2.1 已知基线（canonical，configs/benchmarks/baseline/）

| 基准 | 维度 | 结果 |
|---|---|---|
| backtest_det.json | 1000×250 → 5000×500 六维 | wall 4.6s → 32.6s；peak_memory 64MB → 404MB；引擎循环分项（5000×500 档）：tradability/信号/撮合/持久化拆分计时 |
| fill_det.json | FillSimulator 专项 | 5000×500 wall 436.5s → **21.0s（-95%）**（CLAUDE.md 变更记录 2026-10-06 性能批 P0-P6） |
| 回测最大维 | 六维最大 wall | 186.0s → **29.5s（-84%）**，峰值内存 2419MB → **404MB**（同上） |
| breakout_strategy_det.json | 策略层（S1-T7） | 5000×250 单调用 53.6s → 1.1s（~50x，向量化重写） |

历史黑洞（memory: project_backtest_perf_baseline）：tradability 逐股过滤曾 34s/调仓日（已向量化，engine.py:1469-1561）、fill 183s@5000×500（已 P2b 列式数组化，fill_simulator.py:304-309）。

### 2.2 查询模式分析（3.3M 行日频下的复杂度）

#### 2.2.1 读路径三段式

**① `_load_prices` 全窗口 IN 查询**（backtest_vector/run.py:1268-1327）：
- universe 解析（全部/前缀/指数成分，backtest_vector/universe.py:95-187）产出 asset_id 列表 → 拼 `asset_id IN (?,...,?)`（6675 个占位符）+ 日期范围，**一次拉全窗口长表**进 Polars（run.py:1297-1311）。
- 复杂度：O(窗口行数)。2 年全市场 ≈ 3.3M 行 × 10 列，DuckDB 扫描 0.1-0.2s（基线 duckdb_load_s 0.11-0.22s 量级），Polars 常驻 ~250-400MB。**当前无虞**。
- 依赖 zone map/日期索引裁剪（idx_silver_prices_1d_date，silver.sql:45-46）；物理写入按年分块（TDX chunk），date 局部性尚可。
- 前置 ffill + 退市处理（run.py:1321-1327）、基准行追查（run.py:1329-1358）都在内存全量 DataFrame 上做——设计上把一切成本压在「整窗常驻内存」这一假设上。

**② 引擎 pivot 宽表**（engine.py:411-438）：`prices.pivot(index=trade_date, on=asset_id, values=close)` → (日期 × 资产) 宽矩阵 + O(1) 行查。500 天 × 5000 资产 × 8B ≈ 20MB——**日频无虞；矩阵大小 = D×N×8B 是分钟级的直接爆炸点**（§3.2）。因子侧同构：ML 训练集从 gold_factor_values 长表查回再 pivot 宽（ml_lab/datasets.py:88-109）。

**③ tradability 逐日扫描**（engine.py:1469-1561，R0-G1 收敛后语义）：每个调仓日 `filter(trade_date==td)` + `filter(trade_date<td).group_by(asset_id).agg(last)` 求 prev_close——**O(D×N) 全帧扫描**。基线实测 ~30-50ns/行·日（1000×500 档 tradability_s=7.82s/500 日 → 15.6ms/日 @ 50 万行 ≈ 31ns/行·日）。日频 2 年全市场：15.6ms × (3.3M/0.5M) ≈ 100ms/日 × 488 日 ≈ 50s 量级（可接受但已是引擎循环最大分项——基线 5000×500 档 tradability 占 engine_loop 近半）。
**修复杠杆（O(D×N)→O(N)）**：一次性 `sort(asset_id, trade_date).group_by(asset_id).shift(1)` 预计算全表 prev_close，逐日循环只做等值连接——5 年日线场景从 ~8 分钟降到秒级（§2.3）。这是日频增长下最划算的单点改造。

#### 2.2.2 factor 物化读写

- 物化读：`materialize.py:231-265` 同样全窗口拉 silver_prices_1d（含 max_lookback 前置，动态 lookback ≥120 天）。
- 物化写：`_write_factor_values`（materialize.py:329-362）把宽表 unpivot 成长表后 **`rows()` 物化 Python 元组列表 → 单次 catalog.upsert → executemany INSERT OR REPLACE**。20 因子 × 2 年全市场 = 66M 行/版本——逐行 prepared 执行 + Python 元组中转，是该路径的吞吐天花板（实测校准待体检脚本；量级推断小时级）。526 因子集（Phase 0-B）若全量物化 2 年 = 17 亿行，**单表 + 四列 PK 的 ART 索引不可行**。
- 缓存面：gold_factor_cache_meta 指纹复用（gold.sql:27-39）避免重算是正确方向。

#### 2.2.3 universe 解析扫描

`resolve_universe` 的 all/前缀 preset 对 silver_prices_1d 做 `SELECT DISTINCT asset_id ... trade_date >= MAX(trade_date)-30d`（backtest_vector/universe.py:16-18, 139-152）——锚定数据最新日（非 CURRENT_DATE）+ 30 天窗口，扫描量 ~N/16，毫秒-秒级。**无虞**；分钟级下 30 天窗口变为 30×240 行/资产，仍可但建议 DISTINCT 改走 silver_assets 维表。

#### 2.2.4 写路径（ingest / upsert）

- `_write_prices`（ingest.py:263-289）docstring 称「via DuckDB stage table」，**实现实为 catalog.upsert → executemany INSERT OR REPLACE 逐行**（duckdb_backend.py:30-40）——文档与实现不符（低危，建议改 docstring 或真走 stage 表 + `INSERT INTO ... SELECT FROM registered_df`，后者是 DuckDB 批量写入的正确姿势，快 1-2 个数量级）。
- WAL 面：批量 upsert 期间 WAL 膨胀，靠 600s 周期 checkpoint + 干净 close 收缩（catalog.py:231-276, 554-580）。日频增量（每日几千行）无压力；分钟级日增量 = 6675×240 ≈ 160 万行/日（1min），WAL/checkpoint 节奏需重估。

### 2.3 增长压力推算（日线延伸）

以 6675 股 × 244 交易日/年，扫描成本 ~30-50ns/行·日（基线反推），Polars 常驻 ~70-80B/行：

| 场景 | 行数 | _load_prices 内存 | tradability O(D×N) | pivot 矩阵 | 判断 |
|---|---|---|---|---|---|
| 现在 2 年 | 3.3M | ~300MB | ~50s/全回测 | 20MB | ✅ 无虞（有基线背书） |
| 5 年 | 8.1M | ~650MB | **~8 分钟** | 49MB | ⚠️ tradability 成主要矛盾；单窗口内存尚可 |
| 10 年 | 16.3M | ~1.3GB | **~32 分钟** | 98MB | ❌ 需 O(N) prev_close 预计算 + 窗口分块 |
| gold_factor_values 5 年 × 20 因子 × 1 版本 | 162M | ML pivot 全量拉取 ~10GB 峰值 | — | — | ❌ 长表+PK 索引先撞墙；需分区/parquet 化或按因子列存 |
| gold_factor_values 5 年 × 526 因子集 | 4.3B | 不可行 | — | — | ❌ 绝对不可进单 DuckDB 表 |

**推论**：日线纵向增长的首个工程动作 = ① prev_close 预计算（一处改动，收益 O(D×N)→O(N)）；② gold_factor_values 超过 ~1 亿行前完成分区化（与分钟级路线 B 共用基础设施）。

---

## 第三部分：分钟级数据扩展性分析（重点）

### 3.1 数据量估算

A 股连续竞价 4h/日 = 240 根 1min bar/日（5min = 48 根）。6675 股 × 244 日/年：

| 频率 | 每年行数 | 2 年 | 5 年 | vs 现日线(3.3M) |
|---|---|---|---|---|
| 1min | 3.91 亿 | **7.8 亿**（与任务书 ~8 亿一致） | 19.5 亿 | ~240-260 倍 |
| 5min | 0.78 亿 | **1.56 亿**（与任务书 1.6 亿一致） | 3.9 亿 | ~48 倍 |
| （对照）1d | 163 万 | 3.3M | 8.1M | 1 倍 |

**存储体积推算**（lean 分钟 schema：asset_id 字典编码 + TIMESTAMP + OHLC×DOUBLE + volume/amount ≈ 56B 原始/行；压缩后 25-45B/行，待体检脚本用 silver_prices_1d 实测 bytes/row 校准）：

| 存储 | 1min 2 年 | 1min 5 年 | 5min 2 年 |
|---|---|---|---|
| DuckDB 单文件（zstd 内置压缩 + zone map 局部性） | **20-35GB** | 50-90GB | 4-7GB |
| Parquet 分区湖（zstd + 按 (asset_id, ts) 排序） | 12-25GB | 30-60GB | 2.5-5GB |
| ClickHouse MergeTree（参照） | 6-12GB | 15-30GB | 1.2-2.4GB |
| Polars 全量内存（现加载模式，~70-80B/行） | **55-62GB** | 不可行 | 11-12GB |

当前 3.93GiB 的库配 1.1GB×7+4 的 gzip 备份保留策略——分钟级单文件路线下备份窗口与磁盘都会成为日常负担。

### 3.2 现设计适配性判断：哪里先崩（按崩溃顺序）

设 1min × 全市场 × 2 年（7.8 亿行）：

1. **内存（第一个崩，加载即死）**：`_load_prices` 整窗常驻 Polars ≈ 55-62GB；引擎 pivot 矩阵 117,120 ts 行 × 6675 列 × 8B = **6.2GB（仅 close 一列）**；FillSimulator `_build_price_arrays`（fill_simulator.py:304-309）再全量复制一份列式数组。任何 16-64GB 工作站都过不去。5min×2 年（~12GB）在 16GB 机器上同样崩。
2. **引擎逐日扫描（第二个崩）**：tradability O(D×N) = 47.7ns × 7.8 亿 ≈ **37s/调仓日 × 488 日 ≈ 5 小时**（5min 也要 ~1 小时）。日频下已占引擎循环近半的分量，分钟级直接统治 wall time。
3. **写入吞吐（初始装载即不可行）**：executemany 逐行 INSERT OR REPLACE + Python 元组中转，按日频路径外推 7.8 亿行需 **十小时-天级**，且 (asset_id, ts) 7.8 亿条目 ART PK 索引拖慢每次插入、WAL 膨胀至 100GB 级。TDX 分块（chunk_days=365）防的是内存，防不了吞吐。
4. **单文件运维面（持续失血）**：20-35GB 单文件 → 每日 gzip 备份变成小时级 IO；checkpoint 暂停拉长；WAL 损坏自愈的「丢尾部写入」风险面随写入频率放大；VACUUM/ANALYZE 无处安放。
5. **gold 层连锁**（若研究延伸到分钟因子）：gold_factor_values 长表模式 × 分钟日期轴 = 直接不可行（§2.3）。

**结论：现设计在分钟级下不是「慢」而是「不可运行」**——内存模型（全窗常驻）、计算模型（逐日全帧扫描）、存储模型（单文件逐行 upsert）三者都要换。任何「只换存储不改编译_consumers」或「只加内存不改扫描」的单点修补都不成立。

### 3.3 路线选项

#### 路线 A：DuckDB 原样 + 分区表/聚簇 + 谓词下推优化
- **做法**：分钟表 `ORDER BY (asset_id, ts)` 聚簇（DuckDB 无原生分区表，靠排序 + zone map）；所有查询强制日期+资产谓词；消费者窗口化加载。
- **成本**：中（消费者改造与 B 相同，但额外背单文件体积/WAL/备份三座山）。
- **收益**：零新概念，SQL 面不动。
- **上限**：5min × 全市场 × ~2 年（~1.56 亿行、4-7GB 文件）勉强；1min 全市场明确不行。
- **迁移代价**：低（新表 + COPY）。
- **判断**：只适合作为 5min 小规模试验的过渡态，不值得作为目标架构投资。

#### 路线 B：分钟级 Parquet 分区湖 + DuckDB 视图统一查询（**推荐**）
- **做法**：
  - 分钟数据落 hive 分区 parquet：`data/lake/silver/prices/freq=1m/year=2026/month=12.parquet`（可选热数据细化到 day=）；按 (asset_id, ts) 排序写入，zstd。
  - DuckDB 建外部视图：`CREATE VIEW silver_prices_1min AS SELECT * FROM read_parquet('data/lake/silver/prices/freq=1m/*/*', hive_partitioning=true)`——**SQL 消费接口不变**，谓词下推 + 分区裁剪 + parquet 统计信息自动生效（查 1 个月 = 只扫该月文件；列裁剪后实际读 OHLCV 几列）。
  - DuckDB 保留：1d 行情（330 万行无压力）、gold/meta 全部、新增 `silver_minute_manifest`（partition_path/rows/min_ts/max_ts/content_hash/written_at）承接 silver 血缘纪律（对齐 bronze_ingestions 模式，bronze.sql:4-18）。
  - 写入：连接器分块 → polars 排序 → 写 `*.parquet.tmp` → 原子 rename（分区级幂等重写替代 PK upsert；manifest 记录 content_hash 去重）。
  - 消费者：`_load_prices` 增加频率/窗口参数，分钟模式按月分区流式拼接（lazy scan + slice），引擎侧配套分块（见 §3.4）。
- **成本**：中。必做项（窗口化加载）任何路线都躲不掉；增量工作是写入路径 + 视图 DDL + manifest + 月度 compaction 例行（并入现有 data_scheduler job 体系）。
- **收益**：① 备份变增量文件拷贝（月分区一旦封版不可变）；② 无 WAL/PK 索引吞吐税；③ Polars/Arrow 零拷贝直读 parquet；④ 视图隔离层保留未来换 ClickHouse/Arctic 的自由（只换视图背后实现）；⑤ **与既有 bronze-parquet 惯例同构**（bronze_writer.py:55-63 已在写 data/lake/bronze/...，架构上不是新事物而是把 lake 提升为分钟级的主存储）。
- **上限**：1min 全市场 5-10 年（分区裁剪 + 列存下，单查询工作集 = 目标月分区的目标列）。
- **迁移代价**：低-中；1d 链路完全不动。
- **风险**：跨分区无事务（用 manifest + 原子 rename 缓解）；小文件问题（月分区 + compaction 控制）；DuckDB 视图 glob 在分区极多时的文件枚举开销（可用 manifest 表驱动的文件列表查询规避）。

#### 路线 C：双库分置（日线 DuckDB 不动 + 分钟级独立存储）
- **C1 ClickHouse**：压缩/聚合查询最强（6-12GB@1min2yr）、MergeTree 原生分区。代价：常驻服务运维（本项目是单用户本地形态）、新查询层（clickhouse-connect）、Polars 零拷贝断裂、Rust 内核喂料要另做序列化。**收益/运维比在当前项目形态下最差**。
- **C2 ArcticDB/Arctic**：量化原生版本化 bar 库，API 贴场景；代价：新依赖 + 许可评估（LDB license）+ 生态绑定，本地 embedded 形态与现有 DuckDB/Polars 栈重叠。
- **C3 独立 minute .duckdb + ATTACH**：B 的退化子集——只省主库体积，单文件 20-35GB、WAL、备份问题原样保留，还多一次 ATTACH 复杂度。不推荐单独成立，可作为 B 的部署变体（分钟 parquet 湖 + 一个薄的 minute manifest duckdb）。
- **判断**：C 系列在「单用户本地 + 已有 DuckDB/Polars 全家桶」约束下性价比不敌 B；B 的视图隔离已保留换引擎期权——**若未来 1min×10 年 + 多用户并发再评估 C1**。

**推荐：B**。理由汇总：零新服务依赖、复用 parquet/bronze 惯例、备份与吞吐问题同解、SQL 接口不破坏、唯一必做的消费者改造成为路线第一步而非沉没成本。**实施顺序建议**：① prev_close O(N) 预计算（日频立即受益）；② parquet 湖地基 + manifest + 视图；③ 消费者窗口化 API（`_load_prices` 频率参数 + 月分区流式）；④ 5min 全市场试点回灌校准；⑤ 1min 视数据可得性排期。

### 3.4 与 R 系列（Rust fill 内核）的衔接

现状：`rust/crates/cquant-event-engine/src/lib.rs` 仅 62 行骨架，R 系列未落地；**规格面已收敛**——parity oracle = `simulate_reference`（fill_simulator.py:311-332，保留勿优化）+ R0-G1 冻结语义（CHANGE.md 2026-12-02：rules 层唯一 tradability 路径、涨停双拒是规范、勿在撮合层加停牌检查）+ participation 冻结参照闸门。

分钟级下 Rust 内核需要的适配：

1. **参与率语义**：日频模型 = `participation = qty / ADV`，cap 于 max_volume_pct，sqrt 滑点（costs.py:133-155；fill_simulator.py:554-584）。分钟级的正确语义：
   - 订单切片（TWAP/VWAP 跨 bar 执行），**逐 bar 参与率约束**（bar_volume × max_pct per bar clip），切片后按各 bar 实际参与率重算 sqrt 冲击再汇总；
   - ADV 从分钟数据聚合（数据面需日聚合视图/物化——parquet 湖上做 rollup 视图即可，勿重复存）；
   - 与日频语义的映射要显式定义（一根日订单在 240 根 bar 上均匀切片 ≈ 现日频模型的上界情形），保证 dual-grain parity 可写断言。
2. **T+1 判定**：`buy_dates` 以日期为键（fill_simulator.py:347）；分钟级必须将 bar 时间戳归一到 session date 再比较（`ts.date()`），否则当日 09:35 买入 09:40 卖出会被误放行。集合竞价 bar 的归属也要定义（09:25 成交算当日）。
3. **涨跌停/tradability**：日频用 `close==high 且 close ≥ prev_close×(1+pct−0.005)`（engine.py:1523-1560，含 NaN 语义守护）。分钟级需逐 bar 对比**当日成立的 limit 价**——建议入库时预计算每 bar 的 limit_up/limit_down 列（由 session prev_close + rules 层板块规则派生），撮合内核只做比较不做推导；rules 层（market_calendar）已是唯一语义源（R0-G1），分钟扩展应加在 rules 层而非撮合层。
4. **数据接口与内存**：P2b 列式数组接口（fill_simulator.py:304-309）可推广为 Arrow RecordBatch 分块喂给 pyo3 内核；全市场 1min 不能整载 → **内核 API 从第一天就按 (daily, minute) 双粒度 + 分块调用 + 跨块组合状态机**（cquant-portfolio crate 的立项理由）设计，避免 Rust 复刻完成后因分钟级再改一次接口、重录一次 parity 基线。

### 3.5 附：生产库体检脚本（停服窗口执行）

> 目的：校准本报告所有推算（各表行数/体积/bytes-per-row/索引/统计）。要求：**停掉 API server 后运行**（DuckDB 单写者锁；read_only 打不开有写者的库）。输出 JSON 落当前目录。

```python
#!/usr/bin/env python3
"""cQuant 生产库体检 — 只读连接，输出 JSON。用法: python db_health_check.py [db_path]"""
import json, os, sys, datetime
import duckdb

DB = sys.argv[1] if len(sys.argv) > 1 else "data/catalog.duckdb"
out = {"generated_at": datetime.datetime.now().isoformat(), "db_path": DB}

# --- 文件面 ---
for p in [DB, DB + ".wal"]:
    out.setdefault("files", {})[os.path.basename(p)] = {
        "exists": os.path.exists(p), "size_mb": round(os.path.getsize(p) / 1e6, 1) if os.path.exists(p) else 0}

con = duckdb.connect(DB, read_only=True)

# --- 库级体积（块统计） ---
out["database_size"] = [dict(r) for r in con.execute(
    "SELECT database_name, block_size, total_blocks, used_blocks, "
    "ROUND(block_size*total_blocks/1e9, 2) AS file_gb_est, "
    "ROUND(block_size*used_blocks/1e9, 2) AS used_gb_est FROM pragma_database_size()").fetchall()]

# --- 逐表: 行数 + 体积 + 索引 ---
tables = [r[0] for r in con.execute(
    "SELECT table_name FROM information_schema.tables WHERE table_schema='main'").fetchall()]
out["tables"] = {}
for t in tables:
    try:
        n = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        # 每表存储块体积（page_type 过滤行数据块）
        sz = con.execute(f'SELECT SUM(block_size) FROM pragma_storage_info(\'"{t}"\')').fetchone()[0] or 0
        idx = [dict(zip(["index_name", "is_unique", "expressions"], r)) for r in con.execute(
            f'SELECT index_name, is_unique, expressions FROM duckdb_indexes() WHERE table_name = \'{t}\'').fetchall()]
        out["tables"][t] = {"rows": n, "bytes": sz, "mb": round(sz / 1e6, 1),
                            "bytes_per_row": round(sz / n, 1) if n else None, "indexes": idx}
    except Exception as e:
        out["tables"][t] = {"error": str(e)}

# --- 重点表画像 ---
def q(sql):
    try:
        return [dict(r) for r in con.execute(sql).fetchall()]
    except Exception as e:
        return [{"error": str(e)}]

out["silver_prices_1d"] = q(
    "SELECT MIN(trade_date) AS min_d, MAX(trade_date) AS max_d, COUNT(DISTINCT asset_id) AS assets FROM silver_prices_1d")
out["gold_factor_values_by_version"] = q(
    "SELECT feature_set_version, COUNT(*) AS rows, COUNT(DISTINCT factor_name) AS factors, "
    "MIN(trade_date) AS min_d, MAX(trade_date) AS max_d FROM gold_factor_values GROUP BY 1 ORDER BY 2 DESC")
out["gold_fills_by_run_top10"] = q(
    "SELECT run_id, COUNT(*) AS fills, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d "
    "FROM gold_fills GROUP BY 1 ORDER BY 2 DESC LIMIT 10")
out["silver_valuation_daily"] = q(
    "SELECT COUNT(*) AS rows, COUNT(DISTINCT asset_id) AS assets, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d FROM silver_valuation_daily")

# --- 统计信息是否新鲜（近因 ANALYZE 的代理: 表行数 vs meta 估计偏差不可得，记录 checkpoint 配置） ---
out["settings"] = {"CQUANT_CHECKPOINT_INTERVAL_SEC": os.environ.get("CQUANT_CHECKPOINT_INTERVAL_SEC", "<default 600>")}

con.close()
dest = f"db_health_{datetime.datetime.now():%Y%m%d_%H%M}.json"
json.dump(out, open(dest, "w"), indent=2, default=str)
print(f"written: {dest}")
```

**读取顺序建议**：`files`（WAL 是否残留）→ `database_size`（文件 vs 已用块，估算回收空间）→ `tables` 按 bytes 排序（确认 3.93GiB 的大头归属，校准 §3.1 的 bytes/row 假设）→ `gold_factor_values_by_version`（各版本物化规模，决定 §2.3 因子分区化优先级）。

---

## 附录：关键断言—证据索引

| 断言 | 证据 |
|---|---|
| 生产库 3.93GiB、有活跃写者 | `ls -lh data/catalog.duckdb`；lsof PID 20325 SIZE/OFF=4,213,977,088 |
| WAL 损坏×4 历史 | data/ 下 4 个 `catalog.duckdb.wal.corrupt-*`（09-19/09-20/09-22/10-02）；自愈逻辑 catalog.py:48-94, 203-225 |
| 备份空窗近两月 | data/backups/ 仅 `catalog-20261007.duckdb.gz`（1.1G）；保留策略 catalog_backup.py:57-96 |
| bronze 只存元数据、parquet 落地 | bronze.sql:1-21；bronze_writer.py:39-92 |
| 行情写入是逐行 executemany | ingest.py:263-289 → catalog.upsert → duckdb_backend.py:30-40（docstring「stage table」与实现不符） |
| 因子物化写路径同构 | materialize.py:329-362 |
| _load_prices 全窗 IN 拉取 | run.py:1297-1311；universe.py:139-187 |
| 引擎 pivot 宽矩阵 | engine.py:411-438 |
| tradability 逐日 O(D×N) 扫描 | engine.py:1496-1509（filter+group_by per day）；基线 backtest_det.json engine_loop.tradability_s |
| FillSimulator 列式全量数组 | fill_simulator.py:304-309；oracle :311-332 |
| Frequency 枚举已含 M1/M5、连接器仅 D1 | core/enums.py:53-61；tdx_connector.py:53-54 |
| 参与率/T+1/涨跌停语义位置 | costs.py:133-155；fill_simulator.py:347, 554-584；engine.py:1523-1560；R0-G1 冻结语义 CHANGE.md 2026-12-02 |
| 性能基线数字 | configs/benchmarks/baseline/*.json；CLAUDE.md 变更记录 2026-10-06 性能批 |
| Rust 内核未落地 | rust/crates/cquant-event-engine/src/lib.rs（62 行） |
| 量级推算过程 | §2.3 / §3.1 表内联公式（行数 = 股数×bar数×交易日；扫描 = 基线 ns/行·日 × 行数 × 日数；内存 = 行数×70-80B；体积 = 行数×25-45B） |
