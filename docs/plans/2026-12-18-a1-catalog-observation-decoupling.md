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

- [x] 子进程 `Catalog.query` 后无 `cquant.api_server` 于 sys.modules（守卫测试锁死：`python/tests/unit/test_catalog_observation_isolation.py` 3 用例——子进程 tripwire + in-process 快照 + re-export 同一对象恒等）
- [x] `/metrics` 端点输出 before/after 一致（探针固定观测 query/execute×3 值，duckdb 序列 + 全 metric 名集 diff 全等，仅 `_created` 进程时间戳天然差异；`/tmp/a1_probe/{before,after}.txt`）
- [x] combo e2e 邻域绿（钉制保留——`test_combo_e2e.py:103` `CQUANT_RUST_ENGINE=""` 未触碰）
- [x] 全量 + ruff/mypy 钉版绿；CI 全绿态保持——CI 同口径全量 **2878 collected / 0 failed**（lastfailed 空 + coverage gate 68.20% ≥ 50% 达标）；ruff `python/cquant` + 新测试 All checks passed；mypy 终态 392 文件 0 issues；combo e2e 3 passed（钉制用例 `test_engine_dispatch_pinned_to_python_oracle` 在内）
- [x] dotenv lazy 化的评估结论：**不做**（本卡最小处置）——`deps.py:62` `JOB_SEMAPHORE` 模块级读 `.env` 可配的 `CQUANT_MAX_CONCURRENT_JOBS`，经 app.py 模块级 route imports（位于 `load_dotenv()` 之后）初始化；任何延后摆放都静默切断该配置线（G4 接线断）。A1 后数据层→api_server 注入向量已在根上关闭；残余向量（API 测试自身导入）由 conftest Q1（CQUANT_API_KEY=""）+ combo 钉制覆盖。彻底收敛需「轻量 `api_server/__init__` + 显式 env bootstrap + JOB_SEMAPHORE 懒化」整备，另立卡

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`b52725f`）；观测语义零变化（只动归属）；CI 红线；禁碰生产 catalog；ps 错峰纪律。
