# S1-T7 任务卡：BreakoutPullback 全市场性能优化

> 建立：2026-11-30 · 依据用户生产验证日志（2026-11-23 run：全市场 WF 一小时仅完成 1 折即取消）
> 执行者：backtest-engineer · worktree 隔离 · 用户正在生产 server 跑 StaticTopN 验证（勿碰生产）
> 门禁重点：**等价闸门（perf 工作不得改语义）** + perf-gate 基线更新

## 生产证据

- Fold 1（2024-01-02~05-06，约 85 交易日，全市场）耗时 ~30 分钟；总 job 3604s 在 Fold 2 被取消
- `dropped N rows with NULL/NaN OHLCV` 日志**逐策略求值重复打印**（数百条、计数递增）——提示每次 generate_signals 调用都在全帧重扫（O(资产×窗口) × 每调仓日 = 平方级）
- P0-P6 性能批优化的是引擎层（tradability 向量化/fill 模拟器/incremental ctx 切片）；**策略层逐资产 Python 循环是未覆盖的独立热点**
- S1-T6 的 null-drop 逻辑本身可能是新增的每次调用全帧扫描点

## 任务项（方向已定，实现自选）

1. **先 profiling 后优化**：用 perf_equiv fixture 管线放大到全市场规模（或合成 5000 资产 × 250 日），cProfile 定位热点分布（逐资产循环 / null-drop 重扫 / 窗口切片 / 条件计算），报告附 profile 摘要
2. **数据面预计算（一次算好）**：null-drop 与上市天数过滤在数据加载后**算一次**（不在每次 generate_signals 里重扫）；清洗后的帧传策略
3. **向量化条件计算**：big_yang（≥6% 放量）/ 回踩 MA10 / 缩量企稳等条件用 Polars 滚动表达式按资产组批量算，替代逐资产 Python 循环
4. **增量窗口**：若逐日全窗重算仍是热点，参照 P3 incremental ctx slicing 模式做增量
5. **日志聚合**：dropped-rows 每折（或每 run）汇总 ≤1 条 INFO（含总行数/资产数），明细进 debug
6. **等价闸门**：优化前后在 fixture 上 NAV/fills **逐位一致**（perf_equiv 位级基线模式）；语义变化 = 卡片失败
7. **基线更新**：为该策略路径建立 perf 基线条目 + wall 改善数据入报告（目标 ≥10×，达不到需论证瓶颈所在）

## owned_files

```
python/cquant/backtest_vector/strategies/breakout_pullback.py   # 主战场
python/cquant/backtest_vector/run.py                            # 仅数据预清洗挂点（如有）
python/tests/fixtures/perf_equiv/generate_fixtures.py           # 大规模合成场景
python/tests/unit/test_breakout_perf_equivalence.py             # 新增：等价+基准
```

## 验收标准（可机械判定）

- [ ] profile 摘要入报告（热点分布有数据）
- [ ] fixture 基准：优化前后 NAV/fills 逐位一致
- [ ] 全市场规模合成基准 wall 改善 ≥10×（或论证性说明）
- [ ] dropped-rows 日志每折 ≤1 条
- [ ] 相关测试全绿；perf 基线条目落 `configs/benchmarks/baseline/`

## 约束

- **不碰生产 catalog/server**（用户正在跑验证）；一切基准走本地 fixture
- 语义零变化是硬门槛——发现必须改语义才能优化的点，停下上报
- TEAM_DESIGN §3.7/3.8 照旧；开工先 merge main 对齐基线
