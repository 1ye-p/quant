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

- [x] 根因结论（容器复现证据或等价论证）——见下方「结果」
- [x] 修复后容器（Linux）33/33 绿 + 本地（macOS）33/33 绿——双平台等价首次显式验证（口径更新：文件现 42 用例；容器 42/42 × POLARS_MAX_THREADS=2/4/12 三档，含容器内 Linux 构建的 cquant_py 真实 rust 接线用例；本地 42/42）
- [x] 全量 + 双门禁绿；CI 转绿（本卡合并后 Unit 步骤应恢复）
- [x] CHANGE.md 条目（含根因链）

## 结果（2026-12-17 · backtest-engineer）

**根因（Docker ubuntu 24.04 + micromamba conda-forge polars==1.40.1 容器复现）**：
判别量是 **polars 线程池大小**——Lead 的 PYTHONHASHSEED 三种子与版本钉版排查均未覆盖此量。
CI runner 4 vCPU → `POLARS_MAX_THREADS=4`；容器设 2 或 4 即复现 CI 同型 8 红（test id 逐一一致），
默认 12（本地开发机同）恒绿。机制：小线程池下 polars `filter` 的并行 take 把日切片输出切成
**2 chunk**，而 `partition_by` 组帧保持 **1 chunk**；`mean/std/median` 规约按 chunk 分部分和再合并
→ 同值不同物理布局的规约结果相差 1-3 ulp → z-score/composite/strength 位级漂移 → dict 路径 vs
filter 路径 `.equals()` False。chunk 切分对给定（池大小×行数）确定性 → CI 四 run 稳定红、本地恒绿。
（推论：filter 路径自身的规约在 R3-P2 之前就随机器核数漂 ulp——R3-P2 等价闸门只是首次在同进程内
把它照出来。）

**修复**（`strategies/multi_factor.py` +19 行含注释）：`generate_signals` 日截面获取后
`day_features.rechunk()` 收敛到规范单 chunk——单 chunk 输入零拷贝 no-op（大池开发机位级不动，
S29/S30 打分语义与 R0 冻结基线零移动），多 chunk 输入（小池 CI / chunked Arrow 批次）收敛后两
路径与任意池大小位级一致。StaticTopN 同点探针（2-chunk 直接喂）0 天分歧——无浮点规约，不动。

**回归闸门新增**（同测试文件 +~80 行）：`test_mf_signals_chunk_layout_independent`（手工 2-chunk
日帧直喂，不依赖线程池大小，任意开发机修复前即红——macOS 实证先红后绿）+
`test_mf_signals_chunky_parent_frame_bit_equal`（2-chunk 父帧端到端，双获取路径）。

**容器 rust 腿**：容器内以 rsproxy/conda 工具链（rustc 1.100.1 + maturin 1.12.6 + conda gcc）
从钉定子模块 commit `0b6cc42` 构建 manylinux cquant_py wheel 并安装——
`test_rust_engine_path_consumes_precompute` 在 Linux × pool=2/4/12 全绿（42/42 × 三档）。

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`3b7e7a4`）；冻结区纪律（S 语义零变化——本卡修的是「取数形状的平台一致性」）；CI 红线；禁碰生产 catalog。
