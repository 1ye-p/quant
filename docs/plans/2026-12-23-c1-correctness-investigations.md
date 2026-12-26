# C1：正确性悬案调查批（signal_details 跨引擎置换 + snapshot 浮点漂移）

> 创建：2026-12-23 · 派发：backtest-engineer（worktree 隔离）
> 依据：R3-P0 worker 上抛的两个预存问题（2026-12-12 至今未立案）——正确性悬案不该再挂
> 类型：调查卡（根因优先，修复随案）

## 悬案一：signal_details python↔rust 跨引擎置换差异

- **症状**（R3-P0 实测）：同值集的明细行分布在不同资产上（同 run 内 python vs rust 引擎对照）
- **嫌疑方向**：detail 捕获时点不同（两引擎的截面上报顺序/窗口）；tie 序在两引擎的分歧；或 rowid 写序差被误读为内容差（先排除这种平凡解释——ORDER BY 后比对）
- **方法建议**：A/B 双引擎同 run 对照 → 明细表 ORDER BY 全键后 diff → 若真置换，定位捕获点代码路径

## 悬案二：snapshot 表 run-to-run 浮点漂移

- **症状**（R3-P0 实测）：同代码同种子两次运行，portfolio_snapshots 等快照表数值漂移（DSL 评分/NAV 浮点累加顺序效应嫌疑）
- **嫌疑方向**：POLARS_MAX_THREADS chunk 分部求和（R3-P2D 已证实同机制！）/ dict/set 迭代序进入累加 / 时间戳参与计算
- **方法建议**：固定线程池 + 固定种子的双跑矩阵定位判别量；漂移若 ULP 级→记档定性（良性）；若可观察级→修
- **注意**：R3-P2H 的 A/B 对照设计（免疫浮点漂移的比对法）是现成参照

## 交付与验收

- [x] 两案各自：根因结论（或「已排除平凡解释后的实证边界」）+ 修复（若应修）+ 回归钉
- [x] 结论入 R0 决策点清单（若属语义边界——如「快照浮点序不保证」应显式裁决记录）
- [x] 全量 + 双门禁 + CI 红线
- [x] CHANGE.md 条目

## 结果（2026-12-26 · backtest-engineer，429 中断后续跑收口）

**工具**：`scripts/c1_cross_engine_probe.py`（真实 BacktestRunner.run 装配 → 每 run
独立临时 catalog → 按 run 过滤 + 全键 ORDER BY dump，浮点 float.hex 全精度 + 每表
sha256 digest；`compare` 子命令做逐键/逐列分类——含悬案一专属的「值集 vs 资产
归属」分解）。

### 悬案一：根因 = S64 era 内核 sizing 分歧（已被 R4 修复）；「置换」系误读

- **平凡解释先排除**：固定环境（PYTHONHASHSEED=0 × POLARS_MAX_THREADS=12 ×
  独立进程）下今日代码双引擎 8 表 digest 全等（MF 500×250 / DSL 500×250 /
  DSL 5000×500 / DSL 60×40）——rowid 写序差不构成内容差（R3-P5 已证的良性面），
  今日无任何可复现分歧。
- **era 复现（决定性）**：`git archive b3633bf`（R3-P0 时代 Python）+ 子模块
  `7a9686e` 构建 era wheel 于隔离 venv（不污染共享环境）+ **MF 20 资产 ×
  top_n=50**（default sizing，负强度必然进入——R4 闸门矩阵当时的缺口正是
  「fixtures 全用等权正强度」）：rust vs python 的 signal_details/positions/
  fills/snapshot 全分歧。
- **分歧分解（悬案一核心答案）**：同 180 行、键集/行序全等、
  **score/rank/action/factor_scores_json 零差异、`asset_score_pairs_equal`
  =true、`days_with_action_displacement`=0**——差异仅在 `prev_weight/
  new_weight` 数值列，比值恰为 S64 特征（python 正强度集 1/n 重归一 0.1 vs
  rust 发出集 1/n 剔负不重归 0.05，20 资产 10 正）。**不是** detail 捕获时点差
  （两引擎 detail 共用 `_generate_day_signals` + read-after-clear 块，全部
  实验中 detail 列恒等）、**不是** tie 序分歧、**不存在资产置换**——R3-P0 的
  「同值集分布在不同资产上」是对权重数值列分歧的误读（分数值集恰好全等，
  权重列差被读作「行分布差」）。
- **修复状态**：根因即 R0 S64（R4 @`0b6cc42` 已修），本卡无需新修；今日同口径
  （MF 20×60）双引擎与 era-python oracle 三方 digest 逐位一致。
- **回归钉（闸门矩阵补缺）**：`python/tests/unit/test_c1_persisted_table_parity.py`
  ——R4 的 parity 钉在引擎级 result 对象；本钉补 **G3 落盘表层**（R3-P0 的
  实际观察面）：S64 暴露面 fixture（20 资产 × top_n=50，负强度暴露由
  「首持仓日持仓数 < 资产总数」先决断言自证，防 fixture 漂移后空洞通过）上
  断言双引擎 gold_bt_signal_details/positions/fills/snapshot 族逐行逐值
  位级一致 + dispatch 非即红（G5）。**先红后绿自证**：era 内核 venv 下本钉
  红（signal_details 跨引擎不一致=悬案一症状复现），当前内核绿。

### 悬案二：实证边界 = 受控环境不存在 run-to-run 漂移；「快照浮点序不保证」被否决入册

- **双跑矩阵 11 格全稳定（位级，含 ULP 级为零）**：跨进程 ×2（hash=0）、
  hash 随机 ×2、POLARS_MAX_THREADS 12↔4、同进程双跑 × {MF, DSL} ×
  {500×250, 5000×500, 20×60} × {python, rust} × {今日代码, era 代码}——
  R3-P2D 的 chunk/ulp 机制在回测落盘面不触发（MF 的 rechunk 收敛 +
  DSL 打分面对池大小不敏感，5000×500 实测 12 vs 4 全等）；dict/set 迭代序
  （hash 种子）不进入任何累加路径。
- **R3-P0 时代观察的最佳解释**：era 引擎翻转（`.env` CQUANT_RUST_ENGINE=1
  经 load_dotenv import 链随调用序注入进程——R3-P2H 2026-12-16 实证该机制
  存在于当时进程面）× S64 era 内核分歧 → 同代码两次运行引擎不同 → 快照级
  数值差（rel 50% 量级，非 ULP）。两因子均已闭合：R4（sizing 对齐）+
  A2 @`24560f2`（load_dotenv 收敛到 env_bootstrap 进程入口唯一合法点，
  数据层查询不再拉起 API 层 dotenv 副作用）。
- **R0 裁决（决议 ⑥ / 新 S65）**：落盘表 run-to-run **位级可复现为规范**，
  观测到漂移即按 bug 立案——「快照浮点序不保证」类语义豁免被显式否决
  （这正是本卡要求的「若属语义边界则显式裁决」的反向结论：不属边界，是
  不变式）。非确定面仅限 run 级随机键列（run_id/fill_id/decision_id/
  created_at/物理写序），ORDER BY 全键读数不受影响。
- **回归钉**：同文件第二钉——同配置同进程双跑，六落盘表逐位一致 +
  run_id 独立性断言。

### 交付物清单

- `scripts/c1_cross_engine_probe.py`（判别探针，era 复现用法在模块 docstring）
- `python/tests/unit/test_c1_persisted_table_parity.py`（双回归钉，era 内核
  先红后绿自证）
- R0 清单：S65 新增 + S64 补 C1 实证链 + 决议表 ⑥
  （docs/research/2026-12-02-r0-semantic-inventory.md）
- 本卡结果节 + CHANGE.md 条目
- 判别 dump 留档（本地 gitignored `artifacts/c1/`；era 四组决定性 dump 的
  digest 已录入上文）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`51d3f49`）；冻结区纪律（修复若涉语义须先补 R0 裁决）；ps 错峰；禁碰生产 catalog。
