# R3-P0：持久化 Arrow 批量写 + rust det 基线（R3-P 首卡）

> 创建：2026-12-11 · 派发：backtest-engineer（worktree 隔离）
> 依据：`docs/research/2026-12-10-r3-migration-assessment.md` §6.2 P0+P4（Lead 裁决独立立项）
> 类型：性能批（R3-P 序列之首；分钟级路线 B 的硬前置）

## 背景与实测证据

- R3 评估实测（5000×500 MultiFactor 全链 17.59s）：**持久化占 67.8%（11.93s）**——机制是 `iter_rows()` 逐行组 tuple → `INSERT OR REPLACE ... executemany`（run.py:2101-2137 / 2055-2084；duckdb_backend.py:37-40），速率 ~3-4ms/行
- 同进程 Arrow 批量对照（register(arrow) + CREATE TABLE AS）：**0.025s ≈ 400×**
- 500×250 档更极端：持久化占 94%。生产 WF 多 fold 场景正在按分钟支付本应毫秒级的写盘

## 任务项

### P0：Catalog 批量写路径

1. `datahub` 的 duckdb backend（duckdb_backend.py:37-40 一带）`upsert` 增加批量路径：Arrow/DataFrame register + `INSERT OR REPLACE INTO ... SELECT`，保持 **upsert 幂等语义**（重放不重复、不丢行）
2. `_persist_signals` / `_persist_fills` / `_persist_positions`（run.py）改走批量路径；**列集单一事实源不变**（S1-T8 `_GOLD_FILLS_COLUMNS` 清单派生逻辑保持；`_ensure_fills_schema` 自动迁移行为不变）
3. 快照级小表（portfolio_snapshots/risk 系列/run 行）可不动——非瓶颈，动反而扩风险面（卡内自行判断并在报告声明）
4. **写盘内容逐行等价**：批量路径写出的行与原逐行路径**完全一致**（值/类型/列序）——这是等价闸门，不是「差不多就行」

### P4：rust 路径 det 基线（随卡）

- R3 §5 缺口：rust 路径分段无 canonical 基线。把 5000×500（或基准规模）的 rust 分段（ctx/kernel/持久化）计时进 `configs/benchmarks/baseline/`，接入既有 perf-gate（wall>30% 防回归门禁）

## 等价与验收

- [ ] **G3 生产装配冒烟**：真实 `BacktestRunner.run`（rust 与 python 双路径）→ 落盘 → 读回，与改造前对照**逐行逐值一致**（可用既有 e2e fixture 跑改造前后各一次留 digest）
- [ ] 幂等重放测试：同 run 二次落盘不产生重复行
- [ ] 行数一致：批量 vs 逐行路径行数相等（含空表/单行/边界）
- [ ] 全量 `pytest python/tests/unit -q --no-cov` 0 红（S1-T8 fills 迁移、gold_positions、signal_details 等持久化邻域必须全绿）
- [ ] 性能证据：5000×500 MF 持久化段 11.93s → **<1s**（报告口径：分段计时前后对照，同机同种子）
- [ ] P4：perf-gate 接入 rust det 基线并通过

## 约束与风险

- run.py 属 R0 冻结区，但本卡只动**输出通道**不动引擎语义——撮合/信号/指标计算路径零改动；若发现必须动语义才能批量写，**停下来上报**而不是绕
- Q1 质量批（lint）可能在同文件做机械修复：开工先 merge main，若 Q1 先合并则在 worktree rebase/merge main 再继续
- 禁碰生产 catalog；bench 用临时 catalog
- T1-A 的 Parquet 湖不涉及
