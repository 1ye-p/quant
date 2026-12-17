# D1：分钟摄取限价预计算舍入 flake 根因收口（CI 最后一红）

> 创建：2026-12-17 · 派发：data-engineer（worktree 隔离）
> 症状：`test_minute_ingest.py::TestMockEndToEnd::test_limit_columns_precomputed_from_rules` —— CI run `53f701e` 红（**当前 CI 唯一失败**）；270a32e 时 CI 绿、本地多次「时红时绿」（R3-P2/R3-P2D 两批 worker 均上抛过）
> 类型：预存 flake 根因收口（datahub 域）

## 已知证据（两例同型）

| 观察 | 实测 | 期望 |
|---|---|---|
| R3-P2D 批（本地全量） | 10.76 | 10.75 ± 0.006 |
| CI run 53f701e | 15.8 | 15.79 ± 0.006 |

共性：**恰好差 1 分（0.01）、方向恒向上**——典型的 `.xx5` 边界舍入模式分歧。

## 待查假设（按优先序）

1. **舍入模式分歧**：管道侧限价计算（polars `round(2)`/duckdb `ROUND`——half-away-from-zero 或 half-even 视实现）vs 测试期望构造（Python `round()`——banker's half-even）在 `.xx5` 精确边界上分道；而乘积（prev_close×1.05）是否恰好落在边界由浮点表示决定 → 「时红时绿」
2. 管道侧取的 prev_close 来源（当日 vs 前日锚）偶发错位 ±1 分
3. mock 数据生成顺序敏感（与前证「顺序敏感」定性交叉验证）

## 修法方向（卡内裁决）

- A股限价语义=**四舍五入到分（ROUND_HALF_UP）**——两侧统一用 `Decimal.quantize(Decimal("0.01"), ROUND_HALF_UP)`（或等价显式实现），管道与测试同源
- mock 数据**保留**边界值用例（.xx5 精确边界专测）——这正是该 flake 的价值
- 修后：单例 + 全量 + 顺序乱跑（`-p no:cacheprovider` 随机序）多轮验证稳定

## owned_files

```
python/cquant/datahub/pipelines/minute_ingest.py（或限价预计算所在模块）
python/tests/unit/test_minute_ingest.py
docs/plans/本卡验收勾选
```

## 验收

- [x] 根因实证（复现脚本：构造 .xx5 边界 prev_close 双侧对照）
  - 机制：测试期望 `Decimal(str(2 - 1.10))` = `Decimal("0.8999999999999999")`（float 减法毒化）vs 管道 rules 层精确 `Decimal("0.90")`；prev_close 末位 5 美分 → `pc×0.9` 精确半分 tie → 恒差 0.01、管道侧向上
  - 三例全对上：seed=2 复现 `[22.82] vs [22.81±0.006]`（pc=25.35→22.815）；CI 15.8 vs 15.79（pc=17.55→15.795）；R3-P2D 10.76 vs 10.75（pc=11.95→10.755）——全为主板 down 侧（`2-1.20=0.8` 干净 → 创业板永不红）
  - 端到端复现：f4b331a 一次性 worktree（/tmp/prefix_d1_f4b331a）PYTHONHASHSEED=2 → 红，签名同 CI
  - 次生语义缺陷：两侧原默认 ROUND_HALF_EVEN ≠ A 股四舍五入（15.785→HALF_EVEN 给 15.78，交易所语义 15.79）
- [x] 修复后边界用例 + 既有用例全绿；乱序多轮稳定
  - 新增 `test_limit_rounding_half_up_at_cent_boundary`（确定性 .xx5 构造，不经 mock hash）：14.35→15.79/12.92、17.55→19.31/15.80、首日 NULL
  - 种子扫描：修复前 seed 0-11 中 seed=2 红；修复后 12 种子 + 扩面 32 种子（终态代码重扫）全绿，每轮进程级 hash 重加盐
- [x] 全量 + 双门禁绿；**CI 转绿（本卡是当前 CI 唯一红——合并即全绿）**
  - 全量 unit 0 红；ruff All checks passed；mypy（Q1 钉版）通过
- [x] CHANGE.md 条目（2026-12-17 D1 节）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`53f701e`）；market_calendar 的限价规则层若涉及则只改舍入实现不动规则阈值；CI 红线；禁碰生产 catalog。
