# F1：CrossSectionScorer 放宽 `Catalog | None` + vectorbt 死 override 清理

> 创建：2026-12-23 · 派发：factor-engineer（worktree 隔离）
> 依据：Q2-3 跟进项（strategy_dsl/executor.py:81 的 DSL 测试真实路径用 `catalog=None` 纯截面数学）+ Q2-3 发现的 `vectorbt.*` 死 override（import 已不存在）
> 类型：小额归因修正卡

## 任务项

1. `factorlab/cross_section_scorer.py`：`__init__` 注解放宽 `Catalog | None`——语义正当（None=纯截面不触库），docstring 写明两态契约；随后删除 `strategy_dsl/executor.py` 的 `type: ignore[arg-type]`（归因修正收口，Q2-1/Q2-2 同款先例）
2. `pyproject.toml`：删 `vectorbt.*` mypy override 死条目（Q2-3 证实 import 已不存在）；顺查是否还有类似死 override
3. 验证：触碰域测试 + 双门禁 + 全量 0 红 + CI 红线

## 验收

- [ ] 放宽 + ignore 删除 + 死 override 清理
- [ ] DSL executor 纯截面路径测试（None 态）显式化——若已有则确认覆盖
- [ ] 全量 + 双门禁 + CI 持绿

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`51d3f49`）；小卡快打勿扩域；ps 错峰；禁碰生产 catalog。
