# W1：fills_persisted 前端消费（空表原因显示——远古 UX 债收口）

> 创建：2026-12-23 · 派发：web-engineer（worktree 隔离）
> 依据：backlog 元老项（web-engineer 角色定义里就写着它）——回测详情 fills 空表无解释，`fills_persisted` tag 落盘已久但前端从未消费
> 类型：UX 债收口（小卡）

## 任务项

1. BacktestDetailPage 的 fills 表空态消费 `tags.fills_persisted`：
   - `false` → 空态显示原因（「该 run 未落盘成交明细（fills_persisted=false）」+ 何时发生的指引文案）
   - `true` 但空 → 「该 run 无成交」（零成交也是信息）
   - tag 缺席（旧 run）→ 兼容显示通用空态
2. 复用既有 DataState 组件的空态带原因模式（团队纪律：空态必须带原因）
3. i18n 双语键；旧 run 兼容测试

## 验收

- [ ] 三态空态（false/true 空/缺席）渲染正确 + 测试
- [ ] i18n 双语同步；tsc + vitest 绿
- [ ] 后端零改动（tag 已有）；全量后端不涉

## 约束

TEAM_DESIGN G1-G6（前端对应物）；开工先 merge main（`51d3f49`）；node_modules 符号链接不入提交；CI 红线。
