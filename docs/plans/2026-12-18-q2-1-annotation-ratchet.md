# Q2-1：注解债务 ratchet 首批（api_server 86 + qlib_bridge 43）

> 创建：2026-12-18 · 派发：platform-engineer（worktree 隔离；Lead 裁决主责含 qlib_bridge 跨域）
> 依据：Q1 移交⑥——214 函数注解债务 + ANN 整组豁免基线化；本批收前两大户，**ratchet 机制立起来**
> 类型：质量批（四层模型「偿还」层续卡）

## 背景

Q1 把 `disallow_untyped_defs=false` 与 ruff ANN 组豁免作为**显式基线**（732→0 的代价）。债务分布：api_server 86 / qlib_bridge 43 / backtest_vector 35 / 其余 50。**backtest_vector 是 R0 冻结区本批不碰**（注解在 def 时求值，import 期求值风险在冻结区不值得冒）。

## 任务项

### 1. Ratchet 机制（本卡核心交付）

- ruff：ANN 组豁免改为**分目录**——api_server/qlib_bridge 目录移出豁免（其余目录维持），即「只收紧永不放宽」的棘轮
- mypy：`disallow_untyped_defs` 以 per-module override 对 api_server/qlib_bridge 生效（其余 false 不变）
- 机制入 pyproject 注释：**ratchet 纪律——下批只许把更多目录移进执法区**

### 2. 注解补齐（86+43 函数）

- 逐函数补签名注解；行为零变化（纯注解）
- **import 期求值安全**：注解表达式在 def 时求值——确保引用的类型名均可解析（TYPE_CHECKING 导入的须有 `from __future__ import annotations` 保护，逐文件核查）
- 顺手修 ANN 组连带（ANN001/ANN002/ANN003/ANN401 等）至该两目录 ruff 绿

### 3. 验证

- ruff/mypy（钉版）全绿——新执法区不红
- 全量 0 红（import 期求值安全的行为级证明）
- CI 红线（连续四次全绿态保持）

## owned_files

```
python/cquant/api_server/**            # 注解补齐
python/cquant/qlib_bridge/**           # 注解补齐
pyproject.toml                         # ratchet 配置
docs/plans/本卡验收勾选
```

## 验收

- [x] ratchet 配置落地（两目录进执法区 + 注释纪律）——pyproject ruff ANN 全局 select + 豁免清单（`**` glob）/ mypy per-module override；双侧「只紧不松」纪律注释
- [x] 129 函数注解补齐（或报告说明不可注解的例外+理由）——mypy no-untyped-def 134→0（api_server 91 + qlib_bridge 43；91 vs 卡面 86 的 +5 为 Q1 清点后新增欠账，棘轮拦截增量债务的实证）；ruff ANN 176→0；15 处诚实 `Any`+noqa 带理由
- [x] ruff/mypy 全绿 + 全量 0 红 + CI 持绿——ruff All checks passed / mypy 392 文件 0 issues / 全量 unit 0 failed；36 模块新鲜解释器 import 全过（import 期求值安全行为级证明）
- [x] CHANGE.md 条目（含剩余债务清单更新：backtest_vector 35 + 其余 50 → Q2-2 候选）——含棘轮翻出的 /factors/correlation 真 bug 修复记录 + Q2-2 排序建议

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`f5352cb`）；**冻结区（backtest_vector/backtest_event）零触碰**；ps 错峰；禁碰生产 catalog；CI 红线。
