# S1-T1 任务卡：止损平仓语义复活（check_exits 死代码激活）

> 建立：2026-11-11 · 依据 S1 侦察报告路 4（Scout 已给 file:line 全证据）
> 执行者：backtest-engineer · worktree 隔离 · 与 S1-T3（web）并行，零文件冲突
> 门禁重点：G3 生产装配冒烟 · G5 异常显式化 · 行为变更须快照同步

## 背景（一句话）

Fixed/Trailing/ATR 三个 stop 类的平仓逻辑（`check_exits`）因类层次挂错而是死代码——forced-exit 循环（engine.py:579-580）只收 `ForcedExitPolicy` 子类（现仅 GlobalStop）；stop 类走 pretrade `evaluate` 只挡加仓不平仓。**用户勾选止损后仓位一路扛**。

## 现状事实（Scout 已核实，直接引用）

- 类层次：`RiskPolicy` 基类（base.py:11）子类含 Fixed/Trailing/ATR stop；`ForcedExitPolicy`（forced_exit.py:32，抽象 check_exits :43）唯一子类 GlobalStopPolicy
- Fixed/Trailing/ATR 各自实现了 check_exits（stop_loss.py:84/:207、atr_stop_loss.py:137）——接口挂错基类
- engine.py:869-876 的 isinstance 分支只有 GlobalStop 一条活路；:856 的 ATR 预计算条件 `any(isinstance(p, ATRStopLossPolicy) for p in forced_exit_policies)` 恒 False
- `_persist_risk_policy_states`（run.py:2202-2209）现仅 Trailing 有 get_state

## 任务项（已定方案，无需再决策）

1. **双继承激活**（Scout 方案 A）：`FixedStopLossPolicy`、`TrailingStopLossPolicy`、`ATRStopLossPolicy` 改为 `class X(RiskPolicy, ForcedExitPolicy)`——各改 1 行类定义；先核对 check_exits 签名与 ForcedExitPolicy 抽象方法兼容（不兼容则最小适配并在报告注明）
2. **TDD 红灯先行**：先写「fixed_stop_loss(-5%) 挂载 + 构造 -6% 行情 → 断言 forced_exit_log 含该资产且期末权重=0」的失败测试，再实施继承修改使其转绿
3. **ATR 复活配套**：:856 预计算分支生效后，若 ATR 运行需要跨日状态（atr_values 传递/state），补齐并给 `ATRStopLossPolicy` 加 `get_state`（若有意义）使 `_persist_risk_policy_states` 覆盖
4. **pretrade 语义不回归**：亏损仓位追加买入仍被 REJECTED（engine.py:1203 路径保留测试）
5. **快照/等价基线同步**：若 perf_equiv / fill_equivalence 的 fixture 场景含止损 policy（位级基线会因平仓激活而变红）——regenerate 基线并在变更报告记录「行为变更理由」（这是特性修复不是回归）
6. 冒烟扩展：test_risk_policy_states_smoke.py 补 fixed-stop 场景（触发日 forced_exit_log 非空 + 权重清零 + 有/无止损结果分叉）

## owned_files

```
python/cquant/riskguard/policies/stop_loss.py
python/cquant/riskguard/policies/atr_stop_loss.py
python/cquant/riskguard/policies/forced_exit.py     # 仅当抽象签名需适配
python/cquant/backtest_vector/engine.py             # 仅限 state 注入微调（大改需上报）
python/cquant/backtest_vector/run.py                # 仅 _persist_risk_policy_states 相关微调
python/tests/unit/test_risk_policies_new.py
python/tests/unit/test_risk_policy_states_smoke.py
python/tests/fixtures/perf_equiv/                   # 仅当基线需 regenerate
```

## 验收标准（可机械判定）

- [ ] fixed 止损触发日：forced_exit_log 含资产 + 期末权重 0（TDD 测试转绿）
- [ ] ATR 挂载时 atr_values 预计算分支被真实覆盖（测试断言）
- [ ] 亏损仓位追加买入仍被拒（pretrade 不回归）
- [ ] 相关测试全绿（risk 系 + 快照基线同步后 perf_equiv 系全绿）
- [ ] 变更报告含「行为变更声明」：带 stop 类 policy 的历史回测结果将变化（理由：平仓语义从死到活）

## 约束

- TEAM_DESIGN §3.7/3.8 纪律照旧；engine.py 只许微调（state 注入），结构性改动停下上报
- 与 S1-T3（web 域）并行中，勿碰 web/
