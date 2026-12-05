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

- [ ] 现有全部 parity 闸门不改且全绿（31/31 parity + GA/GC/GAP1）
- [ ] 5000×500 wall 改善 ≥2×（vs R1 的 1.67s）
- [ ] Python 侧 `_simulate_rust()` 代码量净减少（Polars 中间步骤消除）
- [ ] maturin 构建通过

## 纪律
Rust 子模块 dev 分支 + push origin；TEAM_DESIGN §3.7/3.8；开工先 merge main
