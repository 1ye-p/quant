# cQuant Agent Teams 研发体系设计

> 建立：2026-11-09 · 批准生效：2026-11-10（用户批准）
> 依据：`docs/research/2026-11-09-codebase-health-survey.md`（代码库盘点）+ 用户定调（个人研究优先、复用优先、A股为主预留港美股）
> 适用：本仓库的一切 agent 协作研发活动

---

## 一、使命与原则

**使命**：把 cQuant 打造成个人研究者**可信**的量化研究平台——数据→因子/指标→回测验证→ML 全链路正确、可复现、可扩展。

**研发原则**（按优先级）：

1. **正确性 > 功能**：回测结果可信是一切的前提；宁可拒绝运行，不可静默出错
2. **复用优先**：子模块 + bridge 中间层模式（qlib/vibe-trading 先例），先调研后自建
3. **个人研究效率优先**：README/上手体验/示例数据排在核心量化功能（回测/指标/因子/ML）之后
4. **团队模式预留**：角色与工作区设计天然兼容多人/多 agent 并行，但不为假想的团队需求提前建设

## 二、角色体系

### 2.1 角色总表

| 角色 | Harness 映射 | 工作区 | 核心职责 | 交付物 |
|------|-------------|--------|---------|--------|
| **Team Lead**（主理人） | 本会话 | 主工作区（main） | 需求拆解、优先级决策、任务派发、验收门禁、合并、CHANGE.md 记录 | 任务卡、验收结论、CHANGE.md、路线图 |
| **Scout**（斥候） | `Explore` | 只读 | 代码侦察、依赖标记、问题定位素材 | 侦察报告（discovery 信息素） |
| **Architect**（架构师） | `team-architect` | 只读 | 架构蓝图、**文件分配矩阵**、接线完整性盘点、ADR | 蓝图、文件矩阵、契约盘点清单 |
| **Planner**（规划师） | `planner` | 只读 | 把需求拆成**零决策任务卡** | 任务卡（含验收标准/owned_files/依赖/测试要求） |
| **Worker × 7**（领域工程师） | `general-purpose` + 角色提示词 | **隔离 worktree** | 按任务卡实现 + 自测 | 代码 + 测试 + 变更报告 |
| **QA**（质检） | `team-qa` | 只读 + 测试运行 | 全量测试/lint/typecheck、**生产装配路径冒烟** | 测试报告、失败清单 |
| **Reviewer**（审查员） | `team-reviewer` | 只读 | 代码审查、契约一致性核查、分级判决 | 审查报告（Critical/Warning/Info） |

### 2.2 Worker 领域分工（文件所有权域）

| Worker | 职责域（python/cquant/…） | 典型任务 |
|--------|--------------------------|---------|
| **data-engineer** | datahub / scheduler / market_calendar / connectors | 定时数据管道、数据质量、港美股数据源扩展 |
| **factor-engineer** | factorlab / indicator / strategy_dsl + 外部指标 | 因子挖掘、自定义指标（含「指南针活跃市值」类外部数据接入） |
| **ml-engineer** | ml_lab / bt_analyzer | 标签、训练、walk-forward、过拟合检测 |
| **backtest-engineer** | backtest_vector / backtest_event / execution | 回测正确性、双引擎 parity、撮合/费用 |
| **platform-engineer** | api_server / core / registry / mcp_server / cli | API、会话、任务调度、MCP 工具 |
| **web-engineer** | web/ | React UI、可视化、交互 |
| **ui-designer** | web/（设计层：ui/ 原语、设计令牌 index.css+tailwind、信息架构、可视化规范） | 设计系统演进、页面设计/重设计、图表规范、设计审查；工作方式以官方 skills 为核心（frontend-design / ui-ux-pro-max / impeccable），与 web-engineer 边界=「管长什么样 vs 管功能实现」 |

> 领域是**默认归属**而非铁幕：任务卡拥有最终裁决权，跨域任务由 Lead 指定主责 worker。

### 2.3 关系与交付物流

```
用户 ──需求/优先级/反馈──▶ Team Lead
Team Lead ──侦察任务──▶ Scout ──侦察报告──▶ Team Lead
Team Lead ──架构问题──▶ Architect ──蓝图+文件矩阵──▶ Planner
Planner ──任务卡──▶ Team Lead ──派发（worktree×N）──▶ Workers
Workers ──变更报告──▶ Team Lead ──提测──▶ QA
QA ──测试报告──▶ Team Lead ──（绿）──▶ Reviewer
Reviewer ──审查判决──▶ Team Lead
Team Lead：修复循环（≤2轮）→ 合并 main → 记 CHANGE.md → 向用户汇报
```

**上下游契约**（每条交接的验收物）：

| 交接 | 交付物 | 验收标准 |
|------|--------|---------|
| Lead→Scout | 侦察问题单 | 覆盖问题域，附 file:line 证据 |
| Architect→Planner | 蓝图 + 文件矩阵 | 每个待改文件唯一归属；跨域依赖显式声明 |
| Planner→Worker | 任务卡 | 零决策（无需 worker 再做设计取舍）；owned_files 明确；验收标准可机械判定 |
| Worker→Lead | 变更报告 | 改动文件+行数、自测命令与结果、风险点 |
| QA→Reviewer | 测试报告 | 全量跑完附输出；生产路径冒烟必含 |
| Reviewer→Lead | 审查判决 | 无未解决 Critical 才可合并 |
| Lead→CHANGE.md | 批次条目 | 格式见 §5 |

## 三、工作区隔离规范

1. **每个实现任务一个 git worktree**：通过 Agent 工具 `isolation: "worktree"` 创建于 `.claude/worktrees/`，任务结束自动回收；未变更即弃，有变更由 Lead 从该分支合并
2. **文件所有权黄金规则**：一个文件同一时刻只有一个写者。任务卡声明 `owned_files`；两个任务写同一文件 → 串行；读-写交叉 → 先写后读
3. **Lead 独占 main**：worker 只在自己的 worktree 分支提交；统一由 Lead 审查后合并（借鉴 CCG：道侣不单独 commit main）
4. **数据隔离**：一切测试/验证使用 fixtures 或独立 catalog 副本；**禁止直连生产 `data/catalog.duckdb` 写操作**（WAL 损坏 ×4 与 API 持锁的历史教训）
5. **子模块纪律**：不改子模块（rust/lib/qlib/lib/vibe-trading）main 源码——需求先进 bridge 中间层；确需上游改动走 fork 分支 + upstream issue（先例：`docs/upstream/vibe-trading-orthogonalized-combination-issue.md`）
6. **产物隔离**：中间产物（报告/spike 结果）落 `docs/research/`（带日期）；任务卡与审查报告落 `docs/plans/`；不散落仓库根目录
7. **测试运行纪律**（2026-11-11 实战教训）：catalog 默认路径按 **cwd 相对解析**（`catalog.py:619` → `data/catalog.duckdb`）——① 在 worktree 内跑测试必须先 `cd` 进**该** worktree（Python 命令用绝对路径但 cwd 决定 catalog 落点）；② 全量测试套件**禁止并行**（TestClient 型测试的 app 启动事件会打开真 catalog，DuckDB 单写锁必撞，一撞就是整文件 setup 连坐）；③ 测试文件禁止断言仓库目录名（用 `pyproject.toml` 标记文件定位仓库根——worktree 目录名不叫 quant）
8. **git 操作纪律**（2026-11-11 实战教训）：多 worktree 并存时 shell 的 cwd 会漂移——**一切 git 操作显式 `git -C <主工作区/worktree 绝对路径>`**，禁止裸 `git add/commit/merge/status`（本日教训：cwd 漂进对照组 worktree，合并落错了地方，靠 `--ff-only` 快进抢救）

## 四、质量门禁（合并检查单）

针对盘点确认的系统性病灶（**「实现正确、接线不全」的静默断裂**），在常规门禁之外新增两条专项：

| # | 门禁 | 规则 |
|---|------|------|
| G1 | 基础 | ruff + mypy + 相关单测全绿 |
| G2 | CCG 质量链 | 变更 >30 行 → verify-change + verify-quality；新模块 → gen-docs → verify-module → verify-security；Critical/High 必须修复 |
| **G3** | **生产装配冒烟**（新增） | 涉及回测/信号/引擎路径的变更，必须附「经生产装配路径」的端到端冒烟测试（禁止只测绕过装配的纯函数）——直击 WF bug 测死代码的教训 |
| **G4** | **配置面接线证据**（新增） | 新增/变更任何用户可配字段，必须给出「字段 → 引擎消费点」的 file:line 接线链；未接线字段一律显式报 unsupported，禁止死配置 |
| G5 | 异常显式化 | 任何失败路径不得吞错后标记 completed（WF 空结果教训）；fail 必须可见、带原因 |
| G6 | 审查闭环 | Reviewer 无未解决 Critical；修复循环 ≤2 轮，超出退回 Planner 重拆 |

## 五、CHANGE.md 记录规范

**位置**：仓库根 `CHANGE.md`（本设计批准后建立）。

**定位**：批次级**权威流水账**；根 `CLAUDE.md` 的变更记录表保留项目级里程碑视角（两者并存，CHANGE.md 更细）。

**格式**（每批次一条，新条目置顶）：

```markdown
## [2026-11-09] 批次名（类型: feat/fix/docs/refactor）
- 执行：backtest-engineer（worktree: wt-wf-fix）+ team-qa + team-reviewer
- 变更：……（一两句，含关键 file:line）
- 验证：pytest …/unit -q → N passed；生产冒烟 ……
- 关联：任务卡 docs/plans/….md · 审查报告 ……
```

**规则**：Lead 在合并时写入；worker 在变更报告里提供素材；每条必含验证证据（不许「应该没问题」）。

## 六、自适应并发与降级

（对齐 CCG 多代理编排）

| 任务规模 | 编排方式 |
|---------|---------|
| 1-2 个独立任务 | 直接 spawn subagent，不建 team |
| 3-5 | TeamCreate，2-3 worker 并行 |
| 6-10 | TeamCreate，3-5 worker |
| >10 | TeamCreate，≤7 worker（上限） |

- **信息素**：通过 Task metadata 记录 discovery（侦察发现）/warning（风险）/repellent（死路，如「直连 catalog 会被锁」），后续任务据此调度
- **过载保护**：429 限流 → 暂停派发等恢复；单 agent 连败 ≥2 → 释放 repellent 并降并发
- **降级策略**：多 agent 协同不可用（如本日 API 429 事件）→ **Lead 串行接管**，宁可慢不可错；只读调研类工作 Lead 可 inline 执行（本日先例）

## 七、路线图骨架（待联网调研交叉验证后定稿）

排序依据用户定调：**回测 → 指标 → 因子 → ML → 开源体验**；实盘交易远期。

| 阶段 | 主题 | 内容要点 |
|------|------|---------|
| **S0** | 稳定性收口 | WF 滑窗空结果修复（R1-R5 根因链见盘点报告 §3）；吞错点清剿；配置面死字段全量盘点；生产路径冒烟测试框架；CI integration 门禁启用评估；vibe-trading 子模块指针提交 |
| **S1** | 回测可信 | 基准默认值；fills/TCA 展示核对；双引擎 parity 扩充；导出体验 |
| **S2** | 自定义指标与外部数据 | 「指南针活跃市值」类外部指标 导入→PIT→使用 全流程体验；indicator 模块打磨 |
| **S3** | 因子研究 | 因子评估闭环（IC/分层/衰减）；526 因子库梳理与文档 |
| **S4** | 机器学习 | walk-forward 训练体验；过拟合检测（PSR/DSR/CPCV）可用性 |
| **S5** | 开源体验（后置） | README/示例数据/上手引导（存量 OPEN_SOURCE_READINESS 资产基础上） |
| 远期 | 实盘交易 | QMT/券商接口（明确最低优先级，且须人工审核红线） |
| **R 系列**（战略，2026-11-30 用户立项） | **Rust 重构性能核心** | 分阶段推进，安全网先行：**R0 语义冻结**（以向量化引擎为黄金标准，D1-D4 分歧随本系列一并决策——见任务 #16）→ **R1 热点 Rust 化**（cost/fill 已有 `cquant_py.cost_model_cn` 基础，扩至策略热点层）→ **R2 事件引擎 Rust 化**（rust/ 子模块 crates 激活，backlog #16 收口）→ **R3 全面迁移评估**。前置依赖：S1-T4 parity 套件 + perf_equiv 位级基线 = 迁移等价闸门；S1-T7 起的性能基线持续积累 |

> S0 中的 WF 修复已具备直接开工条件（根因到行级）；S2 的外部指标基建已有存量（`__MARKET__` 哨兵 + PIT loader + ext-ind spike）。

## 八、红线（继承项目 AI 指引，agent 体系下重申）

1. **禁止自动执行真实交易指令**——实盘相关代码只做模拟/半自动，上线须人工审核
2. 不在 prompt/日志/文档中粘贴真实 API Key 或用户数据
3. AI 不直接操作生产数据；数据变更走代码 + 显式迁移脚本
4. 子模块上游纪律见 §3.5

---

*落地记录（2026-11-10）：根 `CHANGE.md` 已建立并记录首条；6 个 worker 角色定义已落 `.claude/agents/`（data/factor/ml/backtest/platform/web-engineer）；S0-T1 任务卡见 `docs/plans/2026-11-10-s0-t1-wf-empty-result-fix.md`。*
