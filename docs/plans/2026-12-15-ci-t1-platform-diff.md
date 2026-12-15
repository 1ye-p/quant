# CI-T1：CI 平台差异用例收口（qlib 缺席适配 + 三个疑难用例）

> 创建：2026-12-15 · 派发：platform-engineer（worktree 隔离）
> 背景：CI Unit Tests 首次真正执行（此前被 lint/mypy 连环挡住数周），在 Linux 全新环境暴露 17 例失败
> 注：rust parity ~32 例（CQUANT_RUST 扩展缺失连坐）由 Lead 的 ci.yml 修复（python job 补构建 cquant_py），**不在本卡范围**

## 失败清单（run 300/301 实录）

### A 组：qlib 缺席（12 例，修法已定向）

- `test_qlib_routing.py` TestStorageFactory ×8 + TestInitMultiSource ×3 + TestBridgeImports ×1：CI 未初始化 lib/qlib 子模块也未安装 → ImportError/ModuleNotFoundError
- `test_qlib_bridge_compat.py::test_qlib_available_is_true_when_installed`：qlib 不在却断言 available==True
- `test_qlib_evaluation.py` ×2 + `test_qlib_bridge_evaluator.py` ×1：qlib 缺席 → None 返回链

**修法（B1 vibe 先例）**：测试改为「与子模块实际存在一致」——qlib 可导入才跑实质断言，缺席则 skipif 带原因（保本地全量覆盖，CI 上跳过不算欠账：在 CI 没装 qlib 是显式决策而非疏漏）。`test_qlib_available_is_true_when_installed` 改为 available==本地实际状态的双向断言。**不要**在 CI 安装 qlib（重依赖+编译坑，成本不成比例）。

### B 组：三个疑难（需本地复现定位，禁止拍脑袋改断言）

1. `test_ext_indicator_refresh_api.py` TestSyncDef ×3：**StopIteration**（本地绿 CI 红）
2. `test_external_indicator_visibility.py::test_ic_compute_external_factor`：IC 计算报 `'float' object has no attribute 'shape'`（本地绿 CI 红）
3. `test_realtime_connector.py::test_missing_fields_use_defaults`：缺字段默认 0.0 变 **nan**（`assert nan == 0.0`；嫌疑：`or 0.0` 惯用法对 nan 失效——nan 是 truthy；这可能是在 CI 输入分布下暴露的**真 bug**，修代码加回归用例，不是改测试迁就）

定位方法：三文件隔离跑 + 全量跑对照（预存顺序敏感 flake：test_minute_ingest::test_limit_columns_precomputed_from_rules）；构造差异变量（Linux/macOS 不可换，但可检查：路径/locale/tz/空迭代器输入/数据序）；若确认为真 bug，修复 + 回归测试并在报告标注根因链。

## owned_files

```
python/tests/unit/test_qlib_routing.py
python/tests/unit/test_qlib_bridge_compat.py
python/tests/unit/test_qlib_evaluation.py
python/tests/unit/test_qlib_bridge_evaluator.py
python/tests/unit/test_ext_indicator_refresh_api.py
python/tests/unit/test_external_indicator_visibility.py
python/tests/unit/test_realtime_connector.py
python/cquant/（仅当 B 组定位为真 bug 时的最小修复）
docs/plans/本卡验收勾选
```

## 验收

- [x] A 组：qlib 缺席时 skipif 带原因；本地（qlib 在）实质断言全绿（49 例；ci-sim 无 qlib 环境 26 skip 带因 0 红）
- [x] B 组三案：根因结论 + 修复（或「确属平台不可复现」的论证 + 防御性修复）+ 回归用例（三案全部本地复刻环境坐实根因：B1 fastapi 0.168/starlette 1.10 `_IncludedRouter` 拓扑、B2 silver DECIMAL 列→scipy 1.18 object 路径、B3 pandas 3.1.2 str-dtype nan；详见 CHANGE.md 2026-12-16 条目）
- [x] 全量单测 0 红（本地，evaluation.py 改后终跑：exit 0 / lastfailed 空 / coverage 68.09% ≥ 60）+ ruff/mypy（Q1 钉版，全树同 CI 口径：391 文件 Success）绿
- [x] 跑全量前 ps 查并发错峰
- [x] 报告含：每案根因链 / 修改 diff 摘要 / CI 预期（哪些失败消失）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（Lead 正在推 ci.yml 变更）；禁止改断言迁就失败（除 A 组的 skipif 语义化改造）；冻结区零行为改动；禁碰生产 catalog。
