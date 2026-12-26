# W1H：fills_persisted 语义补全（空早退盖章 + 前端异常态修正）

> 创建：2026-12-23 · 派发：backtest-engineer（worktree 隔离；第二波——C1 交付后）
> 依据：W1 合并的安全审查 MEDIUM 发现（Lead 亲验属实）：`_persist_fills` 空早退不盖章 → 真零成交 run tag 缺席；`tag=true && total=0` 实为「写成功读回零」异常态但前端显示「无成交」
> 类型：语义补全小卡（冻结区输出通道 + 前端映射）

## 任务项

1. **后端**（run.py `_persist_fills`，S1-T8/S2-T3 输出通道先例）：空早退前盖章 `fills_persisted: True` + `fills_count: 0`（非空路径顺带 `fills_count: N`——审查建议采纳，一次到位）；G5 纪律：盖章自身失败走既有 `_mark_fills_persist_failure` 通道
2. **前端**（BacktestFillsTab）：三态改四态——`true && fills_count===0` →「无成交」；`true && total===0 && fills_count 非 0 或缺` → 异常态文案（「明细已落盘但读取为空——检查数据湖/权限」）；tag 缺席（旧 run）→ 通用空态；false → 原因指引（不变）
3. **兼容**：旧 run（无 fills_count）在 `true && total===0` 时落异常态——宁警勿瞒；测试四态全覆盖
4. **验证**：fills 持久化邻域测试 + 前端 tsc/vitest + 双门禁 + CI 红线

## 验收

- [ ] 空早退盖章 + fills_count 双路径落盘 + 测试
- [ ] 前端四态映射 + 测试
- [ ] 全量 + 双门禁 + CI 持绿

## 约束

TEAM_DESIGN G1-G6；开工先 merge main；run.py 只动输出通道零引擎语义；ps 错峰；禁碰生产 catalog。
