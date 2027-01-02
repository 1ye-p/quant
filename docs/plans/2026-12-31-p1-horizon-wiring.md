# P1：label horizon 全链 fail-closed 接线（安全审查 #3 跨域部分）

> 创建：2026-12-31 · 派发：platform-engineer（worktree 隔离）
> 依据：ML-2 安全审查 #3——`label_horizon_trading_days` 防泄漏守卫是 opt-in（None=跳过验证，CWE-636 fail-open），生产入口（routes/ml.py、orchestrator.py）全都没传
> 类型：接线卡（ml 侧注册表由 ML-2H 提供，本卡接 API 边界）

## 任务项

1. **ml 侧协调**：ML-2H 会建标签注册表（已知标签列 → horizon）；本卡消费之——`target_col` 无已知 horizon 且未显式传 `label_horizon_trading_days` → **422 拒绝**（fail-closed）；0/负数 → 422
2. **接线面**：`routes/ml.py`（训练/WF/预测端点）、`orchestrator.py`、`routes/backtests.py`（若消费 ML 策略 spec）、API 边界校验 `gap_days >= horizon` 所需日历日换算（用 market_calendar）
3. **错误映射**：ML-2H #8 的 RuntimeError → 通用 500 detail（不透传内部异常文本）；顺手审计 routes 里其他 `str(exc)` 直传点
4. 测试：边界三态（无 horizon 拒/显式传过/注册表命中）+ gap 不足拒

## 验收

- [ ] API 边界 fail-closed 三态测试
- [ ] 错误映射 + str(exc) 审计清单
- [ ] 全量 + 双门禁 + CI 红线

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（注意 **ML-2H 可能并行在 ml_lab**——你的 owned_files 限 routes/orchestrator，与 ML-2H 文件零交集；若注册表未就绪则以接口约定 mock 并在报告注明）；ps 错峰；禁碰生产 catalog。
