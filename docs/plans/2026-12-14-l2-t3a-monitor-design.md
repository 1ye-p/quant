# L2-T3a：L2MonitorPage 设计规范（ui-designer 首批任务）

> 创建：2026-12-14 · 派发：ui-designer（worktree 隔离，**doc-only 设计卡**）
> 依据：侦察 §4（看板架构：分钟轮询/情绪总览/资金榜/个股三联）+ §5.1 L2-T3 行
> 交付物：`docs/design/2026-12-14-l2-monitor-page.md`（新建 docs/design/ 目录）
> 下游：L2-T3b 实现卡（本卡交付后由 Lead 派发）

## 任务项

### 0. Skills 前置（强制，你的角色定义要求）

动手前依次 invoke：`frontend-design:frontend-design`（美学方向/反模板化）→ `ui-ux-pro-max:ui-ux-pro-max`（dashboard 类型的布局/配色/图表选型查询）。产出文档须含「skill 使用记录」（用了哪个、查了什么、影响了哪个决策）。

### 1. 信息架构

- L2MonitorPage 三区布局：**情绪总览**（市场级 S1-S4 + D3 告警态）/ **资金榜**（M3 异动榜 + 净流入排名）/ **个股三联**（选中个股的 M1 分时轨迹 + M2 占比 + M5 内外盘）
- 面板优先级与折叠规则（首屏最多三块黄金位）；从 watchlist 选股的交互流
- 与 AlertsPage 的衔接（M4 背离告警 → 告警流条目结构）

### 2. 每面板数据契约草案

- 图表选型（分时轨迹/排名条/占比面积等——用 ui-ux-pro-max 的 chart 类型库选，注明理由）+ 每图需要的 `/l2/*` 端点字段草案（key/ts/value/asset_id），供 T3b 端点实现直接对表
- 分钟级轮询的加载态/空态/延迟态三态规范（空态必须带原因——团队既有纪律）；60s 轮询的视觉节律（更新指示器，不做整页刷新）

### 3. 视觉规范

- **只用既有设计令牌**（`web/src/index.css` CSS 变量 + Tailwind 映射）：明暗双主题双侧映射表；CN 金融色规（红涨绿跌）不可反转；资金流入/流出语义色（流入=红/流出=绿，与涨跌同规）
- 复用既有 `ui/` 原语（MetricCard/SparkLine/DataTable/StatusBadge）的映射清单——不够用先扩原语再上页面
- i18n 双语文案键草案（zh-CN/en-US 键名清单，T3b 直接落）

## owned_files

```
docs/design/2026-12-14-l2-monitor-page.md   # 新（唯一交付物）
docs/plans/本卡验收勾选
```

## 验收

- [x] skill 使用记录完整（两个官方 skill 都实际 invoke 并影响决策）——`docs/design/2026-12-14-l2-monitor-page.md` §0
- [x] 信息架构三区 + 优先级 + 折叠规则明确——§2（ASCII 线框 + 断点折叠表 + 选股流 + AlertsPage 衔接）
- [x] 每面板图表选型 + 数据契约草案（T3b 可直接开工）——§4 图表选型（逐幅理由）+ §5 三端点字段级契约（含类型与红线）
- [x] 令牌映射表双侧（light/dark）+ 原语复用清单——§7（双主题对比度实测表）+ §8（复用 5 项 / 扩展建议 5 项 / 新组件提案 5 个）
- [x] i18n 键草案——§9（zh-CN/en-US 全量双语表，44 键）
- [x] 空态/加载/延迟三态规范——§4.0（通用三态）+ 各面板空态原因枚举（§4.1-4.3）

## 约束

**doc-only：不写任何生产组件代码**；不动 web/src；令牌零新增（不够用列「原语扩展建议」）；设计以侦察 §4 架构裁决为边界（分钟轮询 MVP，不做 SSE/流式）。
