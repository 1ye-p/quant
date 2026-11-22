# S0-T4 任务卡：自定义股票池闭环

> 建立：2026-11-11 · Team Lead 出卡（依据 `docs/research/2026-11-10-config-surface-audit.md` 风险#2/#10）
> 执行者：platform-engineer（主）+ web 部分 · worktree 隔离 · 前置：S0-T3 已合并
> 门禁重点：G3 生产装配冒烟 · G4 配置面接线证据 · G5 异常显式化

## 背景（一句话）

「自定义股票池」功能整体断裂：① RunModal 手输的 customAssets 被静默丢弃（`universeId === 'custom' ? 'all' : universeId`，BacktestRunModal.tsx:704）静默跑全市场；② POST /datasets/universes 存入 `meta_custom_universes` 后无任何读取（GET 只返回 hardcoded 预设、引擎 resolve 只认 UNIVERSE_PRESETS、回测层对 custom_* 直接 400）——能存不能用。

## 已定方案（无需再决策）

**双路径闭环**：

1. **临时池（主路径，用户研究高频场景）**：`BacktestCreateBody` 新增 `custom_asset_ids: list[str] | None = None`——提交回测时直接携带资产列表，**不持久化**（避免每次临时输入污染股票池列表）。解析优先级：`custom_asset_ids` > `universe_id` > 默认；两 者 同 传 → 422。引擎侧 `backtest_vector/universe.py` 增加显式资产列表解析分支（跳过预设过滤，仍走指数剔除等既有清洗）
2. **保存池（孤岛激活）**：`resolve` 支持 `custom_*` 前缀 → 从 `meta_custom_universes` 查表（catalog 访问方式自适应：universe.py 现有签名如无法拿到 catalog，允许在 run.py 装配处预解析后传入——**不得**在 universe.py 里新开全局连接）；`GET /datasets/universes` 返回值并入 custom 条目（id/name/asset 数）
3. **前端**：BacktestRunModal 的 customAssets 输入 → 提交时放行为 `custom_asset_ids`（删掉 `? 'all'` 静默替换）；空列表时按钮禁用 + 提示（G5：不许静默回退全市场）

## owned_files

```
python/cquant/api_server/routes/backtests.py
python/cquant/api_server/routes/datasets.py
python/cquant/backtest_vector/universe.py
python/cquant/backtest_vector/run.py            # 仅 universe 装配点（如需预解析）
web/src/components/strategies/BacktestRunModal.tsx
web/src/lib/types/backtest.ts                   # 类型补充（如有）
python/tests/unit/test_custom_universe.py       # 新增
```

## 任务项

1. 后端双路径（上述方案 1/2）
2. 前端放行（方案 3），i18n 双语键同步
3. 测试（test_custom_universe.py）：
   - a) `custom_asset_ids=[3 只]` 提交 → 真实装配路径跑通 → **断言信号/持仓只含这 3 只**（G3 防静默放大）
   - b) custom_asset_ids 与 universe_id 同传 → 422；空列表 → 422
   - c) 保存池：POST /datasets/universes 存一个 → GET 列表含它 → universe_id=custom_* 回测解析到同列表
   - d) 指数剔除仍生效（880xxx 不进池，B2 遗产不回退）

## 验收标准（可机械判定）

- [ ] RunModal 输入自选股 → 提交 → 回测只跑这些股（冒烟断言）
- [ ] `grep -n "universeId === 'custom' ? 'all'" web/` 零命中
- [ ] GET /datasets/universes 返回 custom 条目；custom_* universe_id 不再 400
- [ ] 相关测试全绿 + ruff/py_compile
- [ ] G4 证据链（UI 输入 → Body 字段 → 解析 → 引擎资产集合）写入变更报告

## 约束

- 不动 UNIVERSE_PRESETS 既有语义；meta_custom_universes 表结构不动
- 数据隔离纪律照旧（TEAM_DESIGN §3.7/3.8）
