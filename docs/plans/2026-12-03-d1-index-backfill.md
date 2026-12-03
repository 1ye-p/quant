# D1 数据卡：宽基指数行情回填 + 成分股导入（akshare）

> 建立：2026-12-03 · 依据：idx_* universe 因 `meta_index_constituents` 空而 422（S1-T5 显式拒绝）；benchmark SSE:000300 仅覆盖 2025-02-05 起（部分覆盖 → 指标 null）。用户已批（队列②），**前置：生产备份确认落盘**
> 执行者：data-engineer · worktree · 生产导入由 Lead 复核数据量后执行（dry-run 先行）

## 数据源（akshare，已定）

- **指数日线**：`index_zh_a_hist`（symbol：000300/000905/000852/000001/399001/399006/000688——对应 UNIVERSE_PRESETS 全部 idx_* + benchmark 默认）
- **成分股**：`index_stock_cons_csindex`（中证系 300/500/1000）+ `index_stock_cons`（上证/深证系兜底）
- 注意 akshare 接口版本差异：worker 先探测实际可用接口名与返回 schema，报告记录

## 任务项

1. **导入器**（datahub 领域实现）：
   - 指数行情 → `silver_prices_1d` 兼容行（asset_id=`SSE:000300` 形态、OHLC/volume/amount、adj_factor=1.0、is_suspended=false、复权列空），回填 **2024-01-01 至今**，幂等 upsert（与既有 2025-02-05 后数据并存：以 akshare 全量覆盖式 upsert，重复行以新数据为准）
   - 成分股 → `meta_index_constituents`（index_code 无前缀形态如 `000300`、asset_id 规范化 SSE:/SZSE:、entry_date、is_current=true，全量替换式导入——历史批次不保留，当前无 PIT 需求）
2. **入口**：CLI 子命令 `python -m cquant.cli.main index-import [--start 2024-01-01] [--dry-run]` + `POST /api/v1/datasets/index-import`（异步 job，复用既有 job 框架；交易端点纪律不适用——数据导入非交易）
3. **dry-run 模式**：不写库，输出报告（每个指数：行数/日期范围；成分股：每指数条数/样例）——**Lead 持此报告向用户通报后才执行生产导入**
4. **测试**（tmp catalog）：导入→断言行数/日期覆盖/asset_id 规范/幂等重跑零重复；网络失败→显式错误（G5）
5. **导入后验证命令**（生产执行后跑）：`GET /datasets/universes` idx_* `data_available=true` + `asset_count>0`；新回测 beta 非 null

## owned_files

```
python/cquant/datahub/connectors/akshare_connector.py   # 扩展或旁挂 index 源
python/cquant/datahub/pipelines/index_importer.py       # 新增
python/cquant/cli/main.py                               # 子命令
python/cquant/api_server/routes/datasets.py             # POST 端点（可选，CLI 优先）
python/tests/unit/test_index_import.py                  # 新增（网络 mock）
```

## 验收

- [ ] dry-run 报告完整（Lead 转用户）
- [ ] tmp catalog 全流程测试绿 + 幂等 + 网络失败显式
- [ ] 生产执行：Lead 复核数据量 → 用户知情 → 执行 → 验证命令全过
- [ ] akshare 接口探测结论记录（实际接口名/schema 与预期的差异）

## 纪律：TEAM_DESIGN §3.7/3.8；开工先 merge main；**生产导入前必须备份已确认**；akshare 限流礼貌重试
