# CHANGE

> cQuant 批次级变更权威流水账。规范见 [docs/agents/TEAM_DESIGN.md](docs/agents/TEAM_DESIGN.md) §5。
> 根 `CLAUDE.md` 的「变更记录」表保留项目级里程碑视角；本文件记录每个研发批次的完整流水（含验证证据）。

---

## [2027-01-02] ML-2H：ML 管道安全硬化——安全审查 ml 域 7 项 MEDIUM 处置（类型: hardening / ml-engineer）

- **执行**：ml-engineer（worktree agent-ac968703bf875d23c，基线=main `0576c6b`）· 依据任务卡 `docs/plans/2026-12-31-ml2h-hardening.md`（ML-2 合并触发的安全审查；第 #3 项跨域部分归 P1 卡，本卡提供标签注册表接口）
- **#1 标签列特征面排除**：`labels.py` 新增**标签注册表**（`LABEL_COLS`/`is_label_column`/`label_horizon_of`/`strip_label_columns`/`register_label`/`require_label_horizon`；**P1 消费 seam 最终属性名 = `KNOWN_LABEL_HORIZONS`**——活字典 dict[str,int]（与内部注册表同对象，register_label 动态生效），P1（main `59d9b7c`）经 getattr 探测命中后零改动自动生效，`tb_label`（无 `*_{N}d` 后缀）唯此可解）；命名碰撞豁免论证：`ret_{n}d` 与动量因子同形（20 因子面含 ret_5d），注册表不按该模式吸收。三入口执法：`MLDataset.from_catalog` labels 装配时 `target_name in feature_names` 即 raise；`run_model_selection`/`run_ml_prediction_pipeline`/`run_purged_cv_pipeline` 经 `ensure_no_label_leakage` 断言（目标列 + 任何已注册标签列）；ml2_baseline 的 `factor_names` 过 `strip_label_columns`（标签未入 gold_factor_values → no-op，Lead triage：读数不受影响）
- **#2 run 唯一 model_version**：`run_ml_prediction_pipeline`/`run_purged_cv_pipeline` 复合 id 加 run 唯一段 `_{run_tag}`（显式参数或 uuid 短码）——旧 `{prefix}_wf_{n}folds` 跨 run 重名使 MLModelStrategy 前缀消费混读陈旧预测行；`ml2_importance_{run_tag}` 同款 run-scoped；`evaluate_model_predictions` 改窗口内 delete+insert（见 #4）。旧行成为无人消费的残留（无害）
- **#3 LIKE 通配符**：`evaluation.fetch_predictions`（prefix 匹配改 `SELECT DISTINCT` + 字面 `startswith` + `IN` 枚举——复合 id 必含 `_`，旧 `LIKE '{id}%'` 的 `_` 通配可误匹配任意单字符差异版本；枚举无解析面，前缀含 `%` 时 fail-closed 零匹配→G5 拒绝）；`ml2_baseline.fold_windows_of` 同款。**跨域残留**：`MLModelStrategy`（backtest 域）仍用 LIKE 前缀——run 唯一 id 后实际碰撞面已消除，语义级修复归 backtest/platform 卡（已上报）
- **#4 原子持久化**：`AccuracyTracker._validated_metric_rows` 整批校验有限性先于任何写（扩展原 persist_metrics 语义）；新增 `replace_metrics_window`（校验→删窗内旧行→单批 upsert）；`_persist_panel` 的 daily+panel 两批合并为**一个**原子批次——修掉「daily 批已写、panel 批校验失败」的部分持久化中间态。删/插非同事务（catalog 无事务面），重跑自愈（幂等），窗外行保留
- **#5 post-gap 执法（防泄漏收紧）**：`verify_split_isolation` post 段存在时 `post_gap ≥ horizon` 硬执法（post 侧训练样本特征落入验证样本标签实现窗 = 双侧防泄漏的 post 侧，M5-18）；或 `EmbargoPolicy` 显式声明（不抛错，`post_gap_ok=False` + 政策内容留痕进 isolation 报告）。**真数据实测**：选型层 embargo=8 日历日 → post_gap=5-6 交易日 < tb10 horizon 10 → 基线以 EmbargoPolicy 声明（候选共享同一政策、排序公平性保持、论文级读数=WF 部署层无 post 段）；默认 enforce 对新实验生效
- **#6 per-asset 成熟度校验（防泄漏收紧，选标记分支并论证）**：`labels.label_maturity_dates`（标签源轴的行轴 `shift(-H).over(asset)` 成熟日映射）；`verify_split_isolation` 提供映射时逐折校验 pre 侧（训练样本实际成熟日 < valid_start）+ post 侧（各资产 post 段最早训练日 > 该资产验证样本最晚成熟日），违例默认 raise、`maturity_mode="mark"` 计数留痕。**真数据实证违例存在**（A 股停牌缺口）：选型层 pre 0/73/93/139 行 + post ≈5.3-5.4k 资产（post_gap<horizon 的逐资产体现，与 #5 声明互相印证）；WF 部署层 pre 11-71 行 / 62 万行级、post 0。基线取 mark（任务卡 #6「拒绝/标记」二选一）：读数一致性验收要求冻结数值，违例占比 <0.01% 且全部留痕进 isolation 报告/readings JSON——诚实披露：purged-CV 组合读数与 WF OOS 读数的乐观偏差里含此泄漏面；新实验应修 embargo/purge 后用 raise 模式
- **#7 客户端安全错误**：`run_online_prediction` 持久化失败 RuntimeError 文案去内部 `{exc}`（路径/SQL/连接串不再直达 API 客户端）；`logger.exception` 服务端全回溯 + `raise ... from exc` 保留 `__cause__`；routes 侧 HTTP 映射归 P1 协调
- **防泄漏语义零放宽论证**：#5/#6 均为「原先不检查 → 现在默认拒绝」的单向收紧；pre 侧交易日语义 gap 执法原样保留（新增独立用例钉住）；唯一豁免通道（EmbargoPolicy/mark）均为显式参数 + 报告留痕，无静默路径
- **P1 seam 激活（merge main `c8ddb00` 后实测）**：`KNOWN_LABEL_HORIZONS` 落地即被 P1 的 getattr 探测命中（routes `_resolve_label_horizon` + orchestrator 镜像）——`tb_label` 从「命名约定不可解→422」转为注册命中（=10，进入 gap 校验）。P1 测试 4 处以 tb_label 充当「未知样例」的 fixture 换真未注册名 `custom_alpha_target`（测试意图不变；**P1 域文件最小适配，随报告上呈 Lead/P1 复核**）；合并态下 P1 58 用例 + ML-2H 39 用例同场全绿
- **基线复跑读数一致性**：catalog 副本（生产 `0576c6b` 态快照，2024-01-02..2025-12-31，3025167 价格行/2482441 训练行）在新硬化下全流程复跑——选型 6 候选逐位复现（shallow 0.1108 胜/excess5 0.0344/tb10 0.0849/n_trials=6）、WF OOS RankIC 0.058765（ICIR 0.3343/IC>0 73.07%/t=4.0135/p=7.23e-05，375 评估日 1,952,320 预测行）、衰减 0.06354→0.03807 半衰期 12.23、分层 Q1 -0.0413→Q4 +0.0145/Q5 +0.0049、换手 0.3207/净IC 0.05780、回测 378 日 8538 笔 completed PSR=0.9999997/DSR=1.69e-11、重要性 gain/split top3 全同——与 ML-2 发布读数一致；composite_id/importance model_id 因 #2 变更（验收预期内，数值面不变）。isolation 留痕（mark 口径）：选型层 post_gap=5-6（post_gap_ok=False×3 折 + EmbargoPolicy 声明文本）、成熟度违例 pre 0/73/93/139 + post 5347/5381/5425/0（worst 2024-07-22/2025-02-21/2025-08-26）
- **门禁**：ruff（ml_lab+新测试）All checks passed（import 序 I001 3 处自动修复；ml_lab 存在先于本卡的 ruff format 漂移，未越域重排）；mypy **全目录** `python/cquant/ml_lab` Success 0 issues（21 文件；G6 验收第 1 轮退回 4 类错误后修复：`_post_gap_check` 未用参数删除、标量比较 `pl.lit` 字面量化（去 operator 违例+双 ignore）、worst `!r` 格式化、`MATURITY_MODE` 标注 Literal——零撒网 ignore；**教训：per-file 管道跑法曾把 mypy exit code 吞在 tail 里假绿，全目录直跑为准**）；新增 39 用例（test_ml2h_hardening.py，26 项先红后绿锚定 + P1 seam 契约）+ 既有测试适配 2 处（test_ml2_selection_and_gap post-gap 新语义）+ P1 域 fixture 4 处（seam 激活）；ML 面 125 用例 + 合并态 P1/ML-2H 97 用例回归绿；全量 3588 用例 exit 0（coverage 69.23%）
- **留痕（V1 教训复发）**：worktree 内裸跑 `python -m cquant.ml_lab.ml2_baseline` 会经 editable 安装**静默解析到主仓库旧代码**（pytest 因 pyproject pythonpath 不受影响；读数首跑因此跑成旧码——isolation 旧 schema 暴露）。修正：`PYTHONPATH=<worktree>/python` + 模块路径哨兵断言后重跑；误跑的旧格式行（ml2_wf_4folds/ml2_importance_final）成为 run 唯一化后无人消费的残留（无害）。后续长跑脚本一律带路径断言
- **关联**：任务卡 `docs/plans/2026-12-31-ml2h-hardening.md` · ML-2 `3174a12`（本卡处置其安全审查）· P1 horizon fail-closed 接线卡（#3 跨域，消费 `labels.require_label_horizon`）· 建议后续：ML-3 用 enforce+合规 embargo 重跑选型；MLModelStrategy LIKE→枚举归 backtest 卡

---

## [2027-01-02] C2H：fill 拒单留痕的门控与通道分离（类型: 加固 / C2 安全审查 MEDIUM 处置）

- **执行**：backtest-engineer（worktree agent-a1965bb88ade68134，基线 main `e9e343f`）· 依据任务卡 `docs/plans/2027-01-02-c2h-trace-gating.md`
- **根因（C2 安全审查 MEDIUM）**：C2 接线把 `spec.extra['catalog']` 直连拒单 flush 后，WF refit 折（train/test 评估 run）与敏感性 grid 变体等**内部 run**（永不落 gold_backtest_runs）复用 extra.catalog，向 meta_alert_history 灌未落盘 run 的 `risk_breach`+`critical` 行——污染运维告警通道与 alert_status LLM 工具（幽灵 run 不可回查）
- **门控（opt-in，`engine.py`）**：新增 `PERSIST_FILL_TRACE_EXTRA_KEY='persist_fill_trace'`——fill simulator 装配处 catalog 仅在标志为真时传入；内存聚合（`rejection_summary` → `result.fill_rejection_summary`）不受门控影响（可见性不丢）。runner 侧只对「将持久化的 run」注入标志：`_run_single` / `run_engine` 两路径 `extra={catalog, persist_fill_trace: True}`；WF 父 spec 只带 catalog（折内 run 零写库）。api 侧敏感性 base_spec（routes 两处）本就无标志——零改动即闭流
- **结构性不变量（内部 run 诞生处摘标志，不依赖调用方自觉）**：`WalkForwardRefit._run_fold` 折 spec 构建 + `GridSearchSensitivity.run()` 入口（覆盖 `_SuiteSensitivity` 子类自建 spec 路径）均摘除标志——即使调用方 base_spec 带标志，内部 run 也不写告警表
- **父聚合（闭合 C2 风险②「WF 折内不汇总」）**：`engine.py::merge_fill_rejection_summaries`（events 按因求和精确；assets 折间求和上界，口径注释显式）；`FoldResult` 新增 `fill_rejection_summary`（折内 train+test 合并）→ `_run_walk_forward` 聚合各折盖父 run tags（`_stamp_rejection_summary_tags`，与单 run `_stamp_fill_rejections` 共用）；折的持久化 run 行保留自身 tags（折级可见性不回退）。敏感性侧 `SensitivityResult` 新增 `fill_rejection_summary` 并入 `summary()`——经既有 routes 序列化流入工件 JSON（api 零改动）
- **通道分离（`fill_simulator.py`）**：拒单行 `rule_type='fill_rejection'`（不再冒用 risk_breach）、`rule_id='fill_{policy}'`、severity 对齐——REJECTED→warning（不再冒用 critical）、非 REJECTED（如 CLIPPED）→info；`risk_breach` 通道归还真风控。`alert_checker.RULE_TYPES` 注册 `fill_rejection`（无 checker、只读通道，UI 分桶/alert_status 过滤锚点）
- **测试（`test_fill_trace_gating.py` 新增，先红后绿）**：修前 6 FAILED（catalog 单独出现即写库 / 内部 run 写库 / 幽灵 run 行+父无聚合 / risk_breach+critical 冒用 / RULE_TYPES 未注册）；修后 7 passed（含 `test_persist_flag_opens_channel` 持久化通道不回退断言）。全部经真实装配（Catalog+Engine/BacktestRunner/WalkForwardRefit/GridSearchSensitivity+真实 FillSimulator；一字涨停合成行情触发真实拒单）。C2 既有两文件适配新通道语义（rule_id=fill_*、severity warning/info、RULE_TYPES 集合）后绿
- **api 协调接口约定（platform 侧，本卡未跨域改）**：①`meta_alert_history.rule_type='fill_rejection'` 行为回测遥测，建议告警 UI 单独分桶（不进运维 critical 面板）；②`alert_status` LLM 工具可按 `rule_type='fill_rejection'` 过滤/单列；③`POST /alerts/rules` 现会接受创建 fill_rejection 规则（在 RULE_TYPES 内）但无 checker 永不触发——建议 routes 加只读通道 403/400 守卫 + UI 创建下拉排除；④生产库存量 C2 期 `risk_breach`+critical 拒单行如需重分类，一次性迁移归 platform（本卡未碰生产 catalog）
- **门禁**：三文件 34 passed；WF/敏感性邻域（professional/wf_production_path/walk_forward_backtest/validation_suite/dead_config_honesty/engine_warmup/analysis_pipeline/job_cooperative_cancel/external_indicator_audit）9 文件绿；parity+fill 等价 69 passed 1 skipped 6 xfailed（撮合语义零改动——`_emit_risk_alert` 调用点与时机逐字未动）；ruff 改动文件 All checks passed；mypy 6 源文件 0 issues；**全量 unit（e9e343f 基线 + 本卡，ps 错峰与 ML-2H 共机）exit 0 / 0 FAILED，coverage 68.81%**；merge main `c8ddb00`（P1 routes，零文件交集）后三文件 + test_l2_routes 复跑绿
- **关联**：C2（本卡为其安全审查处置）· 任务卡 `docs/plans/2027-01-02-c2h-trace-gating.md`

---

## [2026-12-31] P1：label horizon 全链 fail-closed 接线（类型: fix / platform-engineer · ML-2 安全审查 #3 跨域部分）

- **执行**：platform-engineer（worktree agent-ae2fd7949a9df418d，基线=main `0576c6b`）· 依据任务卡 `docs/plans/2026-12-31-p1-horizon-wiring.md`
- **根因收口**：`label_horizon_trading_days` 防泄漏守卫（消费链 `run_ml_prediction_pipeline` → `selection.verify_split_isolation` 逐折执法）此前 opt-in（None=跳过验证，CWE-636 fail-open）且三个生产入口从不传——守卫空转。本卡把「标签成熟期已知」变成 API 边界强制项
- **三态 fail-closed 边界（routes/ml.py `submit_ml_job` + routes/backtests.py one-click ML 训练块，均在 INSERT/重活之前 422）**：①未知 horizon（标签不可解且未显式声明）拒；②显式 `label_horizon_trading_days` 过（0/负数拒；低于已知值=低报拒）；③注册表/命名约定命中过。新 schema 字段：`MLJobBody.label_horizon_trading_days` / `MLTrainConfig.label_horizon_trading_days`
- **horizon 解析 seam（与 ML-2H 衔接）**：优先消费 `cquant.ml_lab.labels.KNOWN_LABEL_HORIZONS`（ML-2H 标签注册表，本卡开工时未落 main）——落地后零改动自动生效；未落地期以 labels.py 构造器的 `*_{N}d` 命名约定（ret_5d→5、xsec_excess_rank_5d→5）做确定性回退。orchestrator 侧同契约镜像（pipeline 包不反向依赖 api_server；注册表落地后两处收敛到 ml_lab 单一实现，归 Lead 协调）
- **gap 日历换算（market_calendar 既有件）**：WF `gap_days` 是日历日，守卫在交易日轴要求 pre_gap ≥ H——边界校验 `gap_days ≥ H 交易日步长的最坏日历跨度`（内置 CN 日历 2005-2035 全区间最大值：H=5→17 天，2020 春节+疫情极值 2020-01-17→02-03；H=10→25）。保守端 fail-closed：过边界即保证逐折精确校验必过（纵深防御外层，精确执法仍在管道内）。**行为变化**：默认 `gap_days=5` + `ret_5d`（H=5）的 WF 训练提交从此 422（旧态实为泄漏许可——5 日历日 ≈3 交易日隔离 < 5），报错文案给出所需值；UI/默认配置跟进归 web 侧
- **深层接线（G3 真实装配路径）**：`_run_ml_job` WF 分支与 `pipeline/orchestrator._stage_ml` 显式透传 `label_horizon_trading_days`（orchestrator 同时钉住 `target_col="ret_5d"` 显式化）；orchestrator stage error 带当前配置值（G5）；默认 `PipelineConfig(gap_days=5)` 五阶段管道在 ML 阶段显式报错带原因（fail-closed，配置默认值是否上调归 Lead 裁决——pipeline/config.py 不在本卡 owned_files）
- **错误映射（ML-2H #8 routes 侧）**：`/ml/predict` 500 detail 去内部 `{exc}` 透传（完整堆栈进 logger.exception，detail 通用文案）；`/ml/predict/batch` per-date 失败响应体同理 genericize（详情进日志）；`FileNotFoundError`→404 / `ValueError`→422（自有用户向文案）保持
- **str(exc) 路由面审计（本卡修复 2 处，其余清单随报告上呈 Lead）**：5xx/502/SSE 直传内部异常文本（advisor×2、knowledge、live×4、demo、datasets bootstrap/index-import 等）列为后续批次；4xx 中自有校验文案的 str(e)（dates/factors/optimize/backtests 校验分支）判可留
- **验证**：新增 `test_p1_label_horizon_wiring.py` 58 用例全绿（三态边界路由级 + 守卫接线 gap=17 过/gap=5 拒配对 + one-click kwarg 捕获 + orchestrator 防御分支 + 内置日历钉值 H=1→11/5→17/10→25/20→39 + 注入日历精确构造 10/11 + 双实现契约参数化对齐）；相邻存量（trainer 白名单/pipeline/dead_config/strategy_optimizer/toml_config）56 用例回归绿；ruff 4 文件 All checks passed；mypy 3 源文件 0 issues；全量 unit 见变更报告
- **关联**：任务卡 `docs/plans/2026-12-31-p1-horizon-wiring.md` · ML-2H `docs/plans/2026-12-31-ml2h-hardening.md`（#8 错误映射 ml 侧 + 注册表交付）· ML-2 `3174a12`（安全审查来源）

---

## [2026-12-29] C2：fill 拒单可见性——引擎 catalog 接线 + 拒单聚合去重留痕 + run tags 汇总（类型: fix / G5 诚实性违例 / 冻结区留痕通道）

- **执行**：backtest-engineer（worktree agent-a5fffb0e232d7821b，基线 main `73d2416`）· 依据任务卡 `docs/plans/2026-12-29-c2-fill-rejection-visibility.md`（ML-1 真数据根因上抛，Lead 裁决=修）
- **根因（ML-1 实测）**：universe 不对齐时模型 top20 里 155/157 不可交易，fill 层全拒且拒因不可见——`VectorBacktestEngine` 构造 `AShareFillSimulator` 不传 catalog → `_emit_risk_alert` 无 DB 句柄静默 return → `meta_alert_history` 无记录 → 零成交 completed 无痕（「零信号显式化」S1-T5 在 fill 层的对偶缺口）
- **留痕通道（`fill_simulator.py`，撮合语义零改动——`_emit_risk_alert` 调用点与时机逐字未动，只改记录侧）**：①拒单改内存聚合 `(policy_name, reason, asset_id) → {decision, count, first/last_date}`，`simulate()` 尾部一次性 flush——62 日 × 20 资产 × 每日拒单从逐日逐行刷屏收敛为 ≤ 20·k 聚合行（旧行为随机 uuid 使 `INSERT OR IGNORE` 恒不触发，实为逐事件 INSERT）②alert_id 改为 `(run_id|policy|reason|asset)` 确定性哈希前缀 `fr_`，OR IGNORE 成为真去重（幂等重 flush / 跨 run 可按 run 分组）③message 携带次数+日期跨度+run_id；表缺失时 CREATE IF NOT EXISTS（与 api_server.alert_checker 同 DDL——既有通道既有 schema，非新表）④G5：旧 `except Exception: pass` 吞错改 `logger.error(exc_info=True)`；flush 失败不影响 run（拒单是遥测非成交）⑤新增 `rejection_summary` 属性 → `{events: {category: n}, assets: {category: 去重资产数}}`（category 稳定 slug：untradable/t_plus_1/price_validity；精确拒因在 alert message）；构造器加 `run_id` 可选参数
- **接线（`engine.py` 装配处）**：`AShareFillSimulator(cost_model, max_volume_pct, catalog=spec.extra.get("catalog"), run_id=run_id)`——run.py 侧 `extra={"catalog": ...}` 自 S 系列即存在，纯消费点接通；`BacktestResult` 新增 `fill_rejection_summary` 字段。另修 `run_engine`（自定义策略路径）漏传 `extra` 的同型缺口
- **tags 汇总（`run.py::_stamp_fill_rejections`，仿 W1H 盖章模式）**：`fill_rejections: {category: 事件数}` + `fill_rejection_assets: {category: 去重资产数}`（后者即 ML-1 诊断口径「top20 里 155 只不可交易」）；无拒单不盖戳（干净 run 零噪音）；`_run_single` 与 `run_engine` 两持久化路径均在 `_persist_fills` 后盖章
- **测试（`test_fill_rejection_visibility.py`，先红后绿）**：修前 4/4 FAILED（核心用例在 `meta_alert_history` 查询处即 CatalogException——表从未被建过，正是「无痕」现场取证）；修后 4/4 passed。核心用例经真实装配（Catalog+BacktestRunner+StaticTopN top_n=6，首资产构造每日一字涨停 +10% 整 → rules 层 YIZI_LIMIT 买侧全拒 20 日）断言：run completed + 涨停资产零成交 + alert 表留痕（含资产与 run 追溯）+ 同 run 同资产同因恰 1 行（去重）+ tags 双键汇总；干净 run 用例断言零噪音（无戳、无行）；模拟器单元用例覆盖多日聚合/跨类目/无 catalog no-op
- **已知边界（本卡不扩）**：①Rust fill 内核路径（`CQUANT_RUST_FILL=1`）与 Rust 引擎（`CQUANT_RUST_ENGINE=1`）内核为纯函数无 Python 回调，拒单不经过 `_emit_risk_alert`——两 flag 默认 OFF，生产默认路径（Python oracle）已全覆盖；内核侧拒单可见性需桥接口变更，属撮合内核域另行立卡②WF 折内 run 的拒单 alert 会落表（catalog 经 `extra` 透传进折），但折级摘要不汇总到 WF 父 run tags（折结果仅提取 metrics，无 per-fold run 行）③前端拒单展示归后续 UX 批（任务卡明示）
- **全量首跑红 → 根因二次发现（.env 注入链引擎翻转的 app-import 变体，上抛 Lead）**：全量 unit 首跑本卡核心用例红（单独/小组跑恒绿）。二分定位至 `test_backtest_artifacts_smoke.py`（唯一必要条件=其 fixture 链），逐步 import 探针铁证：**`import cquant.api_server.app` → `ensure_env_loaded()`（app.py:70）经 dotenv 调用点发现解析到主检出根的未跟踪 `.env`（本机含 `CQUANT_RUST_ENGINE=1`/`CQUANT_RUST_FILL=1`）→ 任何 import 过 app 的测试文件把整个 pytest 进程翻转成 Rust 引擎+Rust 撮合内核路径**（两 gate 均逐次读 env，进程内持续生效）——A2/R3-P2H「.env 注入链引擎翻转温床」的又一变体，此前无人察觉因无测试断言 Python fill 层专属行为。处置（本卡内）：C2 两个装配用例 `_pin_python_fill_path`（monkeypatch.delenv 双标志，钉死 Python oracle 路径，外层预置双标志下验证仍绿）；**系统性修复（如 tests/conftest.py 进程级钉死或 ensure_env_loaded 测试态隔离）不属本卡冻结区，建议 Lead 另行立卡**
- **门禁**：`pytest python/tests/unit/test_fill_rejection_visibility.py -q` 4 passed（修前 4 FAILED 先红取证）；W1H fills 邻域（fills_persistence/schema_migration/upsert_batch_equivalence/artifacts_smoke）30 passed；fill 等价+Rust fill parity（test_fill_equivalence/test_rust_fill_parity）50 passed 1 skipped；parity 套件 23 passed 6 xfailed；ruff（CI 口径改动文件）All checks passed；mypy fill_simulator/engine/run 0 issues；**本地 perf-gate**（改动文件全在 perf-gate path 清单，静机错峰跑）：fill_simulator 5000×500 wall 23.29s（峰值 384.5MB，与基线同量级无回归）、backtest 1000×250 维度门禁 wall 4.163s vs 基线 4.561s（**-8.7% PASS**）、引擎循环门禁 wall 3.437s vs 基线 6.004s（**-42.8% PASS**）；既有 `test_alert_enhancement.py::TestFillSimulatorRiskAlert` 四用例同步迁移到「聚合→flush」新语义（原断言锚定逐事件立即写行为——C2 有意变更，属同域测试适配；顺手 ruff --fix 清该文件存量 13 项机械违规）；**全量 unit 终跑（钉路径修复后，ps 错峰独跑）exit 0 / 0 FAILED（~3755 用例）**；污染定位中间证据：失败前缀复现（a–c1 42 文件 + 本文件）红 → `_pin_python_fill_path` 后同前缀复跑绿 + 外层预置双标志下本文件 4 passed
- **关联**：任务卡 `docs/plans/2026-12-29-c2-fill-rejection-visibility.md` · ML-1（根因发现，`docs/plans/2026-12-23-ml1-loop-wiring.md`）· ML-2（universe 对齐硬约束——拒单可见性的上游对偶修复）· W1H（tags 盖章模式先例，`_stamp_run_tags` 邻域）· S1-T5（零信号显式化——本卡为其 fill 层对偶）

---

## [2026-12-29] ML-2：截面排序模型——universe 对齐硬约束 + 双层训练结构 + 20 因子基线正式读数（类型: feat / ml-engineer 第二卡）

- **执行**：ml-engineer（worktree agent-a6f0ca726f915352c，基线=main `5163ecf`）· 依据任务卡 `docs/plans/2026-12-26-ml2-cross-sectional-ranking.md`
- **universe 对齐硬约束（最高优先，Lead 裁决②落地）**：`MLDataset.from_catalog` 装载 SQL 内联 `datahub.universe.INDEX_EXCLUSION_SQL`（与回测 `resolve_universe` 同一常量零漂移），板块指数 880xxx/881xxx 不再进训练面（实测 6673 资产中 1116 只为 SSE:880xxx 指数）；新增 `asset_ids` 显式股票池交集 + `labels` 集中式标签装配参数；过滤后为空显式报错带被剔除计数（G5）。`run_online_prediction` 预测面同源过滤（预测不再落在不可交易指数上）。生产入口 routes/ml.py / orchestrator.py 以 kwargs 调用自动获得过滤（跨域效果=设计意图，随卡上报）
- **G5 修复（Lead 裁决①）**：`run_online_prediction` 持久化失败从吞 warning 改为 error 留痕 + RuntimeError 上抛（gold_predictions 未写入即显式失败，不再返回「成功 top 列表」）
- **双层训练结构**：选型层 `ml_lab/selection.py::run_model_selection`（PurgedKFold，候选=模型×超参×标签，折均 OOS Rank IC 选胜者，**不写 gold_predictions**，n_trials 诚实计数供 DSR）+ 部署层 `run_ml_prediction_pipeline`（WF 再训练，胜出配置产出唯一部署 OOS 面）。purged-CV 读数仅作选型参考（非末折训练集含验证窗后数据，K-fold 固有乐观），论文级读数一律 WF OOS
- **防泄漏红线显式化**：`selection.verify_split_isolation` 在**已实现交易日轴**上逐折验证「训练-验证边界间隔 ≥ 标签成熟期」（精确计数，节假日天然计入；优于日历换算近似）；选型 purge=15 日历日/embargo=8（覆盖 tb10 标签 10 交易日成熟期）、部署 WF gap=15；WF 型切分 require_pre=True（无时序前置训练段即拒绝）。**修一个自审发现的泄漏面**：frame 挂多套标签列时省缺特征推断会把非目标标签（前向-looking）吸进特征——选型/部署入口均加 `feature_names` 显式圈定
- **标签对比实验（集中定义处切换）**：`labels.py` 新增 `cross_sectional_excess_return_labels`（原始超额，ML-1 rank 的去 rank 变换版）+ `triple_barrier_labels_fast`（polars 向量化，与循环参考实现逐行 parity 有测试钉；顺带修循环版 group_by tuple 键 → asset_id 变 list 列的存量 bug）。三标签进选型层同台对比（读数见下）
- **评估落库（gold_prediction_accuracy 接线裁决=接线）**：`ml_lab/evaluation.py::evaluate_model_predictions`——IC/ICIR/IC>0%/Newey-West t 检验/衰减/半衰期/分层/换手/净IC 全套面板 + 逐日 ic/rank_ic/hit_rate 与 panel_* 汇总行落 gold_prediction_accuracy（`AccuracyTracker.persist_metrics` 批量 upsert，非有限值显式拒绝）；prefix 匹配支持 WF 组合 id 拼接评估
- **20 因子基线真数据读数（catalog 副本 2024-01~2025-12，484 交易日，5552 可交易资产，选型 6 候选×4 折 → WF 4 折部署，隔离度逐折验证 pre_gap=10-11 交易日 ≥ tb10 标签 10 交易日）**：
  - 选型层（purged-CV，仅选型参考）：rank5 三配置 mean OOS RankIC 0.099-0.111，excess5=0.034，tb10=0.085——**标签对比结论：截面超额 rank 显著优于原始超额与 triple-barrier**（rank 变换驯服尾部，回归目标稳健）；胜者 lgbm_shallow（0.1108）
  - 部署层 WF OOS（论文级读数，2024-06-05..2025-12-24，375 评估日，195 万预测行）：**mean RankIC=0.0588**（ICIR 0.334，IC>0 73.1%，Newey-West t=4.01 p=7.2e-05），Pearson IC=0.069；purged-CV 组合读数 0.111 ≈ WF 的 1.9×——K-fold 乐观被双层结构实证隔离
  - 衰减 lag1→10 = 0.0635→0.0381（半衰期 12.2 日）；分层 Q1→Q4 单调（-0.0413→+0.0145）但 **Q5 回落到 +0.0049**（顶部过度外推，top 分位拥挤——top_n 调参归 ML-3）；换手 0.32/日，净 IC 0.0578（30bps 成本几乎无损）
  - WF 部署回测（MLModelStrategy 生产装配，top-20 long-only，全成本）：378 日 8538 笔 completed；总收益 21.3%，年化 13.8%，vol 33.1%，**Sharpe 0.56**，MDD -45.1%；**PSR=1.0**（SR>0 高置信）/**DSR≈0**（E[maxSR|6 trials]≈1.30 > 0.56——6 次试验的 multiple-testing 门槛未过，诚实读数：正向但不显著胜出选型搜索）
  - 重要性双口径：gain top = ret_5d/turnover_rate_20d/downside_vol_20d；split top = downside_vol_20d/ret_1d/turnover_rate_20d（反转+低波+流动性主导）；meta_feature_importance 落 40 行（gain=ml2_importance_final，split=::split 后缀）
  - 可复现性实证：尾部重跑（同预测面+同 seed）回测位级一致（378 日/8538 笔/PSR-DSR 全同）；读数 JSON 落 worktree data/ml2_artifacts/ml2_readings.json
- **过程发现（上报 Lead）**：①`FactorEvaluator._ic_per_date` group_by tuple 键 → ic_series 的 trade_date 列实为 List(date)（跨域 factorlab，本卡在评估侧规范化，根治归 factor 卡）；②catalog 副本上进程异常退出 → 未 checkpoint 的 WAL 被自愈机制隔离 → 尾部写入丢失（本卡重跑恢复；长跑脚本应 finally-checkpoint，ml2_baseline 已内置）
- **门禁**：ruff（ml_lab+新测试）All checks passed；mypy ml_lab Success 0 issues；新增 26 用例（test_ml2_universe_alignment/selection_and_gap/evaluation）+ 既有 ML 面 54 用例回归绿；全量 unit 见变更报告
- **关联**：任务卡 `docs/plans/2026-12-26-ml2-cross-sectional-ranking.md` · ML-1 `e70f6b3`（两处 Lead 裁决随本卡执行）· C2 fill 拒单可见性卡（backtest-engineer，拒因不可见侧）· ML-3 建议见变更报告

---

## [2026-12-29] V1：vol_percentile 生产向量化——L2 真数据就绪度（类型: perf / data-engineer 域）

- **执行**：data-engineer（worktree agent-a724f72314fd48a10，基线 main `e4b2669`→merge `307a8e6`）· 依据任务卡 `docs/plans/2026-12-29-v1-volpercentile-vectorize.md`（L2-T2 风险① 上抛的收口卡）
- **变更**（1 改 + 1 测试扩充）：`python/cquant/datahub/pipelines/l2_indicators.py::_compute_vol_percentile` 由 (日,时刻) 长表自 join 改 (交易日×时刻) 宽矩阵 pivot + K=window 次 shift 元素级比较——旧路径 join 中间物 O(分钟数×历史日数) 二次膨胀且物化后才过滤窗口（500 日≈30M 行/峰值 RSS ~5GB，外推 1000 日≈20GB>16GB 本机，多年级回补 OOM）；新路径 O(天数×时刻×window) 全程元素级、无跨块浮点规约（R3-P2D chunk 教训免疫面）。**指标语义零改动**（平均秩 (#less+0.5·#eq)/n、NaN/缺格/skip 桶全保形）
- **位级等价闸门**（任务卡核心验收）：旧实现逐字保留为测试参照 `_vol_percentile_join_reference`；新实现 vs 参照在 20 随机帧×window{1,3,5,8}（tie/NaN 传播/缺格）+ 120 日×240 bar 大帧 + 全 tie/NaN 尾部 + window=0 端点，输出与 skip 双向 `.equals()` 全绿；既有黄金值（[0.0,0.0,0.75,0.5] 平均秩 / 三日同构全 0.5）原样通过。等价三锚：同一 Polars `<`/`==` 内核（NaN==NaN→true）、null 单元格 ⟺ 湖内缺格（`_amt` group_by sum 恒非 null 不变量）、宽矩阵行序 = 旧 day_rank
- **实测**：曲线（window=5）旧 0.021s@10日→1.90s@250日→8.76s@500日（二次），新 0.35~0.47s 平坦（峰值 RSS 215MB vs 旧 4.97GB）；**生产形状 3000 资产×250 日×240 bar = 180M px 行全程 11.09s**（S4 计算本体 <0.5s，余为 180M 行 group_by 线性扫描），行数对账 59,760+240=60,000 分钟恒等式成立——「从不可行→分钟级内」达标
- **门禁**：`pytest python/tests/unit/test_l2_indicators.py` 44 passed（含 5 个新等价用例）+ `test_l2_routes.py` 16 passed；ruff（2 文件 All checks passed + format 已应用）；mypy `l2_indicators.py` 0 issues；全量 unit `pytest python/tests/unit -q` **2913 passed / 0 failed（exit 0），coverage 68.56%**（ps 错峰后独跑；CI 由 Lead 合并后触发核）
- **留痕**：conda editable 安装指向主仓库——`python /tmp/*.py` 直接 `import cquant` 会静默解析到旧实现（bench 首轮数据作废，已用 worktree 路径注入+断言纠正；pytest 不受影响，有行号证据）
- **关联**：任务卡 `docs/plans/2026-12-29-v1-volpercentile-vectorize.md` · L2-T2 `docs/plans/2026-12-12-l2-t2-indicator-engine.md`（风险①）· R3-P2D（chunk/浮点规约教训参照）

---

## [2026-12-29] W1H：fills_persisted 语义补全——空早退盖章 + fills_count + 前端四态（类型: fix / 冻结区输出通道 + 前端映射）

- **执行**：backtest-engineer（worktree agent-af98358c768e79def，基线 main `5163ecf`）· 依据任务卡 `docs/plans/2026-12-23-w1h-fills-tag-semantics.md`（W1 合并安全审查 MEDIUM 处置）
- **后端（`backtest_vector/run.py::_persist_fills`，仅输出通道零引擎语义）**：①空早退（`fills.is_empty(): return`）不再静默——早退前盖 `fills_persisted=True` + `fills_count=0`，真零成交 run 的 tag 缺席不再被误读为「旧 run/写失败未知」；盖章包 try/except 路由 `_mark_fills_persist_failure`（G5，与非空路径同构）②非空路径成功戳顺带 `fills_count=frame.height`（落盘行数），让读侧区分「真零成交」与「写成功读回零」异常态。Rust 引擎（`CQUANT_RUST_ENGINE=1`）在 `VectorBacktestEngine._run_impl` 内分发，所有引擎变体共用本输出通道，零 parity 扩散
- **前端（`BacktestFillsTab.tsx` 三态→四态）**：`false` → 原因指引（不变）；`true && fills_count===0` → 「该 run 无成交」（零成交亦结果）；`true && 读回空 && fills_count>0 或缺` → 新增异常态 `empty_readback_anomaly`（「成交明细已落盘但读取为空——检查数据湖/权限」；旧 W1 run 无 count 也落此态，宁警勿瞒）；tag 全缺席（pre-S1-T8 旧 run）→ 通用空态。i18n zh/en 双语新增一键
- **测试**：后端 `test_fills_persistence.py` 新增 `test_zero_fills_run_stamps_success_with_count_zero`——经真实装配（`BacktestRunner.run`，StaticTopN + initial_cash=1 → 整手取整 qty=0 → 零成交成功 run；DSL 路不可行因空 risk_policies 回填 fixed_stop_loss，其现金整手公式在极小现金下清空权重触发零信号错误）断言 `fills_persisted=True`+`fills_count=0`；正常路径用例加 `fills_count==fills.height` 断言。前端 6 用例四态全覆盖（含旧 run 兼容异常态与 fills_count=12 读回零异常态）
- **门禁**：`pytest python/tests/unit/test_fills_persistence.py -q` 8 passed；fills 邻域+冒烟（schema_migration/upsert_batch_equivalence/artifacts_smoke）22 passed；parity 套件 28 项 exit 0；全量 unit（CI 同口径含 cov≥50）2912 collected / lastfailed 空 / exit 0（cov 68.55%）；ruff（CI 口径 `python/cquant`）All checks passed；mypy run.py 0 issues；web `tsc --noEmit` 零错 + vitest 全量 45 文件/272 用例全绿
- **关联**：任务卡 `docs/plans/2026-12-23-w1h-fills-tag-semantics.md` · W1（三态透出先例，B2 成功戳）· S1-T8（fills schema 迁移先例）· 后继 C2（fill 拒单可见性，同域顺排）

---

## [2026-12-26] ML-1：ml_lab 体检 + 基线模型全链闭环接线（类型: feat / 基础设施 / ml-engineer 域激活首卡）

- **执行**：ml-engineer（worktree agent-af1cd908f752fba48，基线 main `a4a84e9`→merge `5a947ad`）· 依据任务卡 `docs/plans/2026-12-23-ml1-loop-wiring.md`
- **体检结论**：ml_lab/bt_analyzer 双域 ruff+mypy 零违规（Q2-3 棘轮执法区无新增欠账）；G3 断层=ML 全链此前无生产装配冒烟（既有 test_ml_model_strategy 为注入式单测）——本卡补齐。发现清单：①`_run_ml_job` walk_forward 分支 `artifact=None`，MLflow 不落 metrics/工件（跨域 routes/ml.py，ML-2 立卡）；②`run_online_prediction` 持久化失败仅 warning 吞掉（G5 灰区，留 Lead 裁决）；③`run_ml_prediction_pipeline` 逐折共用 model_id → 模型文件互相覆盖（ML-1 新管道改折级唯一 id，生产 WF 管道待 ML-2 收）；④PurgedKFold 防泄漏语义完好（双侧 purge+embargo）但不在任何生产路径（ML-2 裁决双层结构）；⑤`accuracy.py` gold_prediction_accuracy 持久化件疑似无消费方（ML-2 查）
- **集中式标签（`ml_lab/labels.py`）**：`cross_sectional_excess_rank_labels` = 未来 N 日收益 − 当日截面均值 → 截面升序百分位排名中心化 [-0.5,+0.5]（最优=+0.5 侧，均值=1/(2n)）；`DEFAULT_LABEL_HORIZON_DAYS=5` + `DEFAULT_LABEL_NAME` 单点定义，换标签只改一处
- **PurgedKFold 基线管道（`ml_lab/pipeline.py::run_purged_cv_pipeline`）**：逐折 LGBM 训练 → ExperimentTracker 逐折 params/metrics/模型工件落 MLflow（`experiments.py` 加 `tracking_uri` 显式参数，None=原行为）→ OOS 预测以折级唯一 model_version 写 gold_predictions → `BaselineRunResult` 返回逐折摘要（`is_chronological` 标记唯末折无未来信息）。防泄漏：purge_window=10 日历日 ≈7 交易日 > 5 日标签成熟期 + embargo 5 日；PurgedKFold/WF 既有切分语义零改动
- **预测持久化批量路径（`ml_lab/base.py::persist_predictions`）**：tuple 列表 → polars DataFrame 直传（R3-P0 批量 upsert，backend 侧 dedup keep=last 复刻逐行 last-wins，写行等价有既有闸门）——ML-1 真数据实测 legacy 逐行 executemany 在 4GB catalog 上写 2.7 万行预测 >10 分钟，批量路径秒级（真数据全链从不可行变可行）
- **G3 全链冒烟（`python/tests/unit/test_ml_loop_wiring.py` 11 用例）**：合成动量市场（8 资产×320 日，DGP 给特征真实预测力）→ 12 特征+集中标签 → PurgedKFold 训练 → MLflow file store 工件断言 → BacktestRunner 生产装配（strategy_type=MLModelStrategy 分支，run.py:1828）非零信号非零成交 → FactorEvaluator RankIC/衰减/分层 → SharpeMetrics PSR/DSR + AnalysisRunner 完整报告落 gold_bt_analysis_runs；回测与 IC 只用末折（时序无泄漏）
- **真数据初读（catalog 副本 /tmp，universe 对齐 top-500，2025 全年 16 因子，PurgedKFold 4 折）**：末折（时序无泄漏）OOS RankIC=0.0193（ICIR 0.21，正率 60.3%，58 日）；分层收益 Q1→Q5 = -0.0083→+0.0107（顶部单调）；IC 衰减 0.010→0.003（5 lag）；回测 completed 62 日 1101 笔成交；PSR=1.0/DSR=0.0（62 日短窗 + n_trials=8 下 cdf 饱和于边界，仅证明管道可算，正式读数属 ML-2）；MLflow file store 4 折工件全落盘。**过程中的根因发现（本卡最有价值产出）**：特征面与回测可交易域不对齐——silver/gold 含 880xxx 板块指数（有因子值有成交额），不对齐时模型 top20 里 155/157 不可交易，fill 层全拒且拒因不可见（引擎构造 AShareFillSimulator 不传 catalog，meta_alert_history 无记录，G5 违例，归 backtest-engineer）；特征装载 universe 同源过滤归 ML-2 硬约束
- **门禁**：`pytest python/tests/unit/test_ml_loop_wiring.py -q` 11 passed；ruff（ml_lab+新测试）All checks passed；mypy ml_lab 0 issues；全量 unit `pytest python/tests/unit -q --no-cov`（对提交态 a857ff8）**2907 用例 0 失败 exit 0**（2896 既有 + 本卡 11）；**Lead 复测**：11 用例+适配套件+双门禁复跑绿（冲突解序 ML-1 置顶）
- **关联**：任务卡 `docs/plans/2026-12-23-ml1-loop-wiring.md` · 后继骨架 `docs/plans/2026-12-26-ml2-cross-sectional-ranking.md`（方向 2）+ `docs/plans/2026-12-26-ml3-regime-ml.md`（方向 3）· S0-T1（G3 冒烟模式先例）

---

## [2026-12-26] C1：正确性悬案收案——signal_details 跨引擎置换 = S64 误读（已修）；snapshot run-to-run 漂移 = 不可复现，位级可复现入 R0 为不变式（类型: 调查 / R3-P0 诚实声明①②收口）

- **执行**：backtest-engineer（worktree agent-a818887546f3b884b，基线 main `ea1810b`；429[1308] 中断数日后续跑收口）· 依据任务卡 `docs/plans/2026-12-23-c1-correctness-investigations.md`
- **悬案一（signal_details python↔rust「同值集分布在不同资产」）根因闭环**：①平凡解释先排除——固定环境（hash=0 × polars 池 12 × 独立进程）今日代码双引擎 8 表 digest 全等（MF/DSL × 500×250/5000×500/60×40）；②era 复现（`git archive b3633bf` + 子模块 `7a9686e` era wheel 隔离 venv + **MF 20 资产 × top_n=50** 负强度暴露面——R4 闸门矩阵当时「fixtures 全用等权正强度」的缺口）：signal_details/positions/fills 全分歧；③**分歧分解**：键集/行序/score/rank/action/factor_json 全等、资产零置换（`days_with_action_displacement`=0），差异仅在 prev_weight/new_weight 数值列且比值恰为 S64 特征（python 正强度 1/n 重归一 0.1 vs rust 发出集 1/n 剔负 0.05）——R3-P0 的「置换」是对权重数值列分歧的误读，非 detail 捕获时点差（两引擎 detail 共用 `_generate_day_signals` + read-after-clear）非 tie 序分歧；④根因即 R0 S64（R4 @`0b6cc42` 已修），今日同口径双引擎与 era-python oracle 三方逐位一致，本卡无需新修
- **悬案二（snapshot 表 run-to-run 浮点漂移）实证边界**：双跑矩阵 11 格全稳定（跨进程/hash 随机/polars 池 12↔4/同进程双跑 × {MF, DSL} × 三规模 × 双引擎 × {今日, era} 代码）——R3-P2D chunk/ulp 机制在回测落盘面不触发、dict/set 迭代序不入累加路径；R3-P0 时代观察最佳解释 = era 引擎翻转（`.env` 注入链，R3-P2H 实证）× S64 叠加，两因子已闭合（R4 + A2 @`24560f2` env_bootstrap 收敛）。**R0 裁决（决议⑥/S65 新增）**：落盘表 run-to-run 位级可复现为规范、漂移即 bug——「快照浮点序不保证」类语义豁免被显式**否决**；非确定面仅限 run 级随机键列
- **变更**（2 新 + 2 改）：①`scripts/c1_cross_engine_probe.py`——判别探针（真实装配 → 临时 catalog → 全键 ORDER BY + float.hex dump + sha256 digest；compare 子命令含「值集 vs 资产归属」分解；era 复现用法在 docstring）②`python/tests/unit/test_c1_persisted_table_parity.py`——双回归钉：跨引擎落盘表位级（S64 暴露面 fixture，负强度暴露由「首持仓日持仓数<资产总数」先决断言自证防空洞）+ 同配置双跑位级；dispatch 非 rust/off 即红（G5）③R0 清刊 S65 + S64 补 C1 实证链 + 决议表⑥（`docs/research/2026-12-02-r0-semantic-inventory.md`）④任务卡结果节
- **验证**：新钉 standalone 2 passed（4.9s）+ **era 内核 venv 下先红后绿自证**（悬案一症状在旧内核复现红、当前内核绿）；双门禁 ruff/mypy 钉版绿（新文件 0 违规）；全量 unit 0 红；探针复跑 digest 与矩阵一致（`3d7a14887a2e785c` 族）；rust 子模块指针用后恢复 `0b6cc42`（era wheel 仅存在于 /tmp 隔离 venv，共享环境未动）
- **关联**：任务卡 `docs/plans/2026-12-23-c1-correctness-investigations.md`（结果节全矩阵）· R4 S64（根因本体）· A2 环境注入收敛（引擎翻转温床）· R3-P0 诚实声明①②（悬案来源）· R3-P2D（chunk/ulp 机制排除参照）· R3-P2H（A/B 免疫漂移设计参照）

---

## [2026-12-23] F1：CrossSectionScorer 放宽 `Catalog | None`（两态契约）+ vectorbt 死 override 清理（类型: 质量 / Q2-3 归因修正候选收口 · 小额归因修正卡）

- **执行**：factor-engineer（worktree agent-aaeffc6dd0cd69b1b，基线 main `ea1810b`）· 依据任务卡 `docs/plans/2026-12-23-f1-scorer-widening.md`
- **放宽（Lead 裁决留痕，Q2-3 遗留项收口）**：`factorlab/cross_section_scorer.py` `__init__` 注解 `Catalog` → `Catalog | None`——语义正当（None=纯截面不触库），类 docstring 写明两态契约（DB 态 score() 全链路 / 纯截面态仅 `_normalize_cross_section`+`_weighted_sum`，即 strategy_dsl/executor.py 复用路径）。新私有守卫 `_require_catalog() -> Catalog`：DB 方法（`_load_factors`/`_load_neutralization_data` 共 4 处 query）在纯截面态显式 RuntimeError（优于 None 的 AttributeError），兼作 mypy union-attr 收窄（`strict_optional` 下 `self.catalog.query` 的必然报错），零新 ignore。`score()` docstring 标注 DB 态前置
- **ignore 删除（归因修正收口，Q2-1/Q2-2 同款先例）**：`strategy_dsl/executor.py` `CrossSectionScorer(catalog)` 行的 `type: ignore[arg-type]` 移除（Q2-3 显式化的注解窄于实际容忍度，本卡放宽后自然消解）；注释块同步改写指向 F1 留痕
- **死 override 清理（`pyproject.toml`）**：mypy `ignore_missing_imports` 覆盖清单删 `vectorbt.*`——删除前自查确认全仓无 `import vectorbt`（仅 `backtest_vector/engine.py` L11/L341 注释 + `__init__.py` L1 docstring 历史残留）。顺查清单其余 20 条目（akshare/tushare/yfinance/qlib/xtquant/trafilatura/pdfplumber/playwright/mlflow/scipy/openpyxl/sklearn/apscheduler/pyarrow/jsonpath_ng/lancedb/fitz/src.*/cquant_py）逐一 grep 确认各至少 1 处真实 import，**无第二条死条目**
- **None 态纯截面测试显式化**：`test_dsl_strategy.py` `TestDSLStrategyExecutor._strategy()` 显式传 `catalog=None`（此前靠形参默认值隐式成立）+ 新增 `test_catalog_none_pure_cross_section` 钉制两态契约（断言 `strat._scorer.catalog is None` + generate_signals 出 3 信号——若误触库即 AttributeError 转红，通过即证纯截面路径）
- **行为影响**：零（放宽仅扩容忍度；DB 态调用方 `api_server/routes/scoring.py:134` 传 Catalog 不变；纯截面态 DB 方法从 AttributeError 变为带契约说明的 RuntimeError，属错误信息改善）
- **门禁**：触碰域子集（test_dsl_strategy + test_cross_section_scorer + test_last_score_detail）53 passed；ruff `python/cquant` All checks passed；mypy 全量 `python/cquant` **393 文件 0 issues**（放宽后零新错误、零新 ignore）；全量 unit `pytest python/tests/unit -q --no-cov -p no:warnings` **exit 0**（2896 collected = Q2-3 批 2895 + 本卡新增 1；lastfailed 空）
- **Lead 复测**：DSL 测试 + ruff/mypy 双门禁复跑绿；冲突解序 F1 置顶
- **关联**：Q2-3（本卡即其「CrossSectionScorer 放宽列为 factorlab 域归因修正候选」+「vectorbt 死 override」两发现）· Q2-2（scorer 注解归位先例）· Q2-1（scoring.py ignore 删除同款先例）

---

## [2026-12-23] W1：fills_persisted 前端消费——回测详情 fills 空表三态原因显示（类型: UX 债收口 / backlog 元老项 #1）

- **执行**：web-engineer（worktree agent-a74dd19cbc46db0d7，基线 main `ea1810b`）· 依据任务卡 `docs/plans/2026-12-23-w1-fills-persisted-ux.md`
- **债的来历**：`tags.fills_persisted` 自 S1-T8 起生产 run 全部落盘，但前端从未消费——fills 空表只显示无解释的通用「暂无成交记录」。此前批次已做 false 态顶部 banner（含 `fills_error` 结构化原因），本卡补齐**空表本身的三态**（团队纪律：空态必须带原因）
- **三态空态（`BacktestFillsTab.tsx`，表格 emptyText 与散点视图共用同一判定）**：①`fills_persisted=false` → 「该 run 未落盘成交明细（fills_persisted=false）」+ 何时发生（回测结束写 gold_fills 阶段失败）+ 恢复指引（重跑可恢复；指标不受影响）——详情仍由既有 banner 承载 `fills_error`；②`fills_persisted=true` 且 fills query 已 settle 确认为空 → 「该 run 无成交。零成交也是有效结果——可检查信号触发条件、标的池范围与涨跌停/流动性约束」（零成交也是信息）；③tag 缺席（S1-T8 前旧 run）→ 兼容显示通用空态。**防闪断言**：「无成交」判定带 `isSuccess` 门槛，loading 期永不误报
- **散点视图一致性**：`view=scatter` 空时原先整屏空白无解释——字面复用 `DataState` 组件（`isEmpty` + 同一三态 emptyText + `isLoading`）包裹 TradeScatter，与团队「空态带原因」模式对齐
- **测试（`BacktestFillsTab.test.tsx` 4 用例全绿）**：false 态断言空表文案含「该 run 未落盘成交明细（fills_persisted=false）」（banner 断言沿用）；true+空 断言「该 run 无成交」出现且通用文案不出现；**旧 run 兼容（tags=null）断言通用空态出现且另两态不出现**；malformed tags（非 dict JSON）回落通用态不炸
- **i18n 双语**：新增 `component.fills.empty_not_persisted` / `component.fills.empty_zero_fills` 两键，zh-CN 与 en-US 同步写入；全量键一致校验 **zh=3035 / en=3035，零单侧缺键**
- **门禁**：`npx tsc --noEmit` 0 错；vitest 全量 **45 文件 270 用例全过**（含本卡 4 例）；`npm run build` 成功（chunk>500kB 警告为既有状况，Monaco 已分离，与本卡无关）；后端零改动（tag 既有）
- **关联**：S1-T8（fills_persisted 落盘 + gold_fills schema 迁移——tag 生产侧源头）· backlog #1（web-engineer 角色定义元老项，本卡收口）

---

## [2026-12-23] Q2-3：注解棘轮非冻结区收官——全部源代码目录进执法区，`feature_importance` 提升进 Trainer ABC（类型: 质量 / Q2-2 偿还层续卡 · 棘轮工程地标）

- **执行**：data-engineer（worktree agent-ae5bcddb5f7b5be02，基线 main `33fc278`）· 依据任务卡 `docs/plans/2026-12-23-q2-3-annotation-final-sweep.md`
- **ratchet 终态（`pyproject.toml`，棘轮工程地标）**：ruff per-file-ignores **删 18 行**（Q2-2 后清单 21 行 → 3 行，**只删未增**）；mypy 执法区 module 列表 **增 18 模块**（4 → 22，**只增未删**）。完成后源代码豁免清单**仅剩两冻结区**（backtest_vector/backtest_event，R0 位级冻结）+ tests——**非冻结区源代码注解债务清零**
- **注解补齐（51 文件 +278/-148）**：ruff ANN **108 → 0**（非冻结区；与 Q2-2 清点精确一致：scheduler 35 / riskguard 17 / ml_lab 11 / ai_advisor 9 / newsflow 7 / knowledge_base 7 / cli 4 / vibe_bridge·strategy_dsl·market_calendar·execution·bt_analyzer 各 3 / pipeline·indicator·core 各 1）；isolated 全量 167 → **59**（= 冻结区 53+6，对账闭合）。注解策略：①`catalog: Any` 失真群归位 `Catalog`（本批 29 处：scheduler 25——data_scheduler 17 + cleanup 5 + catalog_backup 2 + strategy_optimizer 1；ml_lab/predict_service + pipeline/strategy_dsl·market_context + strategy_dsl·executor（`Catalog | None`）各 1；TYPE_CHECKING 惰性）；②动态模块对象 `-> Any` 归位 `ModuleType`（ml_lab 三 trainer 的 `_lightgbm`/`_xgboost` + kb `_openai`）；③异构载荷收窄 `object`（providers `_parse_response` ×2 + kb `_jsonable` + newsflow `parse_vendor_datetime` + bt_analyzer `_to_date` + strategy_optimizer `_json`/`data`）；④精确契约（newsflow 三 connector `client`→`httpx.AsyncClient`、execution `AlgoOrderManager.broker`→`Broker` 基类、ml_lab `_create_trainer`→`Trainer`、cli `_get_broker`→`PaperBroker`/`_print_order`→`Order`、riskguard `breach`/`rearm_ok`→`Callable[[float,float],bool]` + scipy 目标函数 `np.ndarray→float` + factory `default: float/int` + 返回 `RiskPolicy | ForcedExitPolicy` union、bt_analyzer `refit_callback` 镜像 WalkForwardRefit 契约、StatusFetcher Protocol 零成本鸭子面、indicator `fn: Callable[..., pl.Series]`）；⑤诚实 Any+noqa 21 处带理由（pyo3 无 stub 动态边界 5 / 无 stubs SDK 透传 7——`_with_retry` 2 + `_safe` 2 + predict_service 2 + vector_lance 1 / pydantic 构造面 kwargs 3——kb service 2 + embedder 1 / vibe zoo 动态因子 2 / PEP 562 规范签名 1 / 工厂 config 透传 2 / 事件总线载荷 1）
- **Trainer ABC 归因修正（Q2-1 遗留收口）**：`feature_importance` 提升进 `ml_lab/base.py` Trainer ABC（基类默认 raise NotImplementedError + 签名 `(model_artifact, importance_type="gain") -> dict[str, float]` 与 LGBMTrainer 覆写对齐）；**删 api_server/routes/ml.py 两处 `type: ignore[attr-defined]`**（Q2-1 时显式化的可选协议失配，本卡归因修正非遮罩）
- **棘轮翻出的类型级问题（2 处，1 处需跟进）**：①openai_provider `_parse_response` 对 `object` 的 `response.choices` 直属性访问（mypy attr-defined）——改为单次 getattr + 真值判断（行为等价，原来就 getattr 两次）；②strategy_dsl/executor `CrossSectionScorer(catalog)`：catalog=None 是 DSL 测试真实路径（仅用纯截面数学不触库），Q2-2 归位的 `Catalog` 注解窄于实际容忍度——scope 内诚实注解 `Catalog | None` + 1 处带理由 `type: ignore[arg-type]`，**CrossSectionScorer 放宽 `Catalog | None` 列为 factorlab 域下批归因修正候选**（Q2-1 scoring.py 同款先例）。**未翻出运行时真 bug**
- **import 期求值安全（技术红线，双重核查）**：①静态——51 个触碰文件逐一确认 `from __future__ import annotations` 在位（新增 TYPE_CHECKING 导入 12 名全部惰性化）；②行为——新鲜解释器（`python -I` + worktree sys.path 显式钉入）51 模块导入 **51/51 OK**
- **门禁**：ruff `python/cquant` **All checks passed**（新执法区配置态，含 5 处 I001 import 重排自动修复——均无副作用 stdlib 排序）；mypy 全量 **393 文件 0 issues**（执法区 22 模块含 disallow_untyped_defs）；触碰域单测子集 4 批全绿（scheduler 5 文件 68 用例 / ml+calendar 6 文件 87 / riskguard+ai_advisor+dsl 9 文件 122）；全量 unit 见卡内验收记录；冻结区零触碰（git diff 无 backtest_vector/backtest_event 文件）
- **终态债务表与后续建议**：源代码非冻结区 **0**；冻结区 **59**（backtest_vector 53 + backtest_event 6——R0 位级冻结 + 51 确定性闸门，注解补齐须走解冻流程，建议与位级参照重放验证同批）；tests **3655**（ruff/mypy CI 不覆盖 `python/tests`，建议按目录分批 + 新测试强制注解先行）
- **关联**：Q2-1（棘轮立规 + feature_importance 失配显式化——本卡收口）· Q2-2（方法论复用：只删只增/求值安全双核查/诚实 Any/归因修正优先）· R0（冻结区解冻流程）

---

## [2026-12-23] Q2-2：注解债务 ratchet 第二批——datahub + factorlab 双执法区成立，CrossSectionScorer 注解失真归因修正收口（类型: 质量 / Q2-1 偿还层续卡）

- **执行**：data-engineer（worktree agent-a2491e1f1da24ac27，基线 main `452580e`）· 依据任务卡 `docs/plans/2026-12-23-q2-2-annotation-datahub.md`
- **ratchet 推进（Q2-1 机制直接套用，`pyproject.toml`）**：ruff per-file-ignores 删 `python/cquant/datahub/**` 与 `python/cquant/factorlab/**` 两行（**只删未增**）；mypy 执法区 module 列表增 `cquant.datahub.*` + `cquant.factorlab.*`（**只增未删**）；执法区注释与债务余额同步更新。完成后执法区 = api_server / qlib_bridge / **datahub / factorlab**（ruff+mypy 双执法，零 ANN 违规）
- **注解补齐（21 文件 +171/-89，含 scoring.py ignore 删除）**：ruff ANN **62 → 0**（datahub 44 项/14 文件 + factorlab 18 项/6 文件，与 Q2-1 清点 44+18 精确一致——两目录无增量债务）；mypy 口径 **45 个 def** 补齐（datahub 37 + factorlab 8）。注解策略延续 Q2-1：①湖/连接器既有风格延续零重构（L2-T1/T2 适配器的 lazy-import 边界原样保留）；②`catalog: Any` 类失真全部归位 `Catalog`（quality_scorer/universe/adjustment_verifier/realtime_connector/两 loader——`Catalog.query() -> pl.DataFrame` 使 df 链路同步获得真实类型）；③`indicator_catalog` 的 `MAX(trade_date)` 锚定三件套精确注解 `date | None`（universe 锚定教训同域代码，注解即文档）；④诚实 `Any`+`noqa: ANN401` 带理由 13 处（adapters 无 stubs 动态边界 5 + executor `Callable[..., T]` 透传 4 + realtime pandas 行/单元格值 3 + `_get_conn` 后端原始连接 1）；⑤`__exit__` 协议完整签名（TracebackType 三参，替代 `*_: Any`）
- **CrossSectionScorer 归因修正（Q2-1 遗留失真收口）**：`__init__` 注解 `duckdb.DuckDBPyConnection` → `Catalog`（真实用法；factorlab 域修正后）——连带**删除其内部 16 处因失真而生的 `type: ignore`**（query call-arg/arg-type/is_empty operator/pivot return-value 等全链）+ **删除 scoring.py 侧 `type: ignore[arg-type]`**（Q2-1 时显式化的存量错配，本卡归因修正非遮罩）；`import duckdb` 一并清除。保留 1 处带理由 ignore：`pivot(columns=)` polars≥1.0 弃用别名（运行时验证可用 + DeprecationWarning，与 factors.py L1135 同款先例；`on=` 迁移属现代化批次）
- **棘轮翻出的类型级问题（1 处，stub 联合误报非真 bug）**：`quality_scorer.py:300` `Series.std()` 被 polars stub 过宽注解为 `float | timedelta`（Duration 序列情形），`std_ret > 0` 触发 operator 错误——价格收益率序列运行时恒为 float，`isinstance(std_ret, float)` 零行为收窄（不可达的 timedelta 路径从 TypeError 崩溃变为跳过离群检测，严格更稳健）。**未翻出运行时真 bug**（与 Q2-1 correlation 先例对照：本批两目录的动态边界原本就以 try/except 显式转译，注解收窄未暴露新断层）
- **import 期求值安全（技术红线，双重核查）**：①静态——20 个触碰文件逐一 `grep -L` 确认 `from __future__ import annotations` 在位（新增 TYPE_CHECKING 导入 12 名全部惰性化：Catalog×8 + pl/pd/psycopg/DuckDBBackend；9 处新建块 + 2 处并入既有块）；②行为——新鲜解释器（`python -I` + worktree sys.path 显式钉入，避免误验主仓安装包）21 模块导入 **21/21 OK**；③A2 零注入 tripwire（`test_catalog_observation_isolation.py` 4 用例）全过——datahub/factorlab 导入面零环境副作用保持
- **门禁**：ruff `python/cquant` All checks passed；mypy `python/cquant/datahub python/cquant/factorlab` 82 文件 **0 issues**（执法区新配置下含 disallow_untyped_defs）+ 全量 `mypy python/cquant` **393 文件 0 issues**；相关子集两批（12+10 测试文件）exit 0；全量 unit `pytest python/tests/unit -q --no-cov` **exit 0 = 0 failed / 0 errored**（pytest 退出码语义；收集规模同 A2 批 2895——本批零测试文件增删；本机 load≈3.6 wall ≈50min）
- **剩余债务清单（Q2-3 候选，ruff ANN `--isolated` 口径）**：backtest_vector 53（**R0 冻结区，解冻流程另议**）· **scheduler 35（Q2-3 首选）** · riskguard 17 · ml_lab 11（含 `feature_importance` 提升进 Trainer ABC）· ai_advisor 9 · newsflow 7 · knowledge_base 7 · backtest_event 6（冻结区）· cli 4 · vibe_bridge/strategy_dsl/market_calendar/execution/bt_analyzer 各 3 · pipeline/indicator/core 各 1；tests 目录 3655 项 ANN（独立批次）
- **关联**：Q2-1（棘轮立规 + CrossSectionScorer 失真显式化——本卡收口）· A2（零注入 tripwire 复验）· Q2-3（scheduler 35 首选）

---

## [2026-12-22] A2：环境注入面彻底收敛——显式 env bootstrap + app.py 模块级收敛 + JOB_SEMAPHORE 懒化（类型: 架构收敛 / flake 温床根治第二期）

- **执行**：platform-engineer（worktree agent-a852e4c0d23d7c9c8，基线 main `66623bd`）· 依据任务卡 `docs/plans/2026-12-22-a2-env-bootstrap-convergence.md`（A1 续卡——A1 关闭了数据层→api_server 注入向量，本卡做完整解法）
- **终态**：进程内环境变量只在**显式 bootstrap 点**被 dotenv 注入一次；任何模块导入（数据层/测试/工具脚本）零环境副作用；A1 否决点（deps.py:62 模块级 JOB_SEMAPHORE 读取切断 G4 接线）以「懒构建 + 两态钉制」解法闭合
- **改造**（5 文件 +265/-54，另新 2 文件）：
  - **新 `python/cquant/core/env_bootstrap.py`**——`ensure_env_loaded(env_file=None, *, override=False) -> bool`：幂等（进程内 `_LOADED` flag，重复调用 no-op 返回 False）、**全代码库唯一合法 `load_dotenv()` 调用点**；无参走 python-dotenv 栈查找（本文件位置上扫 repo root `.env`，与 A2 前 app.py 模块级行为位级一致——worktree 嵌套主仓场景由 conftest Q1 pin 继续防御）；`override=False` 默认保持真实 env 优先（conftest Q1 语义根基）；dotenv 缺席静默跳过（可选依赖契约不变）
  - **`api_server/app.py`**——①删除模块级 proxy-env 清除 + `load_dotenv()`（A1 记录的注入源头），收编为 `_configure_process_env()`（顺序语义保持：proxy 清理 → bootstrap → route imports）；②27 个 route 模块 import 从模块级移入 `create_app()` 函数体（bootstrap 后导入——JOB_SEMAPHORE/AUTH_MODE/engine flags 等 env 消费面观察到注入值的前提）；③模块级 `app = create_app()` 装配实例删除，改 PEP 562 `__getattr__` 惰性单例（首次属性访问装配并缓存进 globals）——`uvicorn cquant.api_server.app:app` 与 `from cquant.api_server.app import app` 双兼容（uvicorn 冒烟实证 200/200），模块导入零副作用
  - **`api_server/deps.py` JOB_SEMAPHORE 懒化（A1 否决点的正解）**——模块级 `asyncio.Semaphore(int(os.getenv(...)))` 改三面：`get_job_semaphore()`（globals-first 查找+首次构建，**setattr 注入的替身恒优先**——test_job_cooperative_cancel 的 monkeypatch 契约不变）+ 模块 `__getattr__`（`deps.JOB_SEMAPHORE` 属性访问/from-import 兜底）+ `run_job_async` 改 `async with get_job_semaphore()`；非法值仍显式 ValueError（不吞，G5）；`__all__` 移除静态不可达的 "JOB_SEMAPHORE"（F822 正确性），注释指向 get_job_semaphore
  - **`cli/main.py`**——`main()` 首行 `ensure_env_loaded()`（console-script 进程入口；scheduler/live 子命令无独立进程入口，经此覆盖——scheduler 包自身是库代码，按本卡纪律不注入 bootstrap）
  - **`api_server/__init__.py` 轻量化评估：保留不改**——app.py 收敛后 `from cquant.api_server.app import create_app` 已是纯定义导入（零副作用），`__getattr__` 惰性化收益仅省一次 fastapi import，最小改动优先
- **G4 接线证明责任（A1 否决教训，两态硬验收）**：新 `test_env_bootstrap.py` 8 用例全子进程隔离（env 剥 CQUANT_*、cwd=tmp）：**态1 设 5 得 5**（bootstrap 含 `CQUANT_MAX_CONCURRENT_JOBS=5` 的 .env → `JOB_SEMAPHORE._value == 5` + `job_queue_stats.snapshot()["max_concurrent"] == 5`）；**态2 未设得 2**（bootstrap 缺席文件 → 默认 2）；不 bootstrap 直接 import 也安全得 2；幂等（override=True 路径二次调用返回 False 且手动改写 env 不被打回——load_dotenv 确未二次执行）；真实 env 优先（override=False）；create_app 恰好调用 bootstrap 一次（计数 patch）；import app 模块不触发 bootstrap（lazy app 契约）
- **零注入 tripwire（守卫扩展）**：`test_catalog_observation_isolation.py` 新增 `test_importing_subpackages_injects_no_env`——22 模块代表面（core/config+env_bootstrap+jobs、datahub 三件、factorlab、riskguard、backtest_vector、execution、portfolio_opt、registry、scheduler 三件、**api_server 整包+app+deps**、cli.main、bt_analyzer、strategy_dsl、market_calendar；重可选依赖包 ml_lab/ai_advisor/knowledge_base/mcp_server/backtest_event 注释排除）导入后断言 CQUANT_*/proxy 全键集（含缺席态）逐字节不变 + `env_bootstrap_done() is False`；子进程 env 剥 CQUANT_*、cwd=tmp_path
- **兼容性验证**：`test_job_cooperative_cancel`（monkeypatch setattr 路径）+ `test_api_server` + `test_dead_config_honesty` 39 passed；uvicorn 端到端冒烟（worktree 代码 + 隔离 tmp catalog + dev 模式）`/api/v1/auth/status` 200 `{"key_configured":false,"mode":"dev"}` + `/api/openapi.json` 200 + startup complete；CLI 冒烟 `cquant auth generate-key` 正常
- **门禁**：ruff `python/cquant` All checks passed（执法区新代码全注解 + 2 处 noqa: ANN401 带码——PEP 562 规范签名）；mypy `python/cquant` **393 文件 0 issues**（disallow_untyped_defs 执法区内新代码零违规）；全量 unit `pytest python/tests/unit -q -p no:warnings` **exit 0**（2895 collected、lastfailed 空、coverage gate 68.38% ≥ 60% 达标；含新增 test_env_bootstrap 8 用例 + 零注入 tripwire 1 用例；本机 load≈7 下 wall ≈20min）；combo e2e 钉制与 conftest Q1 pin 未触碰（双保险不撤）
- **G4 接线清单（.env 可配项 → 消费点，改造后行号）**：`CQUANT_MAX_CONCURRENT_JOBS`→deps.py:100(懒构建)+150(snapshot) · `CQUANT_JOB_TIMEOUT_SEC`→deps.py:178 · `CQUANT_AUTH_MODE`→deps.py:627+routes/auth.py:24 · `CQUANT_API_KEY`→deps.py:628+routes/auth.py:23 · `CQUANT_LOG_JSON`→middleware.py:115 · `CQUANT_DISABLE_API_SCHEDULER`→data_scheduler.py:210 · `CQUANT_FACTOR_CATALOG_TTL_SEC`→routes/factors.py:311 · `CQUANT_DEMO_DATA_DIR`→routes/demo.py:43 · `CQUANT_RUST_ENGINE`→backtest_vector/engine_rust.py:69 · `CQUANT_RUST_FILL`→backtest_vector/fill_simulator.py:64 · `CQUANT_DB_PATH`→core/config.py:80+datahub/catalog.py:621 · `CQUANT_DB_BACKEND`/`CQUANT_PG_DSN`→catalog.py:614/616 · `CQUANT_CHECKPOINT_INTERVAL_SEC`→catalog.py:232 · `CQUANT_SCHEDULER_LOCK`→scheduler/scheduler_lock.py:65 · `CQUANT_LAKE_ROOT`/`CQUANT_KNOWLEDGE_ROOT`/`CQUANT_LOG_LEVEL`/`CQUANT_INITIAL_CASH`/`CQUANT_DEFAULT_MARKET`/`CQUANT_BACKTEST_VERBOSE`→core/config.py:81/82/120/107/108/121 · `CQUANT_IFIND_MOCK`/`CQUANT_IFIND_REFRESH_TOKEN`→connectors/ifind_http_connector.py:800/824 · `CQUANT_MINUTE_INGEST_BUDGET`/`CQUANT_FUNDFLOW_INGEST_BUDGET`→scheduler/data_scheduler.py:444/504 · `CQUANT_PLUGIN_PATHS`→execution/strategy_loader.py:103 · `CQUANT_MARKET_PANEL_CACHE`→strategy_dsl/market_context.py:56 · `CQUANT_QLIB_DATA_SOURCE`→qlib_bridge/storage_factory.py:68 · TUSHARE/WIND/IFIND/ANTHROPIC/OPENAI/OLLAMA/MLFLOW keys→core/config.py:50-95
- **风险点**：①.env 中 `CQUANT_MAX_CONCURRENT_JOBS` 现在真实生效（此前经 API 进程也生效、但经 CLI/直连进程从不生效）——运维若曾在 .env 写入该键，CLI 行为会有所见变化（正是本卡目的，但属行为变化需知会）；②测试进程内「先 import deps 后改 env」的顺序语义从 import 时冻结变为首用冻结——全库无此依赖用法（monkeypatch setattr 走 globals 优先路径），已验证；③`get_job_semaphore` 无锁 check-then-set——首用全部发生在事件循环/装配期（单线程 by construction），注释已钉
- **关联**：A1（数据层向量关闭 + dotenv lazy 化否决分析——本卡即其建议的整备卡）· Q1（conftest .env 上扫 pin）· R3-P2H（combo flake 根因链）

---

## [2026-12-18] Q2-1：注解债务 ratchet 首批——api_server + qlib_bridge 双执法区成立，棘轮机制立规（类型: 质量 / Q1 移交⑥ 偿还层续卡）

- **执行**：platform-engineer（worktree agent-a2e2569163628e9a3，基线 main `3cd8d70`）· 依据任务卡 `docs/plans/2026-12-18-q2-1-annotation-ratchet.md`
- **ratchet 机制（本卡核心交付，`pyproject.toml`）**：①ruff `select` 恢复 ANN 组（全局），未清偿目录在 `per-file-ignores` 以 `**` 模式暂缓执法（**执法区 = 不在豁免清单内的目录**，新目录默认进执法区）；②mypy 新增 per-module override：`cquant.api_server.*` / `cquant.qlib_bridge.*` 恢复 `disallow_untyped_defs=true`（与 ruff 豁免清单互为镜像）；③双侧注释钉死**棘轮纪律——只许收紧（ruff 豁免清单只删不增 / mypy module 列表只增不删），放宽须 Team Lead 裁决留痕**
- **注解补齐（37 文件 +300/-160）**：mypy no-untyped-def 错误 **134 → 0**（api_server 91 + qlib_bridge 43；qlib_bridge 与 Q1 清点 43 精确一致，api_server 86→91 为 Q1 后新代码欠账 5 个——棘轮拦住增量债务的实证）；ruff ANN 违规 **176 → 0**（ANN001/002/003/201/202/204/401 全清）。注解策略：私有 helper 精确类型（`Catalog`/`BacktestRunSpec`/`Trainer` 等）；qlib 适配层的透传 `**kwargs`/工厂返回值按契约诚实标 `Any`+`noqa: ANN401` 带理由（41 处/15 文件，集中在 storage 三件套与通知通道的重复模式）；防御性解析入参用 `object`（`_parse`）
- **import 期求值安全（技术红线，双重核查）**：①静态——37 个触碰文件逐一确认 `from __future__ import annotations` 在位（TYPE_CHECKING 导入全部惰性化保护）；②行为——新鲜解释器 `importlib` 导入全部 36 个触碰模块 **36/36 OK**（含 `cquant.api_server.app`，即 FastAPI 全路由注册/签名内省全过 = 运行时内省面零破坏）
- **棘轮翻出 1 个真 bug（已修 + 回归钉住）**：`POST /factors/correlation`（`_compute_correlation_sync`）调 `polars.Series.corr()`——**不存在**，两个已物化因子 + ≥10 联合观测即 AttributeError → 500。Q1 只修了 `/analytics/factor-correlation` 同型 bug，本端点漏网。修复同型（`pl.corr` 表达式）+ `test_factor_correlation_route.py` 新增 `TestQuickCorrelation` 2 用例钉住（修复前 500，现 200 且 r=1.0 精确断言）
- **注解显式化的存量错配（3 处 `type: ignore` 带理由，零行为变更）**：①`scoring.py` CrossSectionScorer 构造（factorlab 侧注解为 DuckDBPyConnection 但运行时按 Catalog 用——其内部自带同款 ignore，注解修正属 factorlab 域）；②③`factors.py` 两处 `pivot(columns=)`（polars 运行时兼容别名、stub 不识别，与既有 L1135 先例同款）。另 `ml.py` 两处 `trainer.feature_importance`（仅部分 trainer 实现的可选协议，运行时 except 兜底）
- **门禁**：ruff `python/cquant` All checks passed（ANN 全域启用后其他目录零误报 = 豁免清单 glob 语义验证）；mypy `python/cquant` 392 文件 **0 issues**（独立退出码实证，非管道）；全量 unit **2880 结果 = 2840 passed + 39 skipped + 1 xfailed，0 failed/errored**（`--no-cov` 口径，进度标记逐字符清点 F/E=0；含新增 TestQuickCorrelation 2 用例）；冻结区 backtest_vector/backtest_event **零触碰**（git diff 无该二目录文件）
- **剩余债务清单（Q2-2 候选，ruff ANN 原始计数/`--isolated` 口径）**：backtest_vector 53（**R0 冻结区，解冻流程另议，非 Q2-2 常规候选**）· datahub 44 · scheduler 35 · factorlab 18（含 CrossSectionScorer 注解失真修正）· riskguard 17 · ml_lab 11（含 `feature_importance` 提升进 Trainer ABC）· ai_advisor 9 · newsflow 7 · knowledge_base 7 · backtest_event 6（冻结区）· cli 4 · vibe_bridge/strategy_dsl/market_calendar/execution/bt_analyzer 各 3 · pipeline/indicator/core 各 1。**建议 Q2-2 顺序：datahub → factorlab（两处 surfaced 错配随批修正）→ scheduler**；tests 目录 3655 项 ANN（ruff/mypy CI 不覆盖 `python/tests`，豁免清单已含，独立批次处理）
- **关联**：Q1（注解债务基线化 732→0 · 214 函数清点）· Q2-2（下批候选）· F5 KNOWN_ISSUES 纪律

---

## [2026-12-18] A1：catalog 观测与 api_server 解耦——DuckDB histogram 下沉中立模块，数据层查询不再拉起 FastAPI 进程引导（类型: 架构修复 / R3-P2H flake 温床根治）

- **执行**：platform-engineer（worktree agent-a47a9570c997184eb，基线 main `10b40a5`）· 依据任务卡 `docs/plans/2026-12-18-a1-catalog-observation-decoupling.md`（派发上下文：R3-P2H 上报①——combo flake 根因链的上游断层）
- **根因（已实证因果链）**：`Catalog.query` → `_observe_duckdb` 懒加载 `cquant.api_server.routes.metrics` → 包 `__init__` → `app.py` **模块级副作用**（FastAPI 全装配 + 代理环境变量清除 + `load_dotenv()` 上扫注入仓根 `.env` 的 `CQUANT_RUST_ENGINE=1` 等）——依赖倒置：数据层一次查询拉起整个 API 层进程引导，「引擎选择随测试序漂移」类 flake 的系统性温床（combo e2e 实际炸过；worktree 嵌套场景还会上扫主仓 `.env`）
- **改造**（观测语义零变化，只动归属）：①新增 `python/cquant/datahub/observation.py`——中立观测模块（仅 stdlib + prometheus_client，零 cquant.api_server 依赖），构造并持有 `duckdb_query_duration_seconds` histogram（名称/label/buckets 位级同迁移前），提供 `observe_duckdb()` contextmanager（prometheus 缺席=透明 no-op，沿用原降级契约）；②`catalog.py` `_observe_duckdb` 改薄委托（懒导入保持 catalog 导入面零 prometheus 依赖；顺带修正：首次观测不再把懒导入耗时计入被观测时长——旧实现 import 在 finally 内、only 首样本被抬高一个 bucket 的可能）；③`routes/metrics.py` 删除本地构造、改 re-export 中立模块对象——两侧共享默认注册表内**同一** metric 对象（若双侧各自构造同名 Histogram 会 duplicate-registration 崩，恒等测试锚定 re-export 接线本身）
- **架构守卫（防回退 tripwire）**：新增 `python/tests/unit/test_catalog_observation_isolation.py`（3 用例）——子进程 stub backend 跑 `query/execute/executemany` 三操作后断言 `sys.modules` 无任何 `cquant.api_server*` 模块 + duckdb 三操作序列已观测（观测仍工作）；in-process 快照对比（数据面导入不新增 api_server 模块）；metrics 路由 re-export 与中立对象 `is` 恒等。子进程 cwd=tmp_path（即使 dotenv 回渗也隔离仓根上扫）
- **/metrics 输出对照**：固定观测探针（query×2 + execute×1，定值）改造前后双跑，duckdb 全序列（bucket/count/sum）+ 全 metric 名集 diff **逐行全等**（仅 `_created` 进程时间戳天然差异）
- **dotenv lazy 化评估：不做**（卡内「评估+最小处置」裁决）——阻断证据：`deps.py:62` `JOB_SEMAPHORE = asyncio.Semaphore(int(os.getenv("CQUANT_MAX_CONCURRENT_JOBS", "2")))` 为**模块级**读取，经 `app.py` 模块级 route imports（位于 `load_dotenv()` 之后执行）初始化；将 dotenv 移入 `create_app()`/lifespan 任何延后位置都会静默切断 `.env → JOB_SEMAPHORE` 配置线（G4 接线断 + G5 静默）。A1 后原始注入向量（数据层→api_server）已在根上关闭；残余向量（API 测试自身导入 api_server）由 conftest Q1（强制 `CQUANT_API_KEY=""` 阻断 override=False 重注入 + dev 模式）与 combo 钉制双保险覆盖。彻底关闭注入面需「轻量 `api_server/__init__` + 显式 env bootstrap + `JOB_SEMAPHORE` 懒化」整备，建议另立卡（收益：TestClient 不再触 dotenv；风险：api_server 全闭包 import 时机审计）
- **combo e2e 钉制保留**：`test_combo_e2e.py:103` `CQUANT_RUST_ENGINE=""` 未触碰（双保险不撤）
- **门禁**：CI 同口径全量（`pytest python/tests/unit/ -q --cov=cquant --cov-fail-under=50 -p no:warnings`）**2878 collected / 0 failed**、coverage gate 68.20% ≥ 50% 达标（lastfailed 空）；combo e2e 集成 3 passed（钉制用例在内）；catalog 邻域子集 21 passed；守卫 3 passed；ruff（python/cquant + 新测试）All checks passed；mypy 终态 **392 文件 0 issues**（含新增 observation.py）
- **关联**：R3-P2H（combo flake 根因上报）· F3/Q1（conftest 侧 .env 上扫先例——scheduler lock 与 API key 隔离）· B1（unit conftest 进程确定性基设）

---

## [2026-12-18] R3-P5：signal_details 物化批量化——B2 明细逐行 Python → Polars 向量化 + Arrow 批量（类型: perf / MF 全链最后大瓶颈）

- **执行**：backtest-engineer（worktree agent-a7414032fb8a459c8，基线 main `6f0f6c2`）· 依据任务卡 `docs/plans/2026-12-18-r3p5-signal-details-batch.md`（派发上下文：R3-P2 上报①——`_persist_signal_details` 54s = MF 5000×500 真实装配 wall 的 94%；P0 Arrow 批量只覆盖 signals/fills/positions 三大表，B2 明细未受益）
- **根因**：`_signal_detail_rows` 对每个调仓日的**全截面**（5000 资产 × 72 日 = 360K 行）做 `iter_rows(named=True)` 逐行 Python 物化——每行建 classified dict + 逐因子 float 取值 + dict 构造，而每日实际落库 ≤ 4×top_n=200 行（全 run 14,400 行）；98%+ 的逐行工作在给「保留集选取」喂料，纯 Python 热路径
- **改造**（`python/cquant/backtest_vector/run.py` +213/-74）：`_signal_detail_rows` 逐行构造 → `_signal_detail_frame` Polars 向量化（membership is_in 分类 → 候选 rank 稳定收纳 `sort(nulls_last=True, maintain_order=True)` → 保留集 concat → 权重 join fill_null(0.0) → asset_id 排序 + cap 击穿 (prio,rank) 裁剪），落盘单 frame 走 P0 `Catalog.upsert` DataFrame→Arrow 批量通道；`_signal_detail_rows` 保留为 tuple 兼容视图（测试/直查消费，单一事实源不分裂）；列集提为模块级 `_SIGNAL_DETAIL_COLUMNS` 单一事实源（原 upsert 内联清单）
- **等价纪律（只动物理通道不动语义）**：D2-A `4×top_n/日` 截断与 S30 tie 行序逐位保持——①重复 asset_id 收敛复刻旧 classified **dict 语义**（值取末次、序取首见，`group_by(maintain_order=True)` + `sort_by(pos).last()`）；②候选 tie/NULL rank 稳定序 = 旧 `sorted(key=(rank is None, rank or 0))`；③cap 击穿裁剪序 = 旧 `(prio, rank None-last)` 稳定 sort；④**factor_scores_json 保持 Python `json.dumps`**（仅对保留行 ~200/日）——实测 Polars f64→Utf8 与 json repr 有 3 类分歧（`1e-05` vs `0.00001`、指数补零 `1e-07` vs `1e-7`、`Infinity` vs `inf`），向量化字符串构造被显式红线禁止（docstring 钉死 + 专测锚定）；⑤trade_date 走 `str(td)`+Utf8→DATE 隐转（旧 tuple 参数路径与 P0 fills 批量路径同通道）
- **G5 强化**：NULL asset_id 旧路径在 `sorted(keep)` 崩溃（→ signals_persisted=false），新路径显式 `ValueError` 同样可见失败，杜绝静默写 NULL 键行
- **性能**：MF 5000×500 det harness（真实装配，rust 强制）`persist::_persist_signal_details` **57.78s → 0.71s（-98.8%**，≤5s 目标 7× 超额）；run wall **70.05s → 13.47s（-81%）**；其余 persist 段零扰动（fills 0.13/0.12s、positions 0.33/0.32s 等，A/B digest JSON 可查）
- **row-for-row 等价证据**：①A/B 真实装配双跑（改造前后各一次 MF 5000×500 全链）——`gold_bt_signal_details` 14,400 行，排除 run_id 后内容序 sha256 digest **逐位一致**（`b76a036765c1df99…` 两侧同值），parquet 复核 `score/prev_weight/new_weight` **浮点位级（uint64 view）相同**、JSON 字符串列全等（证据 `artifacts/benchmarks/r3p5_ab/{pre,post}/`）；②新等价闸门 `python/tests/unit/test_signal_details_batch_equivalence.py`（+494 行，11 用例）：200 种子 fuzz oracle（旧逐行逻辑测试内冻结复刻，P0 模式）逐行逐值含行序 + 截断语义专项（>4×top_n 超额截面击穿裁剪集逐位一致、rank 平列稳定收纳、重复 asset_id dict 语义）+ JSON 格式红线（`1e-05`/`NaN`/`Infinity` 逐字符）+ 落库对照（frame Arrow 批量 vs 旧 tuple executemany 表内容逐行一致）+ 通道闸门（必须单 DataFrame 进批量）+ NULL asset_id 可见失败
- **已知良性差异（非本卡回归）**：物理写入序（rowid）改变——P0 批量通道 `_upsert_arrow` 的 `unique()` 无 maintain_order 的既有属性（fills 自 P0 同源），任何 ORDER BY 读数一致；如需物理序一致可由 datahub 域在 unique 加 maintain_order（本卡 owned_files 不含 backend，未越域改）
- **canonical det 门禁**：StaticTopN 口径四门禁（run wall / signal_ctx / rust_kernel / persist）全 PASS（5000×500 wall 6.44s vs 基线 8.46s；persist +0.4%/-3.6% 阈内）；canonical 基线文件未动；MF 段前后对照 JSON 留 `artifacts/benchmarks/`（`2026-12-18_r3p5_baseline_pre.json` + A/B digest）为重录留痕
- **全量 + 双门禁**：全量 unit **2835 passed / 0 failed**（CI 同口径含 coverage：68.19% ≥ 50% 门禁绿，`PYTEST_EXIT=0` 无管道污染退出码）；parity 23 passed + 6 xfailed；ruff `python/cquant` All checks passed；mypy 391 文件 0 issues；rust 子模块零改动
- **CI 预期**：CI 全绿态保持——本卡未动撮合/成本/引擎语义（纯持久化输出通道），D1 后唯一风险面（全量回归）已本地三绿实证
- **关联**：R3-P0（Arrow 批量通道与本卡同款等价纪律）· R3-P2（上报本瓶颈）· B2（gold_bt_signal_details 原始批次）· D2-A（截断语义冻结）· S30（tie 确定性标准）

---

## [2026-12-17] D1：分钟摄取限价预计算舍入 flake 根因收口——`.xx5` 半分边界 × 测试侧浮点毒化乘数（类型: fix / CI 最后一红）

- **执行**：data-engineer（worktree agent-a04e7b2959b0cc5ad）· 依据任务卡 `docs/plans/2026-12-17-d1-limit-rounding-flake.md`（派发上下文：CI run 53f701e 唯一红 + R3-P2D 批本地 10.76 vs 10.75 两例同型——差恰 1 分、方向恒向上）
- **根因（双侧对照实证，f4b331a 一次性 worktree PYTHONHASHSEED 扫描复现）**：`test_limit_columns_precomputed_from_rules` 期望值用 **float 字面量构造跌停乘数** `Decimal(str(2 - upper))`——`2 - 1.10 = 0.8999999999999999`（二进制浮点减法污染）而管道侧走 rules 层精确 `Decimal("0.90")`。prev_close 末位为 5 美分（mock 价格域内 `.xx5`）时 `pc×0.9` 恰落精确半分 tie：主板恒红（乘数被毒化）、创业板 `2 - 1.20 = 0.8` 浮点干净永不红——与三例观察全部吻合：seed=2 复现 `[22.82] == approx([22.81±0.006])`（pc=25.35→22.815 tie）、CI 15.8 vs 15.79（pc=17.55→15.795 tie）、R3-P2D 10.76 vs 10.75（pc=11.95→10.755 tie）。触发频率 = 主板 4 个日转换 × P(prev_close 末位=5) ≈ 1/3 种子——「时红时绿」由 `hash((code, date))` 进程加盐决定（`_mock_price` 用 str hash，PYTHONHASHSEED 敏感）
- **次生缺陷（语义，同卡收口）**：两侧原本都用 `quantize` 默认 **ROUND_HALF_EVEN**（银行家舍入）——A 股交易所限价语义是**四舍五入**（`14.35×1.10=15.785` → 正确涨停 15.79，HALF_EVEN 给 15.78）。修复前管道产出的限价在全部 `.xx5` 边界系统性偏离交易所语义 1 分
- **修复**（`python/cquant/datahub/pipelines/minute_ingest.py` +25/-7）：新增 `round_limit_price()`——`Decimal.quantize(Decimal("0.01"), ROUND_HALF_UP)` 显式四舍五入，管道侧 `_derive_limit_columns` 两处 append 改走该函数；docstring 钉死「乘数必须 rules 层精确 Decimal，禁止 float 字面量经 `2 - x` 构造」纪律。rules 层阈值零触碰（约束遵守）
- **测试同源化**（`python/tests/unit/test_minute_ingest.py` +83/-14）：①既有端到端断言的期望乘数改从 `_SVC.price_limit(asset, d)` 取（R0-G1 唯一语义源，精确 Decimal），舍入共用 `round_limit_price`——拔除毒化源；②新增 `.xx5` 边界专测 `test_limit_rounding_half_up_at_cent_boundary`：确定性构造（不经 mock hash）prev_close 14.35/17.55 两资产，断言 15.79/12.92 与 19.31/15.80——up 侧值（HALF_EVEN 会给 15.78/19.30）钉死舍入模式，另断言首日 limit 显式 NULL（G5）
- **flake 纪律验证**：修复前 f4b331a 一次性 worktree 扫描 seed 0-11 → seed=2 红（签名同 CI）；修复后同 12 种子全绿 + 扩面 32 种子（13…32749）全文件 14/14 全绿（`[100%]` 零 F，进程级 hash 重加盐每轮生效）
- **全量 + 双门禁**：全量 unit 0 红（终态代码，ps 错峰）；ruff（CI 口径 `python/cquant` + 改动文件）All checks passed；mypy（Q1 钉版）通过
- **CI 预期**：本卡合并后 Unit 步骤全绿——D1 是 R3-P2D 合并后 CI 唯一残余红，其根因（测试侧毒化乘数）已被同源化消灭，且边界专测在任意 hash 种子下确定性锁定 ROUND_HALF_UP 契约
- **关联**：R3-P2D（其全量验证时上抛本 flake，本卡是其建议立案的收口）· R0-G1（rules 层唯一语义源——期望值构造也必须走 rules 层，本卡是该原则在测试侧的补全）· T1-A（minute_ingest 原始批次）

---

## [2026-12-17] R3-P2D：CI-only dict/filter 等价分歧定位——polars 线程池 × chunk 布局 × 浮点规约 ulp 漂移（类型: fix / 平台一致性）

- **执行**：backtest-engineer（worktree agent-a0954662a35ba402f）· 依据任务卡 `docs/plans/2026-12-17-r3p2d-linux-path-divergence.md`（派发上下文：R3-P2 新等价闸门自 bc5f1e1 起四 run 稳定 8 红、本地恒绿——CI 全绿最后一层）
- **根因（Docker ubuntu 24.04 + micromamba conda-forge polars==1.40.1 容器复现，test id 逐一一致）**：判别量是 **polars 线程池大小**——Lead 已排除的 PYTHONHASHSEED/版本漂移/跨进程随机均未覆盖此量。CI runner 4 vCPU → 池=4；容器 `POLARS_MAX_THREADS=2/4` 即复现同型 8 红，池=12（本地开发机同）恒绿。机制三层：①小线程池下 polars `filter` 的并行 take 把日切片输出切成 **2 chunk**（容器实证 `chunks filter=[2,2,2,2,2]`），`partition_by` 组帧保持 **1 chunk**；②`mean/std/median` 规约按 chunk 分部分和再合并 → 同值不同物理布局的规约结果相差 1-3 ulp（`f_beta.mean bfa7f7bb2d33c9f5 vs …f8` 等逐位实证；`.equals` 只比逻辑值故分区契约测试全绿——假象保护伞）；③z-score→composite→strength 继承 ulp 差 → dict 路径 vs filter 路径 `.equals()` False。chunk 切分对（池大小×行数）确定性 → CI 四 run 稳定红、本地恒绿。**推论**：filter 路径自身的规约在 R3-P2 之前就随机器核数漂 ulp（4 核 vs 12 核机器同策略输出 ulp 级不同）——R3-P2 等价闸门只是首次在同进程内把它照出来
- **修复**（`python/cquant/backtest_vector/strategies/multi_factor.py` +15）：`generate_signals` 两获取路径汇合点 `day_features.rechunk()` 收敛到规范单 chunk——单 chunk 输入零拷贝 no-op（大池开发机与 R0 冻结基线位级零移动；S29/S30 打分语义、tiebreaker、权重逻辑零触碰）；多 chunk 输入（小池 CI / chunked Arrow 批次 / 任意未来 partition_by 内部行为变化）收敛后两路径与任意池大小位级一致。放置点在 `_handle_missing_factors` 之前（fill_median 的 median 规约同受保护；`drop_nulls`/`with_columns` 保持 chunk 数已实证）。StaticTopN 同点探针（2-chunk 日帧直喂，池=2）：0 天分歧——无浮点规约、sort 全序确定性，不动
- **回归闸门新增**（`python/tests/unit/test_mf_features_precompute_equivalence.py` 36→42 用例）：①`test_mf_signals_chunk_layout_independent`（×4 模式）——手工 2-chunk 日帧（`pl.concat(rechunk=False)`）经 features_by_date 直喂 vs 1-chunk 同值帧，**不依赖线程池大小**：任意开发机修复前即红（macOS 实证先红后绿 TDD 链）、修复后恒绿；②`test_mf_signals_chunky_parent_frame_bit_equal`（×2 路径）——2-chunk 特征父帧端到端（DuckDB/Arrow 批次形状）双获取路径逐位一致。另清 HEAD 既有 F401（FeaturesCtxCache 未用 import）
- **双平台验证**：容器（Linux x86_64，conda-forge polars）`POLARS_MAX_THREADS=2/4/12` 三档 **42/42** 全绿——含容器内从钉定子模块 `0b6cc42` 以 rustc 1.100.1 + maturin 1.12.6 构建的 manylinux cquant_py wheel 跑真实 rust 接线用例；本地（macOS x86_64，PyPI polars，池=12）文件 42/42 绿。修复前容器复现清单与 CI 8 红完全一致（mf_signals[True-×5] + weight_boundaries[True] + generate_day_signals[×2]）
- **全量 + 双门禁**：全量 unit 仅 1 红 = `test_minute_ingest::test_limit_columns_precomputed_from_rules`（10.76 vs 10.75±0.006 边界 flake——单例复跑 5/5 绿、与本卡 diff 无因果（暂撤 diff 复跑对照过）、datahub 域非本卡 owned_files，建议 Lead 另行立案）；ruff（CI 口径 `python/cquant` + 改动文件）All checks passed；mypy（Q1 钉版）Success 391 files
- **CI 预期**：本卡合并后 Unit 步骤恢复绿——8红的根因（池=4 下 chunk 不对称）被 rechunk 收敛消灭，且新回归用例在任意池大小下锁定该契约
- **关联**：R3-P2（`bc5f1e1`，本卡是其 CI 红收口）· R3-P2H（同文件守卫批）· S1-T7/S29/S30 确定性标准（rechunk 是该标准在「物理布局」维度的补全——此前只锁了行序/值序，未锁 chunk 序）· R4 S64（rust sizing 修复同文件的姊妹卡）

---

## [2026-12-16] R4：rust 默认 sizing 负强度语义对齐——R0 S64 裁决补录 + 子模块修复 + 闸门矩阵补缺（类型: fix / 冻结语义裁决）

- **执行**：backtest-engineer（worktree agent-a2875c5bb77a4e7e3）· 依据任务卡 `docs/plans/2026-12-16-r4-sizing-semantics.md`（派发上下文：R3-P2H flake 根因追查上抛——生产正确性优先）
- **问题（R3-P2H 实证链）**：默认 sizing（spec.sizer=None）下信号含负强度时，python oracle = **正强度集内 1/n 重归一**（engine.py:979-981：`filter(strength>0)` 后 n=len；单正 pick→1.0），rust = **发出集 1/n 剔负不重归一**（负强度不入 dict 但占分母；2 信号含 1 负→幸存者 0.5）。暴露面：`CQUANT_RUST_ENGINE=1` 生产路径 + 含负强度策略（MF/composite z-score 截面天然产负）→ 仓位系统性偏差（闲置现金 1-1/n）；R3-P2 上报② MF 小资产数 fills 37≠36 同根。**闸门为何没拦**：既有 parity/冻结 fixtures 全用等权正强度信号——两语义在无负信号时恒等（「闸门正确覆盖不全」，S0-T1「接线不全」病灶的测试面对偶）
- **R0 核查与裁决补录**：S01-S63 无 sizing 负强度裁决（S10=NAV 基数 / S27=保序 / S28=EqualWeightSizer / S34=风控快照，均不覆盖默认 sizing 负强度分支）→ 按 R0 基本原则（oracle=黄金标准）+ 决议③（rust 实现 vector 语义）补录：**S64**（清单 D 节：正强度集 1/n 重归一，n 计正条目含重复、dict 后行覆盖；全负=空目标、committed 保留同 S63 下游）+ 决议表 **⑤**。关键佐证：rust engine_loop.rs 头注释本就写明 "default mode = 1/n over **strength>0** assets"——实现与自身文档语义相悖，纯实现 bug 非语义争议；EqualWeightSizer（S28，|strength|>1e-9 active 集含负重）两侧本就一致不受影响
- **rust 修复**（子模块 `origin/dev/r4-sizing` @ `0b6cc42`，自 `7a9686e`，dev 分支+push origin 纪律）：`size_signals` Default1N 分支 n 改计 `strength>0` 条目（`sigs.iter().filter(...).count()`，每调仓日一次小 vec 双遍历，perf 噪声内）；SizingMode doc + 文件头 S27/S28/S31 语义锚同步更新；+3 rust 单测（单正=1.0 / 1正1负+2正1负重归一 / 全负空目标保仓）——cquant-event-engine 23/23 绿、workspace 全绿、engine_loop.rs fmt 清零（存量 cquant-core/portfolio fmt 债不碰）
- **闸门矩阵补缺**（`python/tests/unit/test_rust_engine_parity.py` 31→37 用例，+240 行）：①`_StrengthScripted`（strength 可编程策略替身）②`TestS64NegativeStrengthSizingDualPath` 四态——单正 pick=1.0（+fills 满配到位 9700-9800 股）/ 2正1负=0.5×2（非 1/3）/ 全负=空目标+committed 保留（正负日包夹，≥2 收益期保 metrics 无 NaN）/ 多日符号翻转 churn（重归一×0.001 触发带×手数取整交互，pre-fix 分歧exact 区）——每例同时断言 py↔rust 全观测面位级一致 **和** 双侧权重锚定规范值（equality-only 可能在双侧同错时虚绿——R3-P2H 教训写入类 docstring）③`TestR3P2SmallUniverseMFDualPath`——5 资产 MF+features 周频（三形态截面轮转：2正+1负/1正/3正），fills 计数 parity（8==8）+ oracle 锚 8 + 形态非空洞断言（1.0 与 1/3×3 必须出现）
- **先红后绿自证**：临时 checkout 旧 engine_loop.rs 重建 wheel → 4 新用例红（单正/多正/churn 红在权重与 fills；MF 红在 `_assert_results_equal` weights 行分歧=账本 1/3、1/2 形态复现；全负用例不红——两语义在空目标态同构，其设计目的就是锁契约）→ 恢复修复重建 → 37/37 绿
- **冻结基线零移动**（正信号路径不受影响的证明面）：GA（test_perf_equivalence_baseline 生产装配 replay）/ GB（test_fill_equivalence）/ GC（test_breakout_perf_equivalence）全绿 0 failed；R0-G3 闸门家族 9 文件+rust parity 共 88/88；combo e2e 3/3（R3-P2H 锁定用例零冲突）；det 基线 row_counts 双维 **MATCH**（5000×500: gold_signals 3600/fills 7070/positions 3600/snapshots 72；500×250: 1800/3198/1800/36——逐项同基线）+ canonical wall 门禁全 PASS（rust_kernel 段亚秒豁免 + persist -4.7%/+4.2% 噪声内）
- **双门禁**：ruff（CI 口径 `python/cquant` + 改动测试文件）All checks passed + mypy（Q1 钉版）exit 0；全量 unit 终跑 0 红（ps 错峰）
- **关联**：R3-P2H（根因链发现+oracle 侧锁定，本卡是其上抛②的 rust 侧收口）· R3-P2 上报②（MF 37≠36 收编）· R0 语义冻结体系（S64 为首个「实证驱动的补录裁决」先例——冻结清单不是一次性快照而是分歧发现后的规范收口点）
- **上报（Lead 知悉）**：共享 conda env 的 cquant_py wheel 已随本卡重建为修复版（maturin develop 既有工作流；main 合并前主 checkout 若跑 rust 引擎路径测试同样走修复内核——向前兼容，python 侧行为不变）

---

## [2026-12-16] R3-P2H：FeaturesCtxCache 契约守卫——dtype fail-safe + benchmark 错配 fail-loud（类型: hardening）

- **执行**：backtest-engineer（worktree agent-a8e0c235fa37f40f6）· 依据任务卡 `docs/plans/2026-12-16-r3p2h-cache-contract-guards.md` · 安全审查对 R3-P2（`bc5f1e1`）的 2 项 MEDIUM 发现处置（Lead 核实定性「低暴露、高价值加固」）
- **变更**（1 代码文件 +~45/−4 + 1 测试文件 +~105）：`engine.py` 两处守卫，冻结区最小改动，打分/tiebreaker/权重逻辑零触碰——①**dtype 契约守卫（fail-safe）**：`_precompute_features_ctx` 增加 schema 门（`trade_date` 列必须 `pl.Date`，缺列同回退）+ 键解包双保险（`type(d) is date`——datetime 是 date 子类，isinstance 不足以排除）；不满足 → return None 走 legacy filter 路径（实证：polars Datetime 列 == date 字面量靠超类型比较可正常匹配午夜行，legacy 是已验证等价老路；无守卫时 partition 键为 datetime、date 键查找永久 miss → 静默零信号，S1-T5 诚实性 bug 类）②**benchmark 分离不变式点用强制（fail-loud，G5）**：`FeaturesCtxCache` 新增 `benchmark_asset_id` 字段（构建时记录剔除基准），`_generate_day_signals` 消费点校验 `cache.benchmark_asset_id == spec.benchmark_asset_id`，错配 raise ValueError（跨 spec 消费会静默泄漏/过度剔除基准行——接线 bug 信号，不 fallback）；全仓仅有的两个调用点（engine.py `_run_impl` + engine_rust.py）均为同 spec 构建+消费，无误伤路径，python oracle 与 rust 路径同步受保
- **测试**（`test_mf_features_precompute_equivalence.py` 33→36 用例）：①`test_datetime_trade_date_falls_back_to_legacy_path`——Datetime 帧预计算得 None（无/有 benchmark 构建 + 缺列三形态）+ `_generate_day_signals` 双路径 ctx.features/signals 位级一致 + dict 路径确未启用（ctx_dicts 全 None）+ legacy 非空信号断言（锁定超类型匹配行为，排除「双空」平凡一致）②`test_benchmark_mismatch_at_consumption_raises`（双向参数化：cache空/spec有、cache有/spec空）——pytest.raises + 接线探针证明 generate_signals 从未执行（无泄漏面）+ 同 spec 正路畅通对照
- **回归**：等价文件 36/36 绿（33 既有零回归 + S30 tiebreaker 锁定）；邻域批 124 例（day_ctx 等价 + parity 全 8 文件 + breakout_perf + rust_engine_parity + R0 gates 家族六文件）118 passed + 6 xfail 零失败；ruff（CI 口径 `python/cquant`）0 红 + mypy（Q1 钉版）Success；全量 unit 0 红（ps 错峰）；CI 变更面仅 `python/cquant/backtest_vector/engine.py`（守卫分支对 Date 型正路零行为差）——不引入红
- **关联**：R3-P2（`bc5f1e1`）· S1-T5 零信号显式化战役（本守卫是「消灭静默空信号」在 R3-P2 新路径上的补全）· P1 DayCtxCache 同构先例（其 partition 键同为 date，但 tradability 帧由引擎自身从 prices 构建而非外部传入，dtype 可控——本次守卫针对 features 外部输入面）
- **追加（Lead 扩围）：test_combo_e2e flake 根因收口**——`test_combo_dsl_and_multifactor_children_match_standalone` standalone 稳定红/全量序时过时不过（CI 三连红之一）。**根因链（逐步插桩实证）**：`Catalog.query` 的 `_observe_duckdb` 懒加载 `api_server.routes.metrics` → 包 `__init__` → `app.py` 模块级 `load_dotenv()` → 开发者仓根 `.env` 的 `CQUANT_RUST_ENGINE=1` 注入进程（worktree 亦中招：dotenv 向上查找命中主仓根 .env）→ 三次 run 派发 rust 引擎，其默认 sizing = 发出集 1/n 剔负**不重归一**（账本单持仓 1/3、1/2 形态），与测试推导模型（python oracle：正强度集内 1/n **重归一**，单正 pick=1.0）系统性错位；污染与否取决于此前是否有查询触发该 import——正是「时过时不过」的机制，R3-P2 当初的嫌疑方向（DuckDB 行序×sorted）排除。**修复**（隔离法，Lead 授权「修复或隔离均可」）：`combo_catalog` fixture `monkeypatch.setenv("CQUANT_RUST_ENGINE", "")`——空串双效（dotenv override=False 不覆写已存在键 + `rust_engine_requested` 判否），测试后环境原样恢复；新增 `test_engine_dispatch_pinned_to_python_oracle` 回归用例锁两层：装配多次 catalog.query 后 dispatch 仍 =off（侧漏免疫）+ 单正强度 pick 日账本权重逐日 =1.0（oracle 默认 sizing 重归一语义——引擎再被污染或语义漂移即红）。**验证**：standalone ×2 绿（修前稳定红）+ 整文件 3/3 绿 + engine.py 零改动（插桩全撤，git diff 净）。**两项上报（跨域，建议 Lead 立卡）**：①`catalog.py` `_observe_duckdb` 的 metrics 懒加载 import 链——数据层一次查询即可拉起整个 API 层进程引导（FastAPI app 装配 + 代理环境变量清除 + load_dotenv），既是架构断层也是一切「引擎选择随测试序漂移」类 flake 的温床；建议把 DuckDB 观测 histogram 移到无 cquant 依赖的中立模块（api_server 域）。②rust 引擎默认 sizing 与 python oracle 的重归一分歧（= R3-P2 上报②「MF+features 小资产数 fills 37≠36」同根，现已精确定位到 sizing 语义而非 z-score 边界；rust 子模块域，R0 冻结语义须裁决后对齐）

---

## [2026-12-16] R3-P2：MultiFactor 信号形状优化——features 按日预分组 + fill 批量化，位级等价（类型: perf）

- **执行**：backtest-engineer（worktree agent-aa16968578344d6d1）· 依据任务卡 `docs/plans/2026-12-16-r3p2-mf-signal-shape.md`（R3-P 序列第三卡，P0/P1 已合并）
- **基线定基修正（诚实声明）**：R3 报告 §2.2 的「MF 策略纯计算 2.76s」在 det harness 真实装配口径下**不可复现**——其测量脚本是调研期临时件（跑完不留，R3 卡明确「零生产改动、临时脚本跑完不留」）。本卡 det harness（`scripts/benchmark_backtest_rust.py --strategy MultiFactor`，新增专项模式）实测改造前基线：5000×500 周频 72 调仓日，**5 因子 pure=0.309s / 20 因子 pure=0.670s**（单/多 chunk 帧、fill_0/fill_median 均 spike 验证无 2.76s 形态）。本卡以此自测基线为前后对照口径
- **变更**（7 改 + 1 新，+~440/−80）：①**StrategyContext.features_by_date**（`strategy.py`，可选字段默认 None——向后兼容，event_engine/live_executor/全部测试构造点零改动）+ **Strategy.uses_features_by_date** ABC 开关（opt-in：非消费策略不付一次性 partition_by 成本，防对 TopN 类策略净回退）②**FeaturesCtxCache + _precompute_features_ctx**（`engine.py`）：features 一次 benchmark 剔除 + `partition_by(trade_date)`（P1 DayCtxCache 同构）；`_generate_day_signals` 新 `features_ctx` 参数——基准剔除从逐日全帧 filter 提升为一次预计算（prices 侧剔除本卡不动，留后续）③`engine_rust.py` 同接线（rust 路径同样消费预分区——接线闸门测试锁死，防「实现正确、接线不全」）④**MultiFactorStrategy**：日切片改 dict O(1) 查找（filter 路径保留为无预计算 fallback）；`_handle_missing_factors` fill 分支逐因子 with_columns 循环 → 单次 with_columns 批量（任务卡「整段向量化」授权项；逐列表达式输出仅依赖本列输入，批/序位级等价——测试内联 legacy 顺序实现作 oracle 对照）⑤**StaticTopNStrategy**（`run.py`）同形状转换（det canonical 门禁路径即生产验证面）⑥**CompositeStrategy**（`combo.py`）opt-in 传播：内嵌任一消费策略即整 spec 启用预分区（接线完整性——否则 Combo+MF 静默退回逐日 filter）⑦**测试侧**：新 `test_mf_features_precompute_equivalence.py`（33 用例，见验收）；`generate_fixtures.py` 捕获点 wrapper 改 **kwargs 透传（捕获语义不变，冻结 fixtures 数值零移动即证据）⑧**det harness**：`--strategy MultiFactor --mf-factors N` 专项模式（canonical StaticTopN 门禁口径不变；新增 strategy_pure/features_precompute 分段；`_StageClock.wrap` staticmethod 描述符感知修复）
- **性能**（5000×500 真实装配，同机顺序跑）：MF 5 因子 strategy pure **0.309→0.211s（−32%）**+fpre 0.053s；20 因子 **0.670→0.385s（−43%）**+fpre 0.102s；验收线 ≤1s 达标（20 因子总账 0.487s）。canonical StaticTopN det：signal_ctx 5000×500 **0.1776→0.112s（−37%）**、500×250 0.0499→0.043s；row_counts 逐项不变
- **位级闸门**：①预分区契约 .equals()（乱序/10-chunk/基准剔除/空帧/全剔除/帧外日期）②MF dict vs filter 路径 signals+last_score_detail+missing_factors 全等 × {fill_0/fill_median/exclude/risk_penalty/未知串} × 权重边界 × 缺列 × 全空列 × 200 资产×40 日随机截面（null/NaN 混合）③**S30 tiebreaker**：并列 composite 截断选取序列（composite desc, asset_id asc）逐位一致 + 语义断言④fill 批量化 vs legacy 顺序 oracle .equals() 四模式⑤StaticTopN 等价⑥`_generate_day_signals` 带/不带 features_ctx（ctx.features/signals 全等 + 接线断言）⑦engine.run 级（python+rust 双路径）预计算启停 fills/NAV/positions 位级一致 + 消费接线断言 + Combo opt-in 传播闸门⑧**G3 生产装配 digest**：500×250 MF 双引擎改造前后 gold_signals/fills/positions/snapshots/signal_details 全等（run 级随机列 run_id/fill_id/created_at/signal_set_version/snapshot_id 排除，P0/P1 口径）⑨perf_equiv 冻结 fixtures 精确匹配（生产装配级位等价最强证据）⑩rust_engine_parity + parity 全绿
- **S30 冻结闸门实战拦截（修复循环 1/2 轮）**：首轮全量跑出 `test_r0_g2_metrics_semantics.py::TestS30MultiFactorTiebreak` 4 红——冻结区测试用 `_StaticCtx` 鸭子类型双打（不带新可选字段）触发 AttributeError。修复：消费侧改 `getattr(ctx, "features_by_date", None)`（与 B2 `last_score_detail` getattr 同一防御模式，ctx 是鸭子协议不是具体类型契约）；修后 S30 四测 + 本卡 33 闸门全绿。教训入库：ctx 协议新增可选能力必须 getattr 消费
- **rust det 基线重录留痕**：signal_ctx 段预期内下降（见性能行）；**锚点口径修正**——旧锚（P1）为同进程双维序的热位 wall，与 perf-gate CI 的 `--dims 5000x500` 单维冷启动形状错配（本机实测冷热差 +34%>30% 阈值会误报）；新锚取单维冷启动（500×250 3.085s / 5000×500 8.456s，冷跑 7.85/7.86/8.87/8.46 取近中位）与 CI 调用形状对齐；门禁 3+1 连跑全 PASS（冷形状 ×3 + 全维 nightly 形状 ×1，四门禁全绿）
- **双门禁**：ruff（CI 口径 `python/cquant`）0 红 + mypy（Q1 钉版，全部改动文件）Success；全量终跑（最终树）除一项 main 既有 flake 外 0 红（见上报③）
- **三项上报（超出本卡 owned_files，建议 Lead 立卡）**：①**`_persist_signal_details` 54s**——MF 5000×500 真实装配 wall 的 94% 在此（`run.py` B2 明细：全排名截面 `iter_rows(named=True)` 逐行 Python 物化 + 逐行 factor json，360K 行；P0 Arrow 批量未覆盖此路径——R3 报告 §2.4 曾按「同一 upsert 速率」外推并入，实测是 Python 行物化而非 upsert 瓶颈）；建议 P0 域批量化/向量化改造卡②**py-vs-rust MF 成交分歧（main 既有）**——MF+features+小资产数场景双引擎信号逐位相同但 fills 37≠36、NAV 分歧（clean `c6f9ddb` 复现，禁用本卡预计算后逐位不变，与本卡无关；500×250 top50 场景不分歧——场景依赖，疑似 z-score strengths 含负值/NaN 边界在 rust kernel sizing 的处理差异）；建议 parity 调查卡（rust 子模块域）③**`test_combo_e2e.py::test_combo_dsl_and_multifactor_children_match_standalone` main 既有 order/env 敏感 flake**——standalone 调用在 clean `c6f9ddb` 上稳定失败（同 assert 复现 2 次；`sorted` 稳定序 × DuckDB 无 ORDER BY 行序 × `strength>0` 截断的组合敏感），全量序下时过时不过（本卡两轮全量：03:41 过 / 04:17 败）；**该测试无 `integration` mark，CI 的 `-m integration` 从未执行它**（CI 绿与 standalone 败并存的原因）；与本卡改动无关（combo 传播摘除后照旧失败）
- **关联**：任务卡 `docs/plans/2026-12-16-r3p2-mf-signal-shape.md` · R3 报告 §6.2 P2 行 · P1 模板（DayCtxCache/test_day_ctx_precompute_equivalence）· 后续：P3 BreakoutPullback precompute spike · 剩余同病灶策略（MarketNeutral/SectorRotation/DSL executor/IndicatorSignal 的 features 逐日 filter）为一次性 one-liner 跟进项（基础设施已就位）

---

## [2026-12-16] CI-T1：CI 平台差异用例收口——run 300 十七例失败的根因链 + 三真 bug 修复（类型: fix）

- **执行**：platform-engineer（worktree agent-af691b25d83de669a）· 依据任务卡 `docs/plans/2026-12-15-ci-t1-platform-diff.md`
- **总根因**：CI Unit Tests 数周来首次真正执行，Linux 全新 micromamba 环境 fresh resolve 拿到一批本地 cQuanty 停留的旧版——与 duckdb/polars 钉版注释（environment.yml L10-13）预言的漂移模式同源，但当时仍有三个未钉口：**pandas>=2.0 → 3.1.2**（conda-forge 实证 py312/linux 解析顶格）、**fastapi>=0.111 → 0.168 + starlette 1.10**、**scipy>=1.11 → 1.18.1**（numpy 2.5.5 双侧一致）。rust parity ~32 例连坐由 Lead 的 ci.yml 修复（09a7826），不在本条
- **B 组三案根因链（本地复刻环境全部坐实，非拍脑袋）**——复刻工具：`ci-sim` conda 环境（pandas 3.1.2 / scipy 1.18.1 / pyarrow 26 / fastapi 0.168 / starlette 1.10 + run 300 钉版 duckdb 1.5.3 / polars 1.40.1）：
  - **B3 `test_realtime_connector::test_missing_fields_use_defaults`（assert nan == 0.0）**：pandas 3 默认 str-dtype 推断下，`pd.DataFrame([{...: None, ...: "-"}])` 混合行列经 `iterrows()` 取出的缺失值是 **NaN 而非 None**（本地 2.3.3 用 `pd.set_option('future.infer_string', True)` 精确复现）；`_safe_float` 仅挡 `None/'-'`，`float(nan)` 穿透 → Quote.price=nan 毒化 paper sizing/监控下游。**真 bug 修复**：`realtime_connector.py` `_safe_float/_safe_int` NaN 显式回落默认值（`math.isnan`）+ 回归用例 `test_nan_fields_use_defaults`（显式 nan 输入，环境无关）
  - **B1 `test_ext_indicator_refresh_api::TestSyncDef ×3（StopIteration）**：starlette 1.10 的 `include_router` 不再把路由摊平进 `app.routes`，而是放无 `path`/`methods` 的 `_IncludedRouter` 包装（`original_router.routes` 承载路由本体、`include_context.prefix` 承载挂载前缀；请求分发正常——所以同文件 TestPostRefresh 全绿）→ `next(r for r in app.routes if r.path==...)` 匹配不到 → StopIteration。**测试侧修复**：`_iter_app_endpoints()` 拓扑无关遍历（0.x 摊平 / 1.x 包装两分支）+ G5 显式 `route not found` 断言（StopIteration 无诊断价值）。全仓唯一 `app.routes` 遍历点（运行时零波及）
  - **B2 `test_external_indicator_visibility::test_ic_compute_external_factor（'float' object has no attribute 'shape'）**：`silver_prices_1d` OHLC 全列 `DECIMAL(18,6)`（sql/duckdb/silver.sql L29-36，精确货币存储）→ duckdb→polars 保 Decimal → `_compute_ic` 收益列 Decimal → `_ic_per_date` 的 `to_numpy()` 产出 **object 数组（Python Decimal 元素）**（探针脚本抓到现场：`array([Decimal('0.004000'), ...], dtype=object)`）；scipy ≤1.15 的 spearmanr 先 rankdata 转 float 侥幸可用，**scipy 1.18 直接 `np.corrcoef`** → numpy `average` 内 `scl.shape` AttributeError。**真 bug 修复**（评估器对项目自家 DECIMAL 存储类型脆弱）：`factorlab/evaluation.py` `_ic_per_date` + `rank_ic_decay` 两处 numpy 边界显式 `cast(pl.Float64)`（相关性本就是浮点计算）+ 回归用例 `test_ic_evaluator_accepts_decimal_typed_columns`（Decimal 列契约；scipy≥1.18 修复前必红）
- **A 组（qlib 缺席 12 例）**：四文件按 `test_qlib_quantdb` 先例加 `skipif(not QLIB_AVAILABLE, reason=...)`——TestStorageFactory ×8（`__init__` 有 `require_qlib()` 闸）/ TestInitMultiSource ×3（`patch("qlib.init")` 需 qlib 可导入）/ `test_import_duckdb_storage` ×1（缺席时类名不导出）/ test_qlib_evaluation ×2（qlib_risk_analysis 缺席按设计返 None）；`test_qlib_available_is_true_when_installed` 改双向一致性断言（`QLIB_AVAILABLE is (find_spec("qlib") is not None)`——CI False 与本地 True 都是正确状态，错的是脱钩）。环境无关的降级路径用例（empty-returns 等）保留不 skip
- **额外真 bug（A 组排查中坐实）**：`QlibEvaluator.risk_analysis` native fallback 零波动分支 `sharpe = 0.0` 与 qlib 路径方向性分歧（恒定正收益 qlib 数值给 ~1e16 正 IR，fallback 给 0.0——CI 无 qlib 走 fallback 即假红）。修复：零波动保号（正漂移 +inf / 负漂移 −inf / 零 0.0，与 qlib 可互换是本封装契约）+ 对称回归用例 `test_negative_drift_zero_vol_has_negative_ir`。无 API JSON 消费面（仅惰性再导出+测试），inf 无外泄路径
- **修改清单**（测试 5 文件 + 代码 3 文件，+~210/−12）：`python/cquant/datahub/connectors/realtime_connector.py`（B3）、`python/cquant/factorlab/evaluation.py`（B2 两处 cast）、`python/cquant/qlib_bridge/evaluator.py`（零波动保号）；`test_qlib_routing/bridge_compat/evaluation/bridge_evaluator`（A 组）、`test_ext_indicator_refresh_api`（B1）、`test_external_indicator_visibility`（B2 回归）、`test_realtime_connector`（B3 回归）
- **验证**：①本地 cQuanty（qlib 在）：七文件 93 passed（含 3 新回归）；全量 unit 2817 nodeids 0 红 + coverage 68.09% ≥ 60 门禁（改动前基线跑 + evaluation.py 改后终跑双确认）；改动文件 ruff 0 红 + mypy（Q1 钉版 2.4.1）Success ②ci-sim（run 300 复刻环境）：七文件 **67 passed + 26 skipped（skipif 带原因）0 红**——B1/B3 在超集漂移环境（fastapi 0.168/pandas 3.1.2）即已验证，B2 在钉版复刻环境验证；A 组 fallback 路径（bridge_evaluator 全文件）无 skip 全过 ③B3 另以 `future.infer_string` 模拟 pandas 3 行为在本地双验证（None-df 原失败形态 + 显式 nan 形态）
- **CI 预期**：run 300 的 17 例失败全部消失（A 组 12 → skip 带因；B1 ×3/B2 ×1/B3 ×1 → 修复后转绿）；rust parity ~32 例由 Lead ci.yml 的 cquant_py 构建收口；无新增风险面（三处代码修复均为防御性收窄：nan/Decimal/零波动都是「原路径碰巧正确」的隐患收口）
- **遗留建议（上报 Lead，不在本卡 owned_files）**：environment.yml 三个漂移口钉版或上界——`pandas`（2.x 系钉 2.3.3 或显式接受 3.x 后全量复验）、`fastapi`/`starlette`（钉 0.115.x/0.46.x 或升级适配 `_IncludedRouter` 拓扑后全量复验）、`scipy`（钉 1.15.x 或接受 1.18+ 依赖 B2 修复已在）。本卡修复对钉与不钉两态均成立（防御性），钉版只是消除下一轮同类漂移
- **关联**：任务卡 `docs/plans/2026-12-15-ci-t1-platform-diff.md`（验收勾选）· run 300/301 · duckdb/polars 钉版先例（ff18622）· Q1 质量批

---

## [2026-12-14] L2-T3b：L2 监控看板——/l2/* 端点 + L2MonitorPage 三区 + 60s 轮询 + M4 告警接线（类型: feature）

- **执行**：web-engineer（worktree agent-ae5e093728981d800）· 依据任务卡 `docs/plans/2026-12-14-l2-t3b-monitor-impl.md` + 设计规范 `docs/design/2026-12-14-l2-monitor-page.md`（T3a，463 行契约对表开工）
- **变更**（17 改 + 7 新）：①**端点** 新 `python/cquant/api_server/routes/l2.py`（~470 行）三端点对表设计 §5——`GET /l2/sentiment/overview`（市场级五键全量 series ≤240 点/键 + `threshold=0.8`/`alert_z=2.0` 服务端常量透出）、`GET /l2/flows/ranking`（监视池截面 + `rank_now`/`rank_lookback` 端点现算：cutoff=as_of−lookback_bars 分钟处各资产 M1 最新值再排名，数据不足 null）、`GET /l2/flows/{asset_id}`（六键恒在不省略 + price 昨收基准 pct_chg，昨收 1d 表→分钟湖兜底，miss 前收整段 price 走空不造 0——设计 §11-4）；PIT 全端点 `available_at <= now` 闸门 + 单交易日限幅（防全表扫）；`market_status` 后端 calendar 推导（open/lunch_break/closed，不可用退化工作日）；**stale 判定下沉服务端**（设计 §11-2 推荐采纳）：`is_stale` = 盘中 ∧ now−available_at>5min，服务端自比消除客户端时钟偏移，收盘/非交易日/历史日期永不假警报；注册点 `app.py` 两行（import + include_router）②**告警接线（M4→AlertsPage）** `alert_checker.py`——`RULE_TYPES` + `check_l2_divergence`（读 gold 表当日 M4 最新值==1 的成员股；`meta_alert_history` 增 `deep_link` 列 ALTER IF NOT EXISTS 迁移 + `_save_alert` 扩参 + history SELECT 透出；同 rule 同资产同日精确消息去重——CN 日界在 Python 侧判（DuckDB VARCHAR/TIMESTAMP 比较丢时区的坑，naive 值必须按 UTC 解释）；**G4 配置面诚实**：不暴露 window_bars/sigma_k 表单项——M4 是引擎侧预计算（窗口在 l2_indicator_refresh 锁定），检查器无法按规则参数重算，填了没用的配置宁可隐藏（对设计 §2.5 的偏离，已声明）③**前端页面** 新 `web/src/pages/L2MonitorPage.tsx` + `components/l2/` 七文件（FlowTriPanel/IntraDayPriceLine/ZeroSplitAreaChart/DivergingBarChart/CompositeZeroLine/ZScoreCell/DivergenceMarker/triData/format）——三区 IA（A 情绪条带永不折叠 / B 资金榜 xl 以下折叠 chevron+localStorage+无选中自动展开 / C 个股三联 `syncId` 同步光标 + M4 ▲ 形状标记 + D1 brand 虚线开关）；60s react-query 轮询静默刷新（`keepPreviousData`、图表不重挂载、时间戳 200ms motion-safe 透明度脉冲）；选股状态入 URL query（asset/watchlist/mode，deep-link 纪律）；三态齐备（骨架预留高度/空态带原因枚举/stale 横幅旧数据保持可见）；色盲双保险全量落地（红绿值一律 +/− 前缀、方向标记带 ▲/▼ 形状、D1 虚线 vs M2 柱线型区分）④**原语扩展（设计 §8.2 落地项）**——`DataState.isStale/staleText`（横幅叠加不清数据）、`DataTable` 键盘行激活（tabIndex + Enter/Space，Zone B 选股键盘主路径）、`MetricCard.tone`（up/down/neutral 金融语义，与 warn/good 系统语义文档分离）、`SparkLine` 默认色改 `var(--brand-500)`（修 dark 侧 4.63:1→5.95:1）、`StatusBadge` 市场状态条目⑤**AlertsPage 最小接入**——history 条目 deep_link 渲染为 Link（跳回三联现场）+ PARAM_FORMS 增 l2_divergence 两项（asset_id 留空=监视池全量/watchlist）
- **口径语义锁（设计 §11-1，测试注释+断言双锚）**：`main_net_inflow_1m`=vendor **累计**口径（断言 [100,300,600,1000] 单调不减，直接画即累计线）；`main_net_ratio_1m`=**bar 级**口径（断言恒 1/3 净额/额，误当累计画即红）
- **验收**：后端 `test_l2_routes.py` 16 测试（契约快照黄金值/空态完整外层 200/limit 后截/PIT 三端点未来行排除/422 非法 date/404 未知池/告警 deep_link+去重+单股模式）+ `test_alert_enhancement` 23 全绿；ruff check 0 红 + mypy（l2.py+alert_checker.py）Success；前端 vitest 全量 45 文件 269 测试全绿（L2MonitorPage 11：三区/S 卡/D3/alert 令牌/行点击挂三联/键盘 Enter/momentum 客户端重排/三种空态原因/stale 横幅/轮询 60s 恰一次+unmount 零泄漏/warmup 注记）+ `tsc --noEmit` 0 错 + `npm run build` 通过；i18n zh/en 3033=3033 全平齐（新增 45 键=设计 44+DataState stale 兜底 1；设计稿单花括号 `{time}` 修正为 i18next 双花括号 `{{time}}`——单括号不插值是运行时实测抓出的）
- **设计偏离声明（4 处）**：①S 卡未用 MetricCard 本体（无 sparkline/紧凑条带 slot）——页面内联紧凑卡，着色/告警左边条用同一令牌映射（`text-price-up`/`border-l-4 border-warning`，后者按设计 §2.4 令牌而非 MetricCard.warn 的 red-400）②告警表单项砍 window_bars/sigma_k（G4 诚实，见上）③StatusBadge 增 pre_open 条目（设计 §8.2-3 要求）但端点只发三值枚举（§5.1 契约）——pre_open 为前向兼容④图表 aria-label 为资产+指标级摘要（设计 §10 的首尾/极值全量摘要降级为 MVP 级）
- **关联**：前置 L2-T2（`f884c8b`）/ 设计 L2-T3a（`4588f05`）· 后续候选：240×5×60s DOM 成本实测（设计 §11-3 降级预案：sparkline canvas 化或 120 点降采样）、M4 告警进每小时 alert 检查的实盘凭证复验

---

## [2026-12-12] L2-T2：L2 指标引擎 v1——gold_l2_indicators + 首批 S/M/D 指标 + D4 日聚合 S2 桥（类型: feature）【双 worker 顶段冲突先例——Lead 合并时解序】

- **执行**：data-engineer（worktree agent-a28330c891a79d448；合成湖先行，真实数据复验凭证后补）· 依据侦察 §2/§3.2/§5.1 L2-T2 行
- **变更**（4 改 + 2 新，+~2200 行）：①**DDL** `sql/duckdb/gold.sql`——`gold_l2_indicators`（PK (indicator_key, asset_id, ts)，`available_at TIMESTAMPTZ` PIT 列，市场级 `__MARKET__` 哨兵）+ `gold_l2_indicator_catalog`（元数据注册表，M 族标 `source='ifind_vendor'`——侦察 V4 vendor 口径审计链落点）；管道侧 `ensure_l2_tables` 同源防御性补建（S2-T3 tags 迁移教训：存量库不依赖下次 initialize）②**指标引擎** 新 `datahub/pipelines/l2_indicators.py`（~1100 行）：`L2_INDICATOR_REGISTRY` 一处定义三处消费（计算/元数据/审计）；首批 11 个分钟指标——S 族 `ad_ratio`/`limit_bust_rate`/`amt_hhi`/`vol_percentile`（市场级，纯 prices 派生零配额）、M 族 `main_net_inflow_1m`（vendor 分时 1:1 透传）/`main_net_ratio_1m`/`flow_zscore_1m`/`main_price_divergence_1m`/`active_buy_sell_ratio_1m`、衍生 `main_buy_amt_share_1m`/`sentiment_flow_composite_1m`；主入口 `run_l2_indicator_refresh(catalog, start, end)`（读 `silver_prices_1min`/`silver_fundflow_1min` 视图 → warmup lookback → 计算 → R3-P0 Arrow 快路径 UPSERT）；PIT 消费闸门 `load_l2_indicator_series`（`available_at <= as_of`，同 external_loader 硬约束模式）③**D4 日聚合 S2 桥（零桥侧新代码）**：`l2_main_net_inflow_1d`/`l2_main_buy_share_1d`（个股级）+ `l2_ad_ratio_1d`（`__MARKET__`）→ `silver_external_indicators(source='l2_derived', rule B)` + catalog 注册 → identity factor 自动装配 → `/factors/available` status='external' → sort_factor/StaticTopN 全链④**调度** `l2_indicator_refresh` job 日 19:00（排 fundflow_ingest 18:50 后；纯湖内派生无凭证前置；湖空 skipped 留痕、对账失败 G5 显式上抛记 failure）
- **行数对账（G5 执法）**：每指标 `expected(输入覆盖恒等式) == written + skipped_structural + skipped_null`，失衡抛 `L2IndicatorReconciliationError`；计算函数统一返回 (输出帧, 被跳过键帧)，skip 帧过滤到输出窗口后计数——warmup 日/M4 窗口 warmup/M5 零分母/S2 无触板分钟/S1/S4 无前史日全部显式进桶，任何静默丢行（含 join 孤儿、null 值）必然打破恒等式报错；对账明细逐指标写入报告（合成湖 3 股×2 日×4 bar 样例：11 指标 expected 8/8/8/8/24/24/24/24/22/24/8 全平，rows_written=165）
- **公式偏离声明（4 条，均同步进指标元数据 description）**：①S1 纯涨日分母地板 1（DOUBLE 存不了 inf）②M5 主动买卖比 = 跨 特大+大+中 档加总（侦察写"原生两列"，湖 25 列契约只有分档列，口径等价实现自加）③D3 等权 1/3 + 日内 expanding z（草案未给权重/窗口；expanding 防分钟面日内未来泄漏）④M4 输出 0/1 告警序列、窗口未满不产出
- **开发期真 bug 修复 2 个（测试黄金值抓出）**：①`vol_percentile` 平均秩比较方向反了（数"前史>今日"而非"前史<今日"——tie 用例漏检、非 tie 用例即翻）②M4 滚窗 `.over()` 表达式在 filter 之后求值（过滤后组内 <W 行窗口永不满 → corr 全 null → 告警恒 0）——over 表达式必须先算后滤
- **验收（40 新测试 + 3 桥侧扩展全绿）**：黄金值逐指标手算断言（S1 [1,2,2,3]/S2 [1.0,0.5,0.5]/S3 =350000/810000/S4 平均秩 [0,0,0.75,0.5]/M1 透传/M2 1/3·2.0·0.6/M3 statistics 独立复算/M4 corr=−1 纯函数/M5 3.0+零分母 skip/D1 0.5·1.5·0.3/D3 expanding z 逐 bar）；**PIT**——整批 available_at=刷新时刻非数据 ts/造未来行 as_of 截断/回补后写胜出/桥侧 03-08 行 available_date=03-11>end 被排除；**__MARKET__ 边界**——S 族+D3 全哨兵、M 族无哨兵、`l2_ad_ratio_1d` 数据在但 identity factor 装配排除（D1-A）；**S2 桥 e2e（L2-T1 mock 摄取合成湖）**——物化值==湖内日终 timeline（3 股×4 日 12 行）、`/factors/available` 含 `l2_main_net_inflow_1d`（status='external'+is_external+materialized+source_type='l2_derived'）、StaticTopN sort_factor Top2 与湖内排名一致（long/strength>0 非零信号）；G1：ruff check（repo 配置含 I 规则）改动文件全绿 + mypy 2.4.1 管道/调度模块 exit 0；全量 unit exit 0（lastfailed 空，coverage 67.77% ≥ 60% 门禁）
- **诚实例行**：①邻域两文件（data_scheduler.py/test_external_identity_factor.py）HEAD 存在 ruff format 债与 1 处 I001——本卡只做纯增量改动 + 修 I001 一行，不顺手重排存量（CI 只执法 `ruff check python/cquant`；格式债留独立卡）②防御 DDL 与 gold.sql 列同源但不含索引（索引是性能非正确性，存量库走 initialize 补）③`vol_percentile` 前史 join 是 O(分钟×N)——生产全市场 2 年量级的优化是 L2-T3 看板卡的事
- **凭证后补验收（不阻塞）**：真实 fundflow 湖上指标快照复验；vendor 口径六档加总恒等式（V4）抽验
- **关联**：`docs/plans/2026-12-12-l2-t2-indicator-engine.md`（验收全勾）· 前置 L2-T1（`2c70132`）· S2 桥（S2-T1/T2/T3）· 后续 L2-T3 看板（`/l2/*` 端点 + L2MonitorPage）

---

## [2026-12-16] CI 全绿战役收官：双 Job 首次全绿——六层洋葱逐层剥除（类型: fix，Lead 主导 + platform-engineer CI-T1）

- **终态**：run on `270a32e`（2026-12-16）**Python Lint and Test + Rust Lint and Test 双 Job 全步骤绿**——数周连红清零
- **六层洋葱**（每层 run 实证）：①ruff 434 错（Q1 清）②mypy 1706/732（Q1 钉版清）③**maturin build**：virtual workspace manifest 传给 maturin 的出生缺陷（`2da4843` 修，run 293 Rust 首绿）④**依赖不诚实**：9+1 包硬 import 未声明（`9bae098`/`ff18622`，第 10 个 openai）⑤**大版本漂移**：duckdb 2.0.1/polars 2.2.0（`ff18622` 钉 1.5.3/1.40.1，MyPy 首绿）+ jsonpath_ng 等 6 包（`2103c1d`，Unit Tests 收集层 34 连坐解除）⑥**平台差异 17 例**（CI-T1 `58f7c19`：pandas 3.1.2/scipy 1.18/starlette 1.10 三案——2 真 bug 修代码 + 拓扑适配 + qlib skipif 化）+ **rust parity 32 例**（python job 缺 cquant_py，`09a7826` 补构建步骤）
- **环境栈终局**（`270a32e`）：pip 段精确钉 numpy 2.5.5/pandas 2.3.3/pyarrow 17.0.0/fastapi 0.115.12/starlette 0.46.2 + scipy==1.18.1（**1.15.2×numpy 2.5.5 为元数据非法组合**——本地历史分层共存属走运，全新联合求解 conda/pip 双拒，runs c3e580e/b465247 实证）；**方法论沉淀：本地 pip 共存栈不可作为 conda 精确钉源；环境漂移四连病根除，升级一律独立卡**
- **过程事故（诚实记录）**：①Lead 误诊 quant-rust 为私有仓（实为交互式凭据提示假象）②Lead 编辑 ci.yml 时游离 `fi` 错位致一 run 假红（`225dead` 修）③精确钉→上界→pip 段三连试错
- **CI-T1 执行**：platform-engineer（worktree；429 限额与网络中断各一次，SendMessage 复活续跑）；ci-sim 复刻环境（pandas 3.1.2 等）为诊断资产保留
- **关联**：runs 279-282→300→`270a32e` · `docs/plans/2026-12-15-ci-t1-platform-diff.md` · 前置 Q1（`7eaac7e`）

---

## [2026-12-14] CI-MyPy 修复：9 个硬 import 未声明依赖补声明（类型: fix，Lead 夜班执行）

- **执行**：Team Lead（夜间自主模式；诊断-修复一体的小型运维修复，未派 worker）
- **根因诊断**（本地破案，无需 CI 日志）：全环境模拟两度失败（网络中断+llvmlite macOS 编译坑）后改用**mypy 包视角 diff** 脚本——扫描 `python/cquant` 全部顶层 import × 本地可导入性 × environment.yml 声明 × pyproject mypy overrides，命中 9 个「本地已装（历史累积）/硬 import 无守卫/environment.yml 未声明/不在 overrides」的包：python-dotenv（app.py 入口）/fastmcp（mcp_server）/slowapi（限流）/prometheus_client（middleware+metrics）/anthropic（ai_advisor providers）/psycopg（postgres backend）/weasyprint（PDF 路由）/jinja2/starlette（显式化）。CI 全新环境（environment.yml 变更使 micromamba cache-environment 缓存键失效后重建）缺包 → mypy `Cannot find implementation` → run 292/293 Python job MyPy 步骤红而本地恒绿——**Q1 pyyaml 同类病（依赖不诚实），同修法：声明**
- **变更**：environment.yml pip 段 +9 包（每条带 import 位置注释，本地版本作下界参考）
- **验证**：本地 mypy 389 文件 exit 0 不变；CI 实证观察中——首观察 run（`9bae098`）双 job 均红但含环境性疑点（actions 被强制 Node 24 + Rust submodule 初始化这类基础步骤也失败，且 rust 指针确认未动 `2da4843..HEAD` 零变更）→ 本条目提交重触发干净 run 复核；若仍红则待用户（admin）贴 MyPy 步骤日志终审
- **关联**：Q1（pyyaml 先例）· run 292/293 · 监控命令链存 `/tmp/ci_watch.log`

---

## [2026-12-12] R3-P1：ctx 构建单遍化（逐日 filter → 全帧一次 group_by）——冻结区位级等价重构（类型: perf）【merge 由 Lead 排序置顶】

- **执行**：backtest-engineer（worktree agent-aa8836b941ae00120）· 依据 R3 报告 §2.5/§6.2 P1（5.9× 对照）
- **变更**（4 文件 +~470/-~60）：①`engine.py`——S15/S16 涨跌停旗标表达式**原字提取**为 `_tradability_flag_expressions()`（`_build_tradability_today` 逐日路径与单遍路径共享同一表达式源，结构性防漂移）；新增 `DayCtxCache` + `_precompute_day_ctx(prices, dates)`：调仓日收窄的单遍全帧表达式 + `partition_by(trade_date)` + 一次 suspended `group_by` + 全局 limit_pct_map（替代每调仓日 72 次 `filter(trade_date==td)` 全帧重扫 + 每日 5000 次 `get_limit_pct` Python 调用）；`_generate_day_signals` 增可选 `day_ctx` 参数（O(1) dict 查表；standalone 调用保持逐日回退路径）；`_run_impl` 调仓日历前置 hoist（纯函数前置，循环读同一 list——cache miss 结构性不可能）②`engine_rust.py`——rust 路径 rebalance_days 处同建 cache 传入③**闸门基建修复**：perf_equiv 夹具采集点 `_build_tradability_today`→`_generate_day_signals`（引擎不再逐日调用前者，原采集点静默记录空集使闸门失效——「实现正确接线不全」病灶的闸门侧镜像；夹具内容语义不变，committed parquet 未动）④新增 `test_day_ctx_precompute_equivalence.py` 14 项位级闸门
- **位级闸门（唯一验收标准，全绿）**：①tradability 逐日 `.equals()`——对照实验 5000×680 帧 73/73 调仓日全等（含 ctx slice 逐日全等）+ 单测乱序帧/引擎排序帧/NaN 四边界（close/prev/high/low）/新上市/首日/prev 列缺失 fallback/dates 子集契约/空日期守卫（顺带修掉 polars 空 map `replace_strict` 丢 return_dtype 的类型陷阱）②S15/S16——`test_tradability_vectorized` 冻结 fixtures 逐位复现 + `test_perf_equivalence_baseline` 生产装配（DSL python/rust-fill 双路径）三工件（tradability/fills/nav）与 committed parquet `check_exact=True` 全等 + `test_tradability_env_independence`/`test_tradability_filter`③`test_ctx_incremental_equivalence` 通过（现自动走 cache 路径）④双引擎 parity 23+6 xfail + rust parity 63（engine 27/fill 19+）⑤**G3 双引擎 digest**：真实 BacktestRunner.run python/rust 双路径 × 改造前后，gold_signals/fills/positions/portfolio_snapshots 四表 sha256 全等（run 级随机列排除口径较 P0 增补 `signal_set_version`（=run_id 字面量）与 `snapshot_id`（内嵌 run_id））⑥engine.run 级 cache vs no-cache（monkeypatch 禁用）NAV/fills/positions/ctx 快照逐位一致
- **性能（同机同种子）**：5000×680 逐日 1.224s → 生产单遍 0.133s（**9.2×**；报告口径「现状 1.1s」本机复现 1.175-1.234s 吻合；报告的单遍 0.190s 为全 680 日形状，本实现调仓日收窄后更优）；det bench 5000×500 signal_ctx 段 **1.306s→0.230s（-82%，≤0.3s 达标**，含 StaticTopN 策略侧 features filter；kernel/persist 噪声内）
- **基线重录（预期内移动留痕）**：`backtest_rust_det.json` anchor `r3p0_arrow_batch_persist`→`r3p1_ctx_single_pass`——signal_ctx 5000×500 **1.7196→0.1776（-90%）**、500×250 0.2666→0.0499；kernel/persist 分段与 row_counts 逐项不变（同确定性负载）；门禁 3 连跑 PASS（run wall ±9% 内）；signal_ctx 段现低于 0.3s 门禁下限转为只记录（改进的自然结果）
- **测试**：全量 unit（含新增 14）+ parity 0 红；ruff/mypy（Q1 钉版）双绿；rust 子模块零改动；未触碰生产 catalog
- **诚实声明**：①对照实验的「现状」侧在 HEAD 代码上实测（1.224s），非报告原值 1.124s（机器噪声内，同数量级）②报告 5.9× 的单遍侧为全 680 日 group_by 形状，本机复测该形状 0.596s（2.1×）——生产实现采用调仓日收窄形状达 9.2×，两者均位级等价，差异全部来自工作量收窄而非语义③`_generate_day_signals` 喂策略/引擎的逐日帧内容逐位不变（ctx slice/ Drop 语义原样）
- **Lead 独立复测**：14 项位级闸门 + 冻结 fixtures（tradability_vectorized/perf_equivalence_baseline）+ ruff/mypy 双门禁复跑全绿；采集点迁移 diff 亲审（hook 换 `_generate_day_signals` 取 `ctx.tradability` 同语义工件，正确）
- **关联**：`docs/plans/2026-12-12-r3p1-ctx-single-pass.md` · 前置 R3-P0（`608cb4f`）· 后续 R3-P2（MF 信号形状，未立卡）

---

## [2026-12-12] L2-T1：资金流数据集接入——fundflow 湖 dataset + 监视池 + dataVol 口径探针（类型: feature）

- **执行**：data-engineer（worktree agent-ae15429d81cc8c150；mock 先行，真实数据与口径结论凭证后补验收）
- **变更**（9 改 + 7 新，+~2600 行）：①**connector** `fetch_fundflow`（THS_HF 25 资金流指标列：`large_amt_timeline` + 主动/被动 × 特大/大/中 × 买/卖 × 量/额；vendor 笔误拼写 `possitive_*` 1:1 保留保审计零映射）；`indicators` 子集面（V1 口径实验：先 1 指标再 25 指标）；mock 确定性合成（blake2b 稳定种子跨进程可复现、13 档量拆分六档加总 < 总量、`large_amt_timeline` = 特大+大单主动净买额日内 cumsum 与 M1 公式一致）+ `datavol_multiplier` 计量倍率模拟②**湖 dataset 泛化** `LakeWriter` 全链 `dataset=` 参数（分区路径/manifest/视图/锚），`DATASET_REQUIRED_COLUMNS` 列契约注册表（缺列 G5 拒写）；fundflow 分区 `silver/fundflow/freq=1m/year/month`，视图 `silver_fundflow_1min`（量 BIGINT/额 DECIMAL(24,2)）；`manifest_rows(freq)` 单参向后兼容默认 prices；fundflow 增量锚独立于 prices③**回灌三件套**：CLI `fundflow-ingest`（`--scope watchlist|all` + `--watchlist`；`--mock` 缺省透传 None 让 `CQUANT_IFIND_MOCK` 生效——修正 store_true 截断 env 回退）、API `POST /datasets/fundflow-ingest`（异步 job）、scheduler `fundflow_ingest` 日 18:50（凭证/池空 skipped 留痕，预算 env `CQUANT_FUNDFLOW_INGEST_BUDGET` 默认 100 万/日）；dry-run 报告双口径配额当量（按行 vs ×25 指标行——V1 裁决输入）④**监视池** `WatchlistStore`（catalog 持久化 `meta_watchlists`/`meta_watchlist_members`，DDL 归位 meta.sql；默认池 ≤300；容量整批拒绝不留半批）+ 7 个 REST 端点（**路由序修正**：移至 `GET /{version_id}` 通配之前避免 404 遮蔽——FastAPI 注册序陷阱）⑤**dataVol 口径探针** `run_datavol_probe`：API dataVol（quota 记账）vs manifest 行数 vs 视图 COUNT 三方对账，偏差 >1% strict 抛 `FundFlowDataVolMismatchError`（G5）；`datavol_per_row` 口径判读（≈1 按行 / ≈25 指标×行 / unknown）；湖完整性检测（分区文件外力改动 → view vs manifest 失配检出）
- **验收（mock 段全勾）**：新增 63 测试（connector 18/lake 10/ingest 15/watchlist 14/probe 6）全绿；**G3 端到端**一条链断言（ingest → hive 分区落盘 → manifest 血缘 → 视图 COUNT → `JOIN silver_prices_1min USING (asset_id, ts)` 键全对齐 2400=2 股×5 日×240 + 指标面抽查）；**封版 tripwire**（prices parquet 字节 SHA-256 + mtime_ns + manifest 行含 content_hash/written_at 三重零变化断言 + dataset 子树物理隔离）；探针 mock 验证（倍率 1 → ok/per_row=1/by_rows；倍率 25 → 2400% 偏差 strict 拒 + basis hint `by_indicators_times_rows`；删分区文件 → view_vs_lake 检出）；G1：ruff 0.17.6 全仓绿 + mypy 2.4.1 改动文件全绿（`WatchlistStore.list` 方法名遮蔽内建 list 类型的 valid-type 错误——改名 `list_all`，Q1 钉版执法价值的即席例证）；全量 unit exit 0（2740 收集 / lastfailed 空 / coverage 67.40%）；CLI 冒烟（dry-run 双口径报告 + tmp 湖实跑 1200 行落盘视图 true）
- **凭证后补验收（不阻塞）**：真实回灌监视池一周三方对账；**dataVol 口径结论落档**（任务卡探针档案表空栏待填）→ 全市场 vs 池化升级决策（Lead+用户）；真实核对项：vendor 指标名/量列小数/-4304 行数与指标数关系
- **关联**：`docs/plans/2026-12-12-l2-t1-fundflow-ingest.md`（验收勾选+探针档案）· 侦察 `docs/research/2026-12-11-l2-indicator-platform-recon.md` §2.2/§3.2 · T1-A 地基（`ec2ed79`）· 后续 L2-T2 指标引擎 / L2-T3 看板

---

## [2026-12-12] Q1：ruff/mypy 钉版本 + 漂移清零——G1 门禁可信度修复 + 9 项真 bug（类型: quality）

- **执行**：platform-engineer（worktree；429[1308] 限额中断后 SendMessage 复活续跑）+ Team Lead 独立复测
- **变更**（223 文件 +1338/-945）：①**钉版本** `ruff==0.17.6`/`mypy==2.4.1`（environment.yml + pyproject dev 组；CI micromamba cache-environment 缓存键含 environment.yml 内容→旧缓存自动失效重建，三方同版本根除漂移）②**ruff 1706→0**：配置级豁免全带理由（E501×434 归 formatter 批/ANN 组基线化/B904/B905 等）、冻结区 per-file-ignores 仅风格规则、自动修复 642、冻结区手工 F401×25（纯名字 import 零行为）、站点级 noqa×9 全带码（含 DuckDB replacement scan 假阳性防误删）③**mypy 732→0**：stubs 补装（pandas-stubs 等 4 项，连带 pandas 2.2.0→2.3.3 修 numpy 2.5 ABI 断裂）、overrides 20 组、`disallow_untyped_defs=false` 基线化 214 项（Q2 ratchet 候选）、带码 ignore×199（warn_unused_ignores 保证 stale 自动暴露）④**401 根因收口**：worktree 嵌套主仓目录 → `app.py load_dotenv()` 上扫主仓 `.env` 的真 `CQUANT_API_KEY` → strict 误激活——`tests/conftest.py` 会话级置空（test_auth_strict monkeypatch 不受影响，CI 无 .env 本就不受影响）
- **真 bug 修复 9 项**（lint 债里挖出）：因子相关性端点 500（`polars.Series.corr` 不存在→`pl.corr`+回归测试×2）/ `portfolio_ledger.get_nav` qty NameError（有持仓必崩）/ news 异常分支缺 logger 自崩 / **S2-T3 tags 迁移缺口**（run INSERT 含 tags 但 `_ensure_run_schema_extensions` 漏防御行→legacy 表 Binder Error，git archive 原始码复现证实非本批回归）/ scoring winsorize 长度校验 500→422+3 例 / cn.py `is_trading_day` 死代码双定义 / deps activate_job 守卫收窄 / B023/F841 等 34 项零行为 / pyyaml 打包声明缺口
- **验证**：worker 全量 2648 passed/39 skipped/7 xfail/0 failed + parity 22 绿；Lead 独立复测 ruff/mypy 双 exit 0 + **冻结区 12 文件 hunk 逐条审计（全部 type-ignore/注释级零行为）** + 定向抽验双 exit 0 + 全量复跑（1 例 TestClient setup 伪影：与 R3-P0 worker 全量套件同机并发所致，隔离重跑绿——Q1 worker 早前也报过同型伪影）
- **移交 Lead 裁决**（8 项摘要）：regime_timeline None 语义（冻结区领域决策）/ event_engine 累积器缺口（框架阶段引擎复活前须补）/ vector_lance no-op 首用 AttributeError / ai_advisor str-bytes×5 / B905/B904 逐点 strict 化 / 注解债务 214+ANN（Q2 ratchet，top3: api_server 86/qlib_bridge 43/backtest_vector 35）/ **rust job maturin build 预存失败（main CI 连红 run 279-282 的另一半，需独立卡）** / 199 处 ignore 的 stub 精度 ratchet
- **环境知会**：本地 cQuanty 顺带升级 pandas 2.3.3/numpy 2.5.5（与 CI 全新解析一致）
- **关联**：`docs/plans/2026-12-10-q1-lint-type-quality.md`（验收全勾）· 四层质量模型「偿还」层首卡

---

## [2026-12-12] R3-P0：持久化 Arrow 批量写 + rust det 基线（类型: perf）

- **执行**：backtest-engineer（worktree agent-a678be889621f8b48）+ Team Lead 验收
- **变更**（8 文件 +~700：`duckdb_backend.py`/`backend.py`/`catalog.py`/`postgres_backend.py`/`run.py`/`bench_common.py` + 新增 `benchmark_backtest_rust.py`/`test_upsert_batch_equivalence.py`）：①`Catalog.upsert` 双路——`rows` 兼收 tuple list（executemany 原路径不动）与 polars DataFrame（**Arrow register + 单条 `INSERT OR REPLACE ... SELECT`**）；批内重复冲突键先按 conflict_columns dedup keep="last"（实测 DuckDB 单语句 OR REPLACE 对批内重复 PK 保留首见行 ≠ executemany 的 last-wins，dedup 后两路完全一致）；postgres 后端 DataFrame→tuples 归一（保持其 ON CONFLICT 语义）②`_persist_signals`/`_persist_fills`/`_persist_positions`（gold_positions 部分）改向量化帧直写；**S1-T8 遗产保持**（`_GOLD_FILLS_COLUMNS` 清单派生 + `_ensure_fills_schema` 迁移 + B2 失败盖戳路径全不动，失败入口仍是 `Catalog.upsert`，既有 monkeypatch 测试零改动通过）；快照级小表（portfolio/risk 系列/run 行/signal_details）按卡不动③P4：`scripts/benchmark_backtest_rust.py`——**真实 BacktestRunner.run 装配**（非代理）分段计时（load/signal_ctx/rust_kernel/逐 `_persist_*`），dispatch≠rust 即 fail（G5 防静默回退）；canonical 基线 `configs/benchmarks/baseline/backtest_rust_det.json`（anchor 2026-12-12_r3p0_arrow_batch_persist）；`bench_common` 第三类 kind + `min_gate_value` 下限（亚秒分段抖动主导只记录不拦截，既有门禁默认 0 行为不变）；perf-gate.yml（CI 门禁 5000x500 稳定档 + paths 扩 run.py/catalog/backends）+ bench-nightly.yml（全维度）接入
- **等价闸门（本卡核心，非「差不多」）**：①单测 12/12——批量 vs 逐行 oracle 逐行逐值一致（含 NULL/0/NaN/unicode/2e9 qty 边界）、列序锁定、空帧 no-op、单行、同键重放不翻倍、批内重复 last-wins、冲突键覆盖、`raw_close None/0→NULL`、positions None 权重→NULL 而 signals None→0、失败路径 monkeypatch 拦截②G3 双路径 digest——真实装配（DSL 含 fills+风控）python/rust 双引擎 × 改造前后各跑一次：**gold_signals/gold_fills/gold_positions 三表 sha256 逐行一致（两引擎 × 两版本共 4 组全等）**；fill_id/run_id/created_at 为 run 级随机列按口径排除（distinct 计数校验）③同进程 A/B——单次 run 结果经生产批量写 vs 逐行 tuple oracle（run.py@HEAD 逐字复刻）双库落盘，三表 row-for-row `equals()` 全等（两引擎）
- **性能（同机同种子，rust 路径 StaticTopN top50 周频）**：5000×500 持久化段 **59.10s→1.216s（-98.0%）**——fills 33.06→0.126s（262×）、signals 13.89→0.030s（463×）、positions 11.43→0.357s（32×，余为不动的小表聚合）；全链 wall **69.81→9.90s（-86%）**；引擎各段无回归（kernel 0.285→0.274s/ctx 1.62→1.41s 噪声内）。500×250：持久化 27.92→0.55s，全链 28.49→1.09s。剩余 1.2s 为快照级小表（卡内显式不动）
- **测试**：新增 12 + 邻域 44/44（fills_persistence/fills_schema_migration/gold_positions/risk_data_layer/signal_details_endpoint）+ 全量 unit 0 红；既有 perf-gate（backtest_det 基线）PASS；rust det 门禁 3 连跑 PASS（5000×500 段 ±16% 内）
- **诚实声明**：①跨版本 digest 对比发现 snapshot 级表（portfolio/risk_snapshots/metrics）存在**先于本卡的 run-to-run 浮点漂移**（同代码两次运行即不同——DSL 评分/NAV 累加的浮点和顺序效应，与写通道无关；A/B 同结果对照即为此设计）；②`gold_bt_signal_details` 存在**先于本卡的 python↔rust 跨引擎差异**（同值集在不同资产上的置换，疑似 detail 捕获时点不同——建议独立卡调查）；③CI 与录制机型差异的 wall 失真沿用 perf-gate.yml 既有重录规程；500x250 档 wall 抖动 ±30% 故 CI 只门禁 5000×500
- **关联**：`docs/plans/2026-12-11-r3p0-persist-batch.md` · 依据 `docs/research/2026-12-10-r3-migration-assessment.md` §6.2 P0+P4 · 后续 R3-P1（ctx 单遍化）

---

## [2026-12-11] L2 指标平台侦察——数据面三档钉死 + 指标矩阵 + 架构推荐（类型: research）

- **执行**：data-engineer（worktree，只读调研零生产代码；429[1308] 限额中断后 SendMessage 复活续写）+ Team Lead 验收（结构/证据链/三档结论抽验）
- **交付**：`docs/research/2026-12-11-l2-indicator-platform-recon.md`（272 行，13 处「待凭证验证」标注，量级估算附计算过程）
- **闸门结论（数据面）**：①**逐笔成交/逐笔委托不存在于 iFinD 任何已文档化通道**——HTTP 手册 v2.1（43 页关键词 0 命中）+ MCP 55 工具 + SuperMind 数据目录三源独立复核；SuperMind `get_tick` 实为五档快照（同花顺语境 tick=快照）；仅剩 DataFeed Level-2 表单/机构定制两条无文档线下渠道（待商务确认，大概率是十档深度 feed）；**冰山单走 QMT 换源（xtdata l2order/l2transaction/l2orderqueue 已文档化），不做 iFinD 幻想依赖** ②**重大利好：THS_HF 分钟线原生 25 个分档资金流指标列**（主力净流入分时 + 主动/被动×特大/大/中×量/额）——天眼族 Tier A 原生可算无需近似 ③T1 调研「五档」修正为**十档**（THS_SS 历史 + THS_RQ 实时）
- **三档假设**：Tier A 仅分钟（+25 资金流指标）/ Tier B +十档快照（盘口/平均单笔解锁）/ Tier C 全量逐笔（换源 QMT）
- **指标目录**：5 族 19 项，逐项公式草案/数据需求/降级路径/量级；**冰山单明确不可降级**（需委托号+撤单标志事件流）；vendor 口径审计方案（六档加总恒等式抽验，湖内留原始列不预聚合）
- **架构裁决**：湖增 fundflow（月分区）+ snapshots（日分区）dataset；分钟指标落新表 **gold_l2_indicators**（TIMESTAMP 粒度+available_at PIT）；日频衍生**复用 S2 外部指标桥**（source='l2_derived'，零新代码全链）；看板 MVP 分钟轮询（react-query 零新依赖），盘口需求出现升 SSE；全流式不做（iFinD 无推送）
- **MVP**：Tier A + L2-T1（资金流接入含 **dataVol 计量口径实测**——最大风险项：若按指标×行计，全市场回灌配额当量 5.2 周→>100 周，主线作废）→ L2-T2 指标引擎+scheduler → L2-T3 L2MonitorPage；冰山单独立 QMT 线（L2-T5/T6）不阻塞主线
- **领域 owner 独立判断**：优先序 天眼>情绪>盘口>冰山；最大风险是 dataVol 口径非逐笔缺失；vendor 口径依赖为长期债（Tier C 自算口径替换，key 不变换来源）
- **关联**：`docs/plans/2026-12-11-l2-indicator-platform-recon.md` · 前置 T1-A（`ec2ed79`）/ T1 调研 · 用户愿景澄清（2026-12-11）

---

## [2026-12-10] R3：全面 Rust 迁移评估——裁决「维持混合」，建议 R3-P Python 内收尾（类型: research）

- **执行**：backtest-engineer（worktree，只读分析零生产代码改动）+ Team Lead 验收（结构/变更面/数字可复现性核查）
- **交付**：`docs/research/2026-12-10-r3-migration-assessment.md`（256 行，全实测：命令+环境+规模全标注，两档规模 5000×500/500×250）
- **关键实测**：①双引擎 headline——Python 162.68s vs Rust 2.35s（69.3×）确认 R2 成果；②**Rust kernel 已仅占全链 1-2%**；③真瓶颈是持久化——`iter_rows→executemany` 逐行 upsert（~3-4ms/行）占全链 **67.8%（MF 5000×500）~94%（500×250）**，同进程 Arrow 批量对照 0.025s（**~400×，纯 Python 内可得**）；④ctx 逐日 filter 72 次扫描 1.124s vs 等价单遍 group_by 0.190s（**5.9×——API 调用形状问题，非语言问题**）
- **裁决**：维持混合现状，不开迁移，不做「为迁而迁」的选择性迁移——P0-P3 形状修复全部 Python 内即可把 MF 5000×500 全链 17.6s→~2.6s（-85%）；迁移成本下限（63 决策点+位级闸门+双轨）无一组件收益可覆盖；ML/DSL/自定义回调结构性钉死 Python
- **替代交付**：R3-P 卡骨架（P0 持久化 Arrow 批量写→P1 ctx 单遍化→P2 MF 信号形状→P3 Breakout precompute spike→P4 rust det 基线）+ 5 条量化重评触发条件（频率上探/规模>5×10⁹ bar/P 落地后仍>60s/参数扫描吞吐/不可向量化策略形态）
- **Lead 附加裁决**：①P0 独立立项优先（68-94% wall 花在逐行写上接近体验缺陷，生产 WF 多 fold 正在按分钟支付本应毫秒级的写盘），P4 随 P0 同卡；②**分钟级是否进路线图为独立产品决策点**（T1-A 已回灌全市场 1min 数据；引擎当前日频形状，分钟级需要的是引擎重构而非性能卡）——提请用户裁决，勿以性能卡形式被动触发；③oracle 路径 price_matrix 10.5s 不对等（ML decline 场景成本）记入 backlog，低于 P0/P1
- **诚实声明**：持久化实测用临时空表 catalog（生产库存量下成本可能略高，方向不变）；Breakout 5000 档为 0 成交压力场景按上界口径引用；i7-9750H 单机（占比结构跨机稳健，绝对值平移）
- **关联**：`docs/plans/2026-12-10-r3-migration-assessment.md` · 前置 R2（engine_loop.rs）

---

## [2026-12-10] S2-T3：回测审计段供数——外部指标覆盖显示（类型: feat）

- **执行**：backtest-engineer（worktree）+ Team Lead 独立复测（新测试 15/15 + 邻域 16 文件 exit=0 + tsc 0 err + web 3/3）
- **变更**（9 文件 +908/-8）：①`run.py` 三路径供数（单段/WF/run_engine）——`_collect_external_indicator_references` 纯函数：regime 段 `indicators` 值为声明式外部引用；截面名（sort_factor/factor_weights/DSL score/combo 子策略，剥 `custom:` 前缀）与 `silver_external_indicators` DISTINCT indicator_key 注册表**求交后才计入**（内置因子同名不误报；打分模式跳过 sort_factor；DSL 策略跳过不被消费的 spec.sort_factor 默认值）；`_stamp_external_indicator_audit` 落 `tags.external_indicators={key:{source,source_type,rule,imported_at,coverage_from/to,level,n_assets?}}`（source 走 arg_max(updated_at) 语义）②**WF 父 run 行 tags 从恒 NULL 变为落盘**（本卡唯一既有消费方可见变更；list/detail 均防御式解析，前端 tags 本就可空）③detail 端点 `external_indicators` 结构化回传（tags 原样保留；损坏 JSON → 字段缺席不 500，G5）④`DecisionSummaryCard` `external_na` 占位符 → 真数据（`{key}：T+1 对齐，来源 X，导入于 Y`，rule A→T+0/B→T+1/null→unknown；覆盖范围+n_assets/市场级进 tooltip）+ i18n 7 键双语 + `ExternalIndicatorRefSchema` 类型
- **G3 冒烟**：真实装配 spec→BacktestRunner.run→DSL 策略→引擎→落盘→API detail 全链（run d8ddd257 completed，双 key 落 tags，API 回传一致）
- **G5 三态**：ghost regime key→全字段 null；catalog 表 DROP→rule/source_type null 数据面保留；数据表 DROP→回测照常 completed+warning，不误报截面引用
- **风险点/移交**：①`test_dead_config_honesty`（7）+`test_backtest_artifacts_smoke`（2）在 worktree clean 基线即 401 失败（auth 预存环境问题，stash 双向验证，建议 CI 或 `CQUANT_AUTH_MODE=dev` 复核）②ruff latest 对 main 报 1708 项 / mypy 1.14 报 686 项（版本漂移非本卡引入，environment.yml 无上界——建议后续卡钉版本）③run_engine 非 DSL 自定义策略对象内部的排序因子不感知（其装配面私有，语义边界已在报告声明）
- **关联**：`docs/plans/2026-12-10-s2-t3-audit-segment.md` · 侦察报告 §5 S2-T3 · 前置 S2-T2（`5842045`）

---

## [2026-12-07] S2-T2：外部指标可见性 + custom_http 体验 + IC 评估适配（类型: feat）【2026-12-10 补记】

> 补记说明：本条及以下两条（S2-T1/T1-A）合并时遗漏 CHANGE.md 登记，2026-12-10 评估中发现补录；证据以任务卡 + git 提交为准。

- **执行**：factor-engineer（主）+ platform-engineer（worktree；用户反馈驱动：「市场级已通但我没找到」+「通用化接入」）
- **变更**：①`/factors/available` 外部指标标注 `status='external'` → 前端 FactorSelector「外部」徽标；②custom_http 创建表单（URL 模板+方法+认证头 key-value 编辑器+提取规则预览）+ 三步 QuickStart 向导；③外部指标管理页 DataTab（列表/手动 refresh/预览/删除，`GET /external-indicators` + `DELETE /{key}`）；④IC 评估适配——外部指标 identity factor 走统一评估管道（**mean_ic=1.0 验证**，identity 直传语义）；⑤导入成功后使用引导（市场级→regime / 个股级→sort_factor 示例）
- **验证**：27/27 gates 绿（`5842045`）；i18n zh-CN/en-US 双语同步
- **关联**：`docs/plans/2026-12-07-s2-t2-visibility-eval.md` · 前置 S2-T1（`a5356ae`）

---

## [2026-12-07] S2-T1：个股级外部指标 identity factor 桥（类型: feat）

- **执行**：factor-engineer（worktree）
- **变更**：外部指标从 `silver_external_indicators` 直达特征面——①`factorlab/dag.py` materialize 挂 `_load_external_indicators`（**PIT 截断按 available_date ≤ end_date**，非 trade_date）；②catalog 扫描 DISTINCT indicator_name 自动注册 identity factor；③`ExternalIndicatorFactor` 仿 ValuationFactor（单列即因子，消费 ctx.extra['external']）；④物化并入 `gold_factor_values`（策略/打分/ML 唯一特征面）；⑤fingerprint 纳入外部指标内容摘要（UPSERT 改值→缓存失效）；⑥`__MARKET__` 行不进特征面（市场级走 regime，设计裁决 D1-A）
- **验证**：24/24 gates 绿（`a5356ae`）——含 PIT 未来行截断、TopN 持仓与值排序一致、缓存失效、零信号消除
- **效果**：`sort_factor='compass_active_cap'` 从零信号变为可用（用户原始诉求「指南针活跃市值」闭环）
- **关联**：`docs/plans/2026-12-07-s2-t1-identity-factor-bridge.md` · 侦察报告 `docs/research/2026-12-07-s2-indicator-landscape.md`

---

## [2026-12-07] T1-A：iFinD HTTP 连接器 + Parquet 湖地基 + 全市场 1 分钟回灌（类型: feat）

- **执行**：data-engineer（worktree；依据 T1 调研 `docs/research/2026-12-04-t1-ths-l2-research.md`）
- **变更**：①`datahub/connectors/ifind_http_connector.py`——refresh_token→access_token（7 天缓存自动刷新，-1305 日限保护）、令牌桶限流 600 req/min（-4400）、配额前后对账 1.5 亿条/周（-4302）、-4103 锁号指数退避+每日硬帽、凭证走 `CQUANT_IFIND_REFRESH_TOKEN`（无凭证 mock 模式 `CQUANT_IFIND_MOCK=1`）；②`lake_writer.py` Parquet hive 分区（lake/silver/prices/freq=1m/year=YYYY/month=MM，tmp+rename 原子写）；③DuckDB 视图 `silver_prices_1min` 统一查询；④1 分钟回灌管道——CLI minute-ingest + API 端点 + 调度 job
- **验证**：164 tests（`ec2ed79`，mock 全覆盖真实 API 路径）；G5 全错误显式
- **里程碑**：cQuant 分钟级数据能力地基；DB 评估路线 B（Parquet 湖）第一块砖
- **遗留**：T1-B L2 快照/逐笔回灌待用户 iFinD 凭证（付费 L2 权限待确认）
- **关联**：`docs/plans/2026-12-07-t1a-ifind-connector.md`

---

## [2026-12-06] B1：测试债清偿——全量单测 0 红收口（类型: fix/test）

- **执行**：backtest-engineer（worktree agent-a421063a0dc272f74；任务卡 `docs/plans/2026-12-05-b1-test-debt.md` 6 项逐项处置）
- **基线→终态**：`pytest python/tests/unit -q --no-cov`（2526 例）从基线 ≥75 红（可见尾 24 FAILED + 15 ERROR + api/query_browser 整文件连坐 ~36，卡内估计 ~59）→ **0 failed**（两遍全量连跑一致；1 xfail 既有、vibe 类 skip 为子模块未 init 的预期守卫）
- **卡内 6 项**：①checkpoint 泄漏——新增 `tests/unit/conftest.py` 硬设 `CQUANT_CHECKPOINT_INTERVAL_SEC=0`（套件级地板；显式测线程的 wal_governance 走 monkeypatch 覆盖不受影响）+ `generate_fixtures.py` 两处 catalog `finally: close()`（R1 worker 报告根因；基线实测 lsof 301 duckdb fd/118 wal 泄漏、wal_governance 8 红在批次 3 合跑转绿）②fundamental_pit fixture 补 `source` 列（Binder Error 消除）+ TestMigrationTiered 期望值从旧 +N 偏移对齐 D4-A 固定披露截止日（镜像权威 test_announce_backfill）③api_server/query_browser client fixture monkeypatch `deps._get_catalog`/`close_catalog`——lifespan 直调 `get_catalog()` 绕过 override，此前每个 TestClient 进站真开 cwd 相对 catalog（基线实测 worktree 生成 data/catalog.duckdb 3.4MB）；share_id 断言 8→12 对齐 share.py ④vibe 三处守卫（gtja191 skipif / bridge_compat 硬断言改「与子模块实际存在一致」/ alpha_adapter load_zoo 用例 skip——ValueError 信息构造本身依赖 zoo 目录）⑤fundamentals 两文件对齐 PIT 新契约（pipeline fixture 补 announce_date + silver_valuation_daily 种子；factors 新增 valuation fixture——估值因子已改读 `ctx.extra['valuation']`）⑥helper 去重——新增 `tests/unit/_r0_gates_helpers.py`（weekdays/signal_frame/ScriptedSignals/PctStop/lot_weight），9 闸门文件改 import（R0-G3 遗留闭合，净 -62 行）
- **卡外必要修复（阻塞 0 红，均单独复现实证）**：`sql/duckdb/gold.sql` gold_backtest_runs 补 `benchmark_asset_id`/`strategy_type`（DDL 归位——`_ensure_run_schema_extensions` 以 `id(catalog)` 记忆已应用集，GC 后 id 复用跳过 ALTER → validation_suite/wf/zero_signal 12 ERROR 连坐：单独跑绿、合跑红）；api_server 4 处坏签名（news.get_news_impact / market.get_prices+search_assets / alerts.check_news_sentiment 的 `CatalogDep = None`，indicators.py 用 CatalogDep 未 import）——此前 `/openapi.json` 生成即崩且对应端点运行时必坏；test_catalog_backup 轮转用例改确定性构造（旧「取 12 个日历日」依赖今天星期几，跨周末窗口仅含 1 个周一）；test_qlib_routing token 用例 monkeypatch.delenv——`api_server.app` import 时 `load_dotenv()` 将主仓 `.env` 的 TUSHARE_TOKEN 注入进程 env（`"" or env` 回退命中，pair 复现锁定）
- **验证**：全量 run2/run3 两遍 0 failed；各修复子集佐证（api+pit 52 passed、gate+vibe 59 passed+13 skip、三连坐+wal 30 passed、backup+qlib 41 passed）
- **风险点/移交**：①`load_dotenv()` 进程级 env 注入是更广的测试密闭性隐患（凡断言 env 回退的用例都可能被染）——建议 tests/conftest.py 统一 delenv 或 api_server 改 lazy dotenv（platform 域）②run.py `id()`-keyed schema 缓存建议改 db-path 键（B2/run.py 领地，未动）③alpha_zoo ValueError 信息构造在子模块缺失时自身抛 FileNotFoundError（生产小瑕疵，未动）
- **关联**：`docs/plans/2026-12-05-b1-test-debt.md`

---

## [2026-12-05] R1.5：Lookup 构建迁 Rust——5000 资产场景最后瓶颈消除（类型: perf）

- **执行**：backtest-engineer（worktree；rust 子模块 `dev/r1.5-lookup` 已 push origin）
- **瓶颈实证**（5000×500=2.5M 行，R1 遗留）：`_ArrayPriceLookup.build` 1.338s 占 rust 路径 1.42s 的 94%——其中 prev_close 块（np.lexsort+argsort+双 fancy scatter）**0.866s=65%**，2×hash join 0.158s、unique+sort 0.148s、6×field scatter 0.212s；另证 `asset_id.to_list()`（2.5M Python str）单项 0.206s，故弃字符串桥改 **Categorical u32 物理编码**（0.105s，编码即列号，Rust 侧零逐行哈希）
- **变更**（3 文件）：①`fill_kernel.rs` 新增 `RawPriceRows`/`PriceMatrices`——Rust 侧构建稠密矩阵 + prev_close，单遍 fused scatter（帧序 last-wins），prev_close 走**帧序携带快径**（逐资产日期非降序探测，日主序/资产主序生产布局均命中），乱序帧回退 decorated (col,drow,row) 全序排序（numpy lexsort 位级同义）；紧凑日期段直接索引表替代 HashMap；删除死重 `present` 矩阵；`FillSimulateInput` 语义不变（内核日循环零改动）②`cquant-py/src/lib.rs` `fill_simulate` 签名改 raw-rows 平面（值列 NaN 预编码 + **仅含空值列携带 null mask**——保住 null→default vs 字面 NaN→传播的 oracle 语义区分）③`fill_simulator.py` `_simulate_rust` 净简化：Polars pivot/join/scatter/lexsort 全消，Python 残余仅零拷贝列提取（~0.11s）；null 键（trade_date/asset_id）显式 fail-loud（防 Categorical NaN→0 静默编码）
- **等价闸门（未改任何测试）**：31/31 parity + GB 26（1 skip 既有）+ GA/GC/GAP1 22 + 邻域 113 全绿；cargo test 11/11（新增 5：gap/重复 last-wins/null-NaN 强制、乱序帧回退等价、G5 校验）；附加差分：null+字面 NaN 混合 / 缺 adj_factor 列 / 乱序帧 / null 键 fail-loud
- **性能**（r1_fill_bench 同机同种子，帧逐位相等）：rust 路径 5000×500 **1.42s→0.26s（5.5×，vs 卡基线 1.67s≈6.4×）**；--daily **2.60s→0.39s（6.8×）**；超额达成 ≥2× 验收线
- **行为变更**：无（输出逐位不变）；边角改善——rust 路径对空 prices+非空权重不再随数组路径崩溃（对齐 dict oracle 语义，原数组路径 Python 侧仍崩，未动）
- **风险点**：乱序帧走回退排序路径（慢径 ~0.4s，仍远快于 R1）；Polars Categorical 编码为进程内布局细节（输出全部按 asset 字符串键控，无跨进程位序依赖）
- **关联**：`docs/plans/2026-12-05-r15-lookup-rust.md`（含验收勾选）· R1 前置 `5d65635`

---

## [2026-12-03] R0-G3：闸门补缺批——51 条确定性闸门 + 周频 benchmark 对齐（类型: test）

- **执行**：backtest-engineer（worktree，4 commits）+ Team Lead（独立复测 39/39/合并 `9d69918`）
- **变更**（11 文件，测试 +666）：9 文件 51 测试覆盖 GAP3/5/6/8/9/10/11/13（forced-exit 状态机 S37-S41 / entry_price 契约 S35 / 退市 NAV 归零 S20 / 行序→买入竞争 S27 / policy 顺序链 S33 / 风控快照基数 S34 / regime 状态机 S42 / 末日丢弃与空信号保留 S04/S63）——**15 项实现突变红证**闸门有效性；附带 A：bt_analyzer 重算回退接 `infer_periods_per_year`；附带 B：benchmark asof 对齐组合执行日序列
- **行为变更**：①1w/1mo 的 beta/IR/TE/alpha 从恒 None 变可用（asof 对齐，日频恒等逐位不变）；②无工件旧 run 周频重算 252→52 口径；perf_equiv 冻结基线全绿（零参照移动）
- **Rust 复刻注记**：执行日快照即可观测全貌（两次执行日间不可观测是有意语义）；lot 量化权重入 rows 需复刻 int() 截断+整手运算次序；asof 缺行取前收为规范
- **验证**：worker 侧 51+153+95+68+61 全绿 + py_compile；闸门自身缺陷一处自愈（GAP11 期望集改交易日历推导）
- **遗留（backlog）**：9 文件脚手架 helper 重复（建议拆 tests/unit/_r0_gates_helpers.py）；bt_analyzer 部分工件 NamedTuple 回退静默重算（存量行为未动）
- **关联**：`docs/plans/2026-12-03-r0-g3-gate-batch.md` · R0 清单 §2 · 至此 **R0 全部 13 项 GAP 闭合，语义冻结完备**

---

## [2026-12-02] R0-G2：指标语义修正——S07 年化频率 + S55 benchmark 口径 + S30 tiebreaker（类型: fix）

- **执行**：backtest-engineer（worktree；限额中断后复活完成，Lead 复测 25/25 合并 `a2f2b19`）
- **变更**（9 文件 +750/-69）：①`infer_periods_per_year()`（中位日历间隙分桶 252/52/12）接入 `compute_metrics`——**日频 15 字段与固定 252 逐位不变**（repr 级证据）、周频手算公式逐位一致、旧口径 vol 失真 **2.2 倍**实证（R0 决议②-S07）；②benchmark 收益 log→简单收益（修正同一生产路径两层口径分裂，engine vs simple oracle 逐位一致；决议②-S55）；③MultiFactor 平值截断 tiebreaker（composite desc, asset_id asc，对齐 S29；决议②-S30）；④顺带修复 **8+3 例 S1-T5 零信号余波测试**（5 文件；原则：补 fixture 保原意图，仅 test_total_trades_fix 意图过时改 raises 契约）
- **验证**：worker 侧 47+36+118+38 全绿 + ruff 净零新增；G3 生产装配冒烟（周频 metrics 工件 52 口径 rel=1e-15 一致）
- **行为变更声明**：1w/1mo 年化类指标全面修正（此前系统性失真）；全频率 beta/IR/TE/alpha 微移（log→simple）；MultiFactor 平值确定化
- **遗留**：bt_analyzer/run.py:97 重算回退仍默认 252（一行接线入 GAP 批卡）；1w/1mo benchmark 日频 vs 组合执行日频率长度不等 → beta None（未裁决项，列入后续）
- **关联**：`docs/plans/2026-12-02-r0-g2-metrics-semantics.md`（随分支入库） · R0 清单 S07/S55/S30 + 决议②

---

## [2026-12-02] R0-G1：tradability 路径收敛（rules 层唯一）+ 参与率闸门 GAP1（类型: fix）

- **执行**：backtest-engineer（worktree；限额中断后复活完成，Lead 复测 21/21 合并 `2b12cc9`）
- **变更**（5 文件，源码净 -58 行 + 闸门 +632）：fill_simulator 的 `market_calendar` rules 层成为**唯一**撮合 tradability 路径——import/配置失败 RuntimeError（fail-loud），legacy 死方法与静默回退删除；**S15 环境依赖分歧绝迹**（R0 决议①A 落地）
- **位级中性零迁移**：GA/GB/GC 冻结基线本录制于健康环境（rules 路径）；七项路径分歧（停牌不阻断/涨停双拒/阈值带宽 [9.5,9.9)%/BSE 板缺失/close==high 条件/退市强平通道/警报面）仅存在于破损环境回退——全部存证语义清单，**Rust 复刻以收敛后语义为准**（勿在撮合层加停牌检查、涨停双拒是规范）
- **GAP1（P0）补闸门**：`participation/` 冻结参照（clip/partial/tiny 整手归零拒单/zero_vol 豁免五资产）+ sqrt 滑点公式同序浮点位级断言；附带发现：sqrt 滑点 1% cap 为死上界（clip ⇒ participation ≤ max_pct ⇒ 滑点项 ≤0.001，S14 细化素材）
- **环境一致性**：7 测试（构造不变式 + 源码 tripwire 防回退 + import 毒化→RuntimeError + 未注册市场 US→RuntimeError——原静默用 A 股规则撮合美股的行为诚实化）
- **验证**：Lead 独立复测 21/21；worker 六闸门 52 passed/3 skipped；Rust 复刻注记四条入报告⑥
- **关联**：`docs/plans/2026-12-02-r0-g1-tradability-convergence.md` · R0 清单 S14/S15/S21 + 决议①

---

## [2026-12-02] S1-T8：gold_fills schema 自动迁移 + benchmark 部分覆盖留痕（类型: fix，插队热修）

- **执行**：backtest-engineer（worktree，限额中断后 Lead 验收合并 `7953aea`）
- **生产证据**：用户验证 run `da85dfb8`（StaticTopN 556 笔交易/116 日/约 1 分钟）tags 实录 `fills_persisted: false`——生产库 gold_fills 缺 `raw_close` 列（CREATE IF NOT EXISTS 对存量表 no-op，代码加列后无迁移通道）；另 benchmark 指数行情仅覆盖 2025-02-05 起 → 指标诚实 null 但无留痕
- **变更**（3 文件 +454/-10）：`_ensure_fills_schema()` information_schema 全量 diff（13 列任意 vintage 自愈，INSERT 列集由 `_GOLD_FILLS_COLUMNS` 清单派生）；benchmark 覆盖度三态 missing/**partial（含 coverage_from/to + warning）**/全覆盖，基准历=股票面窗口首末交易日
- **验证**：Lead 独立复测 14/14 + worker e2e（DROP 列→run→自动恢复+API fills total>0）+ 相邻回归 38/38；worker 转交发现：test_benchmark_metrics/test_metrics_persistence 各 2 例为 S1-T5 零信号严格化基线余波（转 R0-G2 处理）
- **关联**：`docs/plans/2026-12-02-s1-t8-fills-schema-migration.md` · R0 清单 S22/S49

---

## [2026-12-02] S1-T7：BreakoutPullback 全市场性能优化——向量化 ~50x + 位级等价闸门（类型: perf）

- **执行**：backtest-engineer（worktree，2 commits）+ Team Lead（独立复测 19/19/合并，`00dc24a`）
- **变更**（8 文件 +968/-190）：`generate_signals` 向量化重写（profile 实证：旧实现 409 万次 `Series.__getitem__` 占 78% 热点 + 每资产 eager `collect()` 3.5 万次）；5000×250 单调用 **53.6s → 1.1s（~50x，目标 10x）**，对照生产证据（全市场 WF 一折 ~30 分钟信号层开销 → ~1.5 分钟量级）；dropped-rows 日志每策略实例 ≤1 条 INFO；perf 基线条目 + 冻结参照（parquet + sha256 digest）落 `configs/benchmarks/baseline/`
- **等价闸门**：生产装配 G3 位级对照（signals/fills/nav `.equals()` 全 True）+ 全规模 digest 逐位一致；**可复现性缺陷修复**——旧 `unique()` 非确定序 + 并列成交量使 top-N 实质是哈希抽奖（run 间不可复现），现信号行序确定化（buy=strength desc+asset_id / sell=asset_id，值语义逐位不变，**唯一有意行为变化**：带该策略的历史 run 与新 run 的成交顺序可能不同）
- **等价陷阱存档（R0 输入）**：①Polars `rolling_mean` 截断序列与全序列差 1 ULP（尾部截断优化因破坏位级等价放弃）；②Rust 复刻需匹配滚动累加顺序，否则 R 系列闸门需降级为容差制——**R0 立决策项：tie-break 规则 + 滚动语义闸门口径**
- **验证**：Lead 独立复测 19/19；worker 侧 breakout 35 + 受影响面 81 + WF 24 + parity 15 全绿；bench harness 初版 probe 切片 bug 已修
- **关联**：`docs/plans/2026-11-30-s1-t7-breakout-perf.md` · R 系列（TEAM_DESIGN §七）

---

## [2026-11-22] S1-T6：风控参数强转 + BreakoutPullback None 硬化（类型: fix，插队热修）

- **执行**：backtest-engineer（worktree，watchdog 卡死后 Lead 抢救验收合并，`ef02f5b`）
- **变更**（4 文件 +506/-22）：①factory 数值参数 `str→float` 统一强转（`_coerce_float/_int/_opt_float`，bool 拒收、错误带参数名→API 422）——用户 server 日志生产栈实证：config 手编 JSON 的 `"max_position_pct": "0.22"` 字符串曾使 **6 个 run** 死于 `TypeError: '<' not supported between 'str' and 'float'`（position_limits.py:62）；②BreakoutPullback 逐资产 `float()` None 硬化——含 None 行跳过该资产该日（warning 计数）不再整资产报废，真实股票 NoneType 逐资产失败（600396/600179/…）是零信号的贡献因子
- **验证**：Lead 独立复测 49/49 绿（coercion + none_hardening + risk_wiring 回归）
- **关联**：`docs/plans/2026-11-22-s1-t6-param-coercion-none-hardening.md` · 生产日志证据见会话记录

---

## [2026-11-22] S1-T5：零信号诚实化 + 指数池修复（类型: fix，插队热修）

- **执行**：backtest-engineer（worktree，用户实测反馈驱动：run `f22822a7` 3 折全零 + completed 尸检）
- **变更**（engine/run/universe + 3 路由 + 5 测试文件）：
  - **零信号显式化**：`StrategyProducedNoSignalsError`（engine.py）不再被 `run()` 泛化 catch 吞成零指标结果——异常上抛，消息含窗口与两条常见原因；`_run_single`/`run_engine` 落 `status='failed'` run 行 + `error_message` 后再上抛
  - **WF 诚实聚合**：全折失败 → 父 run 行 failed + error_message 后上抛（此前父记录 completed 全零）；单折失败 → `failed_folds_json` + `aggregated_metrics_json` 标 `degraded/successful_folds/failed_folds`
  - **error_message 落库**：`_persist_run` 写入 error 列（ALTER 兜底补列）；新增 `_persist_failed_run`（INSERT 或 UPDATE 既有 run 行）
  - **idx_* universe 修复**：universe.py index 分支删除 ``except: return None`` 静默回退全市场——表缺失/空 → 显式 ValueError 带导入指引；API 提交期 fail-fast 422；`GET /datasets/universes` idx_* 带 `data_available`/`asset_count`
  - **因子覆盖诊断**：`GET /factors/coverage`（rows/min_date/max_date/distinct_dates/assets）；`GET /factors` 预览尊重 `start_date`/`end_date`（原忽略日期参数恒回最新 100 行）
- **验证**：新增 test_zero_signal_honesty 4 + test_index_universe 10 全绿；回归子集（universe/WF/backtest/engine/factors/datasets 关键字）全绿；3 个固化旧吞错行为的测试更新为新契约（all-suspended / insufficient-warmup / runner-utils fixture 补 features）
- **语义变化**：①零信号/引擎错误回测从「零指标 completed（或 failed 无因）」变为「failed + error_message」；②idx_* 缺成分股数据从静默全市场变为提交期 422；③"trade_date" not found 未能在 schema 忠实的真实 Catalog 复现（6 变体矩阵：成分股表 populated/empty/missing × 单跑/WF + 全 API 链路）——本批之后任何此类失败必落 error_message + 栈可查
- **关联**：`docs/plans/2026-11-22-s1-t5-zero-signal-honesty.md`

---

## [2026-11-21] S1-T4：双引擎 parity 扩充——真 parity 对象纠偏 + 四项结构性分歧存证（类型: test）

- **执行**：backtest-engineer（worktree 隔离，WIP `d0a37c7`；前置 merge main 取得 S1-T1 止损语义）
- **变更**（3 文件 +542/-48，零生产代码改动）：
  - **真 parity 对象纠偏**：任务卡侦察假定「两引擎共用 AShareFillSimulator」——经核实不成立，`event_engine.py` 自行 `_execute_fill`（导入了 AShareFillSimulator 但从未使用）。真 parity 对象落地为 `EventDrivenEngine(event_engine.py) ↔ VectorBacktestEngine`
  - **费用矩阵**（test_cost_parity.py Layer 1）：相同 (qty, price, side) 下两引擎费用成分**逐位一致**（exact 容差 0），parametrize 5×2 含最低佣金 5 元边界上下侧；rust 模块级 importorskip 降为逐测试 lazy skip（原连坐跳过整个文件）
  - **一字板**（perf_equiv 管线新增 `build_limit_board_prices`，不改既有）：涨停买不进/跌停卖不出两引擎各自拦截路径 exact 断言（零成交）
  - **恒等式改名**：`test_event_engine_fallback_parity` → `test_event_engine_fallback_smoke_not_parity`，显式标注「非 parity，仅回退冒烟」+ `event_engine_mode=vector_fallback` tag 断言
- **发现的不一致（已按卡纪律停下上报，未改引擎语义、未放宽容差）**：D1 执行时点（vector next-bar T+1 vs event same-day T）；D2 撮合/sizing 基准（FillSimulator NAV 基准+0.98 缓冲+参与率约束 vs event 剩余现金基准）；D3 event 引擎不读 `rebalance_frequency`；D4 event 无 ForcedExitPolicy/check_exits 通路且风控 sizing 以剩余现金为基（满仓后 qty 取整 0 → 资产判为非目标 → 次日全卖，买卖 churn）。频率×策略 2×2 / 同计划全量 fills / fixed-stop 场景的全量 parity 断言以 `pytest.xfail` 存证（容差保持 0/1e-9，分歧消除自动 XPASS 转绿）
- **验证**：`pytest python/tests/parity` 15 passed / 8 skipped（rust wheel，维持 skip 语义）/ 6 xfailed（全部带分歧编号与数值证据，如 NAV 1280527.62 vs 1334418.02）/ 0 failed
- **风险与建议**：D1-D4 是引擎语义设计分歧而非单纯 bug——建议单独立卡决策「事件引擎是否对齐 vector 语义」（对齐项：next-bar、FillSimulator 复用、rebalance_frequency、forced-exit 通路），本卡 xfail 断言即该卡的验收测试
- **关联**：`docs/plans/2026-11-11-s1-t4-parity-expansion.md` · S1-T1（前置，`7373fee`）

---

## [2026-11-21] S1-T2：基准默认挂载与数据链修复（类型: fix）

- **执行**：backtest-engineer（worktree `agent-aca4a53d2ecdba331`，rebase main 后实施）
- **变更**（5 文件 +400/-13）：①`_load_prices` 基准行追查 `_append_benchmark_rows`——基准不在选股资产集时单独查行并入 prices（run.py:1138/1148），自选股池显式填基准不再恒空；②`_run_single`/`_run_walk_forward`/`run_engine` benchmark 直达引擎 BacktestSpec（此前主路径漏传 → beta/IR/TE/alpha 恒 null）；③引擎 ctx 双侧剔除基准（prices+features，engine.py:635）——universe 与基准分离，基准绝不进选股候选；④缺数据显式留痕 `_stamp_benchmark_presence`：tags `benchmark_data=missing` + warning（G5 不许静默 null）；⑤API Body 默认 `SSE:000300`（backtests.py:299）+ tags `benchmark=default|explicit|none`（`_benchmark_source_tag`，仿 risk_source，显式空串尊重不回落）；⑥CLI 空默认回落 SSE:000300（args > TOML > default，--benchmark "" 显式禁用）
- **验证**：`test_benchmark_default.py` 8/8 绿（四验收断言 a-d：custom 池四指标非 null / 缺数据 missing 留痕不炸 / all+默认基准 fills·positions 零基准（特征面故意给基准最高分的强断言）/ 显式空串尊重）；回归 benchmark_metrics + metrics_extended + backtest_routes_fixes + run_engine_custom + fills/gold_positions 持久化 + risk_wiring + rebalance + dead_config + wf_folds + wf_production + combo + tradability + cli 全绿（~160 tests）；一切走 fixture，未碰生产 catalog
- **行为变更声明**：API/CLI 不传基准的回测从此默认挂载沪深300（此前恒无基准）；生产库 silver_prices_1d 是否存有 SSE:000300 未核实——若无行则 metrics 诚实 null + `benchmark_data=missing` 留痕
- **关联**：`docs/plans/2026-11-11-s1-t2-benchmark-default.md` · S1 侦察报告路 1 · 摩擦 3-8

---

## [2026-11-11] S1-T1：止损平仓语义复活——check_exits 死代码激活（类型: fix）

- **执行**：backtest-engineer（worktree，TDD 红 `17631da` → 绿 `7373fee`）+ Team Lead（独立复测 21/21/合并，`18d7437`）
- **变更**（4 文件 +209/-5，源码仅 +61/-8）：`Fixed/Trailing/ATRStopLossPolicy` 改双继承 `(RiskPolicy, ForcedExitPolicy)`——激活 engine forced-exit 循环死分支（engine.py:869-871）与 ATR 预计算（:856，原恒 False）；ATR 补 `get_state/set_state`；engine.py/run.py 零改动
- **修复的静默错误**：修复前 stop 类只在 pretrade 挡加仓、**从不平仓**——用户勾选止损后仓位一路扛；修复后日频 forced-exit 真实触发（含 exit_fraction 部分平仓）
- **验证**：TDD 红灯证据留存；risk 系 102 绿 + 基线 batch 72 绿 + perf_equiv 位级基线无需 regenerate（fixture 不挂风控，已核实）
- **行为变更声明**：带 stop 类 policy 的历史回测结果将变化（平仓从死到活，特性修复）；同时挂 global_stop 的策略原本已兜底
- **关联**：`docs/plans/2026-11-11-s1-t1-stop-loss-exit-revival.md` · 侦察报告路 4

---

## [2026-11-11] S1-T3：TCA/压力测试空态引导 + 回测产出 e2e 冒烟（类型: feat）

- **执行**：web-engineer（worktree，3 commits）+ Team Lead（独立复测/合并，`3e956e2`）
- **变更**（7 文件 +509/-6）：TcaTab 三态空态分流（404 分析未生成 → 可操作引导 + 触发分析按钮；200 零成交；加载失败——G5「空态必须带原因与出路」）；RiskTab 压力测试 404 空态卡片（原静默消失）；e2e 冒烟走真实装配路径断言五项产出（fills/round-trips/tca/stress/fills_persisted）——**「回测产出可信」的最小端到端定义自此有自动化守卫**；i18n 16 键双语同步
- **验证**：Lead 独立复测后端冒烟 3/3 + 前端 6/6；worker 侧 vitest 全量 248 绿 + tsc 0 错
- **备注**：压力测试空态实际在 RiskTab（任务卡猜 AdvancedTab，worker 按实际处理并记录偏差）；`fills_persisted` 成功路径不写 true 只失败盖 false 的写侧语义留待后续
- **关联**：`docs/plans/2026-11-11-s1-t3-tca-ux-smoke.md` · 侦察报告路 2

---

## [2026-11-11] S0-T5：死配置诚实化批——S0 收口批收官（类型: feat）

- **执行**：platform-engineer（worktree）+ Team Lead（合并冲突裁决/独立复测/合并，`5b90811`）
- **变更**（17 文件 +605/-245 + 融合修复）：eval_mode 删除（OOS 统一走 train_end_date）；StrategyBuilder 删除 filters/market_rule/sizer 三死配置区块（-113 行）；max_positions→top_n 哨兵映射；**wfTrainRatio 真接线**（UI→`WalkForwardConfig.train_ratio`(0.1-0.9 校验)→run.py→`WalkForwardRefit`，G4 全链 + 生产装配断言；wfValidRatio 删除）；trainer 单一事实源（`GET /ml/jobs/supported-trainers` 端点 + TrainForm 端点拉取，消除「目录数十种/能跑 3 种」落差）；i18n 删 13 死键×2 增 2 键×2
- **合并裁决**：worker worktree 基于 origin/main（落后本地 main）——手工融合 T1/T6 交叠三处：common.py docstring 合璧、run.py train_ratio 取 API 透传版、ml.py `_SUPPORTED_TRAINERS` 双重定义拆分（frozenset 名称集 + `_TRAINER_DISPLAY_NAMES` 显示名映射）；两处过时测试形状同步修正
- **验证**：Lead 独立复测合并态 40/40 绿（honesty 13 + trainer 4 + WF 23）；机械验收 grep 三项零命中；前端 tsc 0 错 + vitest 242 绿（worker 侧）
- **语义变化**：①wfTrainRatio 从装饰性变为真实生效（默认 0.7 不变）；②max_positions 与 top_n 并存时前者优先（符合 UI 语义）；③POST /ml/jobs 白名单外 trainer 请求期 422（原先后台失败）
- **关联**：`docs/plans/2026-11-11-s0-t5-dead-config-honesty.md` · 审计风险#3-#8

---

## [2026-11-11] S0-T4：自定义股票池闭环（类型: feat）

- **执行**：platform-engineer（worktree，2 commits）+ Team Lead（独立复测/合并）
- **变更**（10 文件 +681/-11）：临时池主路径 `BacktestCreateBody.custom_asset_ids`（body>config 继承、互斥/空值 422）；引擎**四面过滤**（prices/features/WF 折内训练面/scoring 面）——G3 冒烟抓到 features 面泄漏（只滤价格时持仓仍含全市场）并修复；保存池孤岛激活（`custom_*` 查 `meta_custom_universes`、GET /universes 并入 custom 条目）；前端删除两处 `'custom'?'all'` 静默替换、空列表禁用提交+已识别计数、i18n 同步
- **验证**：Lead 独立复测 13/13 绿；grep 静默替换零命中；G3 冒烟：3 目标股提交 → signal_details/positions/fills 的 DISTINCT asset ⊆ 目标集（对照股与 880 指数零出现）；前端 tsc exit 0 + vitest 239 绿（worker 侧）
- **语义说明**：无行情/指数代码在自定义池中被剔除并 warning（UI 有已识别计数提示）——typo 缩池可见但非 422；`_load_features` 特征面过滤暂仅对自定义池启用（preset 池维持既有行为，是否推广待 Lead 决策）
- **关联**：`docs/plans/2026-11-11-s0-t4-custom-universe-closure.md` · 审计依据风险#2/#10

---

## [2026-11-11] S0-T3：策略风控接线——risk_policies 死配置修复（类型: feat）

- **执行**：platform-engineer（worktree，2 commits）+ Team Lead（越界补丁审查/独立复测/合并，`0d618c5`）
- **变更**（7 文件 +784/-42）：
  - 共享工厂 `riskguard/policies/factory.py`（10 键单一事实源，新增 `global_stop` 键）；risk.py 改薄封装
  - `create_backtest` 装配链：Body 新字段 `risk_policies`（body>config>none）+ 名字/参数归一化（`stop_loss→fixed_stop_loss`、`stop_loss_pct→stop_pct`、`max_drawdown_pct` 符号翻转）+ risk_limits 并入（position_limit 无条件；leverage_limit 仅 <1.0 合成）+ DSL 豁免防双重风控 + `risk_source` tags 留痕 + 未知策略名 422
  - 引擎两处最小补丁（worker 越界、Lead 已审）：RiskSnapshot `gross_leverage` 改真实持仓计算（原硬编码 1.0 会使 leverage_limit 拒绝一切买入）；pretrade 循环补 `isinstance(policy, RiskPolicy)` 守卫（混装 GlobalStopPolicy 原会 AttributeError）
- **验证**：worker 29 用例 + **Lead 独立复跑 44/44 绿**；G3 冒烟三要素全过（risk_policy_states 落库非空 / 止损出场 fill 可观测 / 有无线控结果分叉 -0.0804 vs -0.0792）
- **语义变化警告**：①**带 risk 配置的历史非 DSL 策略重跑结果会变**（此前风控恒未生效，结果虚高）——本批就是修这个；②UI 无条件写 risk_limits → 存量策略默认新增 position_limit；③risk.py 构造期错误从 500 → 422
- **遗留**（另卡处理）：FixedStopLoss 非 ForcedExitPolicy 子类致引擎 forced-exit 循环 isinstance 分支死代码；`_persist_risk_policy_states` 仅 Trailing 有 get_state
- **关联**：`docs/plans/2026-11-11-s0-t3-risk-policy-wiring.md` · 审计依据 `docs/research/2026-11-10-config-surface-audit.md` 风险#1

---

## [2026-11-11] S0-T1 + S0-T6 合并：WF 滑窗空结果修复 + ML trainer 白名单（类型: fix/feat）

- **执行**：backtest-engineer ×2（主体实施 + 中断后调和）、platform-engineer（T6）、Team Lead（QA 对照裁决/测试基建修复/合并）· worktree 隔离全流程；两次 API 中断（429[1113]→1311 模型资源包错配）后抢救完成
- **变更**：
  - **S0-T1**（13 文件 +747/-187，`4754142`）：切分失败显式化（不再吞成 completed 空结果，报「实际 N 个交易日/至少约 M 个」）；按交易日切分（新增 `trading_dates` 显式日历参数，`from_backtest_result` 从 portfolio_returns 供日历）；`window_type` 真接线（sliding/expanding）、`step_days`/`purge_window` 显式 422 unsupported；删除死代码 `_generate_splits_static`；fold 失败透出（`gold_wf_folds.failed_folds_json`，DDL 归位 `sql/duckdb/`）
  - **S0-T6**（`970afb2`）：`_SUPPORTED_TRAINERS` 单一事实源 + `submit_ml_job` 请求时 422（白名单外 trainer 原先 202 后异步失败）
  - **测试基建**：4 个 perf 测试的仓库目录名断言 → `pyproject.toml` 标记断言（兼容 worktree 隔离）
- **验证**：S0-T1 目标 4 文件 68/68 绿（含 G3 生产装配冒烟三场景）；S0-T6 新测试 13/13 绿 + 全量串行重跑与 **main 基线对照组**（cd7a89d 干净 worktree）**零增量失败**——残留 ~59 个失败为 main 既有环境耦合债（api_server/query_browser/fundamentals/vibe 等，已立任务 #14 处置，证据 `/tmp/pytest_control.log`）
- **语义变化警告**：①短区间 WF 提交从「completed 空结果」变为显式 failed + 原因；②validation suite 的 wf 步在短区间下 failed（job 整体仍 completed，其余步不受影响）——历史短区间 WF run 与新结果不可比
- **关联**：`docs/plans/2026-11-10-s0-t1-wf-empty-result-fix.md` · `docs/plans/2026-11-10-s0-t6-ml-trainer-validation.md` · 根因链 `docs/research/2026-11-09-codebase-health-survey.md` §3

---

## [2026-11-10] Agent Teams 研发体系建立 + 三路调研 + 续用决策（类型: docs）

- **执行**：Team Lead（inline 执行；子代理因 API 429 [1113] 不可用，按 TEAM_DESIGN §6 降级条款运行）
- **变更**：
  - **代码库健康盘点**（2026-11-09 执行，只读）：26 模块 ~78k 行、235 测试文件、在案问题闭环率 10/10；定位 walk-forward 滑窗空结果 bug 完整根因链 R1-R5——切分失败被吞成 completed 空结果（`bt_analyzer/walk_forward_refit.py:384-398` + `backtest_vector/run.py:826-836`）、按自然日切分导致短区间必触发、配置面死字段（window_type/step_days/purge_window）、单测测死代码（`_generate_splits_static` 仅测试调用）
  - **框架全景调研 + 参考资料消化**（curl + GitHub API 实测）：依赖三大外部件（qlib 5.0万⭐/vectorbt/akshare）全部活跃维护；quant-handbook（Polars+DuckDB+PIT+Purged CV+Barra/cvxpy）与本项目架构完全同构，印证「差距在正确性可信度，不在架构」
  - **续用 vs 重建正式结论**：续用现有工程 + S0 稳定性收口先行（用户批准 2026-11-10）
  - **团队方案落盘** `docs/agents/TEAM_DESIGN.md`：7 类角色、worktree 隔离 + 文件所有权黄金规则、G1-G6 质量门禁（新增 G3 生产装配冒烟、G4 配置面接线证据）、CHANGE.md 规范、自适应并发与降级策略
  - **6 个 worker 角色定义** 落 `.claude/agents/`（data/factor/ml/backtest/platform/web-engineer）
  - **S0-T1 任务卡**：WF 滑窗空结果修复（`docs/plans/2026-11-10-s0-t1-wf-empty-result-fix.md`），根因到行级、零决策、含 G3 冒烟测试要求
- **验证**：本批无代码变更（纯调研 + 体系文档）；GitHub 维护状态经 api.github.com 实测（2026-11-09）；参考资料内容经 curl 抓取原文核验；盘点结论全部附 file:line 证据
- **关联**：`docs/research/2026-11-09-codebase-health-survey.md` · `docs/research/2026-11-09-landscape-and-references.md` · `docs/agents/TEAM_DESIGN.md`
---

## [2026-12-05] R1：Rust fill 内核——cQuant 首个生产 Rust 组件（类型: feat）

- **执行**：backtest-engineer（worktree，3 commits）+ Team Lead（独立复测 53/53/合并 `c7a8686`）
- **变更**（9 文件 +887/-3 + rust 子模块 dev/r1-fill-kernel 分支 2 commits）：1106 行 `fill_kernel.rs` 实现 S08-S26 全语义（卖先买后/T+1/手数/参与率 clip+sqrt 滑点/涨跌停/退市归零/费用 Decimal）；pyo3/numpy 绑定零拷贝；`CQUANT_RUST_FILL=1` feature flag（默认 off，Python oracle 保留）；跨域修复 costs.rs 印花税 0.0005 对齐；两个 1-ULP 浮点陷阱锚定（CPython Neumaier sum + libm pow）
- **等价闸门**：Lead 独立复测 **53/53 绿**（R1 parity 31 + GAP1+GA+GC 22）；worker 侧 R0-G3 57 测试双路径全绿 + perf gate PASS + 19 专项 parity
- **性能**：日频调仓 4.1x / 五日调仓 7x（day loop）；5000 资产场景 lookup 构建（Polars 侧）为下一步优化目标
- **Rust 子模块**：`rust/` 指针更新至 `dev/r1-fill-kernel` 分支（含 fill_kernel.rs + pyo3 绑定 + costs.rs 修复）；maturin develop --release 构建
- **关联**：`docs/plans/2026-12-05-r1-fill-kernel.md` · R0 清单 §1.B S08-S26 · R0 决议④
