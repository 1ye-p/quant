# T1-A 任务卡：iFinD HTTP 连接器 + Parquet 湖地基 + 全市场 1 分钟回灌

> 建立：2026-12-07 · 依据 T1 调研（docs/research/2026-12-04-ths-l2-research.md）+ DB 评估路线 B
> 执行者：data-engineer · worktree · 前置：T1 调研已合并；用户有 iFinD 账号意向
> 里程碑：**cQuant 分钟级数据能力的地基**

## 架构（T1 调研已定）

```
iFinD HTTP API (quantapi.51ifind.com)
  ↓ THS_HF 接口（分钟 K 线，Interval=1/5/15/30/60）
ifind_http_connector.py（token 管理 + 限流 600req/min + 配额追踪 1.5亿条/周）
  ↓ DataFrame
lake_writer.py（Parquet hive 分区：lake/silver/prices/freq=1m/year=YYYY/month=MM/）
  ↓ 原子写入（tmp + rename）
DuckDB 视图 silver_prices_1min（read_parquet 统一查询接口）
```

## 任务项

### 1. iFinD HTTP 连接器（`datahub/connectors/ifind_http_connector.py`）

基于 T1 调研原型（`scripts/spike/ths_ifind_l2_spike.py` 的 --real 模式 HTTP 客户端逻辑）：

- **认证**：refresh_token → access_token（7 天有效，缓存 + 自动刷新；日获取有限制 -1305 → 必须缓存）
- **限流**：600 req/min（-4400）→ 令牌桶；配额 1.5 亿条/周（-4302）→ 前后对账
- **接口**：`THS_HF` /high_frequency（分钟 K 线：indicators=EQRATESTA 等，Interval 参数）
- **退避**：-4103（锁号）→ 指数退避 + 每日硬帽
- **凭证**：从 `CQUANT_IFIND_REFRESH_TOKEN` 环境变量或 `.env` 读取；无凭证时 mock 模式可选（`--mock` 或环境 `CQUANT_IFIND_MOCK=1`）
- **G5**：一切错误显式报（token 过期/配额耗尽/接口异常），不静默

### 2. Parquet 湖写入器（`datahub/lake/` 新目录）

- **分区布局**：`data/lake/silver/prices/freq={1m|5m}/year=YYYY/month=MM/data.parquet`
- **原子写入**：先写 tmp 文件 → rename（防中断留半成品）
- **格式**：zstd 压缩、按 (asset_id, trade_date) 排序（谓词下推友好）
- **manifest 表**：`silver_lake_manifest`（DuckDB）记录每次写入的 file_path/row_count/date_range/content_hash——血缘纪律
- **幂等**：同月重写 = 整月文件替换（月分区为原子单位）

### 3. DuckDB 视图（统一查询接口）

```sql
CREATE OR REPLACE VIEW silver_prices_1min AS
SELECT * FROM read_parquet('data/lake/silver/prices/freq=1m/*/*/*.parquet', hive_partitioning=true);
```
- 列对齐 `silver_prices_1d` 精度纪律（DECIMAL(18,6)/BIGINT）
- 预计算 `limit_up`/`limit_down` 派生列（rules 层参数，撮合只比较——R0-G1 语义）

### 4. 1 分钟回灌管道（`datahub/pipelines/minute_ingest.py`）

- **CLI**：`python -m cquant.cli.main minute-ingest --start 2024-01-01 --end 2025-12-31 --freq 1m [--dry-run] [--symbols SSE:600000,...]`
- **分片**：按月分批（每批 ~6675 股 × ~20 日 × 240 bar ≈ 3200 万条/月，在 THS_HF 单命令 200 万条限制内需再按股票分片）
- **增量**：锚定 lake 已有 MAX(trade_date) 后追加
- **dry-run**：不写盘，输出数据量报告（各月行数/资产数）
- **API 端点**：`POST /datasets/minute-ingest`（异步 job，复用 job 框架）

### 5. 调度器集成

`data_scheduler` 新增 `minute_ingest` job（每日收盘后增量，频率待用户定）。

### 6. 测试

- mock 模式全流程（connector → lake writer → DuckDB 视图 → 查询）
- 幂等重跑（同月重写零重复）
- 无凭证显式报错
- 配额/限流模拟

## owned_files

```
python/cquant/datahub/connectors/ifind_http_connector.py  # 新增
python/cquant/datahub/lake/__init__.py                    # 新增
python/cquant/datahub/lake/writer.py                      # 新增
python/cquant/datahub/pipelines/minute_ingest.py          # 新增
python/cquant/api_server/routes/datasets.py               # minute-ingest 端点
python/cquant/cli/main.py                                 # 子命令
python/cquant/scheduler/data_scheduler.py                 # 调度 job
python/tests/unit/test_ifind_connector.py                 # 新增（mock）
python/tests/unit/test_lake_writer.py                     # 新增
python/tests/unit/test_minute_ingest.py                   # 新增
sql/duckdb/lake.sql                                       # manifest DDL + 视图 DDL
```

## 验收

- [ ] mock 模式端到端：connector → parquet lake → DuckDB 视图 → 查询返回行
- [ ] 幂等：同月重跑零重复、manifest 正确更新
- [ ] dry-run 报告完整（月/资产/行数）
- [ ] 无凭证时显式 RuntimeError（G5）
- [ ] 配额/限流模拟正确（令牌桶 + 退避）
- [ ] 相关测试全绿

## 用户凭证

生产回灌需要你提供 `CQUANT_IFIND_REFRESH_TOKEN`（从 iFinD 超级命令客户端「工具 → refresh_token 查询/更新」获取）。**没有凭证也可以开工**——mock 模式覆盖全部代码路径，凭证到位后一键切换真实数据。

## 约束
TEAM_DESIGN §3.7/3.8；开工先 merge main；禁碰生产 catalog（lake 是新目录不冲突）
