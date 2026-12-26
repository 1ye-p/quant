# cQuant — 项目文档

> 初次扫描时间：2026-05-11T11:18:07+08:00
> 当前状态：**Agent Teams 研发模式 · Python+Rust 混合架构**（R1.5 fill 内核已上线，S0-S1 收口完毕，R0 语义冻结完备）

---

## 变更记录 (Changelog)

| 日期 | 操作 | 说明 |
|------|------|------|
| 2026-12-18 | R3-P 性能系列收官 | P0-P3 七卡全合：MF 5000×500 全链 17.6→13.5s（persist -98%/ctx -82%/Breakout 4.9×），全程位级等价；R4 rust sizing 语义对齐（R0 S64） |
| 2026-12-23 | CI 治理+质量棘轮 | CI 四日战役九层剥除后七连绿（依赖全钉版+pip 精确栈）；Q2 棘轮三批非冻结区源代码注解债清零；A1/A2 环境注入面收敛（观测解耦+显式 bootstrap） |
| 2026-12-15 | L2 指标平台 MVP | 湖（fundflow）+11 指标（天眼/情绪/衍生）+S2 桥+L2MonitorPage 三区看板+M4 告警——合成湖全链就绪，等 iFinD 凭证接真实数据 |
| 2026-12-05 | R1.5 lookup 迁 Rust | fill 内核 lookup 构建（84% 瓶颈）迁入 Rust：5000×500 rust 路径 1.42s→0.26s（5.5×）；`CQUANT_RUST_FILL=1` 启用；子模块 main 推送 |
| 2026-12-05 | R1 Rust fill 内核 | cQuant 首个生产 Rust 组件：939 行 fill_kernel.rs（S08-S26 全语义位级复刻）+ pyo3 绑定；31 项 parity + 100 种子 fuzz 全绿 |
| 2026-12-05 | D1 指数回填 | akshare 7 宽基指数行情（2024-01~2025-12 全覆盖）+ 4,589 成分股导入生产；idx_* universe 全部可用；benchmark beta/IR/TE 不再 null |
| 2026-12-04 | R0 语义冻结 | 63 个决策点清单 + 51 条确定性闸门 + 位级冻结参照 + D1-D4 裁决（全走 Rust）；tradability 收敛 rules 层 + GAP1-13 闭合 |
| 2026-12-02 | S1-T8 fills 修复 | gold_fills schema 自动迁移（生产库缺 raw_close 致 556 笔丢失）+ benchmark partial 留痕 |
| 2026-12-02 | S1-T7 性能 | BreakoutPullback 向量化 ~50×（53.6s→1.1s@5000×250）；可复现性缺陷修复（unique() 非确定序）|
| 2026-11-22 | S1-T5/T6 热修 | 零信号显式化 + 指数池修复 + 参数强转 + None 硬化（用户实测反馈驱动）|
| 2026-11-11 | S1 回测可信批 | T1 止损平仓复活 / T2 基准默认 / T3 TCA 引导 / T4 parity 扩充 + D1-D4 存证 |
| 2026-11-11 | S0 稳定性收口 | WF 空结果修复 / 配置面审计 12 项死配置 / 风控接线 / 自选股池 / 死配置诚实化 / trainer 白名单 |
| 2026-11-10 | Agent Teams 建立 | 团队体系 + 三路调研 + 续用决策；TEAM_DESIGN + CHANGE.md + 角色定义 |
| 2026-10-06 | 性能批 P0-P6 | 回测性能优化收官：FillSimulator 5000×500 wall 436.5s→21.0s（-95%）、回测六维最大维 wall 186.0s→29.5s（-84%，峰值内存 2419MB→404MB）；基准补引擎循环分项计时（tradability/信号/撮合/持久化）+ wall>30% 防回归门禁（perf-gate CI + nightly，canonical 基线 `configs/benchmarks/baseline/`） |
| 2026-05-11 | Phase 1 Step 1 | 环境初始化：environment.yml、pyproject.toml、CI、configs、scripts、目录骨架 |
| 2026-05-11 | 初始生成 | 自动扫描空目录，生成文档骨架 |
| 2026-05-17 | Phase A | TDX 数据集成：TdxDuckDBConnector、批量摄取、silver 层数据（6,675 股票，3M+ 行） |
| 2026-05-17 | Phase B | 研究增强：回测持久化、bt_analyzer 持久化、20 个因子、端到端验证 |
| 2026-05-17 | Phase C | CLI 模块：cquant 命令行工具（ingest、bootstrap、factors、backtest、status） |
| 2026-05-19 | Phase 1.5 | 关键修复：止损、回撤熔断、Sortino/VaR/CVaR/Beta、涨跌停动态、Kelly/TargetVol |
| 2026-05-19 | Phase 2.0 | 基本面因子（30个）、因子评估、多因子策略、ML标签/预处理、杠杆/行业限制 |
| 2026-05-19 | Phase 2.5 | PurgedKFold、MVO/BL Sizer、CompositeStrategy、DAGPipeline |
| 2026-05-19 | Phase 3.0 | API Server 测试、Web build fix、Plugin manifests |
| 2026-05-20 | Phase P0 | DAG引擎接入、动态lookback、silver_fundamentals、ML预测持久化、MLModelStrategy |
| 2026-05-20 | Phase P1 | IR/TE/Alpha指标、HWM追踪、DrawdownBreaker分级、SectorLimit自动加载、因子评估扩展 |
| 2026-05-20 | Phase P1b | CLI多数据源、PaperBroker风控、API认证、数据质量过滤、pyproject.toml依赖 |
| 2026-05-20 | Phase P2 | 协方差估计器、ATR止损、时间止损、LightGBM特征重要性、会话持久化 |
| 2026-05-20 | Phase P3 | 行业轮动/市场中性策略、benchmark指标接入、portfolio_opt集成、组合快照修复 |
| 2026-05-22 | Phase 0 | Qlib 子模块集成：qlib_bridge 封装层（_compat、data_handler、evaluator、factor_set）+ Alpha158 因子（50 个 Polars 实现） |
| 2026-05-22 | Phase 1 | UI Bug 修复：sonner Toast、ConfirmDialog、ErrorBoundary、策略表单校验、404 页面 |
| 2026-05-22 | Phase 2 | 回测评估增强：异步回测（BackgroundTasks + job_id 轮询）、IR/TE/Alpha 展示、过拟合分析触发、CSV/JSON 导出 |
| 2026-05-22 | Phase 3 | 因子研究+ML 打通：Rank IC 衰减图、分层收益图、换手率卡、FactorsPage/MLLabPage 流程步骤、创建策略跳转 |
| 2026-05-22 | Phase 4 | AI Advisor 升级：SessionStore SQLite 持久化、FastMCP server（mcp_server）、IntentRouter 事件路由 |
| 2026-05-22 | Phase 0-B | Vibe-Trading 集成：526 因子（qlib158+alpha101+gtja191）、引擎对比文档、Swarm 加载器（29 团队）、LLM 供应商适配器（14 供应商） |
| 2026-06-02 | Phase 5 | Research UX：DataTable 组件、Factor DSL（parser+evaluator+16 函数）、FactorDSLEditor（Monaco）、策略版本管理（50 版本+回滚）、fills 分页、自动过拟合分析、ScoringPage 改进（分布图+CSV 导出）、ML 模型→策略导航、Monaco chunk 分离、响应式布局 |
| 2026-10-04 | Wiring batch1 | A1 财务 PIT 收口（D4-A 固定截止日+回填+端点）/ B4a gold_positions 修复（DDL+落盘+三端点恢复） |
| 2026-10-05 | Wiring batch2 | B1 Brinson 归因读侧（端点三态+tab+DDL 归位）/ B2 信号明细（gold_bt_signal_details 落盘+端点+tab） |
| 2026-10-05 | Wiring batch3 | A2 Combo 混编（透传/深度/抛错）/ A3 双轨统一（Top20%+v2 标记+missing 枚举+死代码）/ B4b 持仓可视化 / B3 研报 markdown 渲染 / A4 universe 接线 |
| 2026-10-07 | 回归与红线收口 | F1 DSL universe 修复（初始化/覆盖提示/tags）/ F2 A1 回填闭环（生产空表验证 no-op）/ F3 调度单例锁+备份+演练 / F4 因子降级可见性 / F5 KNOWN_ISSUES+上游草案 |

---

## 项目愿景

cQuant 是一个 AI 工具项目，定位于量化分析/计算辅助领域（Quantitative / Computing）。
项目目标、核心功能与目标用户群体请在开发启动后补充至此处。

> TODO: 补充项目背景、核心功能、目标用户、与同类项目的差异点。

---

## 架构总览

**技术栈**：Python 3.12 (conda cQuanty) + Rust (git submodule, pyo3/maturin) + React [Phase 3]

```
cQuant/
├── environment.yml          # conda 环境定义
├── pyproject.toml           # 构建后端 (hatchling)
├── python/cquant/           # Python 控制平面
│   ├── core/                # 共享类型、枚举、事件总线 [Phase 1]
│   ├── market_calendar/     # CN/US/HK 交易日历、涨跌停规则 [Phase 1]
│   ├── datahub/             # 数据接入、DuckDB 三层仓库 [Phase 1]
│   ├── factorlab/           # 因子 DSL、DAG、特征物化 [Phase 1]
│   ├── riskguard/           # 风控策略、仓位 sizing [Phase 1/2]
│   ├── backtest_vector/     # 向量化回测 (vectorbt) [Phase 1]
│   ├── backtest_event/      # 事件驱动回测 (Rust pyo3) [Phase 2]
│   ├── ml_lab/              # ML/DL/LLM/RL + MLflow [Phase 2]
│   ├── newsflow/            # 新闻接入、PIT 控制 [Phase 2]
│   ├── bt_analyzer/         # 过拟合检测 (DSR/PSR/CPCV) [Phase 2]
│   ├── knowledge_base/      # 研报/策略知识库 (RAG) [Phase 3]
│   ├── ai_advisor/          # 多 Agent 研究助手 [Phase 3]
│   ├── qlib_bridge/         # Qlib 封装层（bridge 接口，屏蔽直接 qlib 依赖）[Phase 0]
│   ├── mcp_server/          # FastMCP 服务器（DuckDB + AKShare MCP 工具）[Phase 4]
│   ├── registry/            # 插件发现与能力管理 [Phase 1]
│   ├── api_server/          # FastAPI 服务 [Phase 3]
│   └── cli/                 # 命令行工具 [Phase 1]
├── rust/                    # Git submodule: cquant-rust repo
├── web/                     # React 前端 [Phase 3]
├── knowledge/               # 知识库数据目录（非代码）
├── schemas/                 # JSON Schema 契约
├── sql/duckdb/              # DDL 文件
├── configs/defaults/        # 各模块默认配置
└── .github/workflows/ci.yml # CI (Python lint+test + Rust lint+test)
```

---

## 模块结构图

> 项目尚未初始化，暂无模块。请在添加模块后更新此图。

```mermaid
graph TD
    A["(根) cQuant"] --> B["(待定模块)"]
    B --> C["src/core"]
    B --> D["src/api"]
    B --> E["src/data"]
    A --> F["tests"]
```

---

## 模块索引

| 模块路径 | 语言 | 职责 | Phase | 状态 |
|----------|------|------|-------|------|
| `python/cquant/core` | Python | 共享类型、枚举、事件总线 | 1 | ✅ 完成 |
| `python/cquant/market_calendar` | Python | CN/US/HK 交易日历、价格限制 | 1 | ✅ 完成 |
| `python/cquant/datahub` | Python | 数据接入、DuckDB 三层仓库 | 1 | ✅ 完成 |
| `python/cquant/factorlab` | Python | 因子 DSL、DAG、特征物化 | 1 | ✅ 完成 |
| `python/cquant/riskguard` | Python+Rust | 风控策略、仓位 sizing | 1/2 | ✅ 完成 |
| `python/cquant/backtest_vector` | Python | 向量化回测 (vectorbt) | 1 | ✅ 完成 |
| `python/cquant/bt_analyzer` | Python | 过拟合检测 (DSR/PSR/CPCV) | 1 | ✅ 完成 |
| `python/cquant/cli` | Python | 命令行工具 | 1 | ✅ 完成 |
| `python/cquant/registry` | Python | 插件发现与能力管理 | 1 | ✅ 完成 |
| `python/cquant/backtest_event` | Python+Rust | 事件驱动回测 | 2 | ⚠️ 框架完成 |
| `python/cquant/ml_lab` | Python | ML训练流水线（标签/特征/LightGBM/XGBoost/Walk-Forward/MLflow） | 2 | ✅ 完成 |
| `python/cquant/newsflow` | Python | 新闻摄取（东方财富/Sina/RSS）+ PIT控制 | 2 | ✅ 完成 |
| `python/cquant/knowledge_base` | Python | RAG知识库（LanceDB/混合检索） | 3 | ✅ 完成 |
| `python/cquant/ai_advisor` | Python | 多Agent研究助手 | 3 | ✅ 完成 |
| `python/cquant/api_server` | Python | FastAPI服务（REST + SSE） | 3 | ✅ 完成 |
| `python/cquant/portfolio_opt` | Python | 组合优化（MVO/风险平价/协方差估计） | 2 | ✅ 完成 |
| `python/cquant/execution` | Python | 执行层（Paper Broker/QMT适配器） | 2 | ✅ 完成 |
| `python/cquant/scheduler` | Python | 策略调度 + 健康检查 | 2 | ✅ 完成 |
| `rust/crates/cquant-core` | Rust | 基础金融类型 | 2 | ✅ 生产（R1/R2 依赖） |
| `rust/crates/cquant-event-engine` | Rust | fill 内核+lookup+引擎日循环+风控状态机（R1/R1.5/R2，`CQUANT_RUST_ENGINE=1` 启用） | 2 | ✅ 生产（5000×500 引擎段 69×） |
| `rust/crates/cquant-py` | Rust | pyo3 绑定（cquant_py wheel，CI 双 job 均构建） | 2 | ✅ 生产 |
| `rust/crates/cquant-portfolio` | Rust | 持仓、风控状态机独立 crate | 2 | 未激活（语义已并入 event-engine） |

---

## 运行与开发

> TODO: 在确定技术栈后填写以下内容。

### 环境要求

```
Python >= 3.12  (via conda cQuanty environment)
Conda / Miniconda / Mambaforge
Rust toolchain (managed via rust/ git submodule)
```

### 快速启动

```bash
git clone <repo-url>
cd quant
# Initialize the git submodule (after configuring the real URL in .gitmodules)
git submodule update --init --recursive

# Create / update conda environment and build Rust wheel
./scripts/bootstrap_dev.sh

# Activate
conda activate cQuanty
```

### CLI 使用

cQuant 提供命令行工具用于常见操作：

```bash
# 查看系统状态
python -m cquant.cli.main status

# 引导元数据（从 TDX 数据库）
python -m cquant.cli.main bootstrap --target all --tdx-db tdx.db

# 摄取市场数据
python -m cquant.cli.main ingest --source tdx --start 2024-01-01 --end 2025-12-31

# 物化因子
python -m cquant.cli.main factors --dataset-version tdx_bulk_v1 --start 2024-01-01 --end 2025-12-31 --all

# 运行回测
python -m cquant.cli.main backtest --dataset-version tdx_bulk_v1 --strategy-id top10 --start 2025-01-01 --end 2025-06-30
```

### 环境变量

| 变量名 | 必填 | 说明 |
|--------|------|------|
| `TUSHARE_TOKEN` | 否 | Tushare Pro API Token（datahub CN 数据源） |
| `ANTHROPIC_API_KEY` | 否 | Claude API Key（ai_advisor，Phase 3） |
| `OPENAI_API_KEY` | 否 | OpenAI API Key（ai_advisor 备用，Phase 3） |
| `CQUANT_API_KEY` | 否 | 平台 API 访问令牌（api_server Bearer 认证；设置后前端需在「设置」页配置。生成：`cquant auth generate-key`，详见 docs/security.md） |
| `CQUANT_AUTH_MODE` | 否 | 认证模式：`strict`（默认，未设 Key 时全站 503）/ `dev`（本地开发，未设 Key 时放行非交易端点）。设置 `CQUANT_API_KEY` 后此变量无效 |

---

## 测试策略

| 层级 | 框架 | 目录 | 说明 |
|------|------|------|------|
| 单元测试 | pytest | `python/tests/unit/` | 因子数学、日历逻辑、数据标准化 |
| 集成测试 | pytest | `python/tests/integration/` | 端到端摄取 → DuckDB → 因子 → 回测 |
| 快照测试 | pytest-snapshot | `python/tests/fixtures/` | 因子值、信号、收益、费用 snapshot 断言 |
| Rust 单元 | cargo test | `rust/crates/*/tests/` | 费用模型 parity、风控状态机 |
| 跨引擎 parity | pytest | `python/tests/parity/` | 向量化 vs 事件驱动结果对比 |

```bash
# Python
conda activate cQuanty
pytest python/tests -v

# Rust (once submodule is configured)
cargo test --manifest-path rust/Cargo.toml --all-targets
```

---

## 编码规范

> TODO: 根据实际技术栈补充规范。

- **代码风格**：遵循对应语言的社区标准（PEP 8 / ESLint / gofmt 等）
- **提交规范**：使用 Conventional Commits（`feat:` / `fix:` / `chore:` 等）
- **分支策略**：建议 `main` + `dev` + `feat/xxx` 三层结构
- **代码审查**：所有 PR 需至少一人 Review 后合并

---

## AI 使用指引

本项目使用 Claude Code 辅助开发，以下约定适用于所有 AI 交互：

1. **不直接修改生产数据**：AI 只生成代码，不操作线上环境。
2. **数据安全**：不在 prompt 中粘贴真实 API Key、密码或用户数据。
3. **文档同步**：每次 AI 辅助完成功能模块后，同步更新对应 `CLAUDE.md`。
4. **索引维护**：新增模块时，在根 `CLAUDE.md` 的模块索引表中添加对应行，并运行架构师扫描工具更新 `.claude/index.json`。
5. **量化场景特别说明**：若项目涉及交易策略回测，禁止 AI 自动执行真实交易指令，所有策略须经人工审核后方可上线。

## .context 项目上下文

> 项目使用 `.context/` 管理开发决策上下文。

- 编码规范：`.context/prefs/coding-style.md`
- 工作流规则：`.context/prefs/workflow.md`
- 决策历史：`.context/history/commits.md`

**规则**：修改代码前必读 prefs/，做决策时按 workflow.md 规则记录日志。
