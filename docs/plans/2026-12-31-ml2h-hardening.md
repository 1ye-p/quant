# ML-2H：ML 管道安全硬化（安全审查 8 项 MEDIUM 处置·ml 域 7 项）

> 创建：2026-12-31 · 派发：ml-engineer（worktree 隔离；ML-2 作者本人）
> 依据：ML-2 合并（`3174a12`）的安全审查——Lead triage 全部成立；**研究读数不受影响**（20 因子纯量价、标签未入 gold_factor_values），硬化面向未来
> 类型：加固卡（第 3 项跨域部分归 P1 卡）

## 七项处置（ml 域）

1. **标签列特征面排除**（#1）：`factor_names` 从 DB 拉取后过 `LABEL_COLS` 排除集；`MLDataset.from_catalog` 硬化——`labels` 装配时 `feature_names` 含 `target_name` 即 raise；selection/pipeline 入口 assert `target_col not in feature_names`
2. **run 唯一 model_version**（#2）：composite id 加 winner 名+run uuid（或先 delete 后 upsert 的窗口替换）；`ml2_importance_final` 同款 run-scoped；`evaluate_model_predictions` 改窗口内 delete+insert
3. **LIKE 通配符**（#4）：`model_version` 含 `%/_` 转义 + `ESCAPE '\'`，或改精确 fold id `IN` 枚举（后者更优——无解析面）；`ml2_baseline.fold_windows` 同步
4. **原子持久化**（#5）：daily+panel 行先全量校验有限性再单批 upsert（或同事务）；写前清该 model_version 评估窗内旧行
5. **post-gap 执法**（#6）：`after` 非空时 `post_gap >= horizon` 或显式 embargo 政策参数；结果进 SelectionReport isolation 摘要
6. **per-asset 成熟度校验**（#7）：按 `(asset_id, trade_date)` 实际标签成熟日（`shift(-H).over(asset_id)`）验证 max train maturity < valid_start；或显式限制声明（帧含 per-asset 缺口时拒绝/标记）——二选一，论证清楚
7. **客户端安全错误**（#8）：RuntimeError 文案去内部 `{exc}`（保留 `__cause__` 与 logger.exception）；routes 侧映射归 P1 协调

## 验收

- [ ] 七项各自：修复 diff + 测试（含先红后绿者标注）
- [ ] ML-2 基线脚本在新硬化下可复跑（读数一致性声明——id 变更后读数应不变）
- [ ] 全量 + 双门禁 + CI 红线

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`3174a12`）；防泄漏语义本身零放宽（只收紧）；ps 错峰（C2/P1 worker 在途）；禁碰生产 catalog。
