# R3-P3：BreakoutPullback precompute-once spike（R3-P 系列收官探针）

> 创建：2026-12-18 · 派发：backtest-engineer（worktree 隔离）
> 依据：R3 报告 §6.2 P3——**spike 性质**（探针卡，不等价则止步存档）
> 类型：性能 spike · 冻结区位级等价纪律

## 背景

- R3 报告：Breakout 信号层 ~80s 量级（5000×500 压力口径，估计——spike 时以实际定基）
- 方案（报告既定）：套用 **S43 ATR 模式**——全帧一次物化滚动指标 vs 逐调用重算；位级等价验证后接入
- **止损线（卡的核心）**：S29 序/滚动语义若无法位级等价（S1-T7 的 1-ULP 前科：rolling_mean 截断序列与全序列差 1 ULP 曾被迫放弃尾部截断优化）——**止步存档**，产出「为何不等价」的实证报告即可交付，不算失败

## 任务项

### 1. 定基

- det harness 或 breakout 专项 bench（S1-T7 建立的 `benchmark_backtest.py` 有 breakout 维度）取当前信号层基线（真实可跑规模——若全市场压力场景 0 成交口径无效，改用能产生成交的代表性参数并在报告声明）

### 2. Spike 实现（等价探针，不接生产）

- 分支上实现 precompute-once 版本（全帧滚动指标一次物化），**与现实现对照**
- 位级闸门：信号 `.equals()`（S29 序：buy=strength desc+asset_id / sell=asset_id）+ 成交后 fills/NAV digest
- 滚动窗口语义逐位（ATR/rolling mean 的累积顺序）

### 3. 裁决三选一（报告必答）

- **等价** → 接入生产 + 性能对照 + 全套回归（升级为正式卡）
- **1-ULP 类不等价** → 止步存档（实证差异样本+根因），保留 spike 分支与报告
- **等价但收益不显著**（<2×）→ 存档不接入（复杂度不值）

## owned_files

```
python/cquant/backtest_vector/strategies/breakout_pullback.py（spike 分支）
python/tests/unit/（spike 等价探针测试）
docs/plans/本卡验收勾选
```

## 验收

- [ ] 基线实测（非估计）
- [ ] 裁决三选一有实证（等价证明 或 不等价样本 或 收益数据）
- [ ] 若接入：全套位级闸门 + 全量 + CI 红线；若止步：报告完整、分支存档
- [ ] CHANGE.md 条目（spike 结论无论哪样都是有效交付）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`5e4bf28` 含 A1）；冻结区纪律；CI 全绿态保持；ps 错峰；禁碰生产 catalog。
