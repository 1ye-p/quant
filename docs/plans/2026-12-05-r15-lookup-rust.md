# R1.5 任务卡：Lookup 构建迁移 Rust——5000 资产场景最后瓶颈

> 建立：2026-12-05 · 依据 R1 性能报告（lookup 构建 Polars 侧占 1.4s/1.67s 总耗时 = 84%）· R0 决议④ 延伸
> 执行者：backtest-engineer · worktree · 前置：R1 已合并（fill_kernel.rs 在子模块 main）

## 背景

R1 性能数据（5000×500 日频）：总耗时 1.67s，其中：
- **Python lookup 构建（Polars pivot/groupby/排序）≈ 1.4s = 84%**
- Rust day loop ≈ 0.27s

Fill 内核已向量化，但喂给它的**数据准备层**（prices → per-asset lookup arrays）仍在 Python/Polars。迁到 Rust 后预计总耗时降至 ~0.3s（**另 5× 提升**）。

## 任务

将 `fill_simulator.py` 中 `_simulate_rust()` 的 lookup 构建段（目前用 Polars DataFrame 操作准备 per-asset price arrays）移入 Rust 内核：

1. **现状分析**：读 `fill_simulator.py` `_simulate_rust()` 找到 lookup 构建代码（Polars pivot / groupby / sort → per-asset numpy arrays）
2. **Rust 侧**：在 `fill_kernel.rs` 中新增 `prepare_lookup()` 函数（或扩展 `fill_simulate()` 签名直接接收原始 DataFrame 数据），将 Polars 操作改写为 Rust 原生循环
3. **数据交换**：直接传 raw arrays（trade_date + asset_id + OHLCV 列的 numpy 数组），Rust 内部构建 BTreeMap/HashMap lookup
4. **等价闸门**：现有全部测试不改（接口透明——Python 侧调用方不感知内部变化）
5. **性能基准**：5000×500 wall 对比（R1.5 前 vs 后）

## owned_files

```
rust/crates/cquant-event-engine/src/fill_kernel.rs    # lookup 构建逻辑
rust/crates/cquant-py/src/lib.rs                      # 绑定扩展（如需改签名）
python/cquant/backtest_vector/fill_simulator.py       # _simulate_rust() 简化
python/tests/unit/test_rust_fill_parity.py            # 现有测试不改（应全绿）
scripts/spike/r1_fill_bench.py                        # 性能基准更新
```

## 验收

- [x] 现有全部 parity 闸门不改且全绿（31/31 parity + GA/GC/GAP1）
- [x] 5000×500 wall 改善 ≥2×（vs R1 的 1.67s）
- [x] Python 侧 `_simulate_rust()` 代码量净减少（Polars 中间步骤消除）
- [x] maturin 构建通过

## 结果（2026-12-05 收口）

- **瓶颈剖析**（5000×500=2.5M 行，`_ArrayPriceLookup.build` 1.338s）：prev_close
  块（lexsort+argsort+双 scatter）**0.866s=65%** 为最大单项；其次 2×hash join
  0.158s、asset unique+sort 0.148s、6×field scatter 0.212s、`asset_id.to_list()`
  0.206s（2.5M Python str 物化）。
- **方案**：`fill_simulate()` 签名改为 raw-rows 平面（R1.5）——Python 侧仅提取
  零拷贝列（int32 epoch 日、**Categorical u32 物理编码**替代逐行字符串、
  float64 值列 NaN 预编码 + 仅含空值列携带 null mask 保住 null→default vs
  NaN→传播的语义区分）；Rust `PriceMatrices::build` 单遍 fused scatter（帧序
  last-wins）+ prev_close **帧序携带快径**（逐资产日期非降序探测成立时免排序，
  乱序帧回退 decorated 全序排序，位级同义）。
- **等价闸门**：31/31 parity + GB 26（1 skip 既有）+ GA/GC/GAP1 22 + 邻域套件
  113 全绿（未改任何测试）；附加差分：null/字面 NaN 混合、缺 adj_factor 列、
  乱序帧（回退路径）、null 键 fail-loud 均 parity OK。
- **性能**（r1_fill_bench，同机同种子）：rust 路径 5000×500 5 日调仓
  **1.42s → 0.26s（5.5×）**；--daily 重日循环 **2.60s → 0.39s（6.8×）**；
  Python oracle 路径不变（1.63-1.94s 随机器负载）。超额完成 ≥2× 验收线，
  达到任务卡 ~0.3s 预期。
- 子模块分支 `dev/r1.5-lookup` 已 push origin。

## 纪律
Rust 子模块 dev 分支 + push origin；TEAM_DESIGN §3.7/3.8；开工先 merge main
