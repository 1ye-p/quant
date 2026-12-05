# B2 任务卡：引擎性能 + 代码质量批

> 建立：2026-12-05 · DB 评估建议 + 历次 worker 发现的代码质量问题
> 执行者：backtest-engineer · worktree · 与 B1 并行（文件不重叠：本卡不动 tests/unit/）

## 任务项

### 1. prev_close O(N) 修复（DB 评估第一建议）

`engine.py:1496-1509` 逐日 tradability 扫描中 prev_close 为逐日全帧 filter+group_by——O(D×N)。
**修法**：数据加载后一次性 sort+shift 预计算 prev_close 列，日循环直接读取。5 年日线预计从 ~8 分钟降至 ~30 秒。
**验收**：现有全部测试不改且全绿（语义不变——prev_close 定义 S18 有闸门）；性能对比数据。

### 2. fills_persisted 成功路径写 true

现状：成功不写 tag（默认 absent = 成功），失败写 `false`。语义不完整。
**修法**：`_persist_fills` 成功后也写 `fills_persisted=true`（一行改动）。

### 3. UI optimization-report 404 清理

策略列表页每次刷新对每个策略请求 `/optimization-report` 全部 404（功能未实现）。
**修法**：策略列表组件不再轮询此端点（或在后端返回 204/空而非 404）。

### 4. CI 添加 maturin 构建 job

Rust 测试目前只在本地跑。CI 加一个 `rust` job：checkout + submodule init + maturin develop + cargo test。
**修法**：`.github/workflows/ci.yml` 扩展（参考现有 rust job 骨架，把 `|| true` 改为硬门禁）。

## owned_files

```
python/cquant/backtest_vector/engine.py          # prev_close 预计算
python/cquant/backtest_vector/run.py             # fills_persisted true
web/src/pages/StrategiesPage.tsx                  # 404 清理（或 api_server）
.github/workflows/ci.yml                          # maturin job
```

## 验收

- [ ] prev_close O(N)：性能对比数据 + 全测试绿
- [ ] fills_persisted=true 可见
- [ ] UI 不再产生 optimization-report 404 噪音
- [ ] CI rust job 硬门禁（非 `|| true`）

## 纪律：TEAM_DESIGN §3.7/3.8；开工先 merge main；与 B1 并行——勿碰 python/tests/unit/
