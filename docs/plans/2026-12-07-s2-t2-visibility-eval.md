# S2-T2 任务卡：外部指标可见性 + custom_http 体验 + IC 评估适配

> 建立：2026-12-07 · 依据 S2 侦察报告 + 用户反馈（「市场级已通但我没找到」+「通用化接入」）
> 执行者：factor-engineer（主）+ platform-engineer · worktree
> 前置：S2-T1 已合并（identity factor 桥）

## 用户痛点

1. **「市场级已通但我没找到」**——功能存在但 UI 入口不直观
2. **「需要支持通用化接入」**——不只是活跃市值，任何外部指标都要能导入→引用→回测
3. **FactorSelector 不区分外部/内置**——全部显示 materialized，用户分不清数据来源

## 任务项

### 1. `/factors/available` 外部指标徽标

- `routes/factors.py` 的 available 端点：为来自 `silver_external_indicators` 的因子标注 `status='external'`（而非统一的 materialized）
- 前端 FactorSelector/FactorBadge 组件消费该字段显示「外部」徽标
- i18n 双语键

### 2. UI 导入向导增强

- `ExternalIndicatorsImport.tsx`：增加 custom_http 源类型的创建表单（当前可能只有 CSV 路径的 UI）
- 表单字段：URL 模板 + 方法 + 认证头（headers key-value 编辑器）+ 提取规则预览
- 创建后跳转到 refresh 管理页（查看拉取历史/手动刷新）
- **「快速开始」引导**：新建指标时的三步向导（选择源类型 → 配置 → 预览导入）

### 3. 外部指标管理页

- 列出全部 `silver_external_indicators` 的 indicator_key（含来源 csv/custom_http/builtin、最新值、覆盖日期范围）
- 操作：手动 refresh（custom_http）、查看数据预览、删除
- 端点：`GET /external-indicators` + `DELETE /external-indicators/{key}`

### 4. IC 评估适配

- `factorlab` 的 IC 计算路径确保外部指标（identity factor）与内置因子走同一评估管道
- `/factors/{name}/ic` 端点对外部指标可用（当前应该已通因 S2-T1 桥，需验证+补测试）
- UI IC 趋势图对外部指标正常渲染

### 5. 市场级使用引导

- Web UI 新增「外部指标使用指南」页面或在导入成功后显示 tip：
  - 市场级 → DSL regime 引用示例
  - 个股级 → sort_factor/因子组合引用示例
- 可以是简单的静态文档页或 dialog

## owned_files

```
python/cquant/api_server/routes/factors.py             # available 徽标
python/cquant/api_server/routes/datasets.py            # external-indicators CRUD
web/src/components/indicators/ExternalIndicatorsImport.tsx  # 向导增强
web/src/components/indicators/ExternalIndicatorsPage.tsx    # 管理页（新增或已有改造）
web/src/components/strategies/FactorSelector.tsx        # 徽标消费
web/src/i18n/locales/zh-CN.json + en-US.json            # 双语键
python/tests/unit/test_external_indicator_visibility.py # 新增
```

## 验收

- [ ] `/factors/available` 外部指标显示 `status='external'`
- [ ] UI FactorSelector 显示「外部」徽标
- [ ] custom_http 创建/管理 UI 可用（URL+headers+预览）
- [ ] 外部指标管理页（列表/refresh/预览/删除）
- [ ] IC 评估对外部指标可用（端点+测试）
- [ ] 导入成功后显示使用引导
- [ ] 相关测试全绿 + i18n 双语同步

## 约束
TEAM_DESIGN §3.7/3.8；开工先 merge main；禁碰生产 catalog
