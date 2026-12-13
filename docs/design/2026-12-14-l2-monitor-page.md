# L2MonitorPage 设计规范（L2-T3a）

> 创建：2026-12-14 · 设计：ui-designer（worktree agent-a56c4dc163b634172，doc-only）
> 任务卡：`docs/plans/2026-12-14-l2-t3a-monitor-design.md`
> 架构边界：侦察报告 §4（`docs/research/2026-12-11-l2-indicator-platform-recon.md`）——**分钟级轮询 MVP（方案②）、三区结构、SSE 延后**，本设计不翻案
> 数据事实：`python/cquant/datahub/pipelines/l2_indicators.py` 指标注册表（11 个分钟指标，L2-T2 已上线）
> 下游：L2-T3b 实现卡——本文档的契约表（§5）、令牌映射（§7）、i18n 键（§9）应可**零决策**直接对表开工

---

## 0. Skill 使用记录（任务卡验收项 0）

| Skill | invoke 方式 | 查了什么 | 影响了哪个决策 |
|---|---|---|---|
| `frontend-design:frontend-design` | 读取 skill 全文并执行其「plan → review against the brief」两 pass 流程（本环境无独立 Skill 调用工具，读取本机插件缓存 `~/.claude/plugins/cache/claude-plugins-official/frontend-design/1.1.1/skills/frontend-design/SKILL.md` 并遵循） | 美学方向（ground in subject matter）、反模板化清单（SaaS-card kit / 全 caps eyebrow / 装饰性动效等 5 类 AI 默认相）、restraint 原则（boldness 花在一处）、文案纪律（空态是行动邀请） | §1 设计立场：**交易终端密度，不是 SaaS 卡片墙**——识别出「把内容切成等大圆角卡 + 每卡同款灰影」正是本页最易滑入的模板默认；预算花在唯一签名元素（个股三联同步光标）；S 族卡片降为「数字条带」而非 hero 卡 |
| `ui-ux-pro-max:ui-ux-pro-max` | 执行其检索脚本 3 次（`scripts/search.py`，数据域 charts.csv / ux-guidelines.csv）：① `--design-system "fintech trading monitor real-time dashboard dense data"` ② `--domain chart "real-time dashboard trend ranking proportion"` ③ `--domain ux "empty state loading skeleton polling stale data"` | ① dashboard 模式（Real-Time/Operations：status 色 + data-dense but scannable）② 图表选型：Line（时序 <1000pt 用 SVG）/ Bar（排名 ≤15 类目 + 值标签 AAA）/ Streaming Area（≥1Hz 才用；**<1/min 用 periodic-refresh line**）/ Anomaly（形状标记非仅色）/ Bullet（KPI vs 阈值）③ 空态（指引 + 行动，非空白） | §4 图表选型三处裁决：**60s 节律被判定为 periodic-refresh 而非 streaming**（不做滚动 ticker/追加动画，全序列替换 + 光标保持）；**排名榜用表格 + 内联条形**（值标签常显，AAA，且天然是可排序 DataTable）；**S4 量能分位 vs P80 阈值考虑 Bullet 后否决**（新组件成本 > MVP 收益，记为备选） |

---

## 1. 设计立场（美学方向）

**主体（subject matter）**：A 股分钟级主力资金监控，单一专业用户（量化交易者），使用场景是盘中持续瞥视 + 时机确认。这不是营销页也不是通用 SaaS 后台——它是**交易终端**的一个面。

三条立场，T3b 实现时作为评审基准：

1. **终端密度，不是卡片墙**。页面 chrome 全部安静：分区用 1px `border` 与留白，不用阴影堆叠；内容密度向 AlertsPage/TasksPage 的既有表格密度看齐，不向营销 hero 看齐。全页唯一"响"的颜色是涨跌/资金红绿——brand 蓝保留给中性结构数据（S 族曲线、坐标轴、链接），语义色不被装饰占用。
2. **数字是主角，字型即层级**。零新增字体令牌（既有 `font-sans` 系统栈 + `font-mono` 用于代码类文本），个性全部押在数字处理上：所有数值列 `tabular-nums`（`font-variant-numeric: tabular-nums`），盘中 60s 刷新时数字列宽零抖动；资产代码（`SH:600519`）一律 `font-mono`（AlertsPage rule_type 展示既有先例）。
3. **预算花在一处：个股三联的同步光标**。价格/主力净流入/大单占比三幅图共享时间轴 + 同步十字光标（Recharts `syncId`），是本页唯一的签名交互；其余一切（S 族条带、资金榜）保持克制，无入场动画、无 hover 浮夸位移。动效预算清单见 §6.3。

反模板化自查（frontend-design skill 的 5 类默认相逐一过检）：无全 caps eyebrow、无 `A · B · C` 中点拼接 meta、无每卡 fade-slide-up、无单一圆角全局滥用（分区容器 `rounded-xl` 沿用 `.card` 既有类，内部元素不重复加圆角框）、无装饰性渐变。

---

## 2. 信息架构

### 2.1 三区结构与首屏黄金位

桌面 ≥1280px 布局（首屏恰好三块黄金位，不多不少）：

```
┌─ AppLayout 既有导航 ─────────────────────────────────────────────────────┐
│ L2 监控   [●live 数据截至 14:32]  [监视池: default ▾]      市场状态: 开盘 │  ← 页头行（紧凑，非 hero）
├──────────────────────────────────────────────────────────────────────────┤
│ Zone A · 情绪总览（市场级，横条带，永不折叠）                              │
│ ┌S1────┐┌S2────┐┌S3────┐┌S4────┐┌D3 复合温度计（2 倍宽，零轴折线）──────┐ │
│ │值+spark││值+spark││值+spark││值+spark││  z 曲线，|z|≥2 高亮告警态      │ │
│ └───────┘└───────┘└───────┘└───────┘└──────────────────────────────────┘ │
├───────────────────────────────┬──────────────────────────────────────────┤
│ Zone B · 资金榜（1/3 宽）      │ Zone C · 个股三联（2/3 宽，选中股联动）    │
│ [净流入排名|异动榜] 模式切换    │ SH:600519 贵州茅台  +2.7%  [M5 内外盘条] │
│ ┌──┬────┬─────┬───────┬─────┐│ ┌ 分时价格（右轴 %涨跌，M4 背离标记▲）──┐ │
│ │Δ排│代码 │ z  ▮▮│净流入  │占比 ││ ├ 主力净流入 M1（零轴分割面积图）─────┤ │
│ │+3 │SH:..│ 2.3│+1.9亿 │18% ││ ├ 大单净额占比 M2（正负分叉柱）────────┤ │
│ │ ..│(DataTable 行点击 → 选中)│ │ └ [D1 主力买入额占比 切换显示]────────┘ │
│ └──┴────┴─────┴───────┴─────┘│    （三图共享时间轴 + 同步光标）          │
├───────────────────────────────┴──────────────────────────────────────────┤
│ （页脚无需额外内容；M4 告警流不在本页，走 AlertsPage——见 §2.5）            │
└──────────────────────────────────────────────────────────────────────────┘
```

### 2.2 面板优先级与折叠规则

| 区 | 内容 | 优先级 | 折叠规则 |
|---|---|---|---|
| Zone A 情绪总览 | 市场级 S1-S4 四张紧凑卡 + D3 复合温度计（加宽） | 1（进页第一眼 = 市场脉搏） | **永不折叠**；高度固定约 120-140px（含 sparkline） |
| Zone C 个股三联 | 选中个股的价格/M1/M2 同步三联 + M5 统计条 + D1 可切换序列 + M4 叠加标记 | 2（交易时机的确认面） | 不折叠；未选中个股时显示**选择引导空态**（§4.4），不隐藏容器（保持三区心智模型稳定） |
| Zone B 资金榜 | M3 双模式榜（净流入排名 / 异动榜） | 3（发现面，服务 Zone C 的选股） | ≥1280px 常驻左栏；<1280px 默认折叠为标题条（chevron 展开，状态存 localStorage）；折叠时若 Zone C 未选中个股，则 B 自动展开（选择流优先） |

断点行为（复用既有响应式纪律，`index.css` 768px 断点先例）：
- **≥1280**：B/C 左右并排，三区同屏。
- **768-1279**：A 在顶；B 默认折叠条；C 全宽在下。
- **<768**：A 变横向滚动卡片条（四张 S 卡 + D3 卡，`overflow-x-auto`，禁换行堆叠）；C 全宽；B 折叠为「资金榜（20）」入口条。内容优先级 = 先脉搏（A）再确认面（C）后发现面（B）。

### 2.3 选股交互流（watchlist → 三联）

1. 页头「监视池」下拉：数据源 `GET /datasets/watchlists`（L2-T1 已有端点），默认选 `default` 池（≤300 只）；切换池 = 切换 Zone B 榜单范围，**不**清空已选个股（跨池查看合法，个股数据按 asset_id 查询与池无关）。
2. Zone B 行点击 → 设置选中 `asset_id` → Zone C 三联加载该股当日序列；选中行 `bg-secondary` 高亮 + `rowClassName` 锁定。
3. Zone C 头部另有紧凑搜索/选择器（`combobox`，候选 = 当前监视池成员；`searchPlaceholder` 走 i18n）——覆盖"已知想看谁"的路径。
4. 选中状态写 URL query：`/l2-monitor?asset=SH:600519&watchlist=default`（deep-link 纪律：可分享、可从告警跳转、刷新不丢状态；导航返回保持状态）。
5. 键盘可达：榜单行可 Tab 聚焦、Enter 选中（DataTable 既有 `onRowClick` 需确认键盘等价物——列入 §8 原语扩展建议 5）。

### 2.4 D3 告警态（任务卡「S1-S4 + D3 告警态」）

- D3 `sentiment_flow_composite_1m` 卡常态：brand 色曲线 + 当前 z 值。
- **告警态**：|z| ≥ 2 时卡片 `border-l-4 border-warning`（沿用 `.card` + MetricCard 既有左边条语言）+ StatusBadge `warning`（扩展条目，见 §8.3）+ 卡片 aria-label 同步播报状态。阈值 2.0（z 语义的自然显著性线，与 S4 的 P80 告警同级的保守选择）。
- S4 `vol_percentile` ≥ 0.80（侦察 §2.1 P80 告警口径）同样进入告警态。
- S2 涨停开板率 MVP **不设阈值告警**（侦察未给口径，不发明数据阈值）；仅展示数值 + 当日曲线，阈值化留给后续配置面。

### 2.5 与 AlertsPage 的衔接（M4 背离）

- 新告警规则类型 `rule_type='l2_divergence'`，`severity='warning'`，归入 AlertsPage 既有 history/rules 基建（`PARAM_FORMS` 增表单项：`asset_id`、`window_bars`（默认 30）、可选 `sigma_k`）。
- 告警条目结构（对表 AlertsPage 既有 history 行字段）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `rule_type` | `'l2_divergence'` | 规则类型键（新增） |
| `severity` | `'warning'` | M4 是"值得关注"级，非 critical |
| `asset_id` | `string` | 触发个股，`font-mono` 展示 |
| `triggered_at` | `ISO 8601 string` | 触发分钟的 `ts` |
| `window_bars` | `number` | 检测窗口（默认 30 分钟） |
| `message` | `string` | 模板见 i18n `page.alerts.l2_divergence_message`（含资产与窗口插值） |
| `deep_link` | `string` | `/l2-monitor?asset={asset_id}`（回到三联现场复核） |

- L2MonitorPage 侧不重复渲染告警流；Zone C 内 M4 以**形状标记**（▲ triangle marker，非仅颜色）叠加在价格图与 M1 图的对应分钟上（ui-ux-pro-max anomaly 选型：形状 + 文字注记，色盲可辨），hover 提示窗口与相关系数方向。

---

## 3. 指标到面板的分配（数据事实对表）

全部 11 个注册表指标的消费位置（key/粒度/口径来源照抄 `l2_indicators.py`，`__MARKET__` = 市场级）：

| 指标 key | 族 | 级别/口径 | 单位与展示 | 面板 |
|---|---|---|---|---|
| `ad_ratio` | S1 | 市场 `__MARKET__` / derived | 无量纲比值，2 位小数；1.0 为平衡参考线 | Zone A 卡 1 |
| `limit_bust_rate` | S2 | 市场 / derived | 0-1 → 展示为百分数 1 位小数 | Zone A 卡 2 |
| `amt_hhi` | S3 | 市场 / derived | 0-1，3 位小数（0 散 → 1 集中） | Zone A 卡 3 |
| `vol_percentile` | S4 | 市场 / derived | 0-1 → `P80` 样式百分数；≥0.80 告警态 | Zone A 卡 4 |
| `sentiment_flow_composite_1m` | D3 | 市场 / mixed | z 值 2 位小数带符号；参考线 0 与 ±2 | Zone A 加宽卡（唯一完整折线） |
| `flow_zscore_1m` | M3 | 个股 / ifind_vendor | z 值 2 位小数带符号 | Zone B 主排序列 + 内联条形 |
| `main_net_inflow_1m` | M1 | 个股 / ifind_vendor | 元（DOUBLE），展示层格式化为亿/万（zh）/B/M（en） | Zone B 列 + Zone C 三联第 2 幅 |
| `main_net_ratio_1m` | M2 | 个股 / ifind_vendor | 比例，百分数 1 位小数带符号 | Zone B 列 + Zone C 三联第 3 幅 |
| `active_buy_sell_ratio_1m` | M5 | 个股 / ifind_vendor | 比值 2 位小数；参考线 1.0 | Zone C 头部统计条 |
| `main_buy_amt_share_1m` | D1 | 个股 / ifind_vendor | 0-1 → 百分数 1 位小数 | Zone C 可切换附加序列（默认关） |
| `main_price_divergence_1m` | M4 | 个股 / ifind_vendor | 0/1 事件 | Zone C 叠加标记 + AlertsPage 告警流 |

**任务卡与侦察的三联定义分歧裁决**：侦察 §4 写「价格/主力净流入/大单占比」，任务卡写「M1 + M2 + M5」。裁决：三联 = **价格 / M1 / M2**（侦察架构裁决优先，且价格上下文是背离与流入解读的前提）；M5 语义是"订单流方向的当前状态"而非轨迹，放 Zone C 头部统计条（当前值 + 当日迷你线），两个输入都得到安放。

**vendor 口径标注（侦察 V4 纪律）**：Zone B 与 Zone C 容器右上角固定小字脚注「主力资金口径：同花顺（iFinD）」（i18n `page.l2_monitor.vendor_note`），`text-muted`；Zone A（derived 族）不加。数据契约透传 `source` 字段（§5），前端不自行判断。

---

## 4. 面板规范与图表选型

每面板给：图表选型 + 理由（引用 ui-ux-pro-max 查询结论）+ 三态。通用三态规范先立，面板只写差异。

### 4.0 通用三态规范（加载 / 空 / 延迟）

| 态 | 规则 | 实现 |
|---|---|---|
| 加载（首次） | 每区独立 skeleton（骨架构图占位，**预reserve 高度**——A 条带 140px、B 表体 10 行、C 每幅图 180px），禁止空坐标轴 frame | `DataState` 既有 `loadingFallback`（`isLoading`） |
| 加载（轮询刷新） | **静默**：无 spinner、无 skeleton、无整页刷新；`placeholderData: keepPreviousData` 保持旧数据直到新数据到达；仅页头「数据截至」时间戳做 200ms 透明度脉冲（§6.3） | react-query 既有能力 |
| 空态 | **必须带原因**（团队纪律）：每个空态文案指明是"非交易日/批次未跑/池为空/回灌未覆盖/未选择"中的哪一种（各面板差异见下）；空态是行动邀请——给下一步（去数据集页加成员 / 点击资金榜选股） | `DataState` `isEmpty` + 定制 `emptyText`（原因枚举见 §9 i18n） |
| 延迟态（stale） | 盘中（`market_status='open'`）且 `now − as_of > 5 分钟`（60s 节律的 5 倍容差，覆盖批次抖动）→ 页头下横向 `warning` 色调横幅：`数据截至 {as_of}，已超过 5 分钟未更新` + 原因提示（引擎批次 `available_at` 停更/调度未运行）+「立即刷新」按钮；**旧数据保持可见**（横幅叠加，不清空） | `DataState` 扩展 `isStale`（§8.2） |
| 错误态 | 沿用 `DataState` DefaultError（红框 + 错误消息 + 重试由页面提供）；轮询期间单次失败不清数据，页头 live 点转 `warning` 并 tooltip 显示最近错误 | 既有 |

非交易日的"正常静止"不是延迟态：`market_status='closed'` 时页头显示「已收盘 · 数据为 {trade_date} 收盘快照」info 徽标，不触发 stale 横幅。

### 4.1 Zone A · 情绪总览

- **形态**：四张紧凑卡（`MetricCard` 扩展 tone，见 §8.1）+ 一张 2 倍宽 D3 卡。每张 S 卡 = 当前值（`tabular-nums` 大数字）+ 标签 + 当日 sparkline（`SparkLine`，240 点 SVG，<1000 点无需 canvas——chart 查询结论 1）。
- **图表选型**：S 族 sparkline 用单色 brand（中性结构数据，不占红绿语义）；**D3 用零参考线折线**（z 值有符号，零线是语义锚）；S1 sparkline 叠加 1.0 参考的语义由当前值着色承担（>1 红 / <1 绿，§7 色规）。
- **考虑过的备选**：S4 量能分位 vs P80 用 Bullet chart（chart 查询结论 5，KPI vs target 的标准解）——**否决**：需新组件，MVP 用「MetricCard 告警态 + sub 显示 P80 阈值」等价传达；Bullet 记为后续增强。
- **空态**：`今日无分钟数据`（原因文案区分：非交易日 / 盘后批 `l2_indicator_refresh` 未运行——由 `market_status` 与 `available_at` 区分，两文案见 §9）。
- **加载**：五卡各自 skeleton（不整条带一个大方块——脉冲粒度=数据粒度）。

### 4.2 Zone B · 资金榜（M3）

- **形态**：`DataTable`（既有原语全复用：排序/搜索/导出/分页/`onRowClick`/`rowClassName`）。列定义：

| 列 key | 标题 | 渲染 |
|---|---|---|
| `rank` | `#` | 等宽序号 |
| `rank_delta` | 排名变动 | ▲+3 / ▼-2 / —（形状+符号+色，非仅色）；异动模式下的主强调列 |
| `asset_id` | 代码 | `font-mono`；同行显示名称（若有） |
| `flow_zscore_1m` | 资金强度 z | **内联水平条形**（单元格内 div 条，宽度 ∝ |z|，色按符号 §7）+ 精确值文本常显（AAA：值标签永远可见，chart 查询结论 2） |
| `main_net_inflow_1m` | 主力净流入 | 带符号 + locale 紧凑格式（§3 单位表）；色按符号 |
| `main_net_ratio_1m` | 大单净额占比 | 带符号百分数 |
| `divergence` | 背离 | 1 → `warning` badge（`page.l2_monitor.divergence_badge`）；0 → 空白（不用灰色噪音占位） |

- **双模式**（段控件，页签式切换，状态入 URL query `mode`）：
  - `ranking`（净流入排名，默认）：按 `main_net_inflow_1m` 降序。
  - `momentum`（异动榜）：按 `rank_delta` 绝对值降序（排名跳变 + 净流入加速的横向对比，M3 语义）。
  - 两模式**同一份数据**（§5 端点一次返回排序所需全字段），纯前端排序切换——不增加端点。
- **图表选型理由**：排名比较 ≤15 可视行（默认 `limit=20`、pageSize 20）→ 「Bar + 值标签 + 排序」的 chart 结论 2 最佳实践的表格化实现（内联条形即 bar，DataTable 即排序与 a11y 层）；>15 类目结论也明说用表格——一致。
- **空态（两个不同原因）**：① 池无成员 → `监视池为空` + 行动链接「去数据集页添加」（`/datasets` watchlist 管理面）；② 池有成员但无当日数据 → `监视池成员今日无资金流数据（回灌未覆盖或非交易日）`。
- 默认排序键 `flow_zscore_1m` 供表头重排；导出按钮沿用 DataTable `enableExport`（`exportFilename='l2-flow-ranking'`）。

### 4.3 Zone C · 个股三联

- **形态**：头部（资产标识 + 当日涨跌% + M5 统计条 + D1 切换）+ 三幅**共享时间轴**的图（Recharts `syncId='l2-tri-{asset_id}'`，竖向堆叠，每幅 180px，x 轴仅最底幅渲染刻度）。
- **三幅选型**（逐幅理由）：
  1. **分时价格**：折线 + 右轴百分数（昨收基准）；线色 = 当日涨跌符号（红涨/绿跌，CN 色规）；**M4 背离标记 ▲ 叠加**（anomaly 选型：形状标记 + hover 注记，chart 结论 4）。不做成交量副图——价格在此是上下文不是主角（KlineChart 是别处的重工具，此处轻量）。
  2. **M1 主力净流入**：**零轴分割面积图**（累计值，正域红填充、负域绿填充，各 20% 不透明度 + 实线描边；chart 结论 1 的 fill 20% 指导）；零参考线常显。
  3. **M2 大单净额占比**：**正负分叉柱图**（bar 级比例逐分钟，正柱红 / 负柱绿）；与 M1 的累计语义互补（bar vs cumulative）——两幅图回答"这一刻"与"这一整天"。
- **M5 统计条**（头部）：当前比值（参考 1.0，>1 红 / <1 绿，=1 中性）+ 迷你 sparkline（`SparkLine`）+ 标签「主动买卖比（内外盘）」。
- **D1 切换**：默认关；开启后在 M2 幅上叠一条 brand 虚线（`strokeDasharray`，与柱区分靠线型——色盲可辨的线型区分，chart 结论 1 a11y 注记）。
- **空态**：① 未选股 → 选择引导（「点击左侧资金榜行，或搜索资产代码」+ 搜索框聚焦）；② 已选但无序列 → 原因文案（非交易日 / 回灌未覆盖该股）；③ M4 预热窗口 → 序列区顶部 info 小字：`背离检测预热中（前 {W} 分钟不产出信号）`（对表 l2_indicators 偏离声明 4）。
- **加载**：三幅图各自 skeleton；切换资产时旧图**淡出前保持**（keepPreviousData）直至新序列到达，禁止闪空白。

### 4.4 轮询视觉节律（60s，不做整页刷新）

详见 §6。

---

## 5. 数据契约草案（T3b 对表开工面）

三个端点（侦察 §4 既定命名），响应为普通 JSON 对象（对齐 `/datasets/watchlists` 既有风格：顶层命名键，无 `data:` 包裹）。字段名与 `gold_l2_indicators` 列（`indicator_key/asset_id/ts/value/available_at`）直接对应。

### 5.1 `GET /l2/sentiment/overview`

**Query**：`date?: string(YYYY-MM-DD)`（默认今日；仅当日支持轮询语境，历史日期合法但页面 MVP 不提供切换器）。

```jsonc
{
  "trade_date": "2026-12-14",                     // string YYYY-MM-DD
  "as_of": "2026-12-14T14:32:00+08:00",           // ISO 8601；最新已计算 bar 的 ts（展示「数据截至」）
  "available_at": "2026-12-14T14:32:06+08:00",    // ISO 8601；引擎批次完成时刻（延迟态判定）
  "market_status": "open",                        // 'open' | 'closed' | 'lunch_break'（calendar 推导）
  "indicators": {
    // 每键 = 注册表 indicator_key（市场级 5 个，硬编码枚举，不做通配）
    "ad_ratio":                    { "latest": 1.83, "series": [{ "ts": "2026-12-14T09:31:00+08:00", "value": 1.02 }, /* ... */] },
    "limit_bust_rate":             { "latest": 0.12 },
    "amt_hhi":                     { "latest": 0.0031 },
    "vol_percentile":              { "latest": 0.86, "threshold": 0.8 },   // threshold 常量透出，前端不硬编码
    "sentiment_flow_composite_1m": { "latest": 1.42, "alert_z": 2.0 }
  }
}
```

类型表：`latest: number`；`series?: {ts: string, value: number}[]`（≤240 点/日）；`threshold/alert_z: number`（服务端口径常量）。S2/S3 的 series 同构（省略号同）。**S 卡 sparkline 只需 series；为 payload 克制，S2/S3/S4 可仅在展开时请求 series**——MVP 简化：overview 一次全量返回五键 series（240×5 点 ≈ 1200 数值，JSON < 100KB，可接受）；若 T3b 实测超预算，备选 `?series=false` 参数按需取。

### 5.2 `GET /l2/flows/ranking`

**Query**：`watchlist?: string`（默认 `default`）；`limit?: number`（默认 20，max 100）；`lookback_bars?: number`（默认 30，排名变动的回看窗）。

```jsonc
{
  "watchlist": "default",
  "as_of": "2026-12-14T14:32:00+08:00",
  "available_at": "2026-12-14T14:32:06+08:00",
  "lookback_bars": 30,
  "rows": [
    {
      "asset_id": "SH:600519",
      "name": "贵州茅台",                        // string | null（元数据面有则给）
      "flow_zscore_1m": 2.31,                    // number（当前分钟截面 z）
      "main_net_inflow_1m": 1850000000.0,        // number，元（vendor 累计口径）
      "main_net_ratio_1m": 0.18,                 // number，比例（非百分数字串）
      "divergence": 1,                           // 0 | 1（M4 当前值）
      "rank_now": 1,                             // number（按 main_net_inflow_1m 降序名次）
      "rank_lookback": 6                         // number | null（lookback_bars 前名次；数据不足 null）
    }
    // ... ≤ limit 行
  ],
  "source": "ifind_vendor"                       // 榜内指标口径（脚注用）
}
```

`rank_delta = rank_lookback − rank_now`（正 = 排名上升；null 时 UI 显示 —）。异动/排名两模式均为前端排序，端点不做 mode 参数。

### 5.3 `GET /l2/flows/{asset_id}`

**Path**：`asset_id: string`（如 `SH:600519`）。**Query**：`date?`（默认今日）。

```jsonc
{
  "asset_id": "SH:600519",
  "trade_date": "2026-12-14",
  "as_of": "2026-12-14T14:32:00+08:00",
  "available_at": "2026-12-14T14:32:06+08:00",
  "source": "ifind_vendor",                      // M/D1 族口径；前端 Zone C 脚注直显
  "price": [ { "ts": "2026-12-14T09:31:00+08:00", "close": 1523.4, "pct_chg": 0.0031 } ],  // 分时价格（prices 视图；pct_chg 昨收基准，可为负）
  "series": {
    "main_net_inflow_1m":        [ { "ts": "...", "value": 1850000000.0 } ],  // 累计口径（元）
    "main_net_ratio_1m":         [ { "ts": "...", "value": 0.18 } ],          // bar 口径，可为负
    "main_buy_amt_share_1m":     [ { "ts": "...", "value": 0.22 } ],          // D1，可选开关
    "active_buy_sell_ratio_1m":  [ { "ts": "...", "value": 1.31 } ],
    "flow_zscore_1m":            [ { "ts": "...", "value": 2.31 } ],
    "main_price_divergence_1m":  [ { "ts": "...", "value": 1 } ]              // 0/1 事件；warmup 期无行（对齐偏离声明 4）
  },
  "divergence_window_bars": 30                    // M4 窗口（预热提示插值用）
}
```

全部 series ≤240 点、`ts` 升序、同一交易日内；缺某个 series（如该股无 M4 行）= 键值为空数组，**不省略键**（前端三态判定按空数组走"原因文案"，不按 undefined 走"契约破裂"）。

### 5.4 契约红线（T3b 测试锚点）

1. 所有 `value` 为 number 原始值（元/比例/z），**格式化（亿/万/百分数/符号）全在前端**——端点不做展示层格式。
2. `as_of` vs `available_at` 语义分离：前者进 UI 文案，后者只用于 stale 判定与审计展示；两者都不缺省。
3. `market_status` 由后端 calendar 推导，前端不自己算交易日。
4. 空数据 = 空数组/空对象 + 完整外层（`trade_date/as_of/...` 永在），HTTP 200——空态原因判定靠字段组合而非状态码。

---

## 6. 轮询与更新节律

### 6.1 查询编排（react-query，零新依赖）

| Query key | 端点 | refetchInterval | 备注 |
|---|---|---|---|
| `['l2','overview', date]` | §5.1 | 60_000 | 常驻 |
| `['l2','ranking', watchlist, lookback]` | §5.2 | 60_000 | 常驻 |
| `['l2','flows', assetId, date]` | §5.3 | 60_000 | 仅选中个股时挂载；`placeholderData: keepPreviousData` |

先例对齐：AlertsPage 30s / TradingPage 5s 均为页面级 `refetchInterval`，本页 60s 与侦察 §4「react-query 60s refetch」裁决一致。**SSE/websocket 不做**（架构边界）。

### 6.2 节律视觉

- 页头右侧恒显：`[●] 数据截至 14:32`（`●` = live 点；刷新成功且 `as_of` 变化 → 时间戳 200ms opacity 脉冲一次）。
- `market_status='open'` 且 stale（§4.0 判定）→ live 点转 `warning` 色 + 横幅。
- 非交易日/收盘 → `[◼] 已收盘 · {trade_date} 收盘快照`。
- **禁止**：轮询触发的整页/整区 loading 态、图表重挂载（坐标系应保持挂载只更新数据 props）、数字滚动动画（odometer 类，违反终端密度立场且 CLS 风险）。

### 6.3 动效预算清单（全部 motion-safe，尊重 prefers-reduced-motion）

| 动效 | 时长 | 触发 |
|---|---|---|
| 时间戳 opacity 脉冲 | 200ms | 轮询数据落地 |
| 段控件/折叠 chevron 过渡 | 150-200ms | 用户操作 |
| 模式切换表格重排 | 无动画（瞬切） | 保持数据可读性优先 |
| 图表入场 | 无 | 终端立场：数据立即可读 |

---

## 7. 视觉规范：令牌映射（明暗双侧）

**零新增令牌**。下表为元素 → 令牌（Tailwind class）→ 双侧值对照（对比度实测，WCAG）：

| 元素 | Tailwind 映射 | Light 值（对比度 vs bg-primary） | Dark 值（vs bg-primary） |
|---|---|---|---|
| 页面/分区背景 | `bg-bg-primary` / `.card` | #ffffff | #111827 |
| 分区边框/分隔 | `border-border` | #e5e7eb | #374151 |
| 主文本 | `text-text-primary` | #111827 (16.1:1) | #f9fafb (17.9:1) |
| 次文本（标签/脚注） | `text-text-secondary` | #6b7280 (4.8:1 AA) | #d1d5db (12.0:1) |
| vendor 脚注 | `text-text-muted` | #9ca3af (2.5:1 — 仅装饰性小字，**不得承载必读信息**；vendor 说明同时进 tooltip 与 aria) | #6b7280 (3.7:1，同规) |
| 中性数据线（S 族 spark/D3/z 条中性段/轴线/网格） | `text-brand-500` / stroke `var(--brand-500)` | #4f63d2 (5.2:1) | #818cf8 (6.0:1) |
| 涨/资金流入（正净值、占比为正、ad_ratio>1、买卖比>1） | `text-price-up` / fill `var(--price-up)` | #dc2626 (**4.8:1 AA 正文过**) | #f87171 (6.4:1) |
| 跌/资金流出（负值、ad_ratio<1、买卖比<1） | `text-price-down` / fill `var(--price-down)` | #16a34a (**3.3:1 — 仅大号/加粗数字过 large-text 3:1；正文小字场景必须加符号前缀，见下**) | #4ade80 (10.2:1) |
| 告警态（D3/S4 阈值、stale 横幅、M4 badge） | `border-warning` / `bg-warning/10` + `text-text-primary` | #f59e0b 边框用（做文字仅 2.2:1 **禁**——横幅文字用 text-primary，warning 只做边框/图标/背景色调） | #fbbf24 (10.6:1，同规但保持同构) |
| 信息徽标（已收盘等） | `bg-bg-tertiary` + `text-text-secondary` | #f3f4f6 | #374151 |
| 选中行（资金榜） | `bg-bg-secondary` | #f9fafb | #1f2937 |

**CN 金融色规（不可反转，图表同规）**：
- 红涨绿跌：`--price-up` 红 = 上涨/正；`--price-down` 绿 = 下跌/负。图表配色与文本配色同源同规（M1 面积正红负绿、M2 柱正红负绿、价格线按日符号、z 条按符号）。
- **资金流入 = 红 / 流出 = 绿**（与涨跌同规同 token，不引入第二套资金色——语义同构：流入=买方主动=强=红）。
- **色盲双保险（强制）**：红/绿承载的每个数值必须同时带**符号前缀（+/−）**；方向性标记必须带**形状**（▲/▼，M4 标记、排名变动）；图表双系列必须**线型/标记区分**（D1 虚线 vs M2 柱）。色不是任何信息的唯一通道。

**light 侧 price-down 对比度限制的处置**（3.3:1 < 4.5:1，既有令牌不可改）：小号绿色数字（表格单元格 14px）一律 `font-semibold` + 显式 `−` 前缀 + 相邻中性上下文；大号数字（Zone A/C 头部 ≥20px bold）直接达标（large-text 3:1）。**设计债登记**（不在本卡、不动令牌）：后续可在 index.css 增加"文本级价格色阶"（如 `--price-down-text`），需走独立令牌变更卡 + 双主题同改。

---

## 8. 原语复用清单与扩展建议

### 8.1 直接复用（零改动）

| 原语 | 用途 | 备注 |
|---|---|---|
| `DataTable` | Zone B 资金榜 | `onRowClick`（选股）/`rowClassName`（选中行）/`enableExport`/排序全用上 |
| `DataState` | 三区加载/空/错误 | 空态原因文案经 `emptyText` 传入 |
| `SparkLine` | Zone A S 卡 + M5 迷你线 | `color` 显式传 `var(--brand-500)`（绕开默认硬编码 #4f63d2 的 dark 侧偏差，见 8.3-4） |
| `MetricCard` | Zone A S 卡（`warn` 用于 S4/D3 告警态左边条） | tone 扩展前，涨跌语义着色由页面包裹 span 实现（见 8.2-1 过渡方案） |
| `.card` / `badge` / `.btn-secondary` | 分区容器/徽标/次按钮 | — |

### 8.2 扩展建议（T3b 落地项，原语层小改，非新令牌）

1. **`MetricCard` 增 `tone?: 'up' | 'down' | 'neutral'`**：映射 `text-price-up` / `text-price-down` / `text-text-secondary`（金融语义）；`warn/good` 保留给系统语义（告警/成功），**文档注释明示不得混用**（"涨"不是"好"——CN 色规与系统状态色是两套语义）。落地前 L2 页的过渡方案：页面直接内联 `<span className="text-price-up tabular-nums">` 包值，扩展合入后替换。
2. **`DataState` 增 `isStale?: boolean` + `staleText?: string`**：stale 时在 children 上方渲染 `warning` 色调横幅（不清空数据），与 isLoading/error/isEmpty 正交。
3. **`StatusBadge` 增市场状态条目**：`open`（running 同款蓝）、`closed`/`pre_open`（duplicate 同款灰）、`lunch_break`（pending 同款黄）；键值即 §5.1 `market_status` 枚举。**既有债备注**：STATUS_CLASS 现为 light 调色（bg-*-100 系），dark 下偏亮——本卡不修（非 owned 边界），登记为设计债。
4. **`SparkLine` 默认色改 CSS var**：`color = 'var(--brand-500)'`（SVG stroke 接受 CSS 变量，文档 DOM 内生效）——修复 dark 侧默认色 #4f63d2 偏暗的问题（4.63:1 → 合规 5.95:1）。属一行修复，建议随 T3b 顺带（原语文件在 web-engineer 与本角色共享域，由 T3b 主责提交）。
5. **DataTable 键盘行激活**：确认 `onRowClick` 行有 `tabIndex`/Enter 等价（若无，T3b 补——Zone B 选股是键盘主路径）。

### 8.3 新组件提案（T3b 的 `web/src/components/l2/`，命名非约束）

| 组件 | 职责 |
|---|---|
| `FlowTriPanel` | Zone C 容器：syncId 编排、共享轴、M4 标记叠加、D1 开关 |
| `ZeroSplitAreaChart` | M1 零轴分割面积（正红负绿填充） |
| `DivergingBarChart` | M2 正负分叉柱 |
| `IntraDayPriceLine` | 分时价格 + 右轴 pct + M4 ▲ 标记 |
| `ZScoreCell` | DataTable 内联 z 条单元格（条 + 数值常显） |

实现栈沿用 Recharts（SparkLine/KlineChart 同栈，零新依赖）。

---

## 9. i18n 键草案（zh-CN / en-US 全量）

命名对齐既有风格：页面 `page.<snake_case>.*`（先例 `page.data_browser`、`page.backtests_list`），导航 `common.nav.*`，告警规则类型 `page.alerts.<rule_type>`。T3b 直接落 `web/src/i18n/locales/{zh-CN,en-US}.json`（parity 校验两边同 commit）。

| 键 | zh-CN | en-US |
|---|---|---|
| `common.nav.l2_monitor` | L2 监控 | L2 Monitor |
| `page.l2_monitor.title` | L2 主力资金监控 | L2 Main-Flow Monitor |
| `page.l2_monitor.subtitle` | 市场情绪 · 资金榜 · 个股三联（分钟级，60 秒刷新） | Market sentiment · flow ranking · stock tri-panel (minute-level, 60s refresh) |
| `page.l2_monitor.live.updated_at` | 数据截至 {time} | Data as of {time} |
| `page.l2_monitor.live.closed` | 已收盘 · {date} 收盘快照 | Market closed · {date} closing snapshot |
| `page.l2_monitor.live.stale_banner` | 数据截至 {time}，已超过 5 分钟未更新。引擎批次可能停更，可点击立即刷新或检查调度。 | Data as of {time}, no update for over 5 minutes. The indicator job may have stalled — refresh now or check the scheduler. |
| `page.l2_monitor.live.refresh_now` | 立即刷新 | Refresh now |
| `page.l2_monitor.watchlist.label` | 监视池 | Watchlist |
| `page.l2_monitor.zone.sentiment` | 情绪总览 | Sentiment Overview |
| `page.l2_monitor.zone.ranking` | 资金榜 | Flow Ranking |
| `page.l2_monitor.zone.stock` | 个股三联 | Stock Tri-Panel |
| `page.l2_monitor.s.ad_ratio` | 涨跌家数比 | Advance/Decline Ratio |
| `page.l2_monitor.s.limit_bust_rate` | 涨停开板率 | Limit-Up Bust Rate |
| `page.l2_monitor.s.amt_hhi` | 成交额集中度 | Turnover Concentration (HHI) |
| `page.l2_monitor.s.vol_percentile` | 量能分位 | Volume Percentile |
| `page.l2_monitor.s.vol_percentile_threshold` | 告警阈值 P80 | Alert threshold P80 |
| `page.l2_monitor.s.composite` | 情绪-资金温度计 | Sentiment-Flow Composite |
| `page.l2_monitor.s.composite_alert` | 情绪-资金温度计偏离（\|z\|≥2） | Composite deviation (\|z\|≥2) |
| `page.l2_monitor.ranking.mode.ranking` | 净流入排名 | Net Inflow Ranking |
| `page.l2_monitor.ranking.mode.momentum` | 异动榜 | Momentum Board |
| `page.l2_monitor.ranking.col.rank_delta` | 排名变动 | Rank Δ |
| `page.l2_monitor.ranking.col.asset` | 代码 | Code |
| `page.l2_monitor.ranking.col.zscore` | 资金强度 z | Flow z-Score |
| `page.l2_monitor.ranking.col.net_inflow` | 主力净流入 | Main Net Inflow |
| `page.l2_monitor.ranking.col.net_ratio` | 大单净额占比 | Large-Order Net Ratio |
| `page.l2_monitor.ranking.col.divergence` | 背离 | Divergence |
| `page.l2_monitor.ranking.empty_no_members` | 监视池为空。去数据集页添加成员后，资金榜才会出现数据。 | Watchlist is empty. Add members on the Datasets page to populate the ranking. |
| `page.l2_monitor.ranking.empty_no_data` | 监视池成员今日无资金流数据（回灌未覆盖或非交易日）。 | No fund-flow data today for watchlist members (backfill not covered, or non-trading day). |
| `page.l2_monitor.ranking.go_datasets` | 去数据集页添加 | Manage in Datasets |
| `page.l2_monitor.sentiment.empty_no_trade` | 今日无分钟数据：非交易日。 | No minute data today: market closed. |
| `page.l2_monitor.sentiment.empty_no_batch` | 今日无分钟数据：盘后指标批次（l2_indicator_refresh）尚未运行。 | No minute data today: the indicator job (l2_indicator_refresh) has not run yet. |
| `page.l2_monitor.stock.select_prompt` | 未选择个股。点击左侧资金榜行，或搜索资产代码。 | No stock selected. Click a ranking row or search an asset code. |
| `page.l2_monitor.stock.search_placeholder` | 搜索监视池资产代码… | Search watchlist asset code… |
| `page.l2_monitor.stock.empty_no_data` | 该股今日无 L2 序列（回灌未覆盖或非交易日）。 | No L2 series today for this stock (backfill not covered, or non-trading day). |
| `page.l2_monitor.stock.stat.active_ratio` | 主动买卖比（内外盘） | Active Buy/Sell Ratio |
| `page.l2_monitor.stock.toggle_d1` | 主力买入额占比 | Main Buy Amount Share |
| `page.l2_monitor.stock.warmup_note` | 背离检测预热中（前 {window} 分钟不产出信号） | Divergence detection warming up (no signal in the first {window} minutes) |
| `page.l2_monitor.divergence_badge` | 背离 | Divergence |
| `page.l2_monitor.vendor_note` | 主力资金口径：同花顺（iFinD） | Main-flow definition: THS (iFinD) vendor |
| `page.alerts.l2_divergence` | L2 主力-价格背离 | L2 Flow-Price Divergence |
| `page.alerts.l2_divergence_message` | {asset} 主力资金与价格背离（{window} 分钟窗口） | {asset}: main-flow vs price divergence ({window}-min window) |
| `component.charts.l2.tooltip_net_inflow` | 主力净流入 | Main net inflow |
| `component.charts.l2.tooltip_net_ratio` | 大单净额占比 | Large-order net ratio |
| `component.charts.l2.tooltip_pct` | 涨跌幅 | Change % |

---

## 10. 可访问性清单（G 门禁对应）

- [ ] 对比度：§7 表全双侧实测；light 绿限制场景有符号前缀双保险；warning 不做 light 小字色。
- [ ] 键盘：Zone B 行 Tab + Enter 选股（8.2-5）；段控件/折叠/D1 开关原生 button；focus ring 不移除（`.btn-secondary` 等既有 focus 态保持）。
- [ ] 色盲：红绿信息全部有符号/形状/线型第二通道（§7 双保险，强制评审项）。
- [ ] 屏幕阅读器：每图 `aria-label` 概要（如「贵州茅台主力净流入分时，当前净流入 1.9 亿，日内由负转正于 10:22」——T3b 按 series 端点生成首尾/极值摘要）；Zone B 本身是表格（天然可达）；D3 告警态卡片 aria-label 带状态。
- [ ] 数字：全数值 `tabular-nums`；`Intl.NumberFormat` locale 紧凑格式（zh: 亿/万，en: B/M），不复用硬编码后缀。
- [ ] 动效：§6.3 清单全 `motion-safe:` 前缀；`prefers-reduced-motion` 下脉冲/过渡全部退化为瞬切。
- [ ] 空态可达：空态文案是文本节点（非仅图形），行动链接是真链接。

---

## 11. 给 L2-T3b 实现卡的风险提示（设计师视角）

1. **契约字段与 l2_indicators 输出语义的对接是最陡坡**：`main_net_inflow_1m` 是**累计**口径、`main_net_ratio_1m` 是 **bar 级**口径（l2_indicators.py 注册表原文）——M1 图直接画 value 即累计线，但 M2 若误当累计画会得出错误结论；建议端点单测里各放一条断言注释锁语义。`rank_lookback` 与 `divergence_window_bars` 是端点侧新计算（gold 表无现成列，需在查询层做 lookback 名次对齐）——工作量在 SQL 不在 UI。
2. **stale 判定时钟**：前端用 `available_at`（批次完成时刻）而非 `as_of` 判 stale，且要处理本机时钟偏移（>5min 判定建议留 1min 余量或直接信任服务端给的 `is_stale`——推荐端点直接给 boolean，T3b 可与后端协商把判定下沉，UI 只渲染）。**若端点不给，前端必须用市场日历判断"现在是否盘中"再判 stale，否则收盘后永远假警报**。
3. **240 点 × 5 序列 × 60s 的 DOM 成本**：Recharts SVG 三幅同步图 + sparkline 5 条，每分钟全量换数据。性能红线：换数据不得触发图表重挂载（key 稳定）；若实测主线程 >16ms/帧，降级方案是 sparkline 改 canvas 或 series 降采样到 120 点（视觉可辨性足够，sparkline 本来就是趋势不是读数）。
4. **`price` 序列来源**：§5.3 的 `price[].pct_chg` 需要 prices 视图昨收对齐——侦察确认昨收在湖内已有，但端点要显式做 miss 前收的股（S1 恒等式里的 skip 桶同类问题）——建议空数组 + 前端走"无数据"文案，不造 0。
5. **AlertsPage 深链路由**：`deep_link` 用 hash router 还是 browser router 取决于部署形态（本仓 `createBrowserRouter`）——告警侧生成 `/l2-monitor?asset=...` 即可，但 AlertsPage 现有通知体若无 deep_link 字段则要扩通知 schema，跨 AlertsPage owner 边界，T3b 开工前与 Lead 确认归属。
6. **本卡裁决项**（T3b 不必再决策，但要知道出处）：三联=价格/M1/M2、M5 进头部统计条（§3 分歧裁决）；60s=periodic-refresh 非流式（§0 skill 记录）；S2 不设阈值告警（§2.4）；异动/排名双模式纯前端排序（§4.2）。

---

## 12. 验收对照（任务卡勾选的证据索引）

| 任务卡验收项 | 本文档落点 |
|---|---|
| skill 使用记录完整（两个都实际 invoke 并影响决策） | §0 |
| 信息架构三区 + 优先级 + 折叠规则明确 | §2.1-2.2 |
| 每面板图表选型 + 数据契约草案 | §4 + §5 |
| 令牌映射表双侧（light/dark）+ 原语复用清单 | §7 + §8 |
| i18n 键草案 | §9 |
| 空态/加载/延迟三态规范 | §4.0 + 各面板空态差异 |
