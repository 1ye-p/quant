# ML-3：regime ML 卡（骨架 · 待 Planner 零决策化）

> 创建：2026-12-26 · 派发：ml-engineer + factor-engineer（建议，跨域）· 前置：ML-2
> 依据：用户裁决 ML 方向 1→3 主线，本卡=方向 3（regime ML）；方向 4（L2 资金流 ML）为终局另立卡

## 目标

用 ML 识别市场状态（regime：趋势/震荡/高波动…），作为策略层的**条件门控**：
不同 regime 下切换策略参数或启用/禁用子策略——不是预测收益本身。

## 既有基建盘点（ML-1 侧确认）

1. **RegimeStateMachine**（`strategy_dsl/regime.py`，DSL 策略 regime 段消费；
   `run.py::_regime_sm_for_strategy` 装配，每折新实例防锁存泄漏）——**规则驱动**，
   ML regime 的天然接入点：把「状态来源」从规则换成模型输出。
2. **regime_timeline.py**（backtest_vector）——回测侧 regime 时间线，可作评估面。
3. **指数数据可用**（D1 回填：akshare 7 宽基 2024-2025 + idx_* universe）——
   regime 特征的原料（指数波动率/回撤/宽度）；benchmark 数据不再缺。
4. **DrawdownBreaker / MarketNeutral 等策略已有分级门控先例**——消费端模式可循。

## 设计约束（骨架依据）

- **尺度失配是本卡核心风险**：截面标签 horizon=5 日，regime 是月级慢变量——
  切分防泄漏论证须按 regime 标签 horizon 重做（gap ≥ regime 标签窗，embargo 相应放大），
  不能沿用 ML-1 的 5 日论证。
- **样本量极小**（2 年数据 ≈ 十几个 regime 转折）：首选小模型
  （LGBM 浅树 / HMM / 规则+ML 混合），防止把门控本身过拟合。
- **评估面**：regime 命中率之外，必须给「条件开/关门控 vs 无条件」的回测差
  （PSR/DSR 用 ML-1 已验证管道），否则门控价值不可证。
- **消费语义**：regime 输出须落库为可回放的时间线表（类似 gold_predictions 的
  PIT 语义），策略回测只能读当日已知状态——禁止回测内直接调模型。

## 任务项（草案）

- [ ] regime 特征面板（指数波动/回撤/市场宽度；PIT 对齐）
- [ ] regime 标签定义（集中一处，同 ML-1 模式）+ 切分防泄漏论证（月级 gap）
- [ ] 基线模型（HMM 或浅 LGBM）→ 状态时间线落库
- [ ] RegimeStateMachine 接 ML 状态源（strategy_dsl 域，跨域协调）
- [ ] 条件门控回测 vs 无条件基线（PSR/DSR 差值报告）
- [ ] 全量 + 双门禁绿

## owned_files（建议）

`python/cquant/ml_lab/regime*`、`python/tests/unit/test_ml3_*`；
`strategy_dsl/regime.py` 接线段跨域（factor/backtest-engineer 协调）。

## 验收（草案）

regime 时间线 PIT 可回放；门控回测差异有 PSR/DSR 存证；防泄漏论证按 regime
horizon 重写并经 Reviewer 核。
