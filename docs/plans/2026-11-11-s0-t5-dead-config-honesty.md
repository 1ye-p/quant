# S0-T5 任务卡：死配置诚实化批（隐藏/删除/小接线）

> 建立：2026-11-11 · Team Lead 出卡（依据 `docs/research/2026-11-10-config-surface-audit.md` 风险#3-#8 + §4 处置建议）
> 执行者：platform-engineer（主，含 web 部分）· worktree 隔离 · 前置：S0-T4 已合并
> 原则：S0 是诚实性批次——死配置要么消失、要么真接线；**不新增功能开发**（filters/sizer 的真接线排 S1+）

## owned_files

```
python/cquant/api_server/routes/backtests.py       # eval_mode 删字段、max_positions 映射
python/cquant/api_server/schemas/common.py         # WalkForwardConfig.train_ratio 新增
python/cquant/backtest_vector/run.py               # train_ratio 透传 WalkForwardRefit
python/cquant/api_server/routes/ml.py              # GET supported-trainers 端点
python/tests/unit/test_dead_config_honesty.py      # 新增
web/src/components/strategies/StrategyBuilder.tsx  # 隐藏 filters/market_rule/sizer 区块
web/src/components/strategies/BacktestRunModal.tsx # evalMode 删、wfTrainRatio 接线、wfValidRatio 删
web/src/components/ml/TrainForm.tsx                # trainer 下拉过滤白名单
web/src/lib/types/backtest.ts / ml.ts              # 类型同步
web/src/i18n/locales/zh-CN.json + en-US.json       # 双语键同步
```

## 任务项（已定方案，无需再决策）

1. **eval_mode 删除**：BacktestCreateBody 删字段 + RunModal 删下拉；错误信息/文档提示「OOS 请用 train_end_date」；存量请求带该 key 由 pydantic 默认忽略（无害）
2. **死配置区块隐藏**（StrategyBuilder）：`filters`（exclude_st 等）、`market_rule`（market/adj_type）、`sizer/sizer_params` 三区块整体删除（含 state 与 config 写入——存量 config 里的残留 key API 侧本就不读，无害）；i18n 键清理
3. **max_positions 小接线**：create_backtest 读取策略 config 的 `max_positions`（仅 IndicatorSignal/BreakoutPullback 类策略存在该 key）映射进 top_n（哨兵语义：显式 body.top_n 优先）
4. **wfTrainRatio 真接线（G4）**：`WalkForwardConfig` 新增 `train_ratio: float = 0.7`（校验 0.1-0.9）→ run.py 透传 `WalkForwardRefit(train_ratio=...)`（S0-T1 已暴露该参数）→ RunModal 的 wfTrainRatio 输入真实生效；**wfValidRatio 输入框删除**（WF 下引擎无此概念），「测试占比」展示改由 `1 - train_ratio` 计算
5. **trainer 下拉诚实化**：ml.py 新增 `GET /ml/jobs/supported-trainers` 返回 `_SUPPORTED_TRAINERS`（单一事实源）；TrainForm 下拉改为从该端点拉取——UI 永远与执行层一致（消除「目录数十种/能跑 3 种」的落差）

## 测试（test_dead_config_honesty.py + 前端）

- eval_mode：Body 无该字段（schema 断言）
- train_ratio：提交 `walk_forward={n_splits:3, train_ratio:0.8}` → 断言 WalkForwardRefit 构造收到 0.8（G4 链测试，参照 S0-T1 的 wf 测试写法）；越界（0.05/0.95）→ 422
- max_positions：config max_positions=5 且 body.top_n 未显式 → spec.top_n==5；body 显式 → body 赢
- supported-trainers：端点返回 == 白名单常量
- 前端：vitest——StrategyBuilder 不再写 filters/market_rule/sizer key；TrainForm 下拉仅白花园项；RunModal 提交体含 train_ratio、不含 eval_mode/wfValidRatio

## 验收标准（可机械判定）

- [ ] `grep -n 'eval_mode' python/cquant/api_server/routes/backtests.py` 零命中（存量 :263/:693 区域）
- [ ] `grep -rn 'exclude_st\|adj_type\|sizer_params' web/src/components/strategies/StrategyBuilder.tsx` 零命中
- [ ] `grep -n 'train_ratio' schemas/common.py run.py` 双命中（接线证据）
- [ ] 后端新测试全绿 + 前端 tsc/vitest 绿
- [ ] G4 证据链（wfTrainRatio: UI → config → run.py → WalkForwardRefit）写入变更报告

## 约束

- 不做 filters/sizer/market_rule 的真接线（S1+ 按用户优先级排期）
- 存量策略 config 的残留 key 保持「API 忽略」现状，不做迁移
- TEAM_DESIGN §3.7/3.8 纪律照旧
