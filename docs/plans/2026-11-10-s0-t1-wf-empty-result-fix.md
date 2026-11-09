# S0-T1 任务卡：Walk-Forward 滑窗空结果修复

> 建立：2026-11-10 · Team Lead 出卡（依据 `docs/research/2026-11-09-codebase-health-survey.md` §3 根因链）
> 执行者：backtest-engineer（主）+ platform-engineer（API 预校验部分）· worktree 隔离
> 门禁重点：G3 生产装配冒烟 · G4 配置面接线证据 · G5 异常显式化

## 背景（一句话）

短日期区间提交 WF 模式回测 → job「completed」但零 fold、无指标——切分失败被吞成合法空结果，全程无错误透出。

## owned_files

```
python/cquant/bt_analyzer/walk_forward_refit.py        # 切分与 fold 执行（主战场）
python/cquant/backtest_vector/run.py                   # _run_walk_forward / _persist_walk_forward_result
python/cquant/api_server/routes/backtests.py           # 提交时预校验（400 快速失败）
python/cquant/api_server/schemas/common.py             # WalkForwardConfig 死字段处理
python/tests/unit/test_walk_forward_backtest.py        # 重写为生产路径测试
python/tests/unit/test_wf_production_path.py           # 新增：G3 冒烟
web/src/components/strategies/BacktestRunModal.tsx     # 仅当 step_days/purge_window 有前端传参时需同步
```

## 任务项（已定方案，无需再决策）

1. **R1 修复 — 失败必须显式**：
   - 删除 `WalkForwardRefit.run()` 中对 `_split_dates` ValueError 的捕获-返回空结果路径（walk_forward_refit.py:385-398），让异常携带明确信息上抛：「区间 {start}~{end} 按当前配置（n_folds={n}, min_fold_days={m}）不可切分，至少需要约 {N} 个交易日」
   - `_persist_walk_forward_result`（run.py:817）增加守卫：`fold_results` 为空时 raise，不得落库 completed
2. **R2 修复 — 按交易日切分**：
   - `_split_dates`（walk_forward_refit.py:146）改为基于 `base_spec.prices` 的实际交易日序列切分，`min_fold_days`/`train_days`/`test_days` 语义统一为交易日；错误提示中的数字同样按交易日计算
3. **R3 修复 — 配置面接线**：
   - `window_type` **接线**：`WalkForwardRefit` 增加参数——`expanding`：每折 train 起点固定为区间起点；`sliding`：现行为（train 窗口滑动）
   - `step_days`、`purge_window` **标注 unsupported**：API 校验中拒绝非默认值并返回 400（消息说明暂不支持）；schema 注释标注 deprecated。先检查前端是否传参，传了则同步移除表单项
   - `train_ratio` 保持 0.7 默认值，但提升为 `WalkForwardRefit.__init__` 显式参数（本卡不暴露到 API）
4. **R4 修复 — 消灭死代码**：
   - 删除 `_generate_splits_static`（run.py:688-751）及 `test_walk_forward_backtest.py` 中对它的测试，用针对 `WalkForwardRefit._split_dates` 的新测试替代（覆盖 sliding/expanding/gap/短区间报错四类场景）
5. **R5 修复 — fold 失败透出**：
   - `_run_walk_forward`（run.py:594-597）收集失败 fold 的 `{fold_id, error}`；全部 fold 失败时 raise；部分失败时写入 run 记录（`gold_backtest_runs` 新增 `failed_folds_json` 列或复用 tags，二选一由执行者按 DDL 归位规范定，默认建议新列走 `sql/duckdb/` DDL）
6. **G3 冒烟测试**（`test_wf_production_path.py`，走真实装配，禁止注入 stub）：
   - 构造 fixture 价格数据 → `BacktestRunner.run(spec_with_walk_forward)`：
     - a) 正常区间 → run completed、`n_folds > 0`、`gold_wf_folds` 行数 == 成功 fold 数
     - b) 短区间 → 抛错（或 job failed），错误信息含「交易日」与所需最少数量
     - c) `window_type='sliding'` vs `'expanding'` → 切分边界可观测不同（断言 fold 边界日期不等）

## 验收标准（可机械判定）

- [ ] 短区间提交 WF → 明确失败，错误信息含所需最少交易日数（不再是空 completed）
- [ ] 正常区间 WF → completed 且 n_folds>0 且 gold_wf_folds 有行
- [ ] `grep -rn '_generate_splits_static python/cquant` 零命中
- [ ] `grep -n 'INTERVAL\|(end - start)' python/cquant/bt_analyzer/walk_forward_refit.py` 无自然日切分残留
- [ ] `conda run -n cQuanty pytest python/tests/unit -q` 全绿（含新增测试）
- [ ] G4 证据：`window_type` 字段→`WalkForwardRefit` 参数的接线 file:line 链写入变更报告
- [ ] 变更报告按角色定义格式提交，CHANGE.md 条目由 Lead 合并时记录

## 依赖与风险

- API 预校验需要交易日来源：用 `market_calendar` 或数据集实际日期，注意不引入循环依赖
- `failed_folds_json` 新列走 DDL 变更：遵守「DDL 归 `sql/duckdb/`」规范
- 兼容性：`_generate_splits_static` 为私有静态方法，无外部调用方（已核实仅测试引用），删除安全
- R6（每折 OOS 双跑的性能优化）**不在本卡范围**，留 S1

## 参考

- 根因链详情：`docs/research/2026-11-09-codebase-health-survey.md` §3（R1-R6 编号与本文一致）
- 切分语义对标：quant-handbook M5-18（Purged & Embargo）→ `docs/research/2026-11-09-landscape-and-references.md` §四
