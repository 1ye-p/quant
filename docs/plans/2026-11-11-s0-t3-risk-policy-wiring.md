# S0-T3 任务卡：策略风控接线（risk_policies 死配置修复）

> 建立：2026-11-11 · Team Lead 出卡（依据 `docs/research/2026-11-10-config-surface-audit.md` 风险#1——最高危死配置）
> 执行者：platform-engineer（主，API 装配）+ backtest-engineer（协，引擎侧验证）· worktree 隔离
> 前置：S0-T1 已合并（backtests.py/run.py 文件冲突）
> 门禁重点：G3 生产装配冒烟 · G4 配置面接线证据 · G5 异常显式化

## 背景（一句话）

StrategyBuilder 里用户勾选的止损/回撤熔断/分层止盈（config.risk_policies + risk_policy_params）从未被 `create_backtest` 读取——非 DSL 策略回测 spec.risk_policies 恒为 []，全部裸奔跑，结果系统性虚高。

## 现状事实（已核实，worker 直接引用）

1. **UI 写入形状**（StrategyBuilder.tsx:205-240）：
   - `config.risk_policies = string[]`（策略名列表，如 `["stop_loss", "drawdown_breaker"]`）
   - `config.risk_policy_params = { [policyName]: params }`，其中快速填充分别写：`stop_loss: {stop_loss_pct, exit_fraction?}`、`drawdown_breaker: {max_drawdown_pct}`、`global_stop: {stop_loss_pct?, take_profit_pct?, stop_loss_tiers?, take_profit_tiers?, tier_rearm_buffer?}`
   - `config.risk_limits = {max_position_pct, max_gross_leverage}`
2. **API 层已有工厂**（routes/risk.py:495-535）：registry 9 键（fixed_stop_loss/trailing_stop_loss/atr_stop_loss/drawdown_breaker/position_limit/sector_limit/leverage_limit/max_holding_days/factor_exposure_limit），**缺 global_stop**
3. **GlobalStopPolicy 存在**（riskguard/policies/global_stop.py:46，参数与 UI quick-fill 完全对齐：stop_loss_pct/take_profit_pct/stop_loss_tiers/take_profit_tiers/tier_rearm_buffer）
4. **引擎接收端已就绪**：run.py:476-481（spec.risk_policies 非空则直接用）+ `_persist_risk_policy_states`（run.py:516）
5. **DSL 参照**：strategy_dsl/executor.py:207 build_risk_policies（DSL 策略已有自己的 risk 段路径）

## owned_files

```
python/cquant/riskguard/policies/factory.py            # 新建：共享工厂（从 risk.py 提取 + 补 global_stop）
python/cquant/riskguard/policies/__init__.py           # 导出
python/cquant/api_server/routes/risk.py                # 改为引用共享工厂（行为不变）
python/cquant/api_server/routes/backtests.py           # create_backtest 读取 config + Body 新字段 + 装配
python/tests/unit/test_risk_wiring.py                  # 新增：接线与归一化测试
python/tests/unit/test_risk_policy_states_smoke.py     # 新增：G3 生产装配冒烟
```

## 任务项（已定方案，无需再决策）

1. **共享工厂提取**：把 risk.py:495-535 的 factory 提取为 `riskguard/policies/factory.py` 的 `build_risk_policy(name: str, params: dict) -> RiskPolicy`，**新增 `global_stop` 键**（GlobalStopPolicy，参数透传）；未知 name → `ValueError`（API 层转 422）。risk.py 改为薄封装调用，行为不变。
2. **名字与参数归一化映射**（在 backtests.py 装配前应用）：
   - 名字别名：UI `stop_loss` → 工厂 `fixed_stop_loss`
   - 参数别名（仅 fixed_stop_loss）：`stop_loss_pct` → `stop_pct`（取绝对值，工厂内部已加负号）
   - 参数别名（仅 drawdown_breaker）：`max_drawdown_pct`（正数百分比）→ `max_drawdown`（负数，乘 -1）
   - `global_stop` 及其余策略：参数原样透传
3. **装配逻辑**（create_backtest，参照 factor_weights 样板语义）：
   - `BacktestCreateBody` 新增 `risk_policies: list[dict] | None = None`（元素 `{name, params}`；None=继承策略 config，显式传=覆盖）
   - 来源优先级：body 显式 > 策略 config（risk_policies+risk_policy_params）> 无
   - **risk_limits 并入**：config.risk_limits 存在且策略列表未含 position_limit/leverage_limit 时，合成这两个 policy 追加
   - **DSL 策略豁免**：strategy_type == "DSL" 时不做 config 装配（DSL 走自己的 risk 段，避免双重风控）——在 tags 里记 `risk_source: dsl|config|body|none`
   - 未知策略名/参数构造失败 → 422（不要落到引擎里再炸）
4. **G3 生产装配冒烟**（test_risk_policy_states_smoke.py）：
   - 构造带止损的策略（fixture 数据、必触发场景）→ `BacktestRunner.run` 真实装配路径 → 断言：`_persist_risk_policy_states` 落库非空 + fills 中出现止损出场记录
   - 同一策略无线控 vs 有止损的回测结果**可观测不同**（防「接了线但没生效」）
5. **接线测试**（test_risk_wiring.py）：名字/参数归一化（三组 quick-fill 形状各一例）、global_stop 构造、未知名 422、risk_limits 合成、body 覆盖语义、DSL 豁免。

## 验收标准（可机械判定）

- [ ] 带 risk_policies 的非 DSL 策略回测 → risk_policy_states 落库非空
- [ ] 止损必触发场景 → 有止损 vs 无风控结果可观测不同（冒烟断言）
- [ ] `grep -n 'risk_source' backtests.py` 命中（来源留痕）
- [ ] 工厂定义仅 factory.py 一处；risk.py 无重复 registry
- [ ] 未知策略名 → 422（测试断言）
- [ ] `conda run -n cQuanty pytest python/tests/unit -q` 相关子集全绿
- [ ] G4 证据：UI config key → 归一化 → 工厂 → spec.risk_policies → run.py:476 的完整 file:line 链写入变更报告

## 约束与风险

- run.py 不在本卡 owned_files（接收端已就绪无需改）；若发现引擎侧缺口，停下报告，不要自行扩域
- UI 侧不改（StrategyBuilder 现有 config 形状就是契约）
- 回测语义变化提醒：合并后带风控配置的历史策略重跑结果会变差（之前虚高）——CHANGE.md 里要明示用户
