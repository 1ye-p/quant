# S1-T2 任务卡：基准默认挂载与数据链修复

> 建立：2026-11-11 · 依据 S1 侦察报告路 1 · 前置：S1-T1 已合并（run.py 空闲）
> 执行者：backtest-engineer（主）+ platform 段 · worktree 隔离 · 与 S1-T4（parity）并行零冲突
> 门禁重点：G4 接线证据 · G5 缺数据显式化 · universe 与基准分离

## 背景（一句话）

benchmark_asset_id API/CLI 默认空 → beta/IR/TE/alpha 恒 null（摩擦 3-8）；且 `_load_prices` 只装 universe 资产——**自选股池（S0-T4 主路径）即使显式填了基准也恒空**（`_extract_benchmark_returns` 从 spec.prices 过滤，run.py:359-369）。

## 现状事实（Scout 已核实）

- Body 默认空串（backtests.py:285）；RunModal 已预填 'SSE:000300' + 硬编码六项下拉（BacktestRunModal.tsx:136/:425-431）——前端超前，后端滞后
- `_load_prices`（run.py:1072-1125）只加载 `asset_id IN (universe)`；宽基指数（SSE:000300 等）不匹配 `:88%` 排除模式
- tearsheet 有独立兜底（直查 silver_prices_1d，backtests.py:2001-2006）；metrics 侧无
- **未核实事实**：生产 catalog 的 silver_prices_1d 是否存有 SSE:000300 行（用户正在用 API，禁碰生产库）——本卡按「可能缺失」设计，缺失路径必须显式

## 任务项（已定方案，无需再决策）

1. **数据链修复**（核心）：`_load_prices` 在 `spec.benchmark_asset_id` 非空且不在资产集时，**单独追查基准行并入 prices**（仅供 metrics/benchmark NAV 消费，**不进选股 universe**——见断言 4）
2. **API 默认值 + 诚实留痕**：`BacktestCreateBody.benchmark_asset_id` 默认 `"SSE:000300"`；run 记录 tags 写 `benchmark=default|explicit|none`（仿 risk_source 模式）；基准行在库中缺失时 tags 加 `benchmark_data=missing` 且 metrics 保持 null + log warning（**不许静默 null**）
3. **CLI 对齐**：cli/main.py 的空默认同样回落 SSE:000300（或读 TOML 显式则尊重）
4. **测试**（fixture 目录带基准行/不带两态）：
   - a) custom 池 + benchmark → metrics beta/IR/TE/alpha 非 null（G3：真实装配路径）
   - b) 基准行缺失 → tags `benchmark_data=missing` + metrics null + 无异常
   - c) `all` universe + 默认基准 → 基准不出现在选股候选/信号（universe 分离断言）
   - d) 显式传空串 → tags `benchmark=none`，不回落（尊重显式空）

## owned_files

```
python/cquant/backtest_vector/run.py               # _load_prices 基准行追查 + tags
python/cquant/api_server/routes/backtests.py       # Body 默认值
python/cquant/cli/main.py                          # CLI 默认回落
python/tests/unit/test_benchmark_default.py        # 新增
```

## 验收标准（可机械判定）

- [ ] custom 池 + 默认基准 → 四指标非 null（测试 a）
- [ ] 缺数据 → `benchmark_data=missing` 留痕且不炸（测试 b）
- [ ] 基准不污染选股（测试 c）
- [ ] 显式空串尊重（测试 d）
- [ ] 相关测试全绿；G4 证据链（Body 默认 → spec → _load_prices 追查 → metrics）写入报告

## 约束

- 禁碰生产 catalog（用户正在使用）；一切验证走 fixture
- 不改 RunModal（前端已就位）；不动 tearsheet 兜底
- TEAM_DESIGN §3.7/3.8 照旧
