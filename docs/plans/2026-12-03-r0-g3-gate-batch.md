# R0-G3 任务卡：闸门补缺批（GAP3/5/6/8/9/10/11/13 + 两项附带）

> 建立：2026-12-03 · 依据 R0 清单 §2 gap 清单（GAP4/7/12 已由 R0-G2 覆盖，本卡跳过）· 执行者：backtest-engineer · worktree
> 性质：**纯闸门**（除两项附带外不改生产语义）——为 R1 Rust fill 内核与后续状态机迁移织完整验收网

## 任务项

1. **GAP3（S37/S38/S39/S41/S42）forced-exit 与 regime 状态机闸门**：确定性信号计划（ScriptedStrategy/固定 weights_df）+ 逐日断言 weights_df 行——覆盖：同日成交注入、阻断卖出每日重试至下个调仓日、冷却剔除与调仓日清空、GlobalStop tier 阶梯、regime: 前缀 pending 存活至恢复、部分平仓 remaining、空信号日状态机推进
2. **GAP5（S35）**：entry_price = 信号日 T close（非成交日）断言
3. **GAP6（S20）**：中途退市资产端到端——NAV 贡献归零、卖出不可达、ffill 尾部不外推
4. **GAP8（S27）**：现金约束下信号行序 → 买入竞争确定性——同输入重跑逐位一致 + 行序置换对照（不同序不同结果也是确定性，锁定映射关系）
5. **GAP9（S33）**：policy 顺序链——CLIPPED 覆盖后 APPROVED 不恢复、后 CLIPPED 覆盖先、REJECT 短路（构造三 policy 顺序置换断言差异）
6. **GAP10（S34）**：风控快照基数断言（drawdown=NAV 估计器口径、leverage=先前持仓 mv/initial_cash、SizingContext NAV=initial_cash）
7. **GAP11（S42）**：regime scale 三态（≤0 清仓注入 pending、(0,1) 缩放、每调仓日评估含空信号日）
8. **GAP13（S04/S63）**：末日信号丢弃、调仓日空信号持仓保留——显式契约测试
9. **附带 A（生产一行）**：`bt_analyzer/run.py:97` 重算回退接 `infer_periods_per_year(ret_df["trade_date"])`（R0-G2 遗留转交；1w/1mo 旧 run 无工件场景口径一致性）
10. **附带 B（行为变化，推荐默认）**：1w/1mo 下 benchmark 日频序列 **asof 对齐**到组合执行日序列，使 beta/IR/TE 从恒 None 变可用（对齐后重算窗口收益；日频行为不变——asof 在逐日时退化为自身）。测试：周频 fixture beta 非 null 且与日频对齐重算 oracle 一致；日频不回归

## owned_files

```
python/tests/unit/test_forced_exit_state_gates.py     # GAP3
python/tests/unit/test_entry_price_contract.py        # GAP5
python/tests/unit/test_delisting_nav_zero.py          # GAP6
python/tests/unit/test_order_competition_determinism.py # GAP8
python/tests/unit/test_policy_order_chain.py          # GAP9
python/tests/unit/test_risk_snapshot_basis.py         # GAP10
python/tests/unit/test_regime_state_gates.py          # GAP11
python/tests/unit/test_signal_edge_contracts.py       # GAP13
python/cquant/bt_analyzer/run.py                      # 附带 A 一行
python/cquant/backtest_vector/engine.py               # 仅附带 B benchmark 对齐段（:1040 附近）
python/tests/unit/test_benchmark_weekly_alignment.py  # 附带 B
```

## 验收

- [ ] 各新闸门全绿且**确实先红后绿**（新断言在无实现时能失败——闸门有效性自证）
- [ ] 纯闸门部分生产代码零改动（grep diff 佐证）
- [ ] 附带 A/B 有行为变更声明（B：周频 beta 从 None→有值）
- [ ] 全部相关回归绿

## 纪律：TEAM_DESIGN §3.7/3.8；开工先 merge main（HEAD b1404b3）；禁碰生产
