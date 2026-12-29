# V1：vol_percentile 生产向量化（L2 真数据就绪度卡）

> 创建：2026-12-29 · 派发：data-engineer（worktree 隔离）
> 依据：L2-T2 风险①（worker 上抛）——`vol_percentile` 前史 join O(分钟数×N)，测试规模零感知但生产全市场 2 年量级不可行；模块 docstring 已留性能注记
> 定位：**L2 真数据解锁前修好，凭证到位零等待**

## 任务项

1. 基线：合成大帧（如 3000 资产×250 日×240 bar）实测当前复杂度曲线，定改造目标
2. 向量化：滚动分位/前史比较改 Polars 全帧表达（`rolling_quantile`/`rank().over()` 类——避免逐资产逐分钟 Python 循环与 join 放大）
3. **位级等价闸门**：向量化前后 vol_percentile 值 `.equals()`（平均秩语义、`<` 与 `=` 区分、边界 NaN/skip——L2-T2 黄金值用例是现成锚）
4. L2-T2 邻域回归 + 全量 + 双门禁 + CI 红线

## owned_files

```
python/cquant/datahub/pipelines/l2_indicators.py
python/tests/unit/test_l2_indicators.py（黄金值扩充大帧对照用例）
docs/plans/本卡验收勾选
```

## 验收

- [x] 基线复杂度曲线 + 改造后实测（目标：3000×250×240 从不可行→分钟级内）
  - 曲线（市场级分钟长表，window=5，2026-12-29，负载注记：QA 波次间歇）：
    旧 join 0.021s@10日 → 1.90s@250日 → 8.76s@500日（**随保留天数二次增长**，
    峰值 RSS @500日 ≈ 4.97GB——join 中间物 30M 行全量物化后才过滤窗口；
    外推 1000 日 ≈ 20GB > 本机 16GB，多年级回补 OOM 即「不可行」的实体）；
    新宽矩阵 0.35~0.47s 全程平坦（峰值 RSS @500日 ≈ 215MB），150 日处交叉
  - 生产形状 3000 资产 × 250 日 × 240 bar = **180,000,000 px 行：新实现全程
    11.09s**（主导成本 = 180M 行 group_by(ts) 线性扫描，向量化后 S4 计算本体
    <0.5s）——「分钟级内」达标；行数对账 59,760 written + 240 skip =
    60,000 distinct 分钟（expected 恒等式成立）
- [x] 位级 `.equals()` + 黄金值锚全绿
  - 旧 join 实现逐字保留为测试内参照 `_vol_percentile_join_reference`
    （test_l2_indicators.py），新实现与参照在：20 随机帧 × window∈{1,3,5,8}
    （tie/NaN 传播/缺格全覆盖）+ 120 日 × 240 bar 大帧 + 全 tie/NaN 尾部 +
    window=0 退化端点，输出与 skip 双向 `.equals()` 位级全绿（Polars NaN==NaN
    视等语义两实现共用同一比较内核）；既有黄金值用例（[0.0,0.0,0.75,0.5]
    平均秩语义 / 全 tie=0.5）原样通过；bench 曲线每点附位级校验 EQUAL
- [x] 全量 + 双门禁 + CI 持绿
  - 全量 `pytest python/tests/unit -q`：**2913 passed / 0 failed（exit 0）**，
    coverage 68.56% ≥ 60% 门禁（2908 基线 + 本卡 5 个新等价用例；
    ps 错峰执行——QA 波次清场后独跑）
  - 双门禁：ruff check 2 文件 All checks passed + format 已应用；mypy
    `l2_indicators.py` 0 issues
  - CI：本卡只动 datahub 管道与单测（回测/装配路径零触碰），红线由
    Lead 合并后 CI 触发核（ML-1 先例同款约定）

## 结果记录（2026-12-29）

- 实现：`_compute_vol_percentile` 改 (交易日 × 时刻) 宽矩阵 pivot + K=window
  次 `shift` 元素级比较（O(天数×时刻×window)，无 join 放大、无跨块浮点规约
  ——R3-P2D 教训免疫面）；等价性三锚：同一 Polars 比较内核 / null 单元格 ⟺
  缺格（`_amt` 经 group_by sum 恒非 null 的不变量）/ 宽矩阵行序 = 旧 day_rank
- bench 陷阱留痕：conda editable 安装指向主仓库——`python /tmp/xxx.py` 里
  `import cquant` 会静默拿到旧实现（首轮 bench "new" 实为旧代码，已用
  `sys.path.insert(0, worktree/python)` + 模块路径断言纠正后重跑）；pytest
  不受影响（报错行号 546 = worktree 新实现独有 semi-join 缺陷，实证解析正确）

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`5163ecf`）；指标语义零改动（只动计算形状）；ps 错峰（W1H/ML-2 worker 在途）；禁碰生产 catalog。
