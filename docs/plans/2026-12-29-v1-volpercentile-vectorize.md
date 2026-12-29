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

- [ ] 基线复杂度曲线 + 改造后实测（目标：3000×250×240 从不可行→分钟级内）
- [ ] 位级 `.equals()` + 黄金值锚全绿
- [ ] 全量 + 双门禁 + CI 持绿

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`5163ecf`）；指标语义零改动（只动计算形状）；ps 错峰（W1H/ML-2 worker 在途）；禁碰生产 catalog。
