# L2-T1：资金流数据集接入（fundflow 湖 + 监视池 + dataVol 口径探针）

> 创建：2026-12-12 · 派发：data-engineer（worktree 隔离）
> 依据：`docs/research/2026-12-11-l2-indicator-platform-recon.md` §3.2/§5.1（L2 系列 MVP 三卡之首）
> 数据档：Tier A（分钟 + THS_HF 原生 25 资金流指标列）
> 模式：**mock 先行开发**（`CQUANT_IFIND_MOCK=1`）；真实数据回灌与 dataVol 口径结论为**凭证后补验收**（不阻塞合并）

## 背景

- 侦察裁决：天眼族（主力资金）在 Tier A 是**原生数据**——THS_HF 分钟线自带 25 个分档资金流指标列（主力净流入分时 + 主动/被动 × 特大/大/中单 × 量/额），无需自算近似
- **最大风险是 dataVol 计量口径未知**（按行 vs 按指标×行）：按行则全市场回灌 ≈5.2 周配额当量，按指标×行计 >100 周主线作废——本卡把口径探针做成就绪态，凭证到位第一个跑
- 湖地基（LakeWriter/manifest/调度/连接器令牌桶+配额追踪）T1-A 全部现成；本卡是 dataset 维度扩展非新建

## 任务项

### 1. Connector 扩展：`fetch_fundflow`

- `datahub/connectors/ifind_http_connector.py`：THS_HF 的 indicators 参数扩展到 25 个资金流列（清单以侦察报告 §2.2 为准，含 `large_amt_timeline`）；单命令 ≤200 万条约束遵守；令牌桶/配额对账走既有设施
- mock 模式覆盖资金流列（确定性合成数据，与真实 schema 完全一致）

### 2. 湖 dataset 泛化：`fundflow`

- `datahub/lake/writer.py`：dataset 维度泛化（manifest 已有 dataset 列）——`lake/silver/fundflow/freq=1m/year=YYYY/month=MM.parquet`
- **封版纪律**：与 prices 分区键对齐（(asset_id, ts) 可 join），**绝不重写既有 prices 分区**（tripwire 测试锁定）
- DuckDB 视图 `silver_fundflow_1m`（统一查询接口，仿 `silver_prices_1m`）

### 3. 回灌管道

- CLI `fundflow-ingest` + API 端点 + scheduler job（仿 T1-A minute-ingest 三件套模式）
- 监视池 vs 全市场两档范围参数（watchlist 优先默认）

### 4. 监视池配置面

- 新 `datahub/pipelines/watchlist.py`：监视池 CRUD（默认池 ≤300 只）、存储落 catalog（表设计卡内定，附 DDL 归位 sql/duckdb/）、API 侧仅暴露必要端点（管理 UI 归 L2-T3，本卡不做前端）

### 5. dataVol 口径探针（凭证后第一跑）

- 探针逻辑：**API 返回 dataVol vs 落湖行数 vs 视图 COUNT 三方对账**，偏差 >1% 显式报警（G5）
- mock 下用模拟计量验证探针逻辑本身；输出文档段落预留「口径结论」栏（空，待凭证）

## owned_files

```
python/cquant/datahub/connectors/ifind_http_connector.py   # fetch_fundflow
python/cquant/datahub/lake/writer.py                       # dataset 泛化
python/cquant/datahub/pipelines/fundflow_ingest.py         # 新（或 minute_ingest 变体，卡内定）
python/cquant/datahub/pipelines/watchlist.py               # 新
python/cquant/cli/（ingest 命令组）                        # fundflow-ingest
python/cquant/api_server/routes/（既有数据端点文件）        # 回灌端点
python/cquant/scheduler/                                   # job 注册
sql/duckdb/（视图/表 DDL 归位）
python/tests/unit/test_l2_fundflow_*.py                    # 新
docs/plans/本卡验收勾选
```

## 验收（mock 段——合并闸门）

- [x] mock 全绿：connector 资金流列 / 分区写入 / 视图 / 管道三件套 / watchlist CRUD / 探针逻辑
  （`python/tests/unit/test_l2_fundflow_{connector,lake,ingest,watchlist,datavol_probe}.py`，35+ 用例）
- [x] **G3 端到端**（mock）：ingest → lake 分区落盘 → 视图可查 → (asset_id, ts) 与 prices 可 join（测试断言）
  （`test_l2_fundflow_ingest.py::TestG3EndToEnd::test_full_chain_report_partition_view_join`）
- [x] 封版 tripwire：prices 分区零重写
  （`test_l2_fundflow_lake.py::TestPricesSealTripwire`——字节 SHA-256 + mtime + manifest 行三重断言）
- [x] G1：ruff/mypy 在 Q1 钉版（0.17.6/2.4.1）下全绿
- [x] dataVol 探针就绪 + 文档「口径结论」栏空置待凭证（见下方探针档案）
- [x] 全量单测 0 红（注意避免与其他 worker 套件同机并发跑全量——伪影教训）
  （`pytest python/tests/unit -q` exit 0；lastfailed 空；coverage 67.40% ≥60% 闸门；
  收集 2740 用例，其中本卡新增 63 = connector 18 + lake 10 + ingest 15 + watchlist 14 + probe 6）

## 凭证后补验收（不阻塞合并，单独留痕）

- 真实数据回灌监视池一周 → 三方对账通过
- **dataVol 口径结论落档** → 全市场 vs 池化的升级决策输入（Lead+用户裁决）

## dataVol 口径探针档案（凭证到位后第一跑）

探针执行体：``python/cquant/datahub/pipelines/fundflow_ingest.py::run_datavol_probe``
（API dataVol vs 落湖行数 vs 视图 COUNT 三方对账；偏差 >1% 显式报警 G5；
``strict=False`` 可只出报告不拦截）。mock 下已验证对账逻辑本身（倍率 1 = 按行
→ per_row≈1；倍率 25 = 指标×行假设 → 偏差 2400% 被检出）。

凭证后实验步骤（侦察 V1）：1 股 × 1 日 × 先 1 指标再 25 指标（
``fetch_fundflow(indicators=[...])`` 子集面）两次调用对比 dataVol。

### 口径结论（凭证后填写——当前空置）

| 项 | 结论 |
|---|---|
| dataVol 计量口径（按行 vs 指标×行） | （待凭证实测） |
| 实测 dataVol/行 比值（per_row） | （待凭证实测） |
| 全市场 vs 池化裁决建议 | （Lead+用户，凭 per_row 输入） |
| 实验日期 / 账号层级 | （待凭证实测） |

## 约束

TEAM_DESIGN G1-G6；开工先 merge main（含 Q1 大 diff + R3-P0 批量写——新代码若走 Catalog.upsert 写 DataFrame 自动获得快速路径）；冰山单/QMT 线挂起不碰；Tier B（快照）/Tier C 不碰；禁碰生产 catalog。
