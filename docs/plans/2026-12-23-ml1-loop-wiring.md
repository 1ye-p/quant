# ML-1：ML 闭环接线首卡（ml_lab 体检 + 基线模型全链打通）

> 创建：2026-12-23 · 派发：ml-engineer（worktree 隔离；**域内首卡**）
> 依据：用户裁决（2026-12-23）——ML 方向 **1→3 主线（接线→截面排序→regime ML），4（L2 资金流 ML）为终局**；本卡=方向 1
> 类型：基础设施接线卡（模型是接线的载体不是研究交付）

## 背景

ml_lab 组件（标签/预处理/LightGBM/PurgedKFold/WF/MLflow/MLModelStrategy/bt_analyzer PSR-DSR-CPCV）全部建于早年直营期，**从未经过 agent-team 门禁体系**。本卡两合一：先体检，再用最小基线模型把「训练→工件→策略→回测→评估」全链接线实证。

## 任务项

### 1. ml_lab 体检（首卡必做）

- 逐组件对照团队门禁体系盘点：棘轮注解（Q2-3 已覆盖 ml_lab——确认无新增欠账）、装配冒烟路径（MLModelStrategy 的 G3 路径是否存在）、既有测试覆盖与质量
- 死代码/坏签名/未接线配置（G4）清点——发现问题小修随批，大问题立卡上报

### 2. 最小基线模型全链（接线载体）

- **标签**：未来 5 日截面超额收益排名（用户默认可推翻——标签定义集中一处便于换）
- **特征**：挑 10-20 个既有因子（如动量/估值/量价类）——够跑通即可，不做特征工程
- 训练一个 LightGBM 基线（PurgedKFold 切分按既有实现）→ MLflow 工件落盘
- **接线**：工件 → MLModelStrategy 预测 → sort_factor 进 BacktestRunner 回测 → G3 生产装配冒烟（非零信号、IC 管道可算）

### 3. 预测评估管道实证

- 模型分数作为因子的 Rank IC / 衰减 / 分层收益跑通（复用 S2 后既有评估面）
- 初步 DSR/PSR 读数（bt_analyzer 既有件——只求「能算出」不求显著）

### 4. 后续卡骨架

- 方向 2（截面排序模型正式卡）与方向 3（regime ML）的卡骨架，基于接线中发现的现实约束

## owned_files

```
python/cquant/ml_lab/**（体检+小修）
python/cquant/backtest_vector/strategies/ml_strategy.py（接线若需）
python/tests/unit/test_ml_loop_wiring.py（新——全链冒烟）
docs/plans/本卡验收勾选
```

## 验收

- [x] 体检报告（组件×门禁矩阵 + 发现清单）——见变更报告（ruff+mypy 零欠账；G3 断层=无 ML 全链生产装配冒烟，本卡补齐；发现清单 5 项归 ML-2/Lead）
- [x] 基线模型全链 G3 冒烟绿（训练→工件→回测非零信号→IC 可算）——`python/tests/unit/test_ml_loop_wiring.py` 11 用例（合成市场全链：PurgedKFold→MLflow→gold_predictions→MLModelStrategy 生产装配→非零成交→RankIC/衰减/分层）
- [x] DSR/PSR 初步读数产出——单测内 SharpeMetrics+AnalysisRunner 落库断言 + 真数据初读（catalog 副本 top-500 / 2025 全年 16 因子，读数见变更报告，只求能算出）
- [x] 全量 + 双门禁 + CI 红线（八连绿态保持）——全量 unit 2907 passed；ruff/mypy 域内零违规（CI 由 Lead 合并后触发）
- [x] ML-2/ML-3 卡骨架——`docs/plans/2026-12-26-ml2-cross-sectional-ranking.md` + `docs/plans/2026-12-26-ml3-regime-ml.md`

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`f7c1df4`）；**本卡不做 alpha 研究**（基线模型唯一目的是接线）；PurgedKFord/WF 既有语义零改动；ps 错峰；conda `cQuanty`；禁碰生产 catalog；额度死亡即留进度报告。
