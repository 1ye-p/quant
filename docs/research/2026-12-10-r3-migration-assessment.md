# R3 全面 Rust 迁移评估报告

> 执行：backtest-engineer（worktree agent-a40435d4a873aa305，base = main 1129165）
> 任务卡：`docs/plans/2026-12-10-r3-migration-assessment.md`
> 日期：2026-12-10 · 性质：只读调研 + 实测，零生产代码改动、零子模块改动
> 全部数字为当日实测（环境见 §1），无估算值冒充实测；个别标注「估计」处均显式声明。

---

## TL;DR

**R2 之后，Rust 引擎内核已只占全链路 wall 的 1-2%。当前真实瓶颈排序：持久化（68-94%）> 信号生成（策略相关，15-95%）> ctx 构建（6%）> 数据准备（4-8%）> 内核（1-2%）。前两名都是 Python API 使用形状问题（executemany 逐行写、逐日全帧重扫描），在 Python 内修复且有实测对照证据。结论：维持混合架构，不开 R3 迁移；开一张 Python 内收尾性能卡（R3-P），并给出重新评估的量化触发条件。**

---

## 1. 测量环境与工具

| 项 | 值 |
|---|---|
| 机器 | Intel Core i7-9750H @ 2.60GHz，16 GB RAM，macOS Darwin 25.2 |
| Python | 3.12.11（conda `cQuanty`） |
| 关键库 | polars 1.40.1 · duckdb 1.5.3 · numpy 1.26.4 |
| Rust 扩展 | cquant_py 0.1.0（site-packages，含 `engine_loop`/`fill_simulate`；当日 r2 bench bit-equal 全过，证明扩展与子模块语义闸门一致） |
| Feature flags | `CQUANT_RUST_ENGINE=1`（R2 引擎日循环）+ `CQUANT_RUST_FILL=1`（R1 fill 内核，engine_loop 内联） |

**工具与命令**（worktree 根目录执行，`CQUANT_API_KEY=` 置空，catalog 均为内存库或临时文件库，未触碰生产 catalog）：

```bash
# A. 双引擎对照（内置 harness，bit-equal 硬校验）
conda run -n cQuanty env CQUANT_API_KEY= PYTHONPATH=python \
    python scripts/spike/r2_engine_bench.py --assets 5000 --days 500   # 及 --assets 500 --days 250

# B. fill 内核专项（内置 harness）
conda run -n cQuanty env CQUANT_API_KEY= PYTHONPATH=python \
    python scripts/spike/r1_fill_bench.py --assets 5000 --days 500

# C. Python oracle 数据段 + 引擎分段（内置 harness，perf-gate 基线工具）
conda run -n cQuanty env CQUANT_API_KEY= PYTHONPATH=python \
    python scripts/benchmark_backtest.py --dims 5000x500 500x250 --no-gate --tag r3_assess

# D. Rust 路径内部分段 + 生产持久化方法实测：临时脚本（已按任务卡纪律删除），
#    方法：在 bench 进程内 monkeypatch 计时包装以下调用点（与 benchmark_backtest.py
#    的 _StageClock 同一技术，引擎本体零改动）：
#    - cquant_py.engine_loop                          → rust_kernel 段
#    - VectorBacktestEngine._generate_day_signals     → signal_ctx 段（engine.py:548）
#    - strategy.generate_signals                      → strategy_pure 段（内嵌于 signal_ctx）
#    - _compute_returns_from_nav / _compute_benchmark_returns /
#      _build_net_returns / metrics.compute_metrics    → postproc 段
#    - 整体 engine.run(spec) wall；data_prep = wall − 已知段之和
#    持久化：以临时 on-disk DuckDB catalog 构造 BacktestRunner，调用真实
#    _persist_run/_persist_signals/_persist_fills/_persist_positions/
#    _persist_portfolio_snapshots（run.py:625-772 生产序列的行数主体）
#    数据：与 r2_engine_bench 同一生成器（seed 42）+ in-memory DuckDB
#    silver_prices_1d 写入→adjusted_ohlc_sql() 读出（生产 _load_prices 等价）
#    策略三型：TopN O(1) 常量成员 / MultiFactor 因子排序 / BreakoutPullback
#    （放宽门槛的压力场景，见 §2.3 注）
```

分段口径与 `benchmark_backtest.py` P6 的 engine_loop 分段一致（tradability/signal/fill/persist/other），新增 rust_kernel / data_prep / pyo3 边界三段以覆盖 R2 后的新形态。

---

## 2. 全链路 wall-time 分解（实测）

### 2.1 双引擎 headline（r2_engine_bench.py，TopN 常量成员策略使测量聚焦引擎循环）

| 规模 | Python oracle | Rust 引擎 | 加速比 | bit-equal |
|---|---|---|---|---|
| 5000 资产 × 500 日 | **162.68s** | **2.35s** | **69.3×** | True |
| 500 资产 × 250 日 | 3.05s | 0.21s | 14.3× | True |

fill 内核专项（r1_fill_bench.py，5000×500，3911 笔成交）：Python simulate 2.07s → Rust 0.27s（7.6×，位级等价）。与 R1.5 收录的 5.5×→R2 合并后路径一致。

### 2.2 Rust 路径内部分段（CQUANT_RUST_ENGINE=1，周频调仓）

**5000×500（72 个调仓日）**，engine.run() wall 分解：

| 段 | TopN（O(1) 策略） | MultiFactor | BreakoutPullback（压力场景*） | TopN@680 日帧 |
|---|---|---|---|---|
| **wall 合计** | **2.23s** | **4.98s** | **171.19s** | **2.57s** |
| 信号预计算（signal_ctx） | 1.13s | 3.87s | 163.62s | 1.13s |
| — 其中策略纯计算 | 0.016s | 2.76s | 162.45s | 0.016s |
| — 其中 ctx 构建（tradability+切片，engine.py:548-611） | 1.12s | 1.11s | 1.18s | 1.11s |
| Rust kernel（cquant_py.engine_loop 调用） | 0.24s | 0.33s | 5.77s* | 0.32s |
| 数据准备残余（filter/sort/prev_close/categorical/raw 提取） | 0.86s | 0.78s | 1.79s | 1.13s |
| 后处理（returns/metrics 重装配） | 0.003s | 0.001s | 0.001s | 0.001s |
| 成交笔数 | 55 | 1,746 | 0* | 2,263 |

**500×250（36 个调仓日）**：

| 段 | TopN | MultiFactor | BreakoutPullback |
|---|---|---|---|
| **wall 合计** | **0.227s** | **0.304s** | **5.04s** |
| 策略纯计算 | 0.007s | 0.094s | 4.69s |
| ctx 构建 | 0.157s | 0.164s | 0.166s |
| Rust kernel | 0.023s | 0.014s | 0.119s |
| 数据准备残余 | 0.038s | 0.030s | 0.066s |
| 成交笔数 | 52 | 854 | 7,771 |

\* **BreakoutPullback 压力场景声明**：为在合成数据上触发入场，门槛放宽（big_yang_gain 0.01 等，min_list_days=10）。在 5000 档的波动帧上 `_exit` 条件对几乎全体资产成立 → 单日发射 ~2,900 行信号（含 sell 行），默认 sizing 1/n 权重 ≈0.00035 < S09 触发带 0.001（fill_simulator.py:366,389）→ 0 成交。**信号层耗时有效**（同一生产代码路径，量级与 S1-T7 的生产证据一致：默认配置 1.1s/调用@5000×250 × 72 调用 ≈ 79s，同数量级）；**kernel 5.77s 为上界**（生产形态信号 ≤10+持仓退出行/日，kernel 成本应参照 TopN 档 ~0.3s）。

### 2.3 数据载入与 pyo3 边界

| 段 | 5000×500 | 500×250 |
|---|---|---|
| DuckDB 载入（生产 `adjusted_ohlc_sql()` 等价路径） | 0.68s | 0.07s |
| pyo3 边界 Python 侧参数准备（raw 列提取 + categorical 编码，engine_rust.py:439-460 同操作实测） | 0.21s | 0.006s |
| 调用内 numpy 数组经 pyo3 零拷贝借用（ascontiguousarray f64 contiguous） | ~0（零拷贝） | ~0 |
| 字符串列表（categories 5,000 个）pyo3→Vec\<String\> 转换 | 未单独实测（**估计** µs 量级，相对 kernel 0.24s 可忽略） | 同左 |

对照（benchmark_backtest.py，Python oracle 路径独有段，5000×500）：DuckDB load 0.694s / **pivot（_build_price_matrix）10.51s** / Python fill simulate 2.38s。注意 **pivot 是 Python oracle 独有成本——Rust 路径直接消费 raw rows，不建稠密矩阵**（engine_rust.py:432-465）。

### 2.4 持久化（生产 `_persist_*` 方法实测，临时 on-disk catalog）

机制：`iter_rows()` 逐行组 tuple → `INSERT OR REPLACE ... executemany`（run.py:2101-2137 / run.py:2055-2084；duckdb_backend.py:37-40）。

实测速率（两档规模一致，跨策略稳定）：

| 表 | 速率 |
|---|---|
| gold_signals（=positions 权重行） | ~3.2 ms/行 |
| gold_fills | ~4.0 ms/行 |
| gold_positions | ~3.0 ms/行 |
| gold_portfolio_snapshots | 0.13-0.27s/次（整表量级小） |

**5000×500 MultiFactor 全链组装**（生产单段 run 的主体成本序列）：

| 段 | wall | 占比 |
|---|---|---|
| DuckDB 载入 | 0.68s | 3.9% |
| engine.run（Rust 路径） | 4.98s | 28.3% |
| — 其中 Rust kernel | 0.33s | **1.9%** |
| 持久化（signals 2.35 + fills 7.06 + positions 2.14 + snapshots 0.26 + run 行 0.12） | **11.93s** | **67.8%** |
| **合计** | **17.59s** | 100% |

TopN 5000×500 更极端：持久化 24.2s（3,600 权重行；含首库 schema 初始化 ~2.4s）vs 引擎 2.23s——**持久化是引擎的 10.9 倍**。500×250 MultiFactor：持久化 5.97s vs 全链 6.34s——**94%**。

**同进程 Arrow 批量写对照**（benchmark_backtest.py persist 代理：register(arrow) + CREATE TABLE AS，633 fills + 2,500 权重行 + 250 returns）：**0.025s**。同形状数据 executemany 路径按上述速率 ≈10s——**Python 内 API 换用即 ~400×，无需任何 Rust**。

未逐项实测的 `_persist_signal_details`（B2 明细）有 4×top_n/日硬上限（run.py:2200，D2-A），走同一 upsert 速率路径，量级并入上表；`_persist_rolling_risk_metrics / drawdown_periods / risk_snapshots / regime_scale_history / risk_policy_states / pretrade_decisions` 行数为快照级（≤调仓日数×常数），非瓶颈。

### 2.5 ctx 构建开销的算法形状证明（反向论证关键实测）

`_generate_day_signals` 每个调仓日执行 `prices.filter(trade_date == td)` 全帧扫描 + tradability 表达式（engine.py:1608）——O(调仓日 × 总行数)。5000×680 帧、72 个调仓日：

| 方案 | wall |
|---|---|
| 现状：72 次逐日 filter+tradability | **1.124s**（与 §2.2 分段实测 ctx 1.11-1.18s 吻合，归因闭合） |
| 等价单遍 group_by(trade_date)（纯 Polars） | **0.190s** |
| **Python 内即可获得的加速** | **5.9×** |

---

## 3. 残余组件迁移价值矩阵

基数：5000×500 MultiFactor 全链 17.59s（§2.4）。成本计价包含：R0 63 决策点复刻、位级等价闸门建设、pyo3 边界改造、双轨维护期（Python oracle 因 decline 路径不可淘汰，见 §4.4）。

| 组件 | 现状耗时（占比） | 迁移 Rust 后预计收益 | 迁移成本（人日 + 风险） | 语义复刻风险 | 建议 |
|---|---|---|---|---|---|
| **持久化**（run.py 12+ `_persist_*`） | 11.93s（**68%**；TopN 档 >80%） | ≤0（DuckDB 是 C++ 内核；瓶颈是 executemany 调用形状） | 若迁移：重写全部 gold 表写入 + 事务/迁移语义；而 **Python 内 Arrow 批量改写 ~1-2 人日，实测对照 400×** | 低（写路径无浮点语义；S1-T8 迁移教训在 SQL 列集对齐） | **不迁；Python 内修（R3-P0，最高优先）** |
| **信号生成—MultiFactor** | 2.76s（15.7%） | ≤1s（逐日 `features.filter(trade_date==td)` 全表扫描是主形状；排序/打分本身是 Polars 内核） | 策略重写 + S30 tiebreaker 类浮点序闸门；**Python 内按日分组预聚合 ~1 人日** | 中高（S27-S31 信号序决策点 + [F] 类 Polars 浮点行为） | **不迁；Python 内修形状（R3-P2）** |
| **信号生成—BreakoutPullback** | ~80s 量级/5000×500（S1-T7 生产证据外推 + 本测压力 162s 上界）；占该策略全链 >90% | 大（但见右） | 已是 S1-T7 向量化（~50×）；每调用重扫全历史是 O(N×D²) 累积形状。**engine_rust._precompute_atr_flat（S43）已证明「全帧一次滚动 = 逐日前缀重算」位级等价**——同一模式可套用，~3-5 人日 + 位级闸门 | 高（S29 排序/tie-break + TDX 动态窗口语义，S1-T7 存档过 1-ULP 陷阱） | **不迁 Rust；Python 内做 precompute-once（R3-P3，先 spike 验证位级等价）** |
| **信号生成—ML/DSL/Combo** | 未单独实测（MLModelStrategy 依赖 LightGBM/mlflow，Python-only） | **不可迁**（模型推理生态在 Python；迁即放弃 ML 策略类型） | — | — | **维持 Python（结构性的，非性能取舍）** |
| **信号生成—TopN/IndicatorSignal** | 0.016s（<0.1%） | ~0 | 不值任何闸门建设 | 低 | 不迁 |
| **ctx 构建**（tradability+切片） | 1.12s（6.4%） | ≤0.19s 差额可在 Polars 内拿到（§2.5 实测 5.9×） | Rust 化需复刻 S15/S16 涨跌停带语义 + 每日快照协议；**Python 内单遍 group_by ~1 人日** | 中（S15 双路径历史教训；R0-G1 已收敛 rules 层） | **不迁；Python 内修（R3-P1）** |
| **数据准备**（DuckDB load + filter/sort/prev_close/categorical/raw 提取） | 0.68+0.78=1.46s（8.3%） | ≤0.3s（且数据仍需过边界：DuckDB→Rust 需 arrow/直连改造，成本转移而非消失） | 高（DuckDB Rust 生态不成熟于 Python 侧；R1.5 已把最贵的 lookup 构建迁完） | 低中（S18 prev_close 帧序语义已由 R1.5 在 Rust 侧复刻） | **不迁** |
| **Rust kernel**（engine_loop + fill） | 0.24-0.33s（1-2%） | —（已在 Rust，R2 交付） | — | — | 维持 |
| **后处理/重装配** | ≤0.003s（<0.1%） | ~0 | 不值 | 低 | 不迁 |
| **pyo3 边界**（Python 侧参数准备） | 0.21s（1.2%） | ≤0.2s/run | 需改 kernel 输入布局（列式批接口），动 R2 契约 | 中（R1.5 null-mask 语义教训） | 暂不动（收益 ≤ 全链 1.2%） |

---

## 4. 反向论证（防确认偏误——先假设「应该迁」，再看证据是否推翻）

### 4.1 「残余 Python」的计算大头本来就在 Rust 内核里跑

拆开 §2.2 的残余段看执行主体：策略纯计算（MF 2.76s）内部是 Polars `filter/sort/with_columns`——Polars 表达式引擎是 Rust；ctx 构建 1.12s 是 Polars filter + 向量化 tradability 表达式；数据准备是 DuckDB（C++）SQL + Polars sort/categorical。**「把 Python 残余迁 Rust」实际含义是「换掉 Rust 内核之上的 Python 编排层」**——真正的 Python 解释器时间占比远小于这些段的 wall 表面值。§2.5 的 5.9× 对照是最直接证据：同一段开销，不换语言、只换调用形状（逐日→单遍），就从 1.12s 到 0.19s。

### 4.2 已迁移部分的边际收益在陡峭递减，且新瓶颈与语言无关

R1（fill 内核 7.6×）→ R1.5（lookup 5.5×）→ R2（引擎日循环 69×）每一步移除的都是 O(D×N) 的解释器循环。R3 候选段里最大的两块——持久化 68% 与信号逐日重扫——**换成 Rust 编排也要重写成批量/单遍形状才能受益**（Rust 逐行 INSERT 一样慢于 Arrow 批量；Rust 逐日扫描一样是 O(D×N)）。形状修复一旦做了，语言切换的增量趋近于零。反之，若不做形状修复，迁了语言也只是把慢的形状编译成快的慢形状。

### 4.3 失去的东西（研究平台的核心资产）

- **ML 训练接口**：LightGBM/XGBoost/mlflow/WF 训练全部 Python 优先；MLModelStrategy 与 ml_lab walk-forward 是结构性 Python 依赖。引擎全面 Rust 化后，ML 策略要么永久走 Python 双轨（则双轨永不退役），要么放弃。
- **策略迭代速度**：本项目 9 个内置策略 + DSL + combo 全在 Python，S1-T7 一张卡即拿到 50×；同等改写在 Rust 侧需要 pyo3 发布循环 + 闸门建设（R2 一张卡 1781 行 Rust + 46 项 parity 测试）。
- **DSL/pydantic 配置生态与 AI 辅助开发效率**：策略 DSL、configs 面向 Python 对象模型；agent 辅助迭代在 Python 侧的效率优势是本团队实际产能的一部分。
- **decline 路径使 Python oracle 不可淘汰**：R2 的诚实降级（sizer/optimizer/policy/自定义子类 → declined:*，engine_rust.py:260-294）意味着 Python 引擎路径必须永久保持正确——「全面迁移」在架构上不成立，最多是「更多场景走 Rust」。

### 4.4 维护面

rust 子模块现状 4,388 行（engine_loop.rs 1,781 + fill_kernel.rs 1,565 + pyo3 绑定 524 + costs/risk 387），配 46 项 rust parity 测试（test_rust_engine_parity 27 + test_rust_fill_parity 19）+ perf_equiv fixtures。这个面已经处于「值得维护的最优规模」：内核热且闸门密。若把编排层也迁入，每张策略卡/数据卡都要过双语言闸门，per-card 成本上升而收益 ≤ 全链几个百分点。

### 4.5 反向论证的边界（什么情况下以上论证失效）

见 §6 触发条件——频率维度（分钟级 bar）与吞吐维度（批量参数扫描）是「解释器编排开销重新变大」的两个真实通道，当前均未成为生产形态。

---

## 5. 与既有基线的一致性核对

- §2.1 的 69.3×/14.3× 与 R2 收录口径（39-89×）一致；fill 专项 7.6× 与 R1.5 收录（5.5×→合并路径）同向。
- §2.2 TopN rust 路径 wall 2.23s 与 r2_engine_bench rust 2.35s（同形状不同脚本）互相印证。
- §2.5 ctx 实测 1.12s 与分段 ctx 1.11-1.18s 闭合归因。
- `configs/benchmarks/baseline/backtest_det.json`（2026-10-06 锚点）是 **Python oracle 路径**的 canonical 基线，本测其 5000×500 段（load 0.694/pivot 10.51/fill 2.38）与基线（0.711/12.52/2.37）在机器噪声内一致——oracle 路径无回归（本卡零生产改动，应当如此）。
- **观察项（非本卡交付）**：Rust 路径目前没有 canonical det 基线 JSON（r1/r2 bench 是对照型 harness，非冻结参照）。若采纳 R3-P，建议顺手把 rust 路径分段也纳入 baseline 冻结，否则 §2.2 这类分解没有防回归锚点。

---

## 6. 结论与建议

### 6.1 三选一裁决：**维持混合现状**（不开全面迁移；不做「为迁而迁」的选择性迁移）

理由归纳：
1. 迁移收益天花板已量化：残余 Python 编排段（load+prep+ctx+signal+post，剔除 kernel）合计 ≈5.3s/17.59s（MF 5000×500）；而这些段连同持久化的大头均可**在 Python 内以形状修复拿回**：仅 P0（持久化批量写，11.9s→<0.1s）即把全链压到 **~5.9s（-67%）**；P0+P1（ctx 单遍，1.12→0.19s）→ **~5.0s（-72%）**；再加 P2（MF 信号形状，2.76→~0.5s 量级）→ **~2.6s（-85%）**——全程不动 Rust 一行。
2. 迁移成本下限：任何新增 Rust 化段都继承 R2 的成本结构（63 决策点复刻 + 位级闸门 + pyo3 契约 + 永久双轨），而 §3 矩阵中没有一个组件的「迁移后收益」能覆盖该下限。
3. 结构性不可迁段（ML 策略、DSL、自定义回调）钉死了 Python 路径的永久存在。

### 6.2 替代交付：R3-P「Python 内收尾」性能卡骨架（建议立项，按序执行）

> 位置：`docs/plans/`（Lead 裁决后建卡）· owner：backtest-engineer · 性质：Python 实现 + 既有 perf-gate

| # | 项 | 内容 | 验收 | 预期（实测外推） |
|---|---|---|---|---|
| P0 | 持久化 Arrow 批量写 | `Catalog.upsert` 增加 arrow register + `INSERT OR REPLACE INTO ... SELECT` 批量路径（duckdb_backend.py:37-40）；`_persist_signals/_persist_fills/_persist_positions` 改走批量；保持 upsert 幂等语义与 S1-T8 列集单一事实源 | 生产装配 G3 冒烟（真实 BacktestRunner.run 落盘后读回逐行一致）+ 行数/幂等重放测试 | 5000×500 MF 全链 17.6s→**~5.9s**（persist 11.9→<0.1s）；500×250 MF 6.3s→~0.5s |
| P1 | ctx 单遍化 | `_generate_day_signals` 的 tradability/切片改全帧一次 group_by（§2.5 已验证形状与一致性路径）；**必须**过 test_ctx_incremental_equivalence + R0-G3 闸门（S15/S16 位级） | 位级：tradability 逐日值与现实现 `.equals()` | ctx 1.12s→0.19s |
| P2 | MultiFactor 逐日 filter 形状 | features 按日预分组（partition_by/join），打分逻辑不动 | S30 tiebreaker 闸门 + 信号 `.equals()` | 2.76s→~0.5s 量级（未实测，spike 时定基） |
| P3 | BreakoutPullback precompute-once spike | 套用 S43 ATR 模式：全帧一次物化滚动指标 vs 逐调用重算，位级等价验证后接入 | 位级闸门（S29 序 + 1-ULP 存档）；不等价则止步存档 | 信号层 ~80s→~5-10s 量级（估计，spike 定基） |
| P4 | rust 路径 det 基线 | §5 观察项：rust 分段进 `configs/benchmarks/baseline/` | perf-gate 对照 | 防回归锚点 |

止损线：P1-P3 任一位级闸门两次修复循环不过 → 回退并存档（G6），保持现实现。

### 6.3 重新评估触发条件（满足任一即重开迁移评估）

1. **频率上探**：出现分钟级（或更高频）bar 的生产回测需求——调仓日数 ×50 以上时，逐日编排开销（ctx/信号/边界）重新成为主导项，且高频撮合语义（盘口/部分成交）值得独立内核。
2. **规模上探**：资产 × 日频等价 bar 数 > 5×10⁹（如全市场 6,000 资产 × 10 年分钟线聚合负载），数据准备段占比实测 > 40%。
3. **R3-P 落地后仍慢**：P0-P3 全部合并后，单策略全市场日频回测 wall > 60s 且分解显示引擎段（kernel+prep+ctx+signal）占全链 > 50%。
4. **吞吐形态**：参数扫描/WF 批量成为用户可感瓶颈（队列 > 分钟级）且判定需要进程内并行——Rust 内核天然利于线程化，Python GIL 限制真实存在（此为迁移的少数硬论据之一，但先以多进程并行评估）。
5. **新策略形态**：出现无法向量化（逐资产路径依赖状态机）且生产在用的策略类型，其信号层占比 > 50%。

### 6.4 若未来触发——R3 实施卡骨架（预埋，非现在开工）

- **R3-T1 信号热点内核化**（仅当触发 5）：选定策略的向量化内核 port 进 cquant-event-engine（沿用 S43/S59 前置计算模式：Polars 全帧等价物先在 Python 侧位级锁死，再 port）；验收 = 46 项 parity 扩充 + perf_equiv 位级 digest。
- **R3-T2 ctx 单遍内核化**（仅当触发 1/3）：tradability+切片进 engine_loop 前置段，输入改列式批接口（顺带消除 §2.3 的 0.21s 边界准备）。
- **R3-T3 并行多 run 内核**（仅当触发 4）：参数扫描批接口在 Rust 侧线程池化，Python 侧仅装配 spec。
- 每张卡强制：R0 语义清单增补段 + 位级闸门先行 + decline 路径文档化。

---

## 附录：已知局限与诚实声明

1. 持久化实测用临时 on-disk catalog（空表 INSERT）；生产库有存量数据与索引，INSERT OR REPLACE 单行成本可能略高——方向与量级结论不变（Arrow 对照同环境）。
2. BreakoutPullback 5000 档为压力场景（0 成交），其 kernel/persist 数字按上界口径引用；信号层成本与 S1-T7 生产证据交叉验证同数量级。
3. ML/DSL/Combo/IndicatorSignal/SectorRotation/MarketNeutral 策略未逐个 bench——其信号层与 MF/TopN 同构（Polars 表达式或 Python 回调），ML 为结构性不可迁已在 §3 论。
4. 字符串 pyo3 转换（categories）未单独实测，报告内显式标注为估计（µs 量级，不构成结论支点）。
5. 本测在个人笔记本（i7-9750H）执行；比例结构（各段占比）跨机器稳健，绝对值会随硬件平移。
