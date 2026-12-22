# Q2-3：注解棘轮非冻结区收官批（scheduler 35 + 六小尾巴 ~55）

> 创建：2026-12-23 · 派发：data-engineer（worktree 隔离；Lead 裁决跨域机械批——scheduler 35 为主责域，其余为同方法注解清扫）
> 依据：Q2-2 剩余债务清单——本批后**非冻结区源代码债务清零**，只剩冻结区（backtest_vector 53/backtest_event 6）与 tests（3655）另议
> 类型：质量批（棘轮收官齿）

## 范围（Q2-2 清单精确数）

| 目录 | 项数 |
|---|---|
| scheduler | 35 |
| riskguard | 17 |
| ml_lab | 11（含 `feature_importance` 提升进 Trainer ABC——Q2-1 遗留的 ml 侧 ignore 归因修正） |
| ai_advisor | 9 |
| newsflow | 7 |
| knowledge_base | 7 |
| cli | 4 |
| 其余 ≤3 的零散 | ~6 |

## 任务项

1. **棘轮推进**：上述目录全部移出 ruff 豁免 + 进 mypy 执法区（只删只增纪律）；完成后源代码豁免清单仅剩两冻结区
2. **注解补齐**：Q2-2 同方法（import 求值安全双核查 + 诚实 Any 带理由 + 归因修正优先于遮蔽）；ml 侧 `trainer.feature_importance` 的 ABC 提升按 Q2-1 留痕执行
3. **验证**：ruff/mypy 全绿 + 全量 0 红 + CI 红线；翻出真 bug 修+钉

## owned_files

```
python/cquant/scheduler/** riskguard/** ml_lab/** ai_advisor/** newsflow/** knowledge_base/** cli/**
python/cquant/api_server/routes/ml.py  # 仅删 feature_importance 失真 ignore（如有）
pyproject.toml
docs/plans/本卡验收勾选
```

## 验收

- [ ] 非冻结区源代码注解债务清零（棘轮豁免清单仅剩两冻结区）
- [ ] import 求值安全 + 全量 + 双门禁 + CI 持绿
- [ ] CHANGE.md 条目（终态债务表：冻结区 59 + tests 3655 的后续建议）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`00835a3`）；冻结区零触碰；ps 错峰；禁碰生产 catalog；额度死亡即报告进度（Lead 可接管续验）。
