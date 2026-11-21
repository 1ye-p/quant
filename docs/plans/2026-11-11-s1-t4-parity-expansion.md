# S1-T4 任务卡：双引擎 parity 扩充

> 建立：2026-11-11 · 依据 S1 侦察报告路 3 · 前置：S1-T1 已合并（止损语义定型）
> 执行者：backtest-engineer · worktree 隔离 · 与 S1-T2 并行零冲突（本卡不碰 run.py/backtests.py 主逻辑）
> 黄金标准：向量化引擎 + 合成 fixture（P1-P6 equivalence-gated 机制）

## 现状（Scout 已核实）

`python/tests/parity/` 仅 2 文件：cost parity（py↔rust，wheel 缺则 skip）+ engine parity（**fallback 恒等式**——EventBacktestEngine 在 rust 不可用时委托 VectorBacktestEngine，「parity」是同构自比，TODO 留给真引擎）。纯 Python 参考实现 `backtest_event/event_engine.py` 有完整管线与涨跌停拦截（:221/:226），复用 vector 侧 FillSimulator/CostModel。

## 任务项（已定方案，无需再决策）

**真 parity 的对象 = 纯 Python 事件引擎（event_engine.py）↔ 向量化引擎**（rust wheel 存在时才挂 rust cost parity，维持现状 skip 语义）。按侦察优先级：

1. **费用矩阵 parity**（成本低/风险中）：同参数下两引擎总成本一致——佣金（含最低 5 元边界）、印花税、过户费、滑点；parametrize 至少 4 组
2. **涨跌停/T+1 场景**（风险高/成本中）：复用 perf_equiv 的 fixture 生成管线构造一字板场景（涨停买不进/跌停卖不出），断言两引擎 fills 的 price/qty **逐位一致**（同为 AShareFillSimulator 应 exact；容差 0）
3. **调仓频率 × 策略类型**（风险中/成本中）：weekly/monthly × StaticTopN/MultiFactor 至少 2×2，断言期末 NAV 与 fills 集合一致（容差 ≤1e-9 或 exact——以实际实现定并写明理由）
4. **风控挂载 parity**（S1-T1 后语义已定型）：fixed stop 触发日两引擎 forced-exit 行为一致（fills + 期末权重）
5. **fallback 恒等式替换**：test_engine_parity.py 的恒等测试改为显式标注「非 parity，仅回退冒烟」，真 parity 断言指向 event_engine.py 路径（`event_engine_mode` tag 断言区分 fallback/真实）

## owned_files

```
python/tests/parity/test_engine_parity.py          # 主体扩充
python/tests/parity/test_cost_parity.py            # 费用矩阵 parametrize 扩充
python/tests/fixtures/perf_equiv/generate_fixtures.py  # 一字板场景（仅新增场景，不改既有）
python/cquant/backtest_event/engine.py             # 仅当需要暴露真实引擎模式供测试断言
```

## 验收标准（可机械判定）

- [x] `conda run -n cQuanty env PYTHONPATH=<wt>/python python -m pytest python/tests/parity -q` 非 skip 项全绿
- [x] 一字板场景拦截一致（exact，零成交）——注：全量 fills 逐位一致因 D1/D2 分歧以 xfail 存证（见 test_engine_parity.py docstring）
- [x] 费用矩阵含最低佣金边界（5 组 × 买卖双向，逐位一致）
- [~] 风控场景：vector 侧 S1-T1 forced-exit 语义已断言（绿）；跨引擎一致因 D4 分歧 xfail 存证上报
- [x] 恒等式测试改名/标注，不再伪装成 parity
- [x] 变更报告写明每场景的容差选择与理由（测试 docstring + CHANGE.md）

## 约束

- 不改两引擎的生产语义——发现不一致先停下上报（可能是真 bug，值得单独修，不要为绿改容差）
- 不碰 run.py/backtests.py（与 S1-T2 并行）
- rust wheel 不强求构建（cost parity 维持 skip 语义）
