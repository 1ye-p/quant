# R0 语义冻结清单 — 向量化引擎行为语义显式化

> 编制：Architect（只读扫描，base = main HEAD c79d9a9，日期 2026-12-02）
> 用途：Rust 重构（R 系列）的可验证规范输入。路径缩写：engine.py = python/cquant/backtest_vector/engine.py；fill_simulator.py = python/cquant/backtest_vector/fill_simulator.py；run.py = python/cquant/backtest_vector/run.py；wfr.py = python/cquant/bt_analyzer/walk_forward_refit.py。
> 可复现性标注：[D] 确定（给定输入+行序位级可复现）/ [O] 依赖输入行序 / [E] 依赖环境 / [F] 依赖浮点实现（Polars 内核）。

## 0. 摘要与关键发现

1. **引擎在给定（输入数据 + 行序）下完全确定，零 RNG**。`random_seed` 在 BacktestRunSpec → BacktestSpec 全链传播但引擎路径无任何消费点（grep 证实：仅定义与透传，engine.py:85、run.py:270,576,645,1051、sensitivity.py:165）。S1-T7 修复信号序后，最后的不确定性来源已消除。
2. **一个环境依赖的行为分歧（必须 R1 前收敛）**：AShareFillSimulator 的涨跌停/停牌/退市判定走双路径——market_calendar rules 层可导入时优先，否则 legacy limit_rules（fill_simulator.py:233-240, 559-579）。同一输入在不同环境产生不同 fills，且两路径分歧无任何闸门。
3. **五处非对称/quirk 需显式裁决**（冻结复刻 or 修复）：forced-exit 同日成交 vs 调仓 T+1；entry_price=信号日收盘；1w/1mo 下收益序列为执行日频率但指标按 /252 日频年化；退市资产 NAV 归零；benchmark 对数收益与组合简单收益混用。
4. **闸门缺口 13 项**（§2），其中成交量参与率约束 + sqrt 滑点从未被任何 fixture 触发（合成数据订单量远低于 volume×10%）。
5. **D1-D4 全部建议选项 B**：Rust 直接实现 vector 语义，Python EventDrivenEngine 标记 legacy（§3）。

## 1. 引擎语义决策点清单

### A. 执行时点与回测日历

- **S01** next-bar 执行：T 日信号 → T+1 日成交；调仓日目标权重以 exec_date=trade_dates[i+1] 追加。[D] （engine.py:577-579, 989-994）
- **S02** 信号上下文含 T 日收盘（search_sorted(td,"right") 含当日切片）；结合 S03 组合语义为「T 收盘选股、T+1 收盘成交」——T→T+1 收盘间价格变动不计入组合（隔夜+T+1 全日 alpha 均放弃）。[D] （engine.py:641-642）
- **S03** 成交价 = 执行日 close（非开盘价；模块 docstring 提及 open 但实现只用 close）。[D] （fill_simulator.py:678, 722, 738, 781）
- **S04** 窗口最后一日的信号被丢弃（i+1 < len(trade_dates) 守卫）。[D] （engine.py:991）
- **S05** 调仓日历：1d 恒真；1w = weekday(cur) < weekday(prev trade date)（节后首日近似，非 ISO 周）；1mo = 月份变更；首日恒为调仓日；未知频率 → daily + warning。[D] （engine.py:323-362）
- **S06** 交易日历 = prices 中出现的 distinct date（数据驱动，非交易所日历）。[D] （engine.py:570-571）
- **S07** [quirk] NAV/收益频率 = 执行日集合：FillSimulator 只在 weights_df 出现的日期生成 snapshot；1w/1mo 下收益为多日区间收益，但指标仍按日频 /252 年化。[D] （fill_simulator.py:337; engine.py:1269-1296; metrics.py:44-104）

### B. 撮合（AShareFillSimulator 日循环）

- **S08** 卖先买后，同日卖出资金可供买入；卖出迭代 positions 插入序、买入迭代目标 dict 序。[O] （fill_simulator.py:357-399）
- **S09** 触发带：卖 current_w > target+0.001；买 current_w < target−0.001（0.1% 容差）。[D] （fill_simulator.py:366, 389）
- **S10** [quirk·明示 do not fix] sizing NAV = 当日 pre-sell NAV（先卖后买不改变当日 sizing 基数）。[D] （fill_simulator.py:350-354）
- **S11** 买入现金缓冲：buy_value = min(target−current, cash×0.98）。[D] （fill_simulator.py:729）
- **S12** T+1：最近买入日严格早于今日才可卖；回测开始前已有持仓不受限。[D] （fill_simulator.py:526-531）
- **S13** 手数向下取整 100；卖出后 qty≤0 删除持仓。[D] （fill_simulator.py:581-583, 377-378）
- **S14** 参与率约束：max_qty=round_lot(volume×max_volume_pct)（默认 0.1，clamp [0.01,1.0]）clip 订单；成交量滑点 = 0.001×sqrt(part/max_pct)，仅 part>0.01 触发、cap 1%。[D] （fill_simulator.py:585-621, 229; engine.py:1006）
- **S15** [E·必须收敛] 双 tradability 路径：market_calendar rules 层可导入时优先（含退市强平 handle_delist 通道，在 _calculate_sell_qty 内），否则 legacy 停牌/涨跌停检查。两路径行为不同且无对比闸门。[E] （fill_simulator.py:233-240, 559-579, 649-663）
- **S16** legacy 涨跌停：close ≥ prev×(1+pct−0.005) 且 close==high（买拒涨停）/ 对称跌停拒卖；板别按 asset_id 前缀；ST 无分支（is_st 恒 False）。[D] （limit_rules.py:48-78; fill_simulator.py:488-524; engine.py:1494）
- **S17** 价格有效性带：0.5 ≤ close/prev_close ≤ 2.0，越界拒单（数据质量防护，与涨跌停独立）。[D] （fill_simulator.py:533-557）
- **S18** prev_close = 该资产上一 available 行的 close；首行 = 自身 close（dict oracle 与 array twin 双实现锁死同语义）。[D] （fill_simulator.py:445-467, 140-151）
- **S19** 停牌：当日 is_suspended 阻断双向；列缺失 → False。[D] （fill_simulator.py:481-486, 153-156）
- **S20** [quirk] 退市/数据终止：行缺失 → price 0.0 → NAV 贡献归零、卖出不可达（price≤0 拒绝）——退市持仓价值从 NAV 消失而非按最后价结算。[D] （fill_simulator.py:165-172, 678-680; run.py:116-150）
- **S21** ffill 缺口行 volume=0 → 参与率约束豁免（volume<=0 直接返回原 qty），且缺口行 is_suspended NULL→False 可交易。[D] （fill_simulator.py:602-603, 154; run.py:38-113）
- **S22** raw_close = price/adj_factor（未复权成交价留痕）。[D] （fill_simulator.py:760-761, 803-804）

### C. 费用

- **S23** Decimal 确定性：commission = max(notional×0.0003, ¥5) quantize 0.01 ROUND_HALF_UP；stamp_duty 仅卖侧 0.0005；slippage 0.0001（pct）。[D] （costs.py:108-131）
- **S24** 市场预设 CN/US/HK；探测 = prices 前 5 行 asset_id 前缀采样。[O] （costs.py:52-77; run.py:1587-1597）
- **S25** 成交量滑点在 CostModel 之外叠加（float 域，非 Decimal）。[D] （fill_simulator.py:749-756）
- **S26** 现金记账：卖 cash += notional−total_cost；买 cash −= notional+total_cost。[D] （fill_simulator.py:375, 398）

### D. 信号序与权重序

- **S27** 默认 sizing 保序：active_assets 按 signal 行序 → weights_dict 序 → 买入执行序（现金约束下决定谁先成交）。[O] （engine.py:700-703; fill_simulator.py:381-399）
- **S28** EqualWeightSizer 保 signal 行序（long 1/n）。[O] （riskguard/sizers/equal_weight.py:24-51）
- **S29** S1-T7 确定序（breakout）：buy sort([strength desc, asset_id asc])、sell sort(asset_id)；注意 max_positions 截断先按 strength 单键 sort+head（截断处平值 resolution 依赖 Polars sort 内部行为）。[F] （strategies/breakout_pullback.py:494-507）
- **S30** [缺口] MultiFactor 截断无 tiebreaker：sort("_composite", desc) 单键 → head(top_n)，平值截断序未规范（与 S29 标准不一致）。[F] （strategies/multi_factor.py:184, 200）
- **S31** 信号行重复 asset：dict 语义后行覆盖。[D] （engine.py:993-994; fill_simulator.py:345-347）
- **S64** [R4 补录 2026-12-16] 默认 sizing（spec.sizer=None）负强度语义：**先 filter(strength>0) 再 1/n 重归一**——n 只计正强度条目（含重复行，dict 后行覆盖），负强度/零强度既不入 dict 也不占分母。单正强度 pick → 权重 1.0；全负 → 空 weights_dict（committed 保留，同 S63 下游）。规范 = python oracle（engine.py:979-981）；实证链：R3-P2H（`docs/plans/2026-12-16-r3p2h-cache-contract-guards.md` 追加节）——rust engine_loop 曾实现为「发出集 1/n 剔负不重归一」（负强度不入 dict 但占分母），在 `CQUANT_RUST_ENGINE=1` 生产路径造成仓位系统性偏差（保留现金 1-1/n），R4 卡修复对齐（S28 EqualWeightSizer 不受影响：其 |strength|>1e-9 active 集含负重，两侧本就一致）。C1（2026-12-26）补证：R3-P0 上报的「gold_bt_signal_details 同值集分布在不同资产上」经 era 复现（b3633bf + 内核 7a9686e + MF 20×60 负强度）分解为**纯 prev_weight/new_weight 数值列分歧**（0.1 vs 0.05 = 本 S64 特征比），(asset, score, rank, action) 配对全等、零资产置换——非 detail 捕获时点差、非 tie 序分歧；两引擎 detail 捕获共 code（engine.py / engine_rust.py 同一 `_generate_day_signals` + read-after-clear 块）。[D] （engine.py:979-981; rust engine_loop.rs size_signals）

（1/3 完——E-J 域见 2/3，闸门矩阵/D1-D4/R1 见 3/3）

### E. 风控（双通路状态机）

- **S32** 双通路：pretrade evaluate 仅调仓日+有权重时；ForcedExitPolicy 从 pretrade 循环排除（isinstance 守卫）；check_exits 每日（含非调仓日）对 committed 持仓。[D] （engine.py:793-807, 878-948, 1233-1235）
- **S33** policy 顺序语义：顺序评估；REJECT 短路 break；CLIPPED 覆盖 final_qty 且后续 APPROVED 不恢复、后 CLIPPED 覆盖先 CLIPPED → 顺序影响结果。[D] （engine.py:1226-1246）
- **S34** [quirk] 风控快照基数：drawdown 来自 NAV 估计器（换手成本折减近似，非 fill NAV）；gross/net leverage 来自先前持仓 market_value/initial_cash；SizingContext NAV = initial_cash 常数；pretrade target_value = initial_cash×weight（非当前 NAV）。[D] （engine.py:824-840, 950-975, 1177-1191, 692-696, 1206）
- **S35** [quirk] entry_price = 资产进入 committed 当日（信号日 T）close，非成交价 T+1 → 止损 P&L 基准偏一日。[D] （engine.py:859-864）
- **S36** trailing peak 首见即初始化、仅新高更新。[D] （engine.py:867-876）
- **S37** [quirk] forced-exit 同日执行：触发日 td 直接注入 target_weight=0/remaining 于 td（当日收盘成交）——与调仓 T+1 不对称。[D] （engine.py:912-920, 1544-1607）
- **S38** 阻断卖出每日重试：pending_force_exits 持续到下个调仓日清除（regime: 前缀键存活至 regime 恢复）；每日为 T+1 注入 remaining 权重行。[D] （engine.py:850-854, 977-987）
- **S39** 冷却：全平资产进 force_exited_assets，下个调仓日信号剔除、调仓日清空；regime 减仓豁免冷却。[D] （engine.py:684-686, 843, 760-762）
- **S40** 部分平仓：remaining=committed×(1−fraction)；<0.01（MIN_REMAINING_WEIGHT）升级全平。[D] （engine.py:54, 1597-1607）
- **S41** GlobalStop tier 梯：调仓日全清、资产全平清（ratchet/rearm 在 policy 内）。[D] （engine.py:857, 948; riskguard/policies/global_stop.py）
- **S42** regime 减仓：scale≤0 → 清空当日目标 + 注入 regime: 前缀 pending 卖出 + 立即删 committed；0<scale<1 → 目标乘 scale；每调仓日评估（空信号日也推进状态机）。[D] （engine.py:742-790, 852-854）
- **S43** ATR 每日全量重算（≤td 全历史 rolling_mean(14) over asset）。[F] （engine.py:886-892; riskguard/policies/atr_stop_loss.py:18-61）
- **S63** 调仓日空信号：committed 持仓保留（不清仓），仅 pending 卖出流动。[D] （engine.py:630, 688, 811-812）

### F. Walk-Forward

- **S44** 切分（交易日计数）：fold_days=(n−gap×n_folds)//n_folds；train=int(×ratio) 地板；末折吸收余日；expanding=train 起点固定 / sliding=前折 test 续接；不可切分显式 ValueError（最低天数公式 min_required_trading_days 可精确计算）。[D] （wfr.py:23-43, 225-293）
- **S45** fold 内 train/test spec 共享同一（已 refit）strategy 实例与 regime_sm 实例；warmup=max(spec, required_history_days)；WF 折回测后 OOS 又经 _run_single 全持久化重跑（双执行，确定性下同果）。[D] （wfr.py:295-411; run.py:717-742）
- **S46** refit 回调：ML 每折重训（deepcopy strategy）+ regime 每折重建；无 model_version 时仅 regime 重建（strategy 跨折共享实例——有状态策略需自清）。[D] （run.py:654-673, 795-821）

### G. 数据装配

- **S47** 复权口径：OHLC×adj_factor；close=COALESCE(adj_close, close×adj_factor)；volume/amount 原始。[D] （backtest_vector/prices.py:26-56）
- **S48** forward-fill：仅 close；联合日历 reindex；无前向 backfill；退市尾不外推（span 锚定于真实行）；其他列缺口 = NULL。[D] （run.py:38-113, 116-150）
- **S49** benchmark：缺行追查并入 prices（仅指标消费）；StrategyContext 构建时从 prices/features 双侧剔除；缺数据显式 tag benchmark_data=missing；默认 SSE:000300（API 层）。[D] （run.py:204, 1249-1297; engine.py:656-663）
- **S50** universe：预设/前缀/指数成分；880/881 板块指数剔除；数据锚 MAX(trade_date)−30d；custom 池优先、空集显式抛错。[D] （backtest_vector/universe.py:16-187; run.py:1198-1202）
- **S51** features：gold_factor_values pivot wide；打分面收敛到 custom 池。[D] （run.py:1318-1366）
- **S52** 当日停牌资产从策略上下文 prices 剔除。[D] （engine.py:644-650）
- **S53** 引擎侧 tradability（喂策略）：向量化判定，恒走 legacy get_limit_pct（无 rules 层分支）；prev_close=严格早于 td 的最后 close；NaN 参与 → False；无 is_suspended 列 → None 短路。注意与 S15 构成「策略见的可交易性」与「撮合层的可交易性」两套口径。[D] （engine.py:1449-1542）

### H. 指标

- **S54** 指标口径：252 年化；sharpe 分母 +1e-12；sortino 下行 dev 总体均值（非样本）；VaR idx=floor(0.05n)；win_rate = r>0 占比（0 收益日计入分母）。[D] （backtest_vector/metrics.py:77-129）
- **S55** [quirk] benchmark 收益 = log-diff，与组合 simple returns 混用求 beta/IR/TE。[D] （engine.py:1040-1049）
- **S56** 首日收益恒 0.0。[D] （engine.py:1285）
- **S57** net-of-fee：管理费日扣 /252 → HWM 业绩费（level-based 复利路径）。[D] （backtest_vector/fees.py:70-120）

### I. 随机性与浮点环境

- **S58** 引擎路径零 RNG；random_seed 全链传播但零消费（装饰性字段）。外部 RNG 用户（api risk.py、bt_analyzer statistical_tests、qlib_bridge 模型 seed=42）各自 local rng，不进引擎。[D] （grep 证据：engine.py:85 定义后无消费点）
- **S59** Polars rolling 起点 1-ULP 敏感（S1-T7 发现）：策略层 rolling 必须全序列评估（截断尾部更快但会移动读值 1 ULP → 翻转 top-N 截断）。Rust 侧不涉及（策略层留 Python/Polars）。[F] （strategies/breakout_pullback.py:30-36, 46-51）
- **S65** [C1 补录 2026-12-26] 落盘表 run-to-run 位级可复现 = **期望不变式而非语义边界**：同代码 × 同引擎选择 × 固定进程环境（PYTHONHASHSEED / POLARS_MAX_THREADS 取任定值）下，全部回测落盘表（signals/fills/positions/signal_details/portfolio·risk 快照族/metrics）逐行逐值确定——**不存在「良性的 run-to-run 浮点漂移」豁免面**；观测到漂移即按 bug 立案。实证边界（C1 双跑矩阵 11 格全稳定，含 era 代码 b3633bf）：跨进程 ×2 / hash 种子随机 / polars 池 12↔4 / 同进程双跑 × {MF, DSL} × {500×250, 5000×500, 20×60} × {python, rust} 全部位级一致；R3-P0（2026-12-12）上报的「同代码两次运行快照漂移」在该矩阵下不可复现，最佳解释 = era 引擎翻转（.env `CQUANT_RUST_ENGINE=1` 经 load_dotenv import 链随调用序注入，A2 @24560f2 收敛）× S64 era 内核分歧的叠加——两因子均已闭合。已知非确定列仅限 run 级随机键（run_id/fill_id/decision_id/created_at/snapshot 物理写序），任何 ORDER BY 全键读数不受影响。[D] （闸门：tests/unit/test_c1_persisted_table_parity.py——同进程双跑位级 + S64 暴露面跨引擎落盘表位级，era 内核下先红后绿自证）

### J. 错误语义

- **S60** 零信号 → StrategyProducedNoSignalsError 上抛（runner 落 failed run 行，S1-T5/G5 语义）。[D] （engine.py:107-115, 376-381, 996-1000; run.py:522-528）
- **S61** 通用引擎异常 → 零指标 error-result；runner 持久化 failed 行后 re-raise。[D] （engine.py:382-405; run.py:586-609）
- **S62** 空价格窗口 → ValueError。[D] （engine.py:567-568）

## 2. 等价闸门覆盖矩阵

现有闸门资产（均已核实存在）：
- **GA** perf_equiv/synthetic + test_perf_equivalence_baseline.py — 生产装配位级（tradability/fills/NAV check_exact）；边界构造：一字涨/跌停、ST±5% 不判板（锁定无 ST 分支）、停牌 30d、新股首日无 prev_close
- **GB** perf_equiv/real_sample + test_fill_equivalence.py — real 数据 fills exact + NAV ≤1e-12；lookup dict oracle；pre-sell NAV quirk 专项③；NAV 快照不变式④（fills 重放独立重算）
- **GC** perf_equiv/breakout + test_breakout_perf_equivalence.py — signals/fills/nav 位级 vs 冻结参照 + 1000×250 信号 digest×3 + 5s wall tripwire
- **GD** test_tradability_vectorized.py — 引擎侧 tradability 向量化 vs 循环 oracle 位级
- **GE** test_ctx_incremental_equivalence.py — ctx 行范围切片等价
- **GF** test_rebalance_frequency.py — 调仓日集合 exact + 默认参数位级 + API Literal 校验
- **GG** test_job_cooperative_cancel.py — cancel_event=None 位级不变
- **GH** parity/test_cost_parity.py — 两引擎费用成分逐位（含最低佣金 ¥5 边界上下侧）；py↔rust 层 wheel 缺席 SKIP
- **GI** parity/test_engine_parity.py — 一字板双向拦截 exact；D1-D4 xfail 存证；fallback 恒等
- **GJ** test_missing_day_forward_fill.py + test_forward_fill_columns.py — ffill 函数级
- **GK** test_walk_forward_pipeline.py + test_walk_forward_backtest.py — WF 单元级
- **GL** configs/benchmarks/baseline/{fill_det,backtest_det,breakout_strategy_det}.json + perf-gate — wall 计时回归（非语义）

矩阵（✓=位级/精确断言；◐=隐式或部分覆盖；✗=无闸门）：

| 语义点 | GA | GB | GC | GD-GE | GF | GH | GI | 结论 |
|---|---|---|---|---|---|---|---|---|
| S01-S03 执行时点/收盘成交 | ✓隐式 | ✓隐式 | ✓隐式 | — | — | — | ◐拦截语义exact | 端到端隐式锁定 |
| S05 调仓日历 | — | — | — | — | ✓ | — | — | 已覆盖 |
| S07 收益频率 quirk | ◐ | ◐ | — | — | ◐仅日集合 | — | — | GAP4 |
| S08/S27 行序→买入序 | ✓一种序 | ✓一种序 | ✓一种序 | — | — | — | — | GAP8（无置换/竞争断言） |
| S10/S11 pre-sell NAV+0.98 | ✓ | ✓+专项③ | ✓ | — | — | — | — | 已覆盖 |
| S12 T+1 / S13 手数 | ✓隐式 | ✓隐式 | ✓ | — | — | — | ◐ | 已覆盖 |
| S14 参与率+sqrt 滑点 | ✗从未触发 | ✗ | ✗ | — | — | ✗ | ✗ | GAP1（最高优先） |
| S15 双 tradability 路径 | ✗ | ✗ | ✗ | — | — | — | ✗ | GAP2（环境依赖） |
| S16 legacy 涨跌停带 | ✓ | ✓ | ✓ | ✓ | — | — | ✓ | 已覆盖 |
| S18 prev_close | ✓ | ✓gappy专项 | ✓ | — | — | — | — | 已覆盖 |
| S20 退市 NAV 归零 | ✗ | ◐real可能含 | ✗ | — | — | — | — | GAP6 |
| S23 费用 Decimal | ✓隐式 | ✓ | ✓ | — | — | ✓专项 | ✓ | 已覆盖（最强） |
| S29/S30 截断序确定性 | — | — | ✓breakout digest | — | — | — | — | S30 无闸门 GAP7 |
| S32/S37/S38 forced-exit 状态机 | — | — | — | — | — | — | ◐记录存在+阻断 | GAP3 |
| S33 policy 顺序 | — | — | — | — | — | — | — | GAP9 |
| S34 风控快照基数 | — | — | — | — | — | — | — | GAP10 |
| S42 regime | — | — | — | — | — | — | — | GAP11 |
| S44-S46 WF | — | — | — | — | — | — | — | GK 单元级；折级位级无 |
| S47-S52 数据装配 | ✓隐式 | ✓ | ✓ | — | — | — | — | ffill 函数级 GJ |
| S55 benchmark log 混用 | — | — | — | — | — | — | — | GAP12 |
| S04/S63 末日丢弃/空信号保留 | ◐隐式 | ◐ | ◐ | — | — | — | — | GAP13（未作为契约断言） |

**gap 清单（R1/R2 前要补的测试）**：
1. **GAP1（P0）** S14：新增 fixture 构造低成交量资产（volume 使 round_lot(volume×0.1) < 目标 qty），断言 clipped qty + volume slippage 位级；补 volume=0 缺口行豁免用例。
2. **GAP2（P0）** S15：先做路径收敛裁决（rules 层 vs legacy 二选一），收敛后加双环境行为一致断言；Rust 只实现选定路径。
3. **GAP3** S37/S38：forced-exit 同日成交、每日重试至调仓、cooldown 剔除、regime: 键存活语义——用确定性计划 + 逐日断言 weights_df 行。
4. **GAP4** S07：1w 模式下断言 NAV 序列日期集 = 执行日集，并显式断言（或修复）指标年化口径。
5. **GAP5** S35：entry_price=T 日 close 的断言。
6. **GAP6** S20：构造中途退市资产，端到端断言 NAV 归零路径。
7. **GAP7** S30：MultiFactor 加 asset_id tiebreaker（对齐 S29）+ 平值截断确定性 fixture。
8. **GAP8** S27：现金约束下信号行序 → 成交竞争的确定性断言（同输入重跑 + 置换序对照）。
9. **GAP9/10/11** S33/S34/S42：policy 顺序链、风控快照基数、regime 状态机各补确定性断言。
10. **GAP12** S55：benchmark 口径裁决后断言。
11. **GAP13** S04/S63：显式契约测试。

## 3. D1-D4 裁决素材

分歧存证：python/tests/parity/test_engine_parity.py:9-36（xfail）；event 引擎证据 python/cquant/backtest_event/event_engine.py（同日执行 131→208；现金基数 sizing 166-174；无 rebalance_frequency 消费；无 check_exits 通路）。

| 分歧 | 选项 A：修 Python event 引擎对齐 vector | 选项 B：Rust 直接实现 vector 语义，event 标 legacy | 建议 |
|---|---|---|---|
| D1 执行时点 | 成本中：订单延迟一 bar 队列化（~50-100 行）；风险低-中（event 无生产默认路径） | 成本 0（Rust 本就要实现，S01-S03 即规范）；风险：xfail 常驻（可转 legacy 差异存证标签） | B |
| D2 sizing 基准 | 成本中：event 换 AShareFillSimulator 复用（架构改动）；与 D4 合并做才有意义 | 同上；simulator 语义已全部显式化（S08-S22） | B |
| D3 调仓频率 | 成本极低：~10 行门控（可选的 legacy 补齐） | Rust 实现 S05 日历语义（weekday-递减近似——复刻时勿「改进」） | B |
| D4 forced-exit 通路 | 成本高：复刻 engine.py:878-948 + S37-S43 全部状态交互；风险高 | Rust 实现；本清单 E 节即完整规范 | B（强烈） |

**总建议**：D1-D4 全走 B。EventDrivenEngine 标 legacy/non-normative；parity 套件 xfail 转为 legacy 分歧存证。理由：vector 语义有位级闸门 + 本清单规范；event 引擎无生产默认路径；双份语义维护成本 > 保留可读镜像的收益。

**quirk 裁决清单**（R1 前逐项 freeze-or-fix）：必须修 S15（环境依赖不可复现）、S30（加 tiebreaker，廉价）；建议修 S55（口径统一简单收益）；冻结复刻 S03/S07/S10/S20/S35/S37/S54（修复会翻转全部 fixture，且部分是有意保留的已存证 quirk）；S07 若修需与指标年化口径联动裁决。

## 4. R1 切入线建议（架构备注）

- **切线 (a) Rust fill 内核**：纯函数 weights_df + prices → fills + snapshots，无 Python 回调。S08-S32、S47-S48 全部可静态规范；直接复用 GA/GB fixture + GAP1 新 fixture 作位级闸门。风险最低、收益最大（fill 是已优化后剩余大头）。
- **切线 (b) 全日循环入 Rust**：需 pyo3→Python Strategy 回调桥（每调仓日一次 generate_signals），复杂度高，且 S59 表明策略层浮点必须留在 Polars——日循环中的信号/风控/状态机（S32-S46）逐段迁移更可控。
- 建议序：(a) → 位级闸门绿 → 再评估 (b) 按状态机分段迁移。

（全文完）

## 5. R0 决议（2026-12-02 用户拍板）

| # | 决策项 | 裁决 |
|---|--------|------|
| ① | S15 双 tradability 路径收敛 | **A：收敛到 market_calendar rules 层**（唯一路径，import 失败 fail-loud；闸门迁移重制） |
| ② | quirk 处置 | **S07 修**（指标年化按收益序列实际频率）+ **S55 修**（benchmark 统一 simple returns）+ S30 修（MultiFactor tiebreaker）；S03/S10/S20/S35/S37/S54 冻结复刻 |
| ③ | D1-D4 | **全走选项 B**：Rust 直接实现 vector 语义；EventDrivenEngine 标 legacy/non-normative；parity xfail 转 legacy 分歧存证 |
| ④ | R1 切入线 | **切线 (a) Rust fill 内核先行**（纯函数 + GA/GB/GAP1 fixture 位级闸门）；日循环/状态机留 (b) 分段评估 |
| ⑤ | S64 默认 sizing 负强度语义（R4 补录 2026-12-16） | **oracle 重归一为规范**：filter(strength>0) 后正强度集内 1/n（n 计正条目含重复；单正 pick=1.0；全负=空仓目标）。依据本清单基本原则（python oracle=黄金标准）+ 决议③（Rust 实现 vector 语义）——R2 实现「发出集 1/n 剔负不重归一」为违背自身头注释的实现 bug，R4 修 rust 对齐（不改 oracle）。闸门补缺：负强度三态进 py↔rust parity + MF fills 计数回归 |
| ⑥ | S65 落盘表 run-to-run 可复现性（C1 补录 2026-12-26） | **位级可复现为规范，漂移即 bug**：同代码 × 同引擎选择 × 固定进程环境（hash 种子/polars 池任定值）下全部落盘表逐行确定；**否决**「快照浮点序不保证」类语义豁免——R3-P0 时代漂移观察经 C1 判别矩阵归因为 era 引擎翻转（.env 注入链，A2 已收敛）× S64（R4 已对齐），非浮点累加序内在属性。非确定面仅限 run 级随机键列（run_id/fill_id/created_at/物理写序）。闸门：test_c1_persisted_table_parity.py 双钉（跨引擎落盘表位级 @ S64 暴露面 + 同配置双跑位级），era 内核下先红后绿自证鉴别力 |

生效：本清单 + 决议 = Rust 重构语义规范。后续实现以 [D]/[F] 标注为可复现性约束，[E] 项在 R0-G1 收敛后绝迹。
