# R3-P2D：CI-only dict/filter 等价分歧定位（Linux 平台特异性）

> 创建：2026-12-17 · 派发：backtest-engineer（worktree 隔离；R3-P2 作者）
> 症状：`test_mf_features_precompute_equivalence.py` 8/33 例在 CI 稳定红（bc5f1e1 起四 run 同型），本地恒绿——**CI 红的直接病灶，最高优先**

## 失败清单（run 3acc1c1 实录）

- `test_mf_signals_bit_equal_dict_vs_filter[True-fill_0/fill_median/exclude/risk_penalty/bogus_mode]` ×5（`signals mismatch @ 2025-01-02/03`）
- `test_mf_weight_boundaries_bit_equal[True]` ×1
- `test_generate_day_signals_with_without_features_ctx_bit_equal[[] / SSE:600000]` ×2

共性：`.equals()` False 但两侧 shape 相同、可见行值相同（0.152929 等）——**差异在行序或被截断显示的行**。注意 `[True-...]]` 参数第一维（大概率 reverse/shuffle 帧标志）的用例全红、`[False-...]]` 全绿。

## 已排除假设（Lead 本地实证）

- ❌ PYTHONHASHSEED（seed=1/42/2026 三跑全绿）
- ❌ 版本漂移（polars/duckdb 全钉且 CI 生效）
- ❌ 跨进程随机（CI 四 run 稳定同型 = 确定性差异）

## 待查假设（按优先序）

1. **Linux polars `partition_by(maintain_order=True, as_dict=True)` 行序怪癖**（1.40.1 Linux 构建 vs macOS 构建的执行面差异）——dict 路径每日期组内行序 ≠ filter 路径行序 → 若策略打分/去重对行序有隐性依赖（tie 顺序/first-last 语义/row_index），即产生值同序不同的信号帧
2. 策略层对输入行序的隐性依赖本身就该修（无论 1 是否成立——`[True-...]` shuffle 帧参数存在却只有 CI 暴露，说明等价性对行序的假设未被两平台验证）
3. tz/UTC（低概率——日期是字面量）

## 方法（建议）

1. **Docker ubuntu 复现**（决定性）：`open -a Docker` 起 daemon → ubuntu 容器内 micromamba 按 environment.yml 建 env → 跑该测试文件 → 应复现 8 红；若 daemon 起不来改用 CI 日志深挖（Lead 可再请用户贴完整 traceback 段）
2. 容器内最小化：单用例 + 打印两侧帧全文 diff（行序差在哪）
3. 定位后修因：若 polars 行序怪癖 → dict 路径加确定性排序兜底（sort by key 列）或 `partition_by` 换等价实现；若策略行序依赖 → 显式 sort 收敛（两路径同一规范序）
4. 修后验证：容器内 33/33 + 本地 33/33（双平台等价）+ 全量 + CI 红线

## owned_files

```
python/cquant/backtest_vector/engine.py 或 strategies/multi_factor.py  # 视根因
python/tests/unit/test_mf_features_precompute_equivalence.py          # 平台回归注记
docs/plans/本卡验收勾选
```

## 验收

- [ ] 根因结论（容器复现证据或等价论证）
- [ ] 修复后容器（Linux）33/33 绿 + 本地（macOS）33/33 绿——双平台等价首次显式验证
- [ ] 全量 + 双门禁绿；CI 转绿（本卡合并后 Unit 步骤应恢复）
- [ ] CHANGE.md 条目（含根因链）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`3b7e7a4`）；冻结区纪律（S 语义零变化——本卡修的是「取数形状的平台一致性」）；CI 红线；禁碰生产 catalog。
