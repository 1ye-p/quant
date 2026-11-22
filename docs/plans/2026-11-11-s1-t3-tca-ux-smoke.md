# S1-T3 任务卡：TCA/压力测试空态引导 + 回测产出 e2e 冒烟

> 建立：2026-11-11 · 依据 S1 侦察报告路 2（链路已通，余下 UX 引导与 e2e 断言）
> 执行者：web-engineer（主）· worktree 隔离 · 与 S1-T1（引擎域）并行，零文件冲突
> 门禁重点：G5 空态必须带原因与出路（不许笼统 no_data）

## 背景（一句话）

fills→API→前端链路已通（`fills_persisted` tag 前端消费已闭环），但 TCA 404（分析未生成）时 TcaTab 只有笼统空态；压力测试空态呈现未核对；缺一条「新 run 完成 → 四类产出端到端非空」的冒烟断言。

## 任务项（已定方案，无需再决策）

1. **TcaTab 404 引导**：`/tca` 404（No TCA data）时显示可操作引导——「分析未生成（回测完成后的自动分析可能仍在运行或已失败），点击触发 /analyze」按钮（复用既有 analyze 触发端点/组件，若无则仅显示指引文案 + 重试按钮）；区分 404（未生成）与 200 空数据（无 fills）
2. **压力测试空态**：核对 stress-test `_EMPTY_IS` 空态在 UI 的呈现位置（AdvancedTab 或对应 tab），补「无成交数据，先确认回测有 fills」引导（若已有合格文案则记录证据不动）
3. **e2e 冒烟**（后端侧测试，新建 test_backtest_artifacts_smoke.py——注意此文件与 S1-T1 无冲突）：fixture 数据跑一条完整 run（真实装配路径）→ 断言 fills>0、round-trips total>0、tca 端点 200（自动分析产物）、stress-test 200、`fills_persisted` tag 为 true——「回测产出可信」的最小端到端定义
4. i18n 双语键同步

## owned_files

```
web/src/pages/backtest-tabs/BacktestTcaTab.tsx
web/src/pages/backtest-tabs/BacktestAdvancedTab.tsx   # 若压力测试空态在此
web/src/i18n/locales/zh-CN.json + en-US.json
web/src/pages/__tests__/（相应测试）
python/tests/unit/test_backtest_artifacts_smoke.py    # 新增
```

## 验收标准（可机械判定）

- [ ] TCA 404 场景组件测试：显示引导文案与操作按钮（非笼统 empty）
- [ ] e2e 冒烟五断言全绿（fills/round-trips/tca/stress/tag）
- [ ] 前端 tsc + vitest 绿；i18n 双语同步
- [ ] 变更报告附空态截图级描述（每种空态的文案与出路）

## 约束

- 后端端点行为不改（404 语义保留）；只做前端引导与 e2e 断言
- TEAM_DESIGN §3.7/3.8 纪律照旧；与 S1-T1 并行勿碰引擎/风控域文件
