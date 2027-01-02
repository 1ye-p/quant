# C2H：fill 拒单留痕的门控与通道分离（C2 安全审查处置）

> 创建：2027-01-02 · 派发：backtest-engineer（worktree 隔离）
> 依据：C2 合并（`175e19d`）安全审查 MEDIUM——内部引擎 run（WF refit 折/敏感性分析）复用 spec.extra 的 catalog，向 meta_alert_history 灌未落盘 run 的 critical risk_breach 行，污染运维告警通道与 alert_status LLM 工具
> 类型：加固卡（小）

## 任务项

1. **留痕门控**：拒单写库改显式 opt-in——runner 侧只对「将持久化的 run」注入（如 `extra={'fill_trace': {...}}` 或 `persist_fill_trace` 标志）；`WalkForwardRefit`/`SensitivityAnalysis` 的内部 run 不写；其拒单**聚合到父 run** 的 `fill_rejections` tags（顺带闭合 C2 风险②「WF 折内不汇总」）
2. **通道分离**：`rule_type='fill_rejection'` 专用值（进 RULE_TYPES 注册）；severity 语义对齐（REJECTED 也不再冒用 critical——用 warning/info 分级）；`alert_status` 工具与告警 UI 侧可过滤/分桶（api 侧最小改动，platform 协调点在报告注明）
3. 测试：内部 run 零写入断言 + 父 run 聚合断言 + rule_type 过滤断言（先红后绿）

## 验收

- [ ] 门控 + 父聚合 + 通道分离 + 测试三态
- [ ] C2 既有用例适配绿；全量 + 双门禁 + CI 红线

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`175e19d`）；撮合语义零改动；ps 错峰（ML-2H/P1 在途）；禁碰生产 catalog。
