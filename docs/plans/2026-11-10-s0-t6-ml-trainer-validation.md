# S0-T6 任务卡：ML trainer 请求时白名单校验

> 建立：2026-11-10 · Team Lead 出卡（依据 `docs/research/2026-11-10-config-surface-audit.md` §1.3 风险#9）
> 执行者：platform-engineer · worktree 隔离 · 与 S0-T1 零文件冲突
> 门禁重点：G5 异常显式化（异步失败提前为请求时 422）

## 背景（一句话）

UI 的模型下拉来自 modelsCatalog（qlib_bridge/models.py，含 catboost/lstm/transformer/linear 等数十种），但 `/ml/jobs` 执行层仅支持 xgb/lgbm/xgb_clf 三种（ml.py:595-605）——用户选了不支持的模型，202 受理后异步失败，等半天换来 error。

## owned_files

```
python/cquant/api_server/routes/ml.py                    # 白名单常量化 + 请求时校验
python/tests/unit/test_ml_trainer_validation.py          # 新增测试
```

## 任务项（已定方案，无需再决策）

1. 把执行层实际支持的 trainer 列表提取为模块级常量（如 `_SUPPORTED_TRAINERS = {"xgb", "lgbm", "xgb_clf"}`），ml.py:595-605 的现有判断改为引用该常量（单一事实源，防止两处漂移）
2. 在 `submit_ml_job`（ml.py:233 附近）请求解析阶段校验 `body.trainer`：非白名单 → 422，错误信息明确列出支持项与用户传入值
3. 测试（TDD：先写「提交 catboost 应 422」的失败测试，再实现）：
   - a) 白名单内 trainer（xgb/lgbm/xgb_clf 各一）→ 202/受理
   - b) 白名单外（catboost、lstm、乱串）→ 422，错误信息含支持列表
   - c) 一致性测试：断言白名单常量与执行层判断使用的集合相等（防再次漂移）

## 验收标准（可机械判定）

- [ ] `conda run -n cQuanty pytest python/tests/unit/test_ml_trainer_validation.py -q` 全绿
- [ ] 提交非白名单 trainer 返回 422（不再 202 后异步失败）
- [ ] 白名单只在一处定义（ml.py 内 grep `_SUPPORTED_TRAINERS` 出现在校验与执行两处引用、定义一处）
- [ ] 相关单测子集全绿，无既有测试破坏

## 约束

- 不扩展 trainer 支持范围（那是后续工作，本卡只做诚实拒绝）
- 不改 modelsCatalog / TrainForm（UI 侧后续随 S0-T5 统一处理）
