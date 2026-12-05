# R1 任务卡：Rust fill 内核——第一行生产 Rust 代码

> 建立：2026-12-05 · R0 决议④（切线 a：纯函数 fill 内核先行）· DB 评估 §4 建议
> 执行者：backtest-engineer · worktree · 前置：R0 全部闸门就绪（63 语义点 + 51 确定性测试 + 位级冻结参照）
> 里程碑：**cQuant 首个 Rust 生产组件**

## 目标

用 Rust 重写 `AShareFillSimulator.simulate()` 的日循环核心，作为 pyo3 扩展暴露给 Python 调用，以**位级等价闸门**验收——Python 实现保留为规范 oracle，Rust 为生产路径。

## 架构设计（已定，无需再决策）

```
Python 侧（不改接口）:
  BacktestEngine → AShareFillSimulator.simulate(weights_df, prices_df)
    ↓ 内部判断
  if rust_fill_available():
      fills, snapshots = cquant_py.fill_simulate(weights, prices, config)  ← 新
  else:
      fills, snapshots = <现有 Python 路径>  ← 保留为 oracle/fallback

Rust 侧（rust/ 子模块）:
  cquant-event-engine/src/fill_kernel.rs  ← 新增（核心）
    - 输入: arrow/ffi 传入的 weights + prices + config
    - 输出: arrow/ffi 返回的 fills + snapshots
    - 纯函数，无 Python 回调，无全局状态
  cquant-py/src/lib.rs  ← 扩展 pyo3 绑定
    - fill_simulate(weights_arrow, prices_arrow, config_json) -> (fills_arrow, snapshots_arrow)
    - 特性 flag: CQUANT_RUST_FILL=1 启用（默认 off，灰度切换）
```

## 语义规范（R0 清单 §1.B S08-S22，逐条复刻）

worker 必读 `docs/research/2026-12-02-r0-semantic-inventory.md` §1.B。核心要点：

- **S08** 卖先买后；卖出迭代 positions 插入序、买入迭代目标 dict 序
- **S09** 触发带 ±0.001
- **S10** sizing NAV = 当日 pre-sell NAV
- **S11** 买入现金缓冲 cash×0.98
- **S12** T+1 卖出限制
- **S13** 手数向下取整 100
- **S14** 参与率约束 clip + sqrt 滑点（同序浮点表达式）
- **S15** tradability = rules 层唯一路径（R0-G1 已收敛）
- **S16-S19** 涨跌停/价格带/prev_close/停牌
- **S20** 退市 NAV 归零
- **S21** ffill 缺口行参与率豁免
- **S22** raw_close = price/adj_factor
- **S23** 费用 Decimal 确定性（commission/stamp_duty/slippage）
- **S26** 现金记账

## 多粒度 API 前瞻（本卡只做 daily，接口预留扩展）

函数签名设计为 `fill_simulate(weights, prices, config, granularity)` 其中 granularity 本卡恒 `Daily`，但 enum 已定义 `Daily | Minute | Snapshot`——避免 R1.5 接分钟级时改接口重录 parity。

## 等价闸门（验收标准）

利用现有冻结参照（**不改参照，只加 Rust 路径断言**）：

1. **GA（synthetic）**: `test_perf_equivalence_baseline.py` 新增 `--engine rust` 参数，断言 Rust 输出与冻结 parquet 逐位一致
2. **GB（real_sample）**: 同上，`test_fill_equivalence.py` 双路径断言
3. **GC（breakout）**: 同上，`test_breakout_perf_equivalence.py` 双路径断言
4. **GAP1（participation）**: `test_participation_gate.py` 双路径断言（clip/滑点/豁免）
5. **R0-G3 闸门**: 51 条确定性测试在 Rust 路径下全绿（forced-exit/entry_price/delisting/行序竞争/policy 链/快照基数/regime/边界契约）
6. **性能对比**：全市场规模 synthetic（5000×250）Python vs Rust wall 数据

## owned_files

```
rust/crates/cquant-event-engine/src/fill_kernel.rs    # 核心实现（新）
rust/crates/cquant-event-engine/Cargo.toml            # 依赖（arrow 等）
rust/crates/cquant-py/src/lib.rs                      # pyo3 绑定扩展
rust/crates/cquant-py/Cargo.toml                      # 依赖
python/cquant/backtest_vector/fill_simulator.py       # 添加 rust 路径切换（feature flag）
python/tests/unit/test_rust_fill_parity.py            # 新增：Rust vs Python oracle 逐位对照
python/tests/unit/test_perf_equivalence_baseline.py   # 扩展：双路径断言
python/tests/unit/test_fill_equivalence.py            # 扩展
python/tests/unit/test_breakout_perf_equivalence.py   # 扩展
python/tests/unit/test_participation_gate.py          # 扩展
```

## 约束

- **位级等价是硬门槛**：Rust 输出必须与 Python 冻结参照逐位一致（含浮点运算次序——S14 sqrt 滑点的同序表达式要逐条复刻）
- **Python 路径不删**：保留为 oracle + fallback（灰度切换用 feature flag）
- Rust 编译产物不入 git（.gitignore 已有）；CI 构建在后续卡做
- **不动策略层/引擎日循环**——只替换 fill simulator 的内部实现
- TEAM_DESIGN §3.7/3.8；开工先 merge main
