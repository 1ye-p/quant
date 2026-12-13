# L2-T3b：L2MonitorPage 实现（/l2/* 端点 + 看板页 + 轮询 + 告警接线）

> 创建：2026-12-14 · **挂起**：等 L2-T3a 设计规范（docs/design/2026-12-14-l2-monitor-page.md）交付后派发
> 派发：web-engineer（worktree 隔离；Lead 裁决主责，含 api 端点跨域）
> 依据：侦察 §5.1 L2-T3 行 + L2-T3a 设计规范（数据契约与视觉规范以设计文档为准）

## 任务项

### 1. `/l2/*` REST 端点（api_server）

- 按 T3a 数据契约：情绪总览 / 资金榜（含异动）/ 个股三联 / 告警流，读 `gold_l2_indicators` + `meta_watchlists`
- PIT 语义：端点默认 `as_of=now`；限幅（最近 N 日/分钟窗口）防全表扫
- 新 `python/cquant/api_server/routes/l2.py` + 注册；契约快照测试

### 2. L2MonitorPage（web）

- 按设计规范三区布局 + 图表选型 + 令牌映射实现；复用/扩展 ui/ 原语
- 60s 分钟轮询（react-query 既有栈）；更新指示器；三态（空态带原因/加载/延迟）
- watchlist 选股交互；i18n 双语键落地（T3a 草案）

### 3. 告警接线

- M4 背离告警进 AlertsPage 流（复用既有 alerts 通道与组件）

## owned_files

```
python/cquant/api_server/routes/l2.py        # 新
python/cquant/api_server/app.py 或注册点      # 路由注册（最小改动）
web/src/pages/L2MonitorPage.tsx              # 新
web/src/components/l2/                       # 新
web/src/i18n/locales/zh-CN.json + en-US.json
web/src/lib/types/（l2 类型）                 # 如需
python/tests/unit/test_l2_routes.py          # 新（契约快照）
web/src/pages/__tests__/ 或组件测试           # e2e mock
docs/plans/本卡验收勾选
```

## 验收

- [ ] 端点契约快照测试全绿（含空态/限幅/PIT）
- [ ] 页面 e2e（mock 数据）三区渲染 + 轮询 60s 无泄漏（内存/句柄）
- [ ] 设计规范符合度自查（对照 T3a 文档逐面板勾选）
- [ ] 告警条目进 AlertsPage
- [ ] **G2 质量链**（>30 行变更）：verify-change + verify-quality
- [ ] i18n 双语同步；明暗双主题截图级验证（或 DOM class 断言）
- [ ] G1 双门禁 + 全量 0 红（ps 错峰纪律）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main；视觉以 T3a 规范为准（偏离须声明）；禁碰生产 catalog；图表库优先既有栈（recharts/lightweight-charts）。
