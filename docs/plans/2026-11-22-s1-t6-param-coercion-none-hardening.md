# S1-T6 迷你卡：风控参数类型强转 + BreakoutPullback None 硬化

> 建立：2026-11-22 · 依据用户 server 控制台日志（生产栈实证）
> 执行者：backtest-engineer · worktree 隔离 · 与 S1-T5（已合并 cd179ad）衔接

## 生产栈实证的两个 bug

**Bug A——字符串参数炸全场**（6 个 run 阵亡：dfde2636/46a77644/dbc617a8/c00f6ba4/28137082/e8d4bd6d）：
```
position_limits.py:62: self._max_pct < 1.0
TypeError: '<' not supported between instances of 'str' and 'float'
```
用户策略 config 里 `"position_limit": {"max_position_pct": "0.22"}`（字符串）→ S0-T3 工厂 `p.get("max_position_pct", 0.10)` 原样透传 → 引擎比较崩。UI 手工编辑 JSON 可写入字符串，工厂无类型防御。

**Bug C——真实股票 NoneType 逐资产失败**（大量 `Strategy 'test_breakout_and': failed for SSE:600396/600179/600250/...: float() argument must be... not 'NoneType'`）：策略的 float() 调用撞 NULL 值行（疑似停牌日/缺失 OHLC），逐资产 try/except 吞掉后 skip——是零信号的贡献因子之一。
（注：日志中 880xxx 指数混入由 resolve None 静默回退导致——**S1-T5 已修**，本卡不重复。）

## 任务项

1. **工厂参数强转**（riskguard/policies/factory.py）：构造 policy 前对数值型参数做 `str→float` 强转（max_position_pct/max_gross_leverage/max_drawdown/stop_pct/exit_fraction/n_atr/max_days/max_sector_pct 等），转不动 → ValueError 带参数名（API 层 422）。测试：`"0.22"` 字符串入 → policy 数值正确；`"abc"` → 422
2. **BreakoutPullback None 硬化**（backtest_vector/strategies/breakout_pullback.py）：逐资产 float() 调用点防御 None/NaN——含 None 的窗口行 skip 该资产该日（warning 计数），不再整资产报废；顺带查 NULL OHLC 的来源（停牌日 is_suspended 行是否带 NULL close？_prepare_prices 的 ffill 是否漏了这些行）——只记录结论，数据侧修复另立
3. 测试：A 的 422/强转用例 + C 的「含 None 行资产不报废、其余资产正常出信号」用例

## owned_files

```
python/cquant/riskguard/policies/factory.py
python/cquant/backtest_vector/strategies/breakout_pullback.py
python/tests/unit/test_policy_param_coercion.py    # 新增
python/tests/unit/test_breakout_none_hardening.py  # 新增
```

## 验收

- [ ] 字符串 "0.22" 构造 position_limit → 引擎跑通且限额=0.22
- [ ] "abc" → 422 带参数名
- [ ] 含 None 行 fixture：该资产跳过、其余资产出信号、run 不失败
- [ ] NULL OHLC 来源结论写入报告
- [ ] 相关测试全绿

## 纪律

TEAM_DESIGN §3.7/3.8 照旧；禁碰生产 catalog。
