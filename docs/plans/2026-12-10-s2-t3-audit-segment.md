# S2-T3 回测审计段供数 — 外部指标覆盖显示（防线 4 兑现）

> 创建：2026-12-10 · 派发：backtest-engineer（worktree 隔离）
> 侦察依据：`docs/research/2026-12-07-s2-indicator-landscape.md` §5 S2-T3
> 前置：S2-T1 identity factor 桥（`a5356ae`）+ S2-T2 可见性（`5842045`）均已合并 main

## 背景与证据

S2 系列已打通「外部指标 → 导入 → 物化 → 回测引用 → IC 评估」。但回测结果侧留有一个诚实性缺口：

- `web/src/components/backtests/DecisionSummaryCard.tsx:116` 对外部指标锚点显示的是 **`external_na` 占位符**——用户无法得知「这个回测实际消费的外部指标是什么、来源哪里、对齐规则、何时导入」
- 侦察报告定位：PIT available_date 硬约束 + 回测审计段是 cQuant 对个人研究者的核心卖点，T3 是把卖点从设计变成现实的一步
- run 元数据持久化通道已就绪：`gold_backtest_runs.tags` JSON（S1-T2 `tags.benchmark_data=missing+warning` 先例，`run.py:628` 附近）

## 问题点

1. `backtest_vector/run.py` 落盘 run 时不感知 spec 引用了哪些外部指标 key
2. `api_server/routes/backtests.py` detail 端点未回传外部指标审计信息
3. `DecisionSummaryCard.tsx` 用占位符敷衍，无真实覆盖数据

## 任务项

### 1. run.py 审计供数（核心）

- 检测本次 run 的 spec **实际引用**的外部指标 key：
  - regime 段 `indicators` 引用的市场级 key
  - 截面引用：`sort_factor` / 组合因子 / DSL 表达式中命中 external registry（S2-T1 的 `ExternalIndicatorFactor` 装配面）的个股级 key
- 对命中的每个 key，从 `silver_external_indicators` 取元数据：`source`（csv/custom_http/builtin）、`rule`（对齐规则，如 T+1）、`imported_at`、覆盖范围（min/max 日期 + distinct asset 数，个股级）
- 写入 run `tags.external_indicators`：`{key: {source, rule, imported_at, coverage_from, coverage_to, n_assets?}}`，仿 S1-T2 `tags.benchmark_data` 留痕模式
- 无引用时不写该 key（或写空对象，二选一，测试固定语义）

### 2. backtests.py detail 回传

- run detail 端点把 `tags.external_indicators` 解析为结构化字段回传（tags 原样保留）

### 3. DecisionSummaryCard 真数据渲染

- `external_na` 占位符替换为真实数据：每个引用的外部指标显示「{key}：{rule} 对齐，来源 {source}，导入于 {imported_at}」
- 覆盖范围可折叠/tooltip 展示（coverage_from→to）
- 退化路径：无外部指标引用 → 显示 —；有引用但元数据缺失 → 诚实显示 unknown（禁止假数据）
- i18n 双语键同步（zh-CN + en-US）

## owned_files

```
python/cquant/backtest_vector/run.py                      # 审计供数 + tags 落盘
python/cquant/api_server/routes/backtests.py              # detail 结构化回传
web/src/components/backtests/DecisionSummaryCard.tsx      # 真数据渲染
web/src/i18n/locales/zh-CN.json + en-US.json              # 双语键
python/tests/unit/test_external_indicator_audit.py        # 新增
```

## 验收

- [ ] 含外部指标的回测：决策卡显示「active_cap：T+1 对齐，来源 compass/manual，导入于 X」格式信息
- [ ] 不含外部指标的回测：显示 —；无引用时锚点位退化（不报错、不显示空壳）
- [ ] `tags.external_indicators` 结构含 key→{source, rule, imported_at, coverage}
- [ ] **G3 生产装配冒烟**：走真实装配路径跑一个含外部指标的回测（可复用 S2-T1/S2-T2 的 fixture 管道），验证 tags 落盘 + API detail 回传 + 前端字段可得
- [ ] **G5**：外部指标表缺失/元数据缺列时 fail-soft 留痕（unknown），不吞错标 completed
- [ ] i18n 双语同步；ruff + mypy + 相关单测全绿

## 约束

TEAM_DESIGN §3.7/3.8 + G1-G6 门禁；开工先 merge main；禁碰生产 catalog；本卡预期无 rust 子模块改动（纯 Python+web）；walk-forward 路径同样供数（`run.py:711` 起 regime 装配有 WF 分支，tags 走 `_persist_run` 同通道）。
