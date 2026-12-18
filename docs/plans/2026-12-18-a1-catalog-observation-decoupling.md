# A1：catalog 观测与 api_server 解耦（数据层拉起 API 进程引导的架构断层修复）

> 创建：2026-12-18 · 派发：platform-engineer（worktree 隔离；Lead 裁决跨域主责——catalog.py 属 datahub 但改动核心是观测/metrics 面）
> 依据：R3-P2H 上报①——combo flake 根因链的上游断层
> 类型：架构修复（flake 温床根治）

## 问题（已实证的因果链）

`Catalog.query` → `_observe_duckdb` 观测钩子 → 懒加载 `cquant.api_server.routes.metrics` → `api_server/__init__` → `app.py` **模块级副作用**（FastAPI app 装配 + 代理环境变量清除 + `load_dotenv()` 把仓根 `.env` 的 `CQUANT_RUST_ENGINE=1` 等注入进程）。

后果：
1. **数据层一次查询即拉起整个 API 层进程引导**——依赖倒置断层
2. **环境注入副作用**——「引擎选择随测试序漂移」类 flake 的系统性温床（combo e2e 已实际炸过；dotenv 注入在 worktree 嵌套场景还会上扫主仓 .env）
3. 数据层单测被迫背负 API 层的导入开销与副作用面

## 任务项

### 1. 观测下沉中立模块

- DuckDB 查询观测 histogram（prometheus_client）移到**无任何 cquant.api_server 依赖的中立模块**（建议 `python/cquant/datahub/observation.py` 或同级轻量位置——datahub 内零外部依赖）
- `catalog.py` `_observe_duckdb` 改引中立模块；**Catalog.query 执行后进程内不得存在 `cquant.api_server` 模块**（这是验收硬指标，用子进程隔离验证）

### 2. api_server 侧对接

- `routes/metrics.py` 从中立模块读/注册 histogram（保持 `/metrics` 端点输出内容不变——抓 before/after 输出对照）
- app.py 模块级 `load_dotenv()` 是否收敛为 lazy：**评估并最小处置**——本卡不强制（风险面大），但要在报告给出建议与理由；若 dotenv 收敛则 CQUANT_* 注入面彻底关闭

### 3. 回归与防复发

- 新增架构守卫测试：子进程执行 `Catalog.query` 后 `sys.modules` 无 api_server（tripwire——防回退）
- combo e2e 的 R3-P2H 钉制（`CQUANT_RUST_ENGINE=""`）**保留**——双保险不撤
- 全量 + 双门禁 + CI 红线

## owned_files

```
python/cquant/datahub/observation.py      # 新（或选定中立位置）
python/cquant/datahub/catalog.py          # _observe_duckdb 改接
python/cquant/api_server/routes/metrics.py # 从中立模块读
python/tests/unit/test_catalog_observation_isolation.py  # 新（架构守卫）
docs/plans/本卡验收勾选
```

## 验收

- [ ] 子进程 `Catalog.query` 后无 `cquant.api_server` 于 sys.modules（守卫测试锁死）
- [ ] `/metrics` 端点输出 before/after 一致（观测数据不丢）
- [ ] combo e2e 邻域绿（钉制保留）
- [ ] 全量 + ruff/mypy 钉版绿；CI 全绿态保持
- [ ] dotenv lazy 化的评估结论（做或不做+理由）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`b52725f`）；观测语义零变化（只动归属）；CI 红线；禁碰生产 catalog；ps 错峰纪律。
