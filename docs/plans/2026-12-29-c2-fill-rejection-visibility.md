# C2：fill 拒单可见性（引擎 AShareFillSimulator 补 catalog 接线）

> 创建：2026-12-29 · 派发：backtest-engineer（worktree 隔离；W1H 之后排）
> 依据：ML-1 真数据根因发现——universe 不对齐时模型 top20 里 155/157 不可交易，fill 层全拒且**拒因不可见**（引擎构造 `AShareFillSimulator` 不传 catalog → `meta_alert_history` 无记录 → 零成交 completed 无痕）
> 类型：G5 修复（诚实性违例）

## 问题

撮合层拒单（不可交易标的/涨跌停/停牌）只体现在结果为零成交，不留任何拒单痕迹——「零信号显式化」（S1-T5）在**fill 层的对偶缺口**。研究者在 ML/因子场景里会把「全拒」误读为「策略无效」。

## 任务项

1. 引擎装配处把 catalog 传入 `AShareFillSimulator`（拒单写 `meta_alert_history` 的既有通道接通——先查该通道既有语义，勿造新表）
2. 拒单聚合留痕口径：同 run 同资产同因去重（防 62 日×20 资产×每日拒单刷屏）；run tags 汇总计数（如 `fill_rejections: {untradable: N}`）
3. G5 断言测试：构造含不可交易标的的 run → completed 但拒单记录存在 + tags 有汇总（修前无痕红、修后绿）
4. 前端不本卡范围（拒单信息展示归后续 UX 批）

## 验收

- [ ] 拒单留痕 + 去重 + tags 汇总 + G5 测试（先红后绿）
- [ ] 冻结区纪律：只动物理构造/留痕通道，撮合语义零改动
- [ ] 全量 + 双门禁 + CI 红线

## 约束

TEAM_DESIGN G1-G6；开工先 merge main；ps 错峰；禁碰生产 catalog。
