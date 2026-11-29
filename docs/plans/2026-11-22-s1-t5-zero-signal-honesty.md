# S1-T5 热修卡：零信号诚实化 + 指数池修复（用户实测反馈驱动）

> 建立：2026-11-22 · 依据 Team Lead 对用户 run `f22822a7` 的 API 尸检 + 本地复现
> 执行者：backtest-engineer（主）· worktree 隔离 · 插队热修（bug fix 属稳定性授权范围）
> 门禁重点：G5 异常显式化（本卡全部条目都是它的化身）

## Lead 已证实的事实（直接引用，勿重复调查）

1. 用户 WF run `f22822a7`（BreakoutPullback / idx_hs300 / 2024-01~08）：3 折全零指标 + 父记录 completed；**折内 run 实际 status=failed 且 error_message 恒空**
2. **引擎吞零信号异常**：engine.py:980 `raise ValueError("Strategy produced no signals...")` 被内部 catch → 退化零结果继续持久化（Lead 本地复现实证，见下）
3. **零信号与 universe 无关**：API A/B 对照——universe=`all` 全市场同窗口同样零交易失败（run `3a62c979`，无组合快记录）；universe=`idx_hs300` 单跑则在更早处报 `"trade_date" not found`（job `0cc804c3`）
4. `resolve_universe` 的 "index" 分支（universe.py:158-168）：查询异常 `except: return None` = **静默回退全市场**；成分股表 `meta_index_constituents` 无导入管道，大概率空/缺
5. `/factors` 预览端点忽略日期参数（只回 max(trade_date) 100 行）——覆盖度不可诊断
6. Lead 本地复现 harness：/tmp/repro_idx.py（MagicMock catalog + DuckDB 内存表）——注意它走的是 no-signals 退化路径，**没有**走到 trade_date 崩溃；后者需要真实 Catalog 类 + 文件库复现

## 任务项（已定方案）

1. **零信号显式化**（engine.py）：no-signals 异常不再吞——run 置 failed + error_message=`策略在窗口 {start}~{end} 内未产生信号（常见原因：①因子数据未覆盖该窗口 ②策略门槛条件未满足）`；测试：零信号 fixture → run failed + 消息可查
2. **WF 父记录诚实聚合**（run.py `_run_walk_forward`）：fold 的 `_run_single` 失败要么上抛使父 failed，要么计入 failed_folds 且 aggregated_metrics 拒绝全零 completed（选：单折失败计入 failed_folds_json 并在 summary 标 degraded；全折失败 → 父 failed）
3. **error_message 落库**：job 的错误串同步写 run 行（现在只有 job 有）
4. **idx_* universe 修复**（universe.py）：
   - 删除 `except: return None` 静默回退——表缺失/空 → 显式 `ValueError("指数 {index_code} 成分股数据未导入——请先执行成分股导入或改用 all/sse/szse")`（API 层转 422）
   - 用**真实 Catalog 类 + 文件型 DuckDB** 复现 `"trade_date" not found` 并修复（Lead 的 mock 复现未触达——差异可能在真实 query 链路；拿到确切栈后在报告贴出）
   - `GET /datasets/universes` 的 idx_* 条目带 `data_available` 状态（查表行数），UI 侧后续消费
5. **因子覆盖诊断端点**（factors.py）：`GET /factors/coverage?factor_name=&start_date=&end_date=` → {rows, min_date, max_date, distinct_dates}；/factors 预览端点尊重日期参数（忽略即 bug）
6. **零信号根因结论**：用 5 的新端点 + production-like fixture，给出 BreakoutPullback 2024-07~08 零信号的代码侧结论（因子窗口 or 策略门槛）；生产数据侧给用户一条自助 curl（重启 server 后可跑）

## owned_files

```
python/cquant/backtest_vector/engine.py            # 零信号显式化
python/cquant/backtest_vector/run.py               # WF 聚合 + error_message
python/cquant/backtest_vector/universe.py          # idx 修复 + 静默回退删除
python/cquant/api_server/routes/backtests.py       # 422 转换
python/cquant/api_server/routes/factors.py         # coverage 端点
python/cquant/api_server/routes/datasets.py        # universes data_available
python/tests/unit/test_zero_signal_honesty.py      # 新增
python/tests/unit/test_index_universe.py           # 新增
```

## 验收标准（可机械判定）

- [ ] 零信号 fixture → run failed + error_message 含「未产生信号」
- [ ] 全折失败 WF → 父 failed；单折失败 → failed_folds_json 记录且不再呈现全零 completed
- [ ] idx 预设缺数据 → 422 含导入指引；`grep -n 'except Exception:\s*$' universe.py` index 分支无静默 return None
- [ ] "trade_date" not found 已复现并修复（报告贴栈）
- [ ] /factors/coverage 可用且预览端点日期参数生效
- [ ] 相关测试全绿

## 约束

- 不碰用户生产 catalog/server（Lead 负责重启后的生产验证）；TEAM_DESIGN §3.7/3.8 照旧
- 引擎改动仅限零信号路径；语义级改动停下上报
