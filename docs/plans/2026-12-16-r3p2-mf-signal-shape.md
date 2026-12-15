# R3-P2：MultiFactor 信号形状优化（逐日 filter → 按日预分组）

> 创建：2026-12-16 · 派发：backtest-engineer（worktree 隔离）
> 依据：`docs/research/2026-12-10-r3-migration-assessment.md` §6.2 P2（R3-P 序列第三卡，P0/P1 已合并）
> 类型：性能批 · 冻结区信号层形状重构（与 P1 同风险级别，位级等价唯一标准）

## 背景与实测基线

- R3 报告：MF 5000×500 策略纯计算 2.76s（占引擎段大头；P0/P1 落地后全链 ~8.8s 中仅剩此项 >1s）
- 病灶形状：MultiFactor `generate_signals` 对 features 做逐日 `filter(trade_date==td)` 全帧重扫（与 P1 的 ctx 同构病）
- 方案（报告既定）：features 按日预分组（`partition_by`/预 join），打分逻辑不动
- 预期：2.76s → **~0.5s 量级**（未实测外推，spike 时定基——报告原文口径）

## 任务项

### 1. 复现定基

- 用 `scripts/benchmark_backtest_rust.py`（P0/P1 建立的 det 分段 harness）对 MF 策略取基线——注意该 harness 的 signal_ctx 段是否含策略侧计算，若不含则补一个 MF 专项分段或用 r2 bench 口径（报告 §2.2 的「策略纯计算」列）

### 2. 形状重构

- MultiFactor 打分的逐日 filter 改按日预分组；**打分/tiebreaker/权重逻辑零改动**（S29/S30 语义冻结）
- 若发现逐日循环本身可消除（整段向量化），同样以位级等价为前提，收益更大但须更全的闸门

### 3. 位级等价闸门（与 P1 同套）

- 信号 `.equals()`（改造前后全量对照，多资产/并列分/权重边界用例）
- **S30 tiebreaker 闸门**（composite desc, asset_id asc——平值截断确定性必须逐位不变）
- R0 冻结基线零移动 + parity + G3 双引擎 digest（随机列 P0/P1 口径）
- rust det 基线：signal_ctx 段如变化则重录留痕（anchor 更新 + 原因）

## 验收

- [ ] 基线复现（改造前分段计时）
- [ ] MF 策略计算段 → **≤1s**（5000×500；报告外推 ~0.5s，达标线放宽到 1s 给 spike 余地）
- [ ] 信号 `.equals()` + S30 + parity + G3 digest 全绿
- [ ] 全量单测 0 红 + ruff/mypy（钉版）绿 + 全量跑前 ps 错峰
- [ ] det 基线更新留痕（如有）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`270a32e`，含 CI-T1 + 环境钉版 + ci.yml python job 构建 cquant_py）；冻结区红线与止损线同 P1（1-ULP 即止步，修复循环 ≤2 轮回退）；**注意：main 的 CI 现已双 Job 全绿——你的卡是 CI 全绿后的第一张性能卡，收尾不得引入任何 CI 红**（本地 ruff/mypy/全量三绿是底线）；禁碰生产 catalog；rust 子模块预期零改动。
