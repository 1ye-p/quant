# Q2-2：注解 ratchet 第二批（datahub 44 + factorlab 18）

> 创建：2026-12-23 · 派发：data-engineer（worktree 隔离；Lead 裁决主责含 factorlab 跨域）
> 依据：Q2-1 剩余债务清单排序——datahub 44（首选）/ factorlab 18（次选，随批修 CrossSectionScorer 注解失真）
> 类型：质量批（棘轮第二齿）

## 任务项

### 1. 棘轮推进（Q2-1 机制直接套用）

- pyproject：datahub 与 factorlab 移出 ruff per-file-ignores 豁免 + mypy per-module override 增 `cquant.datahub.*` / `cquant.factorlab.*` 的 `disallow_untyped_defs=true`
- 豁免清单只删不增（棘轮纪律）；完成后剩余豁免：scheduler/riskguard/ml_lab/ai_advisor/newsflow/knowledge_base/cli/两冻结区/tests

### 2. 注解补齐（~62 函数）

- datahub 44 + factorlab 18（Q2-1 `--isolated` 原始计数；以实际复核为准，报告给精确数）
- **factorlab 随批修正**：Q2-1 遗留的 `scoring→CrossSectionScorer` type: ignore 失真（factorlab 侧注解改对后删除 scoring 侧 ignore——归因修正非遮蔽）
- import 期求值安全红线同 Q2-1（`from __future__ import annotations` 核查 + 新鲜解释器导入面验证）
- 湖/连接器文件注意：L2-T1/T2 的既有注解风格延续，勿重构

### 3. 验证

- ruff/mypy（钉版）全绿（新执法区不红）+ 全量 0 红 + CI 红线
- 棘轮翻出的任何真 bug：修+钉+报告（Q2-1 翻出 correlation bug 的先例）

## owned_files

```
python/cquant/datahub/**
python/cquant/factorlab/**
python/cquant/api_server/routes/scoring.py  # 仅删 CrossSectionScorer 失真 ignore
pyproject.toml
docs/plans/本卡验收勾选
```

## 验收

- [x] 棘轮两目录推进（配置 diff）+ 剩余豁免清单收窄——ruff per-file-ignores 删 `datahub/**`+`factorlab/**` 两行（只删未增）；mypy 执法区 module 列表增 `cquant.datahub.*`+`cquant.factorlab.*`（只增未删）；债务余额注释更新（Q2-3 首选 scheduler 35）
- [x] 注解补齐统计 + CrossSectionScorer 归因修正——ruff ANN 62→0（datahub 44 项/14 文件 + factorlab 18 项/6 文件，与卡面 44+18 精确一致）；mypy 口径 45 个 def 补齐（datahub 37 + factorlab 8）；CrossSectionScorer.__init__ `DuckDBPyConnection`→`Catalog` 修正后：内部 16 处失真 ignore 全删、scoring.py 侧 ignore 删（归因修正收口）；诚实 `Any`+noqa 13 处（adapters 动态边界 5 + executor 透传 4 + realtime pandas 值 3 + `_get_conn` 1）
- [x] import 求值安全证据 + 全量 + 双门禁绿 + CI 持绿——20 触碰文件逐一确认 `from __future__ import annotations` 在位（grep -L 零 MISSING）；新鲜解释器（-I + worktree sys.path 显式钉入）21 模块导入 21/21 OK；ruff `python/cquant` All checks passed / mypy `python/cquant/datahub factorlab` 82 文件 0 issues + 全量 0 issues / 全量 unit 0 红（数字见 CHANGE.md）
- [x] CHANGE.md 条目（剩余债务更新：scheduler 35 为 Q2-3 首选）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`24560f2` 含 A2——**注意 app.py/deps.py 刚收敛，datahub 测试若依赖模块级 env 副作用须走 bootstrap**）；冻结区零触碰；ps 错峰；禁碰生产 catalog。
