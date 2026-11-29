# S0-T2 侦察报告：配置面接线状态全量盘点（2026-11-10）

> 执行：Scout（Explore agent，48 次工具调用，只读）
> Lead 抽查验证：两项最重指控已独立复核属实——① `grep risk_polic backtests.py` 确认 create_backtest（:442-580 请求解析段）不读策略配置的 risk_policies，非 DSL 回测 spec.risk_policies 恒为 []（run.py:476-480 唯一来源是 spec 或 DSL executor）；② BacktestRunModal.tsx:704 确认 `universe_id: universeId === 'custom' ? 'all' : universeId`，自定义股票池输入被静默丢弃。
> 路径缩写：`routes/` = python/cquant/api_server/routes，`run.py` = python/cquant/backtest_vector/run.py，`web/` = web/src

---

## 1. 接线状态总矩阵

### 1.1 BacktestCreateBody（routes/backtests.py:245-296）

| 字段 | 声明处 | 消费点 | 状态 |
|---|---|---|---|
| strategy_id / dataset_version / start_date / end_date | backtests.py:246-249 | backtests.py:677-681 → run.py `_run_single` | ✅ |
| top_n | :250 | backtests.py:442（哨兵）→ run.py:1280/1321 | 🟡 哨兵陷阱 |
| sort_factor | :251 | backtests.py:443（哨兵）→ run.py | 🟡 哨兵陷阱 |
| feature_set_version | :252 | backtests.py:649-656（空则自动探测） | ✅ |
| strategy_type | :254 | backtests.py:462（哨兵）→ run.py:1262+ | 🟡 哨兵陷阱 |
| model_version | :255 | backtests.py:489 → run.py refit 回调 | ✅ |
| label_name | :256 | backtests.py:490（哨兵） | 🟡 哨兵陷阱 |
| ml_config（train_mode/model_type/model_id_prefix/n_splits/gap_days/model_params） | :258, 232-242 | backtests.py:496-558 → ml_lab/pipeline.py:54-117 | ✅ |
| train_end_date | :260 | backtests.py:591-599（OOS 起点调整） | ✅ |
| walk_forward.n_splits / gap_days | schemas/common.py:33-34 | run.py:583-585（WalkForwardRefit） | ✅ |
| walk_forward.window_type / step_days / purge_window | schemas/common.py:35-37 | 无（WalkForwardRefit 无此参数；ml_lab/walk_forward.py:26 有 purge_window 但 pipeline.py:54 签名不含） | 🔴 **S0-T1 在途** |
| **eval_mode** | :263 | backtests.py:693 写入 spec；run.py 全文仅 :214 声明、:604 写入 fold spec，**无任何读取** | 🔴 死配置 |
| short_n / top_sectors / top_n_per_sector / combo_method / missing_factor_strategy / penalty_per_missing | :265-287 | backtests.py:562-580（全部哨兵判断）→ run.py:1281/1289-1290/1306 | 🟡 哨兵陷阱 |
| sector_map / sub_strategy_configs | :267/271 | backtests.py:563/566 → run.py:1288/1300 | ✅ |
| custom_weights / entry_conditions / exit_conditions / indicator_specs | :274-278 | backtests.py:574-577 → run.py:1310-1321 | 🟡 or-回退（空值无法显式清空） |
| universe_id | :280 | backtests.py:578 `_resolve_request_universe`（:307-340）→ run.py resolve_universe | ✅ |
| benchmark_asset_id | :282 | run.py:354-357（基准 NAV 计算） | ✅ |
| scoring_run_id | :284 | backtests.py:603-646（校验+截断）→ run.py:456 | ✅ |
| factor_weights | :289 | backtests.py:452-459（校验+优先级）→ run.py MultiFactor | ✅ |
| dsl_spec | :292 | backtests.py:467-487（请求时校验）→ run.py DSL 路径 | ✅ |
| breakout_config | :294 | backtests.py:710 → run.py:1328 | ✅ |
| rebalance_frequency | :296 | backtests.py:713 → run.py:498/554 | ✅（但见 1.2） |

### 1.2 策略配置（StrategyBuilder.tsx 写入 config，create_backtest 读取面）

| config key | 写入处(UI) | create_backtest 读取 | 引擎消费 | 状态 |
|---|---|---|---|---|
| top_n / factors / factor_weights / missing_factor_handling / penalty_per_missing | StrategyBuilder.tsx:132-140 | backtests.py:442-457/579-580 | ✅ | ✅ |
| **risk_policies / risk_policy_params**（止损/回撤熔断/global_stop/tiers） | :205-240 | **无**（backtests.py 请求解析段不读；BacktestCreateBody 亦无该字段） | run.py:476-481 仅 DSL executor.build_risk_policies 生效 | 🔴 **非 DSL 策略风控全死** |
| **risk_limits（max_position_pct / max_gross_leverage）** | :201-204 | backtests.py:686 仅摊平进 tags 留痕 | tags 只持久化不参与风控（run.py:1474） | 🔴 死配置（仅留痕） |
| **sizer / sizer_params** | :136/198-199 | 无 | python/cquant 全文无策略级 sizer 消费 | 🔴 死配置 |
| **market_rule（market / adj_type）** | :241 | 无 | 无 | 🔴 死配置 |
| **filters（exclude_st / exclude_suspended / exclude_limit_up_down）** | :166-170 | 无 | 无（factorlab/universe/builder.py:27-29 同名参数属另一管线，未连接） | 🔴 死配置 |
| **max_positions（IndicatorSignal）** | :96/165 | 无 | run.py:1321/1329 用 spec.top_n 顶替 | 🔴 死配置（被 top_n 静默顶替） |
| rebalance_frequency | :131 | backtests.py 不读 config 值（仅 body）；BacktestRunModal.tsx:124 UI 预填弥补 | run.py:498 | 🟡 API 直连用户死 |
| universe_id | :130/57 | backtests.py:326 fallback | ✅ | ✅ |
| short_n / top_sectors / top_n_per_sector / combo_method / sub_strategy_configs / breakout_config / entry/exit/indicator_specs | :142-196 | backtests.py:562-577 | ✅ | ✅ |

### 1.3 ML 路由（routes/ml.py）

| 字段 | 声明处 | 消费点 | 状态 |
|---|---|---|---|
| MLJobBody.trainer | ml.py:47 | ml.py:595-605 **仅支持 xgb/lgbm/xgb_clf**；UI TrainForm.tsx:71-95 下拉来自 modelsCatalog（含 catboost/lstm/transformer/linear 等大量模型） | 🟡 半接线（不支持的 trainer 202 后异步失败） |
| MLJobBody.feature_set_version / target_name / params / model_id | :48-51 | ml.py:611-653（params→trainer fit） | ✅ |
| MLJobBody.walk_forward.n_splits/gap_days | :53 | ml.py:643-644 | ✅ |
| MLJobBody.walk_forward.window_type/step_days/purge_window | schemas/common.py:35-37 | ml.py:638-645 不透传 | 🔴 S0-T1 在途 |
| MLJobBody.train_ratio / valid_ratio | :55-56 | ml.py:649-652（仅非 WF 路径；WF 启用时静默忽略） | 🟡 条件忽略 |
| Predict / BatchPredict / RegisterModel | :23-43 | ml.py:271+/520+/467+ | ✅ |

### 1.4 Web 表单（方向 B）

| UI 字段 | 位置 | 提交去向 | 状态 |
|---|---|---|---|
| BacktestRunModal: customAssets（自定义股票池输入框） | BacktestRunModal.tsx:356-367 | **不提交**——:704 `universe_id: universeId === 'custom' ? 'all' : universeId`，输入被静默丢弃、跑全市场 | 🔴 死 UI |
| BacktestRunModal: evalMode（OOS 评估模式下拉） | :594-600 | :760 发送 body.eval_mode | 🔴（API 收下但引擎死配置） |
| BacktestRunModal: wfTrainRatio / wfValidRatio | :629-642 | **不发送任何字段**；引擎 run.py:584 train_ratio=0.7 硬编码 | 🔴 装饰性伪装成可配置 |
| BacktestRunModal: wfWindowType | :619-624 | :766 发送 | 🔴 S0-T1 在途 |
| BacktestRunModal: 其余（日期/topN/sortFactor/dataset/universe/rebalance/benchmark/ML/scoring） | :695-768 | 对应字段 | ✅ |
| TrainForm: trainer 下拉 | TrainForm.tsx:71-95 | mlApi.submitJob | 🟡（见 1.3） |
| TrainForm: trainRatio/validRatio | :124-135 | :47-48 发送 | 🟡（WF 时忽略） |
| TrainForm: hyperParams | :167-183 | :38-46 → params | ✅ |

### 1.5 其他路由

| 字段 | 声明处 | 消费点 | 状态 |
|---|---|---|---|
| ScoringConfigBody 全部 | routes/scoring.py:59-76 | scoring.py:97-115 → cross_section_scorer.py | ✅ |
| OptimizeRequest 全部（含 constraint_config/views/tau/risk_aversion/cost_rate） | routes/optimize.py:94-112 | optimize.py:156-365 → portfolio_opt | ✅ |
| CovarianceRequest / FrontierRequest 全部 | optimize.py:22-27/123-130 | optimize.py:237+/382+ | ✅ |
| **UniverseCreateBody（name/asset_ids/filter_type/filter_value）** | schemas/common.py:40-45 | routes/datasets.py:204-217 写入 meta_custom_universes 后**无任何读取**：GET /universes（:169-201）只返回 hardcoded predefined；引擎 resolve_universe（backtest_vector/universe.py:46-57）只认 UNIVERSE_PRESETS；回测层对 custom_* 直接 400 | 🔴 孤岛表（能存不能用） |
| AnalysisTriggerBody.embargo_days | backtests.py:1179-1181 | :1205/1224 | ✅ |
| StatisticalTestBody | backtests.py:981-987 | :990+ | ✅ |

## 2. 风险排序清单（死配置按用户误信代价降序）

1. 🔴 **策略风控配置（risk_policies / risk_policy_params / global_stop）**——StrategyBuilder 勾选止损/回撤熔断/分层止盈，非 DSL 策略回测完全无风控，结果系统性虚高。最高危（影响面比 WF 死字段更宽）
2. 🔴 **customAssets**——手输自定义股票池 → 静默跑全市场
3. 🔴 **eval_mode**——选 "valid"/"all" 以为 OOS 评估，实际全区间跑
4. 🔴 **filters（排除 ST/停牌/涨跌停）**——以为过滤了 ST 股，实际未过滤
5. 🔴 **market_rule（market/adj_type）**——复权方式选择无效
6. 🔴 **sizer / sizer_params**——仓位算法选择无效（等权 hardcoded）
7. 🔴 **max_positions**——UI 独立输入框被 top_n 静默顶替
8. 🔴 **wfTrainRatio/wfValidRatio**——引擎硬编码 0.7，带「测试占比」自动计算显示，伪装成可配置
9. 🟡 **MLJobBody.trainer**——UI 目录数十种模型，/ml/jobs 仅 3 种能跑，其余异步失败
10. 🔴 **UniverseCreateBody**——自定义股票池 API 孤岛（与 #2 共同构成自定义池功能整体断裂）
11. 🔴 WF window_type/step_days/purge_window——S0-T1 在途
12. 🟡 **risk_limits**——仅 tags 留痕无风控效果（并入 #1 处置）

## 3. 哨兵值陷阱清单（backtests.py:442-580）

`create_backtest` 用「显式传默认值 == 未覆盖」反推用户意图，**显式传默认值会被策略配置覆盖**：

| 字段 | 陷阱表达式 | 后果 |
|---|---|---|
| top_n | `body.top_n != 10`（:442） | 策略 config top_n=20 时 API 显式传 10 无效 |
| sort_factor | `!= "ret_20d"`（:443） | 同上 |
| strategy_type | `!= "StaticTopN"`（:462） | 无法显式回退 StaticTopN |
| label_name | `!= "ret_5d"`（:490） | 同上 |
| short_n | `!= 10`（:562）；top_sectors / top_n_per_sector `!= 3`（:564-565） | 同上 |
| combo_method | `!= "equal_weight"`（:573） | 同上 |
| missing_factor_strategy | `!= "fill_0"`（:579）；penalty_per_missing `!= 0.5`（:580） | 同上 |
| custom_weights / entry / exit / indicator_specs | `body.X or parsed.get(...)`（:574-577） | **空容器 `{}`/`[]` 无法显式清空**——or 把空值当假值回退 |
| universe_id | `body_universe_id != "all"`（:322） | 语义合理（"all"=不指定）但同属该模式 |

## 4. 处置建议

| 项 | 建议 |
|---|---|
| risk_policies/risk_policy_params/risk_limits | **接线**：create_backtest 读取 parsed 的 risk_policies/risk_policy_params，经 risk.py:522-526 同款映射构造 RiskPolicy 列表传入 spec.risk_policies（run.py:476 已有合并逻辑，只差 API 层读取）；risk_limits 建议废弃或并入 position_limit/leverage_limit |
| customAssets | 二选一：接线（POST /datasets/universes 后传 custom_* 并让引擎读 meta_custom_universes）或删除输入框；现状最危险 |
| eval_mode | 要么实现 train/valid/test 数据裁剪，要么从 Body 与 UI 删除（train_end_date 已覆盖 OOS 主场景） |
| filters / market_rule / sizer | 标注 unsupported 并从 StrategyBuilder 隐藏，或排期接线（优先级：filters > market_rule > sizer） |
| max_positions | 最小修复：create_backtest 读取 max_positions 映射进 top_n，消除双输入框不一致 |
| wfTrainRatio/wfValidRatio | 短期删输入框；中期 WalkForwardConfig 加 train_ratio 透传 run.py:584 |
| MLJobBody.trainer | submit_ml_job 请求时白名单校验（与 :595-605 同步），异步失败变 422 |
| UniverseCreateBody | 要么 resolve_universe 查表 + GET /universes 列出 custom，要么下线该路由 |
| 哨兵值陷阱 | 系统性改造：可覆盖字段改 `X \| None = None`（None=继承策略配置），消除「显式默认值被吞」；至少 API 文档标注 |

**正面确认**：`universe_id`、`factor_weights`、`dsl_spec` 的优先级解析（backtests.py:307-355/452-469）是本项目接线最完整的样板（显式 None 继承 + 请求时校验 + tags 留痕），可作为上述改造的参照语义。
