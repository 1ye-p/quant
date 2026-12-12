# R3-P1：ctx 构建单遍化（逐日 filter → 全帧一次 group_by）

> 创建：2026-12-12 · 派发：backtest-engineer（worktree 隔离）
> 依据：`docs/research/2026-12-10-r3-migration-assessment.md` §2.5/§6.2 P1（R3-P 序列第二卡，P0 已合并 `608cb4f`）
> 类型：性能批 · **冻结区位级等价重构（最高风险级别）**

## 背景与实测证据

- R3 报告 §2.5：ctx 构建的调用形状是**逐日 filter 72 次全帧扫描**（1.124s），等价单遍 `group_by`（纯 Polars，0.190s）= **5.9×**——API 使用形状问题，非语言问题
- P0 合并后全链分解（5000×500 MF）：载入 0.68s + 引擎 4.98s（其中 ctx ~1.1s）+ 持久化 ~0.5s——ctx 已是引擎段内最大可优化项
- R3 全链推演：P0+P1 后 MF 5000×500 ≈ 5.0s（-72% vs 17.6s 基线）

## 任务项

### 1. ctx 构建单遍化

- `_generate_day_signals` 的 tradability 计算/逐日切片：改全帧一次 `group_by`（或等价形状），消除逐日 filter 重扫描
- R3 §2.5 已验证「形状与一致性路径」——先复现报告的 5.9× 对照实验确认起点，再动生产路径
- 涉及的引擎装配层（BacktestRunner 的 day 循环喂入）零语义变化：喂给策略/引擎的逐日帧内容**逐位不变**

### 2. 位级等价闸门（本卡的唯一标准）

- tradability 逐日值与现实现 `.equals()`（改造前后全量对照）
- **R0-G3 闸门（S15/S16 位级）必须全绿**；`test_ctx_incremental_equivalence` 必须过
- 双引擎 parity + 51 闸门冻结基线零移动
- 生产装配 G3：真实 BacktestRunner.run（python+rust 双路径）改造前后 signals/fills/nav digest 全等

### 3. rust det 基线更新（预期内移动，非回归）

- P0 建立的 `backtest_rust_det` 基线中 ctx 段将大幅下降——**重录基线并留痕**（旧值→新值+原因），perf-gate 对新基线 3 连跑 PASS
- 其余分段（kernel/persist）应在噪声内

## 验收

- [ ] 改造前 5.9× 对照实验复现（报告口径）
- [ ] ctx 段 5000×500 计时 ~1.1s → **≤0.3s** 量级（分段计时前后对照，同机同种子）
- [ ] tradability `.equals()` 位级等价 + S15/S16 + ctx_incremental + parity 全绿
- [ ] G3 双引擎 digest 全等（fill_id/run_id/created_at run 级随机列按 P0 口径排除）
- [ ] rust det 基线重录留痕 + 门禁 3 连 PASS
- [ ] 全量单测 0 红 + ruff/mypy（Q1 钉版）全绿

## 约束与止损线

- **R0 位级冻结区**：表达式级等价是唯一验收标准——遇到无法位级等价的优化（1-ULP 类问题，S1-T7 曾因此放弃尾部截断优化）**止步存档上报**，不降级为容差制
- 修复循环 ≤2 轮（G6），不过则回退保持现实现并存档
- 开工先 merge main（含 Q1 + R3-P0 + L2-T1 卡）
- **全量套件跑前确认无其他 worker 同机并发**（TestClient setup 伪影教训；l2t1-fundflow worker 在途）
- 禁碰生产 catalog；rust 子模块预期零改动（纯 Python 形状重构）

## 预期收益汇总位（R3-P 进度）

P0 persist -98% ✅（已合并）→ **P1 ctx 5.9×（本卡）** → P2 MF 信号形状（未立卡）→ P3 Breakout precompute spike（未立卡）
