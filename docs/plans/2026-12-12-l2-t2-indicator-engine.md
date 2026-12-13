# L2-T2：L2 指标引擎 v1（gold_l2_indicators + 首批指标 + S2 桥日聚合）

> 创建：2026-12-12 · 派发：data-engineer（worktree 隔离）
> 依据：`docs/research/2026-12-11-l2-indicator-platform-recon.md` §2（指标目录公式草案）/§3.2（物化层 DDL 草案）/§5.1（L2-T2 行）
> 前置：L2-T1 已合并（`2c70132`，mock fundflow 湖可用）；S2 桥已验证（identity factor 自动注册）
> 模式：合成湖（mock）开发；真实数据复验凭证后补

## 任务项

### 1. `gold_l2_indicators` 表

- 按侦察 §3.2 DDL 草案：`indicator_key / asset_id / ts(TIMESTAMP) / value / available_at(TIMESTAMPTZ, PIT)`，PK `(indicator_key, asset_id, ts)`；市场级用 `__MARKET__` 哨兵（S2 惯例）
- DDL 归位 `sql/duckdb/gold.sql`；表创建走 catalog 惯例（`_ensure_*` 模式或既有初始化通道，与 S2-T3 的 tags 迁移教训一致——防御清单要含新表）

### 2. 首批指标（侦察 §2 公式草案为准）

- **情绪族 S1-S4**（纯派生自 prices 湖，零配额）：涨跌家数 / 涨停开板率 / 成交额集中度 / 量能分位
- **天眼族 M1-M5**（fundflow 湖 vendor 口径）：主力净流入分时 / 大单净额占比 / 资金流向排名与异动 / 主力-价格背离 / 主动买卖比
- **衍生 D1/D3**：侦察目录定义的组合指标
- vendor 口径纪律：指标元数据标 `source='ifind_vendor'`；公式偏离侦察草案须在报告声明理由

### 3. 管道与调度

- 新 `datahub/pipelines/l2_indicators.py`：`run_l2_indicator_refresh(catalog, start, end)`（读湖→算指标→写 gold_l2_indicators，**行数对账断言**：输出行数 vs 输入覆盖面恒等式）
- scheduler job `l2_indicator_refresh`（衔接 fundflow_ingest 之后；失败 G5 显式）
- 日聚合 D4 → `silver_external_indicators(source='l2_derived')` UPSERT → **S2 桥自动注册 identity factor**（`l2_main_net_inflow_1d` 等日频名）

## owned_files

```
python/cquant/datahub/pipelines/l2_indicators.py   # 新
sql/duckdb/gold.sql                                # DDL 归位
python/cquant/scheduler/data_scheduler.py          # job
python/tests/unit/test_l2_indicators.py            # 新（快照黄金值+PIT+对账+桥）
python/tests/unit/test_external_identity_factor.py # 邻域（桥侧扩展断言）
docs/plans/本卡验收勾选
```

## 验收

- [x] 指标值快照测试：合成湖（L2-T1 mock fundflow + prices）上黄金值断言——每指标至少 1 个手工可验算例
  （`test_l2_indicators.py` TestSentimentGolden/TestFundflowGolden/TestD3CompositeGolden：S1 [1,2,2,3]/S2 [1.0,0.5,0.5]/S3 =350000/810000/S4 平均秩 0.75 用例/M1 透传 100→1000/M2 1/3·2.0·0.6/M3 截面 z statistics 独立复算/M4 corr=−1 纯函数用例/M5 3.0+零分母 skip/D1 0.5·1.5·0.3/D3 expanding z 逐 bar 手算；另 L2-T1 mock 湖 e2e 类 TestS2BridgeEndToEnd）
- [x] **S2 桥通路 e2e**：`/factors/available` 出现 `l2_main_net_inflow_1d`（status='external' 或 'l2'——与 S2-T2 徽标语义对齐）；StaticTopN `sort_factor=该因子` 回测非零信号
  （test_factors_available_lists_l2_factor：status='external'+is_external+materialized+source_type='l2_derived'；test_static_top_n_nonzero_signals：Top2 与湖内日终 timeline 排名一致 + long/strength>0；桥侧扩展 test_external_identity_factor.py TestL2DerivedSourceCohabitation 3 项）
- [x] PIT 断言：available_at > 查询时点的行不进消费面（造未来行验证截断）
  （test_future_available_row_truncated：as_of=T1 排除/as_of=T_future 可见；test_available_at_is_batch_time_not_data_ts：整批=刷新时刻非数据 ts；test_backfill_available_at_overwritten：回补后写胜出；桥侧 test_gold_factor_values_match_lake：03-08 行 available_date=03-11>end 被 PIT 排除）
- [x] 行数对账 + G5（对账失败显式报错不吞）
  （test_all_identities_balance：expected==written+skipped_structural+skipped_null 逐指标；test_silent_row_loss_raises：monkeypatch 丢行→L2IndicatorReconciliationError；test_warmup_day_as_window_start_reports_skips / test_orphan_fundflow_rows_counted：结构性 skip 显式计数）
- [x] `__MARKET__` 市场级行不进个股特征面（S2-T1 同款断言）
  （test_market_indicators_use_sentinel / test_stock_indicators_never_market / test_market_daily_key_not_in_factor_plane：l2_ad_ratio_1d 数据在、identity factor 装配排除）
- [x] G1 双门禁 + 全量 0 红（跑前 ps 查并发错峰）
  （ruff check+format 4 文件绿；mypy 2.4.1 管道+调度模块 exit 0；全量 unit 见汇报）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（含 R3-P1）；指标语义以侦察 §2 为准；禁碰生产 catalog；L2-T3 看板不做（下一卡）；api routes 尽量零改动（S2 桥自动注册应已覆盖，若确需扩展先上报）。
