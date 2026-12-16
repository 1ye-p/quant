# R4：rust 默认 sizing 语义对齐（剔负重归一分歧——R0 决策点补录 + rust 修复）

> 创建：2026-12-16 · 派发：backtest-engineer（worktree 隔离）
> 依据：R3-P2H flake 根因追查的精确定位（与 R3-P2 上报② MF fills 37≠36 同根）——**生产正确性优先级**
> 类型：冻结语义裁决 + rust 子模块修复

## 问题（已实证的最小复现）

- **分歧**：默认 sizing 下，信号含负强度时——python oracle：**正强度集内 1/n 重归一**（单正强度 pick → 权重 1.0）；rust 路径：**发出集 1/n 剔负不重归一**（2 信号含 1 负 → 幸存者权重 0.5）
- **实证链**（R3-P2H 报告）：combo e2e 账本单持仓 1/3、1/2 形态 + `signals 2 行含 1 负 → new_weights {600036: 0.5}`（oracle 应 1.0）；R3-P2 上报的小资产数 MF fills 37≠36 同形
- **暴露面**：`CQUANT_RUST_ENGINE=1` 生产路径（用户 .env 已启用）+ 含负强度信号的策略（MF/composite 天然产生）——**不是边角**：仓位系统性偏差（保留现金 1-1/n）
- **闸门为何没拦**：既有 parity/冻结 fixtures 全用等权正强度信号——两语义在无负信号时恒等。**闸门矩阵缺口**

## 任务项

### 1. R0 决策点核查与裁决补录

- 查 R0 语义冻结清单（63 决策点）是否已有 sizing 负强度裁决；若无：按 R0 基本原则（python oracle 为黄金标准）**oracle 重归一语义为规范**，补录为新决策点（编号顺延），注明本卡来源
- 若发现 R0 已裁决为 rust 现行为 → 停下上报（那就反过来要修 oracle——Lead+用户裁决，不自行定）

### 2. rust 修复（子模块纪律）

- rust 子模块 dev 分支修复默认 sizing 对齐 oracle（正强度集 1/n 重归一）；**push origin 后才可合并**
- 影响面排查：engine_loop.rs 的 sizing 段 + 所有消费默认 sizing 的路径（自定义 sizer 不受影响）

### 3. 闸门矩阵补缺（防再漏）

- parity/冻结 fixtures 增加含负强度信号的 sizing 用例（单正 pick=1.0 / 多正含负重归一 / 全负空仓）——python/rust 双路径逐位一致
- R3-P2 上报②的复现场景（小资产数 MF fills 37≠36）作为回归用例收编——修后应 37==37

## owned_files

```
rust/ 子模块（dev 分支）           # sizing 修复
python/tests/parity/ + 冻结 fixtures  # 负强度 sizing 用例
docs/（R0 决策点清单）             # 裁决补录
docs/plans/本卡验收勾选
```

## 验收

- [x] R0 裁决补录：核查 S01-S63 无 sizing 负强度裁决（S10/S27/S28/S34 均不覆盖负强度分支；S28 仅 EqualWeightSizer）→ 按 R0 基本原则补录 **S64**（D 节）+ 决议表 **⑤**（oracle 重归一为规范；rust 现行为系违背自身头注释的实现 bug——engine_loop.rs 头注释本就写明 "1/n over strength>0 assets"）
- [x] rust 修复 + 子模块 push origin：`origin/dev/r4-sizing` @ `0b6cc42`（自 `7a9686e`）；size_signals Default1N 的 n 改计正强度条目；+3 rust 单测（23/23 绿）+ fmt 清零 + workspace 全绿
- [x] 负强度 sizing 三态用例双路径逐位一致 + MF 37≠36 场景收编转绿：`test_rust_engine_parity.py` 31→37 用例（S64 三态+churn 4 例 + MF 小资产数回归 1 例）；**先红后绿自证**（旧内核复刻下 4 例红——单正/多正/churn 红在权重与 fills、MF 红在 weights 行分歧=账本 1/3、1/2 形态；修复后 37/37 绿）
- [x] 全量 + parity + 双门禁绿；**CI 不引入红**（全量 unit 0 红 + ruff/mypy 钉版绿 + rust fmt/clippy 对 engine_loop.rs 零新增）
- [x] 51 闸门 + perf_equiv 冻结基线零移动：GA/GB/GC 冻结 fixtures 位级 replay 全绿（0 failed）+ R0-G3 闸门家族+rust parity 88/88 + combo e2e 3/3 + det 基线 row_counts 双维 MATCH（5000×500/500×250）+ wall 门禁全 PASS（-4.7%/+4.2% 噪声内）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`3acc1c1`）；子模块改动必须 dev 分支+push origin+指针有效（历史教训 R1 v1）；冻结区纪律——本卡是「补裁决后修 rust 对齐」，不是改 oracle；CI 红线。
