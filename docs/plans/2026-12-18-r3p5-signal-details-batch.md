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

- [ ] 基线复现（改造前分段计时）
- [ ] 该段 54s → **≤5s**（360K 行量级；向量化+Arrow 后应为亚秒~秒级）
- [ ] row-for-row 等价 + 截断语义 + 行序闸门全绿
- [ ] 全量 0 红 + ruff/mypy 钉版绿 + CI 红线（**CI 现应为全绿态——不得破坏**）
- [ ] det 基线重录留痕

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`fb8b713` 含 D1）；冻结区纪律（只动输出通道不动语义——D2-A 截断与 S30 序是语义）；全量跑前 ps 错峰；禁碰生产 catalog。
