# P1H：horizon 守卫类别收口（自报绕过 + 非 WF 旁路——P1 安全审查残余）

> 创建：2027-01-02 · 派发：platform-engineer（worktree 隔离；P1 作者）
> 依据：P1 合并（`1f0ac17`）安全审查 2 MEDIUM——Lead triage 成立，本卡选**强修法**收口类别
> 类型：加固卡

## 两项处置（修法已定）

### 1. 注册表唯一（消灭自报绕过）

- `_resolve_label_horizon` 改 **registry-only**：`target_name` 不在 `KNOWN_LABEL_HORIZONS`（含命名约定解析的已知族）→ **422 拒绝**（不再接受任何自报 horizon 放行未知标签）——错误文案指明注册方法（labels.py 加一行）
- 自报值仅在**已知标签**上允许且必须 ≥ 注册值（现状保留）；`target_name`/`label_name` 加 `max_length`
- 依赖：ML-2H 的注册表（若未落 main，按 getattr 契约 + 现有命名约定族实现，注册表落地自动增强）

### 2. 非 WF 分支盖住（消灭旁路）

- `submit_ml_job` 的 else 分支（单次 train/valid split）：训练集尾部按 `_required_gap_calendar_days(horizon)` **保守剔除**（train 尾 trade_date + 所需日历日 ≥ valid_start 的行丢弃）+ `verify_split_isolation([(train, valid)], horizon)` 在 `trainer.fit` 前执法——保留单拆可用性而非 422
- `train_valid_test_split` 若本身支持 gap 参数则优先用之（报告说明选择）

### 测试

- 未知标签自报任意 horizon → 422（三端点）；已知标签低报 → 422（现状）
- 非 WF + tb_label 无剔除 → 拒/剔除后通过（断言剔除行数与首行日期）+ WF 侧既有 58 用例零回归
- 全量 + 双门禁 + CI 红线

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（`1f0ac17`）；与 ML-2H（ml_lab 域并行）零文件交集；ps 错峰；禁碰生产 catalog。
