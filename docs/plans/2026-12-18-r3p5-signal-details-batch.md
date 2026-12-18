# R3-P5：signal_details 物化批量化（B2 明细逐行 Python → 向量化批量）

> 创建：2026-12-18 · 派发：backtest-engineer（worktree 隔离；P0 域续卡）
> 依据：R3-P2 上报①——`_persist_signal_details` 54s = MF 5000×500 真实装配 wall 的 **94%**（360K 行 `iter_rows` 逐行 Python 物化；P0 的 Arrow 批量只覆盖 signals/fills/positions 三大表，B2 明细表写入路径未受益）
> 类型：性能批 · P0 同款等价纪律（写盘内容逐行等价是闸门）

## 任务项

### 1. 基线与瓶颈确认

- det harness（`scripts/benchmark_backtest_rust.py`）对 MF 5000×500 取 `_persist_signal_details` 分段基线（R3-P2 实测 54s；注意 det 基线 canonical 口径是否含此段——P2 基线重录时留过口径注记）

### 2. 向量化重构

- B2 明细物化（`gold_bt_signal_details`）从逐行 Python 组 dict 改 Polars 向量化构造（cross/composite 展开列式化），落盘走 `Catalog.upsert` DataFrame（Arrow 批量路径——P0 已建）
- **语义红线**：D2-A 的 `4×top_n/日` 硬上限截断语义逐位保持（run.py:2200 一带）；S30 tie 序列的行序/选取集逐位不变；列集单一事实源不变
- 快照小表若有同类逐行残留一并评估（报告声明，不强制）

### 3. 等价闸门

- 改造前后 `gold_bt_signal_details` **row-for-row 逐行逐值一致**（含行序；同 run 双跑对照或 A/B 双库——P0 口径）
- 截断语义用例（>4×top_n 日构造超额截面 → 截断集逐位一致）
- 全量 + parity + 双门禁；det 基线该段重录留痕

## owned_files

```
python/cquant/backtest_vector/run.py                # _persist_signal_details 区段
python/tests/unit/test_signal_details_endpoint.py   # 邻域
python/tests/unit/（等价新用例文件）
docs/plans/本卡验收勾选
```

## 验收

- [x] 基线复现（改造前分段计时）
- [x] 该段 54s → **≤5s**（360K 行量级；向量化+Arrow 后应为亚秒~秒级）
- [x] row-for-row 等价 + 截断语义 + 行序闸门全绿
- [x] 全量 0 红 + ruff/mypy 钉版绿 + CI 红线（**CI 现应为全绿态——不得破坏**）
- [x] det 基线重录留痕

## 验收证据（2026-12-18，worktree agent-a7414032fb8a459c8）

- **基线复现**：MF 5000×500 det harness（真实装配，rust 强制）`persist::_persist_signal_details` = **57.78s**（`artifacts/benchmarks/2026-12-18_r3p5_baseline_pre.json`；卡述 54s 同源）
- **改造后**：同 harness 同维 **0.71s**（-98.8%，≤5s 目标 7× 超额达成）；run wall 70.05s → 13.47s（persist 总占比 94% → 5%）
- **row-for-row 等价（真实装配 A/B 双库）**：改造前后各一次 MF 5000×500 全链跑，`gold_bt_signal_details` 14,400 行，排除 run_id 后内容序（ORDER BY trade_date, asset_id）**sha256 digest 逐位一致**（`b76a036765c1df99…` 两侧相同；A/B dump 脚本与 digest JSON 留 `artifacts/benchmarks/r3p5_ab/{pre,post}/`）；parquet 复核：schema 相等、`score/prev_weight/new_weight` **浮点位级（uint64 view）相同**、`factor_scores_json` 字符串列全等、`rank/action` 全等。已知良性差异：物理写入序（rowid）不同——P0 批量通道 `_upsert_arrow` 的 `unique()` 无 maintain_order 的既有属性（fills 同源），任何 ORDER BY 读数一致，非本卡回归
- **fuzz oracle 等价**：`python/tests/unit/test_signal_details_batch_equivalence.py`——200 种子随机记录（rank 平列/NULL、重复 asset_id dict 语义、缺列、未打分持仓成员、cap 击穿、恶劣浮点）× 新 `_signal_detail_rows` vs 测试内冻结的旧逐行 oracle，逐行逐值（含行序、`json.dumps` 浮点格式 `1e-05`/`NaN`/`Infinity`）全绿
- **截断语义**：`test_cap_breach_trim_set_identical`（>4×top_n 超额截面 → 击穿裁剪集逐位一致）+ `test_candidate_budget_rank_ties_stable`（候选 rank 平列稳定序）+ 既有 `test_signal_sink.py` 边界裁剪 11 例全绿
- **canonical det 门禁**：`scripts/benchmark_backtest_rust.py`（StaticTopN 口径）run wall / signal_ctx / rust_kernel / persist 四门禁全 PASS（5000×500 wall 6.44s vs 基线 8.46s，-23.9%；persist +0.4%/-3.6% 均在阈内）——canonical 基线文件未动，MF 段前后对照 JSON 留 artifacts/ 为重录留痕

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`fb8b713` 含 D1）；冻结区纪律（只动输出通道不动语义——D2-A 截断与 S30 序是语义）；全量跑前 ps 错峰；禁碰生产 catalog。
