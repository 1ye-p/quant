# Q1 质量批：ruff/mypy 钉版本 + 漂移清零（G1 门禁可信度修复）

> 创建：2026-12-10 · 派发：platform-engineer（worktree 隔离）
> 依据：S2-T3 移交项② + B1/S2-T3 多批次自证「残留为 main 同款漂移」
> 类型：质量批（四层模型中的「偿还」层）

## 背景与证据

- S2-T3 worker 实测：**uvx ruff latest 对 main 报 1708 项**、**mypy 1.14 对 main 报 686 项**
- CI（`.github/workflows/ci.yml:37,44`）跑 `ruff check python/cquant` + `mypy python/cquant`，工具来自 environment.yml——**无版本约束**，且 action `cache-environment: true`：CI 绿可能只是缓存里的旧 ruff/mypy 在跑
- 本地 cQuanty 环境未装 ruff（S2-T3 worker 用 uvx 临时跑）——本地/CI/worker 三方工具版本不一致
- 后果：G1 门禁（ruff+mypy 全绿）失去可信度；lint 曾真发现过问题（B1 的 api_server 4 处坏签名），漂移会把真问题淹没在噪音里

## 任务项

### 1. 摸底（先做，产出进报告）

- environment.yml / pyproject.toml 中 ruff/mypy 当前声明方式；CI 缓存环境的实际版本（可从 CI 日志或 lock 推断）
- 1708 项 ruff 按 rule 分桶统计（top 10 rule 占比）；686 项 mypy 按 error-code 分桶
- 分桶后判定：哪些 rule/code 是**新版本新增规则**（噪音候选）、哪些是**真问题**（B1 类坏签名、未定义名、明显 bug）

### 2. 钉版本

- environment.yml 显式钉 `ruff==X.Y.Z` + `mypy==A.B.C`（选当前最新稳定版，报告里说明选型理由；钉死比上界更可复现）
- 本地 cQuanty 环境安装同版本（worker 自测用）；如 pyproject dev 依赖组存在，同步
- 目标：本地 / CI / 任何 worker 三方同版本

### 3. 漂移处置（分类，不是全修）

- **真问题**：修（优先级：正确性 > 命名 > 风格）
- **新规则噪音**：在 pyproject `[tool.ruff.lint]`（或 ruff.toml）精确 per-rule ignore + 每条注释理由；禁止无脑 `ignore = ["ALL"]` 或大范围豁免
- **存量风格问题**：数量大且无正确性价值的，可 per-file-ignores 或基线化，报告列清单
- mypy：机械修复为主（补注解、`# type: ignore[code]` 带码）；**语义可疑的不修**，列「移交 Lead 裁决」清单

### 4. 红线（冻结语义区保护）

- `python/cquant/backtest_vector/`、`backtest_event/`、`rust/` 相关绑定层：**只允许注释级/零行为改动**——这些区域在 R0 位级冻结 + 51 闸门 + parity 保护下，任何表达式重排都可能破坏等价
- 修完必须跑：全量 `pytest python/tests/unit -q --no-cov`（B1 后基线 0 红）+ parity/闸门子集；有条件再跑 `python/tests/parity/`
- `test_dead_config_honesty`（7 例）+ `test_backtest_artifacts_smoke`（2 例）的 401 预存失败（S2-T3 移交项①）：本卡顺带定性（auth 环境问题还是真回归），能修则修，不能修列明复现条件

## owned_files

```
environment.yml                     # 钉版本
pyproject.toml                      # [tool.ruff]/[tool.mypy] 配置 + dev 依赖
python/cquant/**                    # 仅机械修复（冻结区零行为改动）
.github/workflows/ci.yml            # 仅在需要显式版本时
docs/plans/本卡验收勾选
```

## 验收

- [x] 钉版本后三方一致（本地装好同版本，CI 声明同版本）— ruff==0.17.6 / mypy==2.4.1（environment.yml 钉死 + pyproject dev 组同步 + cQuanty 本地已装；environment.yml 变更使 CI micromamba cache-environment 缓存失效，CI 将按钉版重建）
- [x] `ruff check python/cquant` exit 0（或仅存带理由的显式豁免）— All checks passed（1706→0；config 级 9 条带理由 ignore + 冻结区 per-file-ignores + 9 处带理由 noqa）
- [x] `mypy python/cquant` exit 0（或显式基线 + 移交清单）— Success: no issues found in 387 source files（732→0；disallow_untyped_defs 显式基线化 + 无 stubs 三方 per-module overrides + 199 处带码 type: ignore + 移交清单见变更报告）
- [x] 全量单测 0 红（含 401 两文件的定性结论）— 401 根因：worktree 嵌套主仓目录，app.py load_dotenv() 向上扫到主仓 .env 的 CQUANT_API_KEY；已在 python/tests/conftest.py 会话级置空隔离（test_auth_strict 的 monkeypatch 不受影响）
- [x] 处置报告：分桶统计 + 修/豁免/移交三类清单 + 理由（见变更报告）
- [x] CI 保持绿（如本地无法验证 CI，报告注明）— 定性修正：main CI 在本批之前已连红 ≥4 次（run 279-282，python job 败于 Ruff lint 步骤；rust job 另有 maturin build 预存失败，不在本卡范围）；本地 ruff/mypy 全绿后 python job 可恢复，rust job 需另行处理

## 约束

TEAM_DESIGN G1-G6；开工先 merge main；禁碰生产 catalog；冻结区零行为改动红线；ruff 修复禁止 `# noqa` 撒网（每处 noqa 必须带 rule code 且理由可查）。
