# S2 侦察报告 — 自定义指标与外部数据全景（indicator / 外部指标 / 因子面）

> 日期：2026-12-07 · Scout 只读侦察 · main HEAD `ec2ed79`
> 服务对象：S2「自定义指标与外部数据批」（用户需求：除 vol/macd/kdj 外，支持外部指标数据/用户自挖因子，eg 指南针活跃市值）

---

## TL;DR

外部指标的**市场级路线已全线贯通**（CSV/custom_http/builtin 12 指标导入 → PIT loader → DSL regime 消费，spike 已真实拉通验证）；**个股级路线断在「进表之后」**——设计文档（2026-09-16 spec §3.4.1）明确了个股级方案「导入后自动注册 identity factor」，但该桥未实现：`silver_external_indicators` 里的 per-stock 数据对因子面（`gold_factor_values`）、策略（`_load_features`/`sort_factor`）、打分器、ML 特征、`/factors/available`、FactorSelector UI **全部不可见**。S2 的核心工程量 = 补这座桥（约一个 `ValuationFactor` 式桥接因子 + 物化管线加载外部指标），其余是可见性/审计收尾。

---

## 1. 现有资产地图

### 1.1 indicator 模块（纯技术指标计算库）

| 文件 | 职责 |
|---|---|
| `python/cquant/indicator/__init__.py` | 30+ 指标按类注册：ohlcv/moving_average/trend/oscillator/volatility/volume |
| `python/cquant/indicator/registry.py:89` | `get_indicator`/`compute(df, specs)` — DataFrame in → 列 out，**无状态、不落库、无 PIT 概念**（PIT 由输入数据保证） |
| `python/cquant/indicator/conditions.py:1-24` | 信号条件 mini-DSL：`"rsi(14) > 70 AND close > sma(20)"`、crosses_above/below、`for 5 bars`/`within 10 bars` 时序修饰 |
| 消费方 | `backtest_vector/strategies/indicator_signal.py`（技术指标信号策略） |

**indicator 与 factorlab 的边界**（现状事实，非文档声明）：
- `indicator` = 无状态数学函数库（OHLCV → Series），给信号条件 DSL 和 indicator_signal 策略用；输出不持久化。
- `factorlab` = 因子体系：`Factor` 类（`factorlab/factor.py`，带 `lookback_days`/`tags`）+ registry + `FactorMaterializer` 物化管线 → `gold_factor_values` 长表（feature_set_version + factor_name）。
- **关键分野：能进 `gold_factor_values` 的才能被策略/打分/ML 消费。** indicator 库输出与 factorlab 是两条路。

### 1.2 外部指标数据链路（市场级已全线建成）

**存储层**（DDL `sql/duckdb/silver.sql:146`）：
- `silver_external_indicators(source, indicator_key, asset_id, trade_date, value, available_date)` — PK 含 source，支持修订（同 key 多行按 updated_at arg_max 去重）
- `silver_external_indicator_catalog` — source_type(csv/custom_http/builtin)/frequency/available_date_rule(A|B)/backfill_start/enabled + 运行时 last_status/stale
- `silver_external_indicator_refresh_log`

**导入层**：
- CSV：`datahub/pipelines/external_indicator_importer.py:132`（`ExternalIndicatorImporter`）— 列映射（trade_date/value/**asset_id 可选**）、`normalize_asset_id`（:50，sh600000/600000/600000.SH/SSE:600000 四形式归一）、`__MARKET__` 哨兵默认（:246）、非交易日 warning（:301）、rule A/B 的 available_date（:313）、upsert 幂等 + catalog write-through（:186）
- builtin 12 指标：`datahub/pipelines/indicator_sources/builtin_registry.py:27`（两融/北向/估值/利率/汇率，akshare 首选 tushare 备选）
- custom_http：`indicator_sources/http_adapter.py` + `http_config.py`（ExtractionSpec：records_path + field_map）+ `http_guard.py`（`${ENV_VAR}` 渲染、密钥脱敏）

**API 层**（`api_server/routes/datasets.py:979-1588`，11 个端点）：catalog CRUD、CSV preview/import、custom_http test/create、builtin enable（带回填）、refresh、runs。

**PIT 读取层**（`datahub/external_loader.py`）：`load_external_series`（:82，available_date <= as_of 硬约束）+ `load_external_series_revisions`（:63，供缓存复刻）。

**运行时消费**（唯一消费方 = regime）：
- `strategy_dsl/market_context.py:67` `MarketSeriesContext` — 外部指标 → `__MARKET__` 伪 panel，LRU 缓存 + 本地 PIT 视图复刻（过滤 → arg_max，顺序与 SQL 一致 :105）
- `strategy_dsl/schema.py:232` `RegimeDef` — 三模式 threshold/switch/continuous，`indicators: dict[alias, indicator_key]`
- `backtest_vector/run.py:1525` `_regime_sm_for_strategy` — 每回测/fold 新建实例（短生命周期契约）
- 预检：`api_server/routes/indicator_coverage.py:27` `check_regime_indicator_coverage`（回测创建时 warnings，spike 已验证语义非空）

**Web UI**：`web/src/pages/ExternalIndicatorsPage.tsx` + `external-indicators/{CatalogTab,BuiltinTab,CustomTab}.tsx` + `ExternalIndicatorsImport.tsx`（导入向导，:34-48 **已支持 asset 列映射**）。

### 1.3 因子/特征面（策略消费侧的「唯一特征入口」）

`gold_factor_values` 是所有截面消费的唯一特征面，四个消费方全部只认它：

| 消费方 | 位置 | 机制 |
|---|---|---|
| 回测 `_load_features` | `backtest_vector/run.py:1445` | `scoring_run_id` → `gold_cross_section_scores`；否则 `feature_set_version` → `gold_factor_values` pivot 宽表 |
| StaticTopN sort_factor | `run.py:365-401` | 要求 sort_factor ∈ day_features.columns，否则零信号 |
| 截面打分 | `factorlab/cross_section_scorer.py:91-111` | `_load_factors` 只查 gold_factor_values（feature_set_version + factor_name IN） |
| ML 特征 | `ml_lab/datasets.py:72-98` | `from_catalog` 同样只查 gold_factor_values |

因子名单可见性：`api_server/routes/factors.py:1286` `/factors/available` = `BUILTIN_FACTORS ∪ gold_factor_values distinct ∪ meta_custom_factors`（:335 `_factor_catalog_state`，60s TTL 缓存）→ 前端 `FactorSelector.tsx` 只拉这一端点。**外部指标（silver_external_indicators）不在名单的任何一个来源里。**

物化管线：`factorlab/materialize.py:71` `run` — prices fingerprint 缓存 key → `_load_prices/_load_valuation/_load_corporate_actions/_load_fundamentals`（:231-327）→ `ctx.extra` → `FeaturePipeline`（DAG）→ unpivot 写 gold_factor_values（:329）。
- **builtin 因子消费 ctx.extra 的既有模板**：`factorlab/factors/_fundamental.py` `ValuationFactor`（`_column` 一根列名即成因子，value.py 的 PETTM/PB/DividendYield 全是它的子类）——**这就是 identity factor 该长成的样子**。
- 自定义因子：`meta_custom_factors`（name/expression）→ `custom_factor_loader.py` → `ExpressionFactor`（`factors/expression_factor.py:104`，受限 eval）— **求值命名空间只有 OHLCV frame 列**（:108-110），ctx.extra 不可达，外部指标列无法引用。

---

## 2. 断链清单（按用户旅程排序）

用户旅程：拿到指南针活跃市值 CSV（个股级或市场级汇总）→ 导入 → 在策略中用作排序/过滤/regime → 回测报告可审计。

| # | 断点 | 现状证据 | 影响旅程段 |
|---|---|---|---|
| **B1** | **个股级 identity factor 未实现（主缺口）** | 设计 `docs/superpowers/specs/2026-09-16-research-loop-optimization-design.md:169` 明确「导入后自动注册 identity factor（个股级），自动获得全套因子设施（IC/分层/衰减/DSL 引用 ext.xxx）」；grep `identity`/`ext.` 无任何实现。importer 只写数据行 + catalog 行，不注册 Factor | 导入完成后，per-stock 数据死在表里 |
| **B2** | 因子面四消费方 + 名单端点全部不知道外部指标 | `_load_features`/`CrossSectionScorer._load_factors`/`ml_lab from_catalog`/`/factors/available` 均只碰 gold_factor_values；FactorSelector 只拉 /available | sort_factor='compass_active_cap' → 零信号 |
| **B3** | 物化管线不加载外部指标 | `materialize.py` 只 load prices/valuation/corporate_actions/fundamentals 四类 | B1 的前置 |
| **B4** | 回测审计段无供数 | 设计防线 4（spec :180「回测报告审计段列出外部指标及对齐规则」）；前端 `DecisionSummaryCard.tsx:114-117` 有 external_source 锚点位但**硬编码 external_na**，后端 run 元数据无对应字段 | 报告可复现性 |
| **B5** | ExpressionFactor 命名空间窄 | `expression_factor.py:108` 只有 frame（OHLCV）列；valuation/fundamentals/external 都不在自定义表达式里可引用 | 用户自挖因子无法组合外部指标（如 active_cap/close） |
| **B6** | 频率/对齐语义薄 | available_date_rule 仅 A/B（交易日）；catalog.frequency 只用于 stale 判断（`indicator_catalog.py:126`）。指南针类数据可能周频/不定期/延时更长 | 导入向导表达能力 |
| **B7** | 覆盖预检只在 regime 路径 | `indicator_coverage.py` 只检查 regime.indicators；截面引用（B1 打通后）无预检 | 早失败体验 |

已贯通、无需再投入的：市场级 → regime 全链（spike 附录二端到端验证）；CSV/custom_http/builtin 导入；PIT 硬约束与修订语义；导入向导 UI（含 asset 列）。

---

## 3. 「指南针活跃市值」端到端模拟

### 场景 A：市场级汇总（如全市场活跃市值总量）→ regime 择时 — **今天就能跑**

1. 指南针导出 CSV（日期 + 总值）→ ExternalIndicatorsImport 向导：映射 trade_date/value，**不映射 asset 列** → `__MARKET__` 行，rule B（次日可查，保守）。
2. DSL 策略：`regime: {mode: switch, indicators: {active_cap: compass_active_cap}, states: [{risk_on: {enter_when: "pct_change(active_cap, 1) >= 0.02", position_scale: 1.0}}, ...]}`（spec :200 原案例）。
3. 回测创建 → `check_regime_indicator_coverage` 预检 warnings（覆盖空洞时告警「首个可见日 X 晚于区间起点」）→ `RegimeStateMachine` 每 reevaluate 用 `MarketSeriesContext` PIT 求值；数据缺失走 hold-state 兜底。
4. 依据：spike 附录二用 nbp_usd_pln 真实 API 走通同构全流程（test → save → refresh → 可见 → regime 引用 warnings 语义验证）。

### 场景 B：个股级活跃市值 → sort_factor / 打分 / 过滤 — **断在 B1-B3**

1. CSV 含股票代码列 → 导入向导映射 asset_id（UI 已支持，`ExternalIndicatorsImport.tsx:34-48`）→ `normalize_asset_id` 归一 → **成功进表**（schema 天然支持截面数据）。
2. 用户设 StaticTopN `sort_factor='compass_active_cap'` → `_load_features` 查 gold_factor_values → 空 → 回测零信号（S1-T5 已把零信号显式化，用户会看到明确报错而非静默）。
3. 缺的桥（S2-T1 实现）：
   - `materialize.py` 加 `_load_external_indicators(spec)`：从 silver_external_indicators 读 **asset_id != '__MARKET__'** 且 `available_date <= spec.end_date`（PIT）的行 → `ctx.extra['external']`；
   - 新 `ExternalIndicatorFactor`（仿 `ValuationFactor`：`_column = f"ext_{indicator_key}"`，从 ctx.extra['external'] 按 (asset_id, trade_date) left join 取列）；
   - 注册：importer `_write_through_catalog` 后注册进物化 registry（或 `custom_factor_loader` 同层扫描 catalog 中 asset 级 key 自动装配）。
4. 桥通后自动获得（零额外代码）：/factors/available 可见（gold_factor_values 有行即 materialized）→ FactorSelector 可选 → sort_factor 直接可用 → CrossSectionScorer 打分/中性化 → IC/RankIC/分层/衰减全套评估 → ML 特征 → DSL score/filter 表达式按 factor_name 引用。
5. **实现时必须处理的三个坑**：
   - **缓存失效**：现有 fingerprint 只算 silver_prices_1d 内容（`materialize.py:74-88`）——外部指标数据更新/补录后缓存不会失效，会把旧值当命中。fingerprint 必须纳入所引用外部指标 key 的内容摘要。
   - **PIT 口径**：物化按 `available_date <= end_date` 截断（与 valuation 的 trade_date 精确匹配不同，外部指标有真实披露延迟）；join 按 trade_date 对齐 value、按 available_date 门控可见性。
   - **命名空间**：factor_name 直接用 indicator_key（如 `compass_active_cap`）即可进现有 DSL 校验白名单（`_dsl_validation_context` 自动收录 gold_factor_values distinct）；`ext.` 前缀方案（spec :169/193）需要改 dsl_evaluator 列白名单，成本高收益低，建议放弃前缀、直接用裸名。

### 场景 C：个股级做过滤条件/中性化变量 — 依赖 B 桥通

multi_factor 的 missing_factor_strategy/fill_null 枚举与 scorer 已统一（A3）；中性化目前只支持 market_cap/industry（`cross_section_scorer.py:292`）——外部指标作中性化变量是后续小扩展，非 S2 必须。

---

## 4. 竞品参考（UX 模式对标）

| 平台 | 自定义指标 UX | 对 cQuant 的启示 |
|---|---|---|
| 同花顺 iFinD / Wind EDB | 服务端序列管理：数据浏览器 + 公式编辑器（基于已有指标派生新序列），Excel 插件双向 | 对应 cQuant 的 catalog + custom_http + meta_custom_factors DSL 三件套；cQuant 已有等价物 |
| 通达信/同花顺 PC 端 | 公式管理器：技术指标公式（本地计算，K 线图叠加） | 对应 indicator.conditions 信号 DSL；但竞品无 PIT/持久化概念 |
| 聚宽/米筐 | 自定义 factor 类（写 Python，平台托管计算） | 对应 ExpressionFactor；cQuant 的受限 eval 是安全收敛版 |
| quant-handbook M3/M4（方法论） | 预处理四步法（去极值/标准化/缺失填充/WLS 中性化）；IC/RankIC/ICIR/分层单调性/Alpha 衰减/假因子排查 | CrossSectionScorer 已对齐四步法（winsorize:120/zscore:148/fill_null 四枚举:43/残差中性化:159）；M4 评估套件（factorlab/evaluation.py）已有——**identity factor 落地后外部指标自动继承全套，不需要为外部指标单独建评估** |

差异化定位：竞品普遍没有 PIT available_date 硬约束 + 回测审计段——这是 cQuant 对个人研究者的核心卖点，S2-T3（审计段供数）是把卖点从设计变成现实的一步。

---

## 5. 任务卡要点建议

### S2-T1 个股级外部指标 identity factor 桥（核心，先做）

- **owned_files**：
  - `python/cquant/factorlab/materialize.py`（+`_load_external_indicators` → ctx.extra['external']；fingerprint 纳入外部指标内容摘要）
  - `python/cquant/factorlab/factors/_external.py`（新，`ExternalIndicatorFactor`，仿 ValuationFactor 消费 ctx.extra）
  - `python/cquant/factorlab/custom_factor_loader.py` 或新 `external_factor_loader.py`（catalog 中 asset 级 key → 自动装配 ExpressionFactor 式实例进 registry）
  - `python/cquant/datahub/pipelines/external_indicator_importer.py`（import 报告中标注「个股级 key：N 个 asset，已可物化」提示）
- **验收断言**：
  1. 导入含 asset 列 CSV（≥3 只股票 × ≥10 交易日）→ 物化 → `gold_factor_values` 出现该 factor_name 的行，值与导入值逐行相等
  2. `/factors/available` 返回该因子且 status=materialized
  3. StaticTopN sort_factor=该因子 → 回测非零信号，持仓与按值 TopN 一致
  4. PIT：available_date > end_date 的行不进物化结果（造一行未来行验证被截断）
  5. 缓存：外部指标表 UPSERT 修改值 → 重跑物化 fingerprint 变化 → 不命中缓存
  6. `__MARKET__` 行不进特征面（市场级仍走 regime）

### S2-T2 可见性与评估打通（UI 收口）

- **owned_files**：`api_server/routes/factors.py`（/available 对 external 来源因子加 source='external' + 来源/导入时间标注）、`web/src/components/strategies/FactorSelector.tsx`（外部指标分组徽标）、`web/src/pages/ExternalIndicatorsPage.tsx`（CatalogTab 加「用于策略」跳转引导）
- **验收**：FactorSelector 可选外部指标并显示来源徽标；因子评估（IC/分层/衰减）对 external 因子出图；ExternalIndicatorsPage 从导入到策略选择的引导链完整

### S2-T3 回测审计段供数（防线 4 兑现）

- **owned_files**：`python/cquant/backtest_vector/run.py`（run 元数据落盘 regime.indicators + 截面引用的外部 key → source/rule/imported_at）、`api_server/routes/backtests.py`（detail 端点回传）、`web/src/components/backtests/DecisionSummaryCard.tsx`（external_na 换真数据）
- **验收**：含外部指标的回测，决策卡显示「active_cap：T+1 对齐，来源 compass/manual，导入于 X」；不含则显示 —；无外部指标引用时锚点位退化

### S2-T4（可选，中优先级）ExpressionFactor 扩列

- 物化 frame join valuation/external 列进表达式命名空间，让自定义 DSL 因子能写 `compass_active_cap / close` 类组合表达式
- **owned_files**：`factorlab/pipeline.py`（frame enrichment）、`factors/expression_factor.py`（ns 扩展）、`api_server/routes/factors.py`（validate 端点同步可用列）
- 设计原文即「后做」，S2 内有余力再做

### 明确不做

- 市场级指标进因子体系（设计 D1-A 已裁决走 regime，勿开倒车）
- `ext.` 前缀 DSL 命名空间（裸 factor_name 进白名单已够用，改 evaluator 列校验成本不成比例）
- 市场宽度外部源（spike 已裁决由 silver 层派生）

---

## 附：本次侦察覆盖的文件清单

python：indicator/{__init__,registry,conditions}.py、datahub/external_loader.py、datahub/pipelines/{external_indicator_importer,indicator_catalog}.py、datahub/pipelines/indicator_sources/builtin_registry.py、api_server/routes/{datasets,factors,indicator_coverage}.py、backtest_vector/run.py（_load_features/_regime_sm_for_strategy/_dsl_validation_context）、factorlab/{materialize,pipeline,cross_section_scorer,custom_factor_loader}.py、factorlab/factors/{expression_factor,value}.py、strategy_dsl/{schema,market_context}.py、ml_lab/datasets.py
web：pages/ExternalIndicators{Page,Import}.tsx、pages/external-indicators/、components/strategies/FactorSelector.tsx、components/backtests/DecisionSummaryCard.tsx
docs：research/ext-ind-spike-result.md、superpowers/specs/2026-09-16-research-loop-optimization-design.md（§3.4）、research/2026-11-09-landscape-and-references.md（M3/M4）
