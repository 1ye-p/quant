# ML-2：截面排序模型正式卡（骨架 · 待 Planner 零决策化）

> 创建：2026-12-26 · 派发：ml-engineer（建议）· 前置：ML-1（`docs/plans/2026-12-23-ml1-loop-wiring.md`）
> 依据：用户裁决 ML 方向 **1→3 主线**，本卡=方向 2（截面排序）；ML-1 已把全链接线实证跑通

## 目标

把 ML-1 的「接线载体基线」升级为**可评估、可复现、防泄漏可论证**的截面排序模型：
模型分数作为 sort 面，经 Rank IC / 分层 / 换手 / 净 IC 面板迭代标签与特征定义。

## ML-1 交接的现实约束（骨架依据）

1. **【最高优先】训练特征面与回测可交易域不对齐（ML-1 真数据实测根因）**：
   silver/gold 表含 880xxx 板块指数（有因子值、有成交额，会进纯量价排序的
   特征选择），但回测 `resolve_universe` 有指数/ST 清洗——不对齐时模型 top
   预测集中在不可交易指数，fill 层全部拒单（实测 top20 覆盖 157 资产仅 2
   只可交易），且**拒因不可见**（引擎构造 `AShareFillSimulator` 不传
   catalog → `meta_alert_history` 无记录 → 零成交 completed 无痕，G5 违例，
   归 backtest-engineer 修）。ML-2 必须把「特征装载经 universe 同源过滤」
   做成 `MLDataset.from_catalog` 的硬约束（生产入口 `routes/ml.py` 跨域协调）。
2. **PurgedKFold 不在任何生产路径上**：生产训练入口（`api_server/routes/ml.py::_run_ml_job`）
   只走 `WalkForwardValidator`（walk_forward 分支）或单次 split；PurgedKFold 仅单测消费。
   ML-2 须裁决双层结构：**PurgedKFold 做模型/超参选择层，WF 做部署再训练层**。
3. **purged-CV 组合 OOS 的前视偏差**：PurgedKFold 非末折训练集含验证窗之后的数据
   （K-fold 固有性质）；`run_purged_cv_pipeline` 已标记 `is_chronological`（唯末折）。
   全期组合 IC 读数偏乐观——正式评估只用时序 WF 或末折。
4. **标签已集中**（`ml_lab/labels.py::cross_sectional_excess_rank_labels` +
   `DEFAULT_LABEL_NAME`）：换标签（原始超额 / triple-barrier / 多周期）只动一处，
   配套标签对比实验须在本卡内做（rank vs 原始超额收益 vs tb_label）。
5. **MLflow 工件断层**：`_run_ml_job` walk_forward 分支 `artifact=None`——
   params 落了但 **metrics/模型工件没落**（ML-1 新管道已逐折落盘，生产入口未接）。
   属 platform 域（routes/ml.py），跨域上报 Lead 协调。
6. **特征面**：`gold_factor_values` 现有 20 个量价因子（2024-01~2025-12 全覆盖）；
   特征工程（交叉/时序聚合/PIT 基本面）超出本卡，先做 20 因子基线特征重要性面。
7. **评估件已验证可算**：FactorEvaluator（Rank IC/ICIR/衰减/分层/换手/净 IC）+
   `ml_lab/accuracy.py`（AccuracyTracker，**零生产消费方**——ML-1 grep 确认，
   gold_prediction_accuracy 表无写入方，接线裁决归本卡）。

## 任务项（草案）

- [ ] 双层训练结构：PurgedKFold 选型 + WF 部署（复用 `run_ml_prediction_pipeline`）
- [ ] 标签对比实验（集中定义处切换，记录 IC/分层差异）
- [ ] 20 因子基线 + 特征重要性面板（LGBM gain/split 双口径）
- [ ] Rank IC / 衰减 / 分层 / 换手 / 净 IC 全套评估落库（含 gold_prediction_accuracy 接线裁决）
- [ ] 末折/时序 WF OOS 作为唯一论文级读数；purged-CV 读数仅作选型参考
- [ ] 防泄漏论证更新（gap ≥ label horizon 逐实验点证明）

## owned_files（建议）

`python/cquant/ml_lab/**`、`python/tests/unit/test_ml2_*.py`；
跨域（routes/ml.py MLflow 断层）单独立卡派 platform-engineer。

## 验收（草案）

- 选型层/部署层分离可复现（seed 固定）；标签对比有结论；评估面板落库可查；
  全量 + 双门禁绿。
