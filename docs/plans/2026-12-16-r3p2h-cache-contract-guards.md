# R3-P2H：FeaturesCtxCache 契约守卫（安全审查加固卡）

> 创建：2026-12-16 · 派发：backtest-engineer（worktree 隔离；R3-P2 代码的作者本人最佳）
> 依据：安全审查插件对 R3-P2 合并（`bc5f1e1`）的 2 项 MEDIUM 发现——Lead 核实后定性为「低暴露、高价值加固」
> 类型：防御性加固（小卡）· 冻结区（engine.py）

## 两项发现与既定修法

### 1. dtype 契约守卫（fail-silent 空信号缺口）

- **缺口**：`partition_by("trade_date", as_dict=True)` 的键随实际 dtype——若 features 的 trade_date 是 Datetime 型，键为 `datetime` 而 `ctx.as_of_date` 是 `date` → `features_by_date.get()` 永远 miss → **静默零信号**（S1-T5 诚实性 bug 类；legacy filter 路径在此场景可正常匹配，形成路径分歧）
- **修法**：`_precompute_features_ctx` 增加契约检查——`features.schema["trade_date"] == pl.Date` 且键解包值确为 `datetime.date`；不满足则 **return None 走 legacy filter 路径**（fail-safe 到已验证等价的老路，不 raise 不吞）
- **测试**：Datetime 型 trade_date 帧 → 断言 dict 路径结果 == filter 路径结果（经由 fallback 自然成立）+ 明确用例锁死该行为

### 2. benchmark 分离不变式的点用强制

- **缺口**：benchmark 剔除在 cache 构建时做（`FeaturesCtxCache.benchmark_asset_id` 已记录），消费点不校验——当前「同 spec 构建+消费」的接线下无错配路径，但不变式是信任的
- **修法**：`_generate_day_signals` 消费 cache 时校验 `features_ctx.benchmark_asset_id == spec.benchmark_asset_id`，错配即 raise（这是接线 bug 的信号，必须 fail-loud 而非 fallback）
- **测试**：构造错配（cache 空 benchmark + spec 有 benchmark）断言 raise + 不泄漏 benchmark 行

## owned_files

```
python/cquant/backtest_vector/engine.py           # 两处守卫（最小改动）
python/tests/unit/test_mf_features_precompute_equivalence.py  # 追加 2-3 用例
docs/plans/本卡验收勾选
```

## 验收

- [x] Datetime dtype → fallback legacy 路径（测试断言双路径一致）
- [x] benchmark 错配 → raise（fail-loud 测试）
- [x] 既有 33+ 邻域用例全绿（守卫零回归）
- [x] ruff/mypy 绿；全量 0 红（ps 错峰）；**CI 不得引入红**

## 追加（Lead 扩围，2026-12-16）：test_combo_e2e flake 根因+修复

- [x] combo flake 根因+修复+standalone 重跑绿——根因链（实证）：
      `Catalog.query` 的 `_observe_duckdb` 懒加载 api_server.routes.metrics
      → 包 `__init__` → `app.py` 模块级 `load_dotenv()` 把仓根 `.env` 的
      `CQUANT_RUST_ENGINE=1` 注入进程 → run 路由 rust 引擎（默认 sizing
      为发出集 1/n 剔负**不重归一**），与测试的 python oracle 推导模型
      （正强度集内 1/n **重归一**）系统性错位；是否污染取决于此前是否有
      查询触发该 import（「时过时不过」机制）。修复=fixture 钉
      `CQUANT_RUST_ENGINE=""`（setenv 空串双效：dotenv override=False 不
      覆写 + rust 判否）+ 回归用例锁 dispatch=off 与重归一语义。
      上报 Lead 立卡：①catalog.py metrics 懒加载 import 链（数据层拉起
      API 层进程引导——架构断层，本卡仅隔离未动）②rust 默认 sizing 与
      python oracle 重归一分歧（= R3-P2 上报② MF fills 37≠36 同根，rust
      子模块域）。standalone ×2 + 整文件 3/3 绿。

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`bc5f1e1` 含你的 R3-P2）；冻结区最小改动纪律；打分/tiebreaker/权重逻辑零触碰。
