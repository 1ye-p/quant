# CI 修复：rust job maturin build 预存失败（main CI 连红的另一半）

> 创建：2026-12-12 · 派发：backtest-engineer（worktree 隔离）
> 依据：Q1 批定性——main CI 连红 ≥4 次（run 279-282）：python job 败于 ruff（**已由 Q1 修复**），**rust job 败于 maturin build（本卡）**
> 类型：CI/构建修复（小卡）

## 任务项

### 1. 根因诊断（先诊断后动手）

- gh CLI 当前不可用：以**本地复现**为主——在 cQuanty 环境跑 CI 同款命令（读 `.github/workflows/ci.yml` rust job 段：maturin build 的准确调用、toolchain 版本、feature flags）
- 本地绿而 CI 红的候选根因：runner 侧 toolchain/依赖锁定/缓存artifact 路径/内存限制——对照 workflow 静态分析
- 结论必须附根因论证（不许「改了就好了」式修复）

### 2. 修复

- 优先 workflow 侧最小改动（钉 toolchain / 修正命令 / 缓存键）
- 若需改 rust/ 子模块代码：**走子模块 dev 分支 + push origin**（子模块纪律：main 直接改禁止；worktree 清理前确认指针有效）
- 若需改 pyo3/maturin 版本矩阵：本地 cargo test + parity 相关测试全绿佐证

### 3. 验证

- 本地完整复现 CI rust job 步骤序列（build + cargo test --all-targets）全绿
- workflow 改动后语法自检（actionlint 或 YAML 解析）

## owned_files

```
.github/workflows/ci.yml        # workflow 修复（如需）
rust/ 子模块（如需，dev 分支）   # 代码侧修复
docs/plans/本卡验收勾选
```

## 验收

- [x] 根因论证清楚（本地复现证据 + workflow 对照分析）——`--manifest-path rust/Cargo.toml` 指向 virtual workspace manifest；显式 `--manifest-path` 不走 `rust/pyproject.toml` 的 `[tool.maturin] manifest-path` 重定向，maturin 直接按包 manifest 解析报 `missing field \`package\``。本地复现：fresh venv + maturin 1.12.6 与 1.16.0 **双版本同样失败**（排除版本回归）；cwd 发现方式（开发命令 `cd rust && maturin develop`）双版本均绿（证明重定向机制仅在 cwd 发现下生效）。该步骤 2026-12-06 `f81928f` 引入，与子模块 bump `29acbb5` 同日——**从诞生即红**，非后来退化
- [x] 本地 CI 同款步骤序列全绿——fresh venv(3.12) + `pip install maturin==1.12.6` + `maturin develop --manifest-path rust/crates/cquant-py/Cargo.toml --release` 构建安装成功 + `cquant_py` import 冒烟（`fill_simulate` 存在）+ `cargo test --workspace --all-targets --all-features` 28 passed / 0 failed；fmt/clippy 软门禁差异与 workflow NOTE 留痕一致（不变）
- [x] 子模块变更（如有）已 push origin——**零改动**（HEAD `7a9686e` = origin/main，工作区干净），无需 push
- [x] 不引入新的 toolchain 漂移（版本显式钉死，与 Q1 钉版哲学一致）——maturin 钉 `==1.12.6`（= cQuanty 开发环境版本，1.16.0 亦验证绿仅作证据）；pyo3 0.22.6 / rust 子模块零触碰

## 约束

TEAM_DESIGN G1-G6；开工先 merge main；rust 子模块零改动时严禁顺手重构；CI 真跑结果以 push 后的 GitHub Actions 为准（本卡只保证本地等价证据 + 根因论证，Lead 合并后观察首个 CI run）。
