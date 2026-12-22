# A2：环境注入面彻底收敛（轻量 __init__ + 显式 env bootstrap + JOB_SEMAPHORE 懒化）

> 创建：2026-12-22 · 派发：platform-engineer（worktree 隔离）
> 依据：A1 的否决分析——deps.py:62 `JOB_SEMAPHORE` 模块级读取是 dotenv lazy 化的 G4 接线阻断点；本卡做完整解法
> 类型：架构收敛（flake 温床根治第二期）

## 目标终态

进程内环境变量只在**显式 bootstrap 点**被 dotenv 注入一次；任何模块导入（数据层/测试/工具脚本）零环境副作用；`.env` 可配项全部有「字段 → 消费点」的完整接线。

## 任务项

### 1. 显式 env bootstrap

- 新 `python/cquant/core/env_bootstrap.py`（或 core 既有位置）：`ensure_env_loaded()`——幂等（进程内 flag）、只在此处 `load_dotenv()`
- 调用点：**进程入口**（api_server app 工厂 create_app、CLI main、scheduler 入口）——库代码（cquant 其余模块）严禁调用

### 2. app.py 模块级收敛

- 删除模块级 `load_dotenv()`，移入 create_app 入口（bootstrap 后再 import routes——现有顺序语义保持）
- `api_server/__init__.py` 轻量化评估：现从 app import create_app 导致包导入即装配——改为 `__getattr__` 惰性导出或保留（评估给出结论，最小改动优先）

### 3. JOB_SEMAPHORE 懒化（G4 接线保持）

- `deps.py:62` 模块级 `asyncio.Semaphore(int(os.getenv(...)))` 改懒获取（函数级缓存或 lazy 对象）
- **接线测试**（A1 否决的证明责任）：`.env`/env 设 `CQUANT_MAX_CONCURRENT_JOBS=5` → 经入口启动后实际 semaphore 值=5；未设 → 默认 2。两态都要钉

### 4. 守卫扩展

- A1 的 `test_catalog_observation_isolation.py` 扩一例：导入任意 cquant 子包后进程 env 的 `CQUANT_*` 键集与导入前一致（零注入 tripwire）
- 全部既有 `.env` 可配项接线链清单入报告（字段→消费点 file:line——G4）

## owned_files

```
python/cquant/core/env_bootstrap.py      # 新
python/cquant/api_server/app.py          # bootstrap 点
python/cquant/api_server/__init__.py     # 轻量化（如评估通过）
python/cquant/api_server/deps.py         # JOB_SEMAPHORE 懒化
python/cquant/cli/main.py                # 入口 bootstrap
python/cquant/scheduler/                 # 入口 bootstrap
python/tests/unit/test_catalog_observation_isolation.py  # 守卫扩展
python/tests/unit/test_env_bootstrap.py  # 新（接线两态+幂等）
docs/plans/本卡验收勾选
```

## 验收

- [ ] 零注入 tripwire（导入任意子包 env 不变）
- [ ] JOB_SEMAPHORE 两态接线测试绿
- [ ] bootstrap 幂等测试（重复调用单次注入）
- [ ] 全量 + ruff/mypy（Q2-1 棘轮下 api_server 已在执法区——注解纪律保持）绿；CI 红线
- [ ] G4 接线清单（.env 可配项 → 消费点）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`9ef5f3b`）；combo e2e 钉制与 conftest 清理**保留**；ps 错峰；禁碰生产 catalog；CI 连续全绿态保持。
