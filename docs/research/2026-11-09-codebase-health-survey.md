# 代码库健康盘点报告（2026-11-09）

> 盘点代理：Team Leader（inline 执行，原派 Explore 子代理因 API 账户 429 全灭）
> 盘点方式：只读走查（git log / 模块统计 / 关键文档比对 / WF 代码路径追踪）
> 目的：为「续用现有工程 vs 重建」评估与稳定性收口优先级提供证据
> 证据基线：commit `d5f70d5`（main）

---

## 一、规模与结构

| 维度 | 数据 |
|------|------|
| Python 模块 | 26 个，~78k 行 |
| 最大模块 | api_server（39 文件 / 15,134 行）、backtest_vector（27 / 8,989）、datahub（38 / 7,436）、factorlab（33 / 6,713） |
| 测试 | 235 个文件（unit 219 / integration 14 / parity 2） |
| TODO/FIXME | 全库仅 4 处（卫生良好） |
| 子模块 | rust（自有仓库，SSH）、lib/qlib（Microsoft）、lib/vibe-trading（HKUDS） |
| 文档体系 | 异常完备：PRD ×14、平台评审 ×2、摩擦日志 ×4、KNOWN_ISSUES、OPEN_SOURCE_READINESS、user-guide、upstream 草案 |

## 二、已知问题闭环追踪（friction log 09-19 → 交付评审 09-22 → wiring/regression 批次 10-04~07）

| 问题 | 级别 | 现状 | 证据 |
|------|------|------|------|
| 1-1/3-1 WAL 反复损坏 | 🔴 | ✅ 已修（P0 三件套：优雅关闭/周期 checkpoint/自愈隔离）；同盘备份风险已声明 | catalog.py:542-553, :224-269；KNOWN_ISSUES #1 |
| 3-2 因子选择断链（509 幻觉因子） | 🔴 | ✅ 已修（/available = 内置∪物化∪自定义 + 降级标注） | 交付评审 Phase 2 C3 |
| 3-3 多因子权重不进引擎 | 🔴 | ✅ 已修（factor_weights 全链路 + legacy 回退） | backtests.py:250,266-295；run.py:1154-1168 |
| 3-5 fills 空表 | 🔴 | ✅ 已修 | 交付评审 Phase 3.5 C5 |
| 3-6 TCA/stress 500 | 🔴 | ✅ 已修（三个独立根因） | 交付评审 Phase 3.5 |
| 3-7 过拟合分析静默失败 | 🔴 | ✅ 已修（签名修复 + 失败透出） | bt_analyzer/run.py load_result |
| 3-9 export 双 500 | 🔴 | ✅ 已修（html 修复，pdf 501 明确降级） | 交付评审 Phase 3.5 |
| B1 regime 层产品死代码 | 🔴 | ✅ 已修（10-05 wiring 批次装配） | run.py:483,540 `_regime_sm_for_strategy` |
| B2 universe 锚定 + 指数过滤 | 🔴 | ✅ 已修（锚定 MAX(trade_date)） | universe.py:12-15 |
| B3 空信号日 regime 卖单丢弃 | 🟡 | ✅ 已修（same-day entry） | engine.py:707-714 |

**闭环率 10/10（在案问题全部修复且多数有测试）**——项目有「发现→修复→验证→记录」的良好节奏。

## 三、新发现：walk-forward 滑窗空结果 bug 完整根因链（未修，即用户报告的问题）

**症状**：短日期区间提交 WF 模式回测 → job「completed」→ walk-forward tab 空（零 fold、无指标）。

**根因链（按因果顺序）**：

1. **R1 主根因 — 切分失败被吞成「成功」**：`WalkForwardRefit.run()` 捕获 `_split_dates` 的 ValueError 后返回**零 fold、空指标、结构合法**的结果（walk_forward_refit.py:384-398）→ 上游 `_persist_walk_forward_result` **无条件写 `status='completed'`**（run.py:826-836，n_folds 可为 0）→ UI 空结果。全程无任何错误透出给用户。
2. **R2 — 触发条件极易命中**：`_split_dates` 按**自然日**算 fold（walk_forward_refit.py:154-168），`min_fold_days=20` + `train_ratio=0.7` 硬编码 + 默认 `n_splits=3` → **区间 < ~200 自然日（约 10 个月）必触发 R1**。季频/半年频回测全中招；自然日 vs 交易日语义混淆还使实际所需区间被高估 ~1.5×。
3. **R3 — 配置面死字段**：`WalkForwardConfig` 的 `window_type`（默认还是 `"expanding"`）、`step_days`、`purge_window` **从未传入 WalkForwardRefit**（run.py:581-588 只传 n_splits/gap_days）；`train_ratio=0.7` 硬编码。用户在 UI 调的窗口类型是死配置——与 3-3/B1 同类的静默语义错误。
4. **R4 — 单测测的是死代码**：`_generate_splits_static`（含正确的 expanding/sliding/gap 语义，run.py:688-751）**只被 test_walk_forward_backtest.py 调用**，生产路径走 `WalkForwardRefit._split_dates`。测试全绿 ≠ 生产正确。
5. **R5 — fold 级失败同样静默**：run.py:594-597 失败 fold 仅 warning 后跳过；全部 fold 失败 → 同样落库为 completed 空结果。
6. **R6（效率非正确性）**：每个成功 fold 的 OOS 区间**跑两遍**（refit 内一遍算指标 + `_run_single` 一遍为持久化，run.py:599-607）。

**修复方向（供后续任务拆解）**：切分失败/fold 全灭 → job 置 failed 并带明确原因；`min_fold_days` 语义改交易日并在提交前做可切分校验（400 快速失败）；死字段三选一（接线/删掉/标注 unsupported）；删除或接线 `_generate_splits_static`；fold 失败数透出到 run 记录；补「生产装配路径」冒烟测试（提交 WF → 断言 fold 数 > 0）。

## 四、系统性病灶（项目自身评审已承认，本次再次印证）

> 交付评审原话：「**实现正确、接线/覆盖不全**的静默断裂……单测全绿（单测直接构造了正确对象，绕过生产装配路径）而生产路径失效」。

WF bug 是该病灶的最新例证（R3 死字段 + R4 测死代码）。**这是验证方法论问题，不是架构问题**——重建工程不会使此类问题消失。

## 五、集成层状态

- **qlib_bridge**（4,566 行）：子模块 + 中间层模式，不阻碍上游更新 ✅（符合复用优先原则）
- **vibe_bridge**（308 行）+ lib/vibe-trading：内部工作区干净，仅 **HEAD 指针未提交**（父仓 `M lib/vibe-trading`，内部无 diff）——需一次指针提交收口
- **KNOWN_ISSUES #3**：vibe-trading SKILL.md 过时章节，上游 issue 草案已备（docs/upstream/）

## 六、CI 与测试门禁现状

| 检查 | 门禁强度 |
|------|---------|
| ruff / mypy / unit（cov≥50%） | ✅ 真门禁 |
| integration | ⚠️ `continue-on-error: true`——形同虚设（ci.yml:71） |
| rust fmt/clippy/test | ⚠️ 全部 `\|\| true`——零阻断（ci.yml:101-116） |
| rust 子模块 | ⚠️ SSH URL，GitHub Actions 无 deploy key 时 clone 会失败 |
| parity（双引擎对齐） | ⚠️ 仅 2 个测试文件，覆盖薄 |

## 七、风险清单（续用视角 top 8）

1. **接线完整性**：配置面死字段还有多少未盘点（WF 已实锤 3 个）——需要一次「配置面 → 引擎消费」全量契约盘点
2. **端到端装配路径无自动验证**：integration 测试无门禁；单测惯于绕过生产装配
3. **异常显式化不足**：吞错→completed 模式至少 2 处（WF 切分、fold 失败）
4. **Rust CI 零阻断** + 子模块 SSH 不可达
5. api_server 15k 行上帝模块倾向（路由内嵌 DDL 等已被评审点名）
6. 备份与生产库同盘（已声明接受）
7. 双引擎 parity 覆盖薄
8. 子模块指针卫生（vibe-trading）

## 八、续用 vs 重建——初步结论（待框架调研交叉验证）

**强烈倾向续用，配合一轮「验证方法论升级 + 稳定性收口」。**

理由：
1. 在案问题闭环率 10/10，且修复质量有交付评审背书——问题出在发现机制，不在工程底子
2. 病灶是「接线/验证」类，**重建不解决这类问题，只会重造一遍同样的风险**，同时丢弃 78k 行已验证资产（数据层/526 因子库/双引擎/风控/ML/UI/MCP 全链路）
3. 架构选型（DuckDB+Polars+vectorbt+子模块 bridge）与「复用优先、不阻碍上游」原则自洽
4. WF 空结果 bug 根因已定位到行级，修复成本低（估计一个批次），不构成推倒理由

---

*附注：本次盘点原计划由三个并行子代理执行（代码库/框架调研/参考资料消化），因子代理 API 全部 429（账户余额/资源包），代码库一路由 Team Leader inline 完成；联网两路待账户恢复后补跑，结论届时交叉验证。*
