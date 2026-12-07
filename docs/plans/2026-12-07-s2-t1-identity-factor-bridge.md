# S2-T1 任务卡：个股级外部指标 → identity factor 桥

> 建立：2026-12-07 · 依据 S2 侦察报告（docs/research/2026-12-07-s2-indicator-landscape.md）
> 执行者：factor-engineer · worktree
> 核心目标：让 `sort_factor='compass_active_cap'` 从零信号变为可用

## 背景

外部指标数据成功导入 `silver_external_indicators` 后就死在那里——策略/打分/ML 的唯一特征面是 `gold_factor_values`，不知道外部指标的存在。本卡打通这座桥。

## 方案（已定，侦察报告 §5.1）

以 ValuationFactor 为模板（`_column` 一根列名即成因子）：

### 1. 物化侧：`factorlab/dag.py` materialize 加载外部指标
- `_load_external_indicators(catalog, dataset_version, start, end)` → 返回 DataFrame 或 None
- 读取 `silver_external_indicators WHERE available_date <= end_date`（PIT 截断——**不是 trade_date**）
- 输出列：`asset_id, trade_date, factor_name(=indicator_name), value`

### 2. 因子注册：catalog 扫描自动注册 identity factor
- `_ensure_factor_catalog` 扫描 `silver_external_indicators DISTINCT indicator_name` → 自动注册为 custom factor（status='external'）
- `ExternalIndicatorFactor(factor_name, column)` 仿写 `ValuationFactor`——evaluate 时从 `ctx.extra['external']` 读取

### 3. 物化管道：external indicators 并入 gold_factor_values
- materialize DAG 中，如果有 external indicators，追加到 gold_factor_values 写入
- feature_set_version 机制不变——外部指标与内置因子共享同一 version

### 4. 三个实现坑（侦察已标注）

**坑 1——fingerprint 缓存失效**：当前 fingerprint 只算 silver_prices_1d 的 MAX(trade_date)。外部数据更新后缓存不失效。**修法**：fingerprint 加 `silver_external_indicators` 的 MAX(available_date)。

**坑 2——PIT 截断语义**：外部指标的 PIT 是 available_date（公告日）而非 trade_date。materialize 时用 `available_date <= end_date` 截断，但 factor value 的 trade_date 对齐到数据自身的 date 列。**测试**：构造 available_date > end_date 的行 → 断言被截断。

**坑 3——DSL 命名**：放弃 spec 里的 `ext.` 前缀方案。裸 factor_name 直接进 DSL 白名单（`_dsl_validation_context` 自动收录 `gold_factor_values DISTINCT factor_name`）。**测试**：`compass_active_cap` 可在 DSL 表达式中直接引用。

## owned_files

```
python/cquant/factorlab/dag.py                          # _load_external_indicators + materialize 扩展
python/cquant/factorlab/factor.py                       # ExternalIndicatorFactor 类
python/cquant/factorlab/catalog.py                      # 自动注册 + fingerprint 扩展
python/cquant/strategy_dsl/validation.py                # DSL 白名单自动收录（如需改）
python/tests/unit/test_external_identity_factor.py      # 新增
python/tests/unit/test_factor_catalog.py                # 扩展
```

## 验收

- [ ] 导入个股级外部指标 → materialize → `gold_factor_values` 含该 factor_name
- [ ] `sort_factor='compass_active_cap'` → 回测产生信号（非零信号）
- [ ] PIT 截断：available_date > end_date 的行被排除
- [ ] fingerprint 缓存：外部数据更新后 materialize 重算（非读旧缓存）
- [ ] DSL 表达式：`compass_active_cap > 1000000000` 可直接引用
- [ ] `/factors/available` 含外部指标（status='external'）
- [ ] 相关测试全绿

## 约束
TEAM_DESIGN §3.7/3.8；开工先 merge main；禁碰生产 catalog
