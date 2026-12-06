# R2 任务卡：引擎日循环 + 风控状态机迁移 Rust

> 建立：2026-12-06 · R0 决议④ 延伸（切线 b：分段迁移）· 前置：R1.5 fill 内核已上线
> 执行者：backtest-engineer · worktree · 子模块 dev 分支 + push origin
> 里程碑：**cQuant 回测引擎核心全面 Rust 化**

## 架构设计

### 现状（R1.5 后）
```
Python engine.py 日循环（~1600 行）:
  for each trading day:
    ├─ [调仓日] StrategyContext → strategy.generate_signals(ctx)  ← Python/Polars（保留）
    ├─ [调仓日] pretrade risk policies (evaluate)                  ← Python
    ├─ [每日] forced-exit check (check_exits)                     ← Python
    ├─ [每日] regime state machine                                ← Python
    ├─ [每日] cooldown / T+1 / pending 管理                       ← Python
    └─ [每日] → fill_simulate() [Rust R1.5]                       ← 已 Rust
```

### 目标（R2 后）
```
Python（数据准备 + 信号）:
  prices/features 加载 → strategy.generate_signals(全窗口) → 信号时间线
  ↓ (一次性传入)
Rust engine_loop:
  for each trading day:                                          ← 全 Rust
    ├─ [调仓日] 读取预计算信号 → 目标权重
    ├─ [调仓日] pretrade risk policy 链（顺序/短路/覆盖）
    ├─ [每日] forced-exit 五重状态机（stop_loss/regime/cooldown/tier/pending）
    ├─ [每日] NAV / drawdown / 杠杆快照
    └─ [每日] 内联 fill 内核（复用 R1.5 逻辑）
  ↓ (一次性返回)
Python（持久化）:
  fills + snapshots + signals + risk_states → DuckDB
```

### 关键决策（已定，无需再讨论）

1. **信号生成留 Python**（S59：Polars rolling 1-ULP 敏感，不可迁移）
2. **信号预计算**：策略在回测开始前一次性生成全窗口信号（多数策略已是如此——StaticTopN/MultiFactor/BreakoutPullback 均支持批量）
3. **有状态策略适配**：如果策略需要逐日前视（如 regime 感知信号），Python 侧预计算时传入 regime 时间线
4. **feature flag**: `CQUANT_RUST_ENGINE=1`（独立于 CQUANT_RUST_FILL）
5. **Python 路径保留**：现有 engine.py 不删，作为 oracle/fallback

## 语义规范（R0 清单 §1.E S32-S43 + §1.A S01-S07）

Worker 必读 `docs/research/2026-12-02-r0-semantic-inventory.md`。核心要点：

### 调仓日逻辑
- **S01** next-bar 执行：T 信号 → T+1 成交
- **S05** 调仓日历（1d/1w/1mo）
- **S33** policy 顺序链：顺序评估，REJECT 短路，CLIPPED 覆盖后不恢复
- **S34** 风控快照基数（drawdown=NAV 估计器 / leverage=先前持仓 / NAV=initial_cash）

### 每日逻辑
- **S32** 双通路：pretrade 仅调仓日 / check_exits 每日
- **S35** entry_price = 信号日 T close（非成交日 T+1）
- **S36** trailing peak 首见初始化、仅新高更新
- **S37** forced-exit 同日执行（与调仓 T+1 不对称——有意语义）
- **S38** 阻断卖出每日重试至下个调仓日
- **S39** 冷却：全平资产下个调仓日剔除
- **S40** 部分平仓 remaining + 尘埃升级
- **S41** GlobalStop tier 梯 + ratchet
- **S42** regime 减仓三态 + 空 signal 日也推进
- **S63** 调仓日空信号：持仓保留不清仓

### R0-G3 闸门（51 条确定性测试——全部须双路径绿）

## 任务分步

### Step 1：Python 侧信号预计算提取
从 `engine.py` `_run_impl` 中提取「策略信号生成」为独立函数：
```python
def _precompute_signals(spec, ctx_builder) -> dict[date, dict[str, float]]:
    """一次性生成全窗口信号时间线"""
```
确保所有策略类型（StaticTopN/MultiFactor/BreakoutPullback/DSL/ML）兼容。

### Step 2：Rust 引擎日循环骨架
在 `rust/crates/cquant-event-engine/src/engine_loop.rs` 中实现：
```rust
pub struct EngineLoopInput {
    pub trading_days: Vec<i32>,           // epoch days
    pub rebalance_days: Vec<i32>,         // subset of trading_days
    pub signals: HashMap<i32, SignalSnapshot>,  // rebalance_day → weights
    pub risk_policies: Vec<RiskPolicyConfig>,
    pub initial_cash: f64,
    pub prices: PriceMatrices,             // R1.5 已有
    pub config: EngineConfig,
}

pub struct EngineLoopOutput {
    pub fills: Vec<FillRecord>,
    pub snapshots: Vec<NavSnapshot>,
    pub forced_exits: Vec<ForcedExitRecord>,
    pub risk_states: Vec<RiskStateRecord>,
    pub signal_details: Vec<SignalDetail>,
}

pub fn engine_loop(input: EngineLoopInput) -> EngineLoopOutput
```

### Step 3：风控状态机实现
在 Rust 中实现五重状态机（S32-S42）：
- Pretrade evaluate 链（S33 顺序语义）
- ForcedExit check_exits 每日循环（S37 同日/S38 重试/S39 冷却）
- GlobalStop tier 梯 + ratchet（S41）
- Regime scale 三态（S42）
- Trailing peak / ATR / entry_price 追踪（S35/S36/S43）

### Step 4：内联 fill 内核
在 engine_loop 的日循环中直接调用 R1.5 的 fill 逻辑（不再作为独立函数调用——合并为单次遍历）。

### Step 5：pyo3 绑定 + Python 集成
`fill_simulator.py` 或新文件 `engine_rust.py` 中添加分派：
```python
if rust_engine_requested() and rust_engine_available():
    result = cquant_py.engine_loop(prepared_input)
else:
    result = <现有 Python engine 路径>
```

### Step 6：等价闸门
全部现有测试不改且全绿（R0-G3 的 51 条确定性闸门是核心验收）。

## owned_files

```
rust/crates/cquant-event-engine/src/engine_loop.rs    # 核心（新增，预计 ~2000 行）
rust/crates/cquant-event-engine/src/fill_kernel.rs    # 复用/内联
rust/crates/cquant-py/src/lib.rs                      # engine_loop 绑定
python/cquant/backtest_vector/engine_rust.py          # 新增：Python 侧集成
python/cquant/backtest_vector/engine.py               # 添加分派（feature flag）
python/cquant/backtest_vector/run.py                  # 装配点
python/tests/unit/test_rust_engine_parity.py          # 新增：双路径对照
scripts/spike/r2_engine_bench.py                      # 性能基准
```

## 验收

- [ ] R0-G3 51 条确定性测试双路径全绿
- [ ] perf_equiv 位级冻结参照双路径全绿（GA/GB/GC/GAP1）
- [ ] 全量单测 0 新增失败
- [ ] 5000×500 性能对比（Python engine vs Rust engine loop）
- [ ] CQUANT_RUST_ENGINE=1 feature flag 可用
- [ ] cargo test --workspace 全绿

## 约束

- **信号生成留 Python**（S59 ULP 约束）
- **现有 engine.py 不删**（oracle/fallback）
- 子模块 dev 分支 + **push origin**（v1 丢失教训）
- TEAM_DESIGN §3.7/3.8；开工先 merge main

## 预估

这是最大单卡——预计 2000+ 行 Rust + 深度语义复刻。建议 worker 分步提交（每步跑闸门确认），不要一次性大爆炸。
