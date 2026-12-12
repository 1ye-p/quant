-- lake.sql — Parquet 分区湖血缘表 + DuckDB 外部视图（T1-A，路线 B；
-- L2-T1 起 dataset 维度泛化：prices / fundflow）。
--
-- 与既有 DDL 分离（不在 catalog._DDL_FILES 内）：外部视图的 read_parquet
-- glob 在湖为空时会绑定失败，故视图由 LakeWriter.ensure_lake_views() 在
-- 有分区文件时按需创建；manifest 表由 LakeWriter.ensure_manifest_table()
-- 幂等建表（DDL 同源）。本文件是 **文档基准**（schema 变更两处同步改）。
--
-- 分区布局（L2-T1，侦察报告 §3.2）：
--   data/lake/silver/prices/freq={1m|5m}/year=YYYY/month=MM/data.parquet
--   data/lake/silver/fundflow/freq={1m|5m}/year=YYYY/month=MM/data.parquet
-- 幂等纪律：月分区为原子重写单位（tmp + rename）；manifest 按 partition_key upsert。
-- 封版纪律（L2-T1）：prices 分区是 T1-A 封版数据——fundflow 与 prices
-- 分区键对齐（(asset_id, ts) 可 join）但物理隔离在 dataset 子树，绝不
-- 重写既有 prices 分区（tripwire 测试锁定）。

-- ── 湖血缘 manifest（对齐 bronze_ingestions 惯例）──────────────────────────
CREATE TABLE IF NOT EXISTS silver_lake_manifest (
    partition_key  VARCHAR PRIMARY KEY,  -- '{dataset}/freq=1m/year=2024/month=03'
    dataset        VARCHAR NOT NULL,     -- 'prices' | 'fundflow'
    freq           VARCHAR NOT NULL,     -- '1m' | '5m' | ...
    year           INTEGER NOT NULL,
    month          INTEGER NOT NULL,
    file_path      VARCHAR NOT NULL,     -- parquet 路径（相对 lake_root）
    row_count      BIGINT NOT NULL,
    asset_count    INTEGER,
    min_ts         TIMESTAMP,
    max_ts         TIMESTAMP,
    trade_dates    INTEGER,              -- 分区内交易日数（质量对账用）
    content_hash   VARCHAR(64),          -- parquet 字节 SHA-256
    written_at     TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_silver_lake_manifest_freq_ym
    ON silver_lake_manifest (freq, year, month);

-- ── 统一查询接口（LakeWriter.ensure_lake_views 按需创建的等价 SQL）─────────
-- 列类型对齐 silver_prices_1d 精度纪律：价格 DECIMAL(18,6)、volume BIGINT、
-- amount DECIMAL(24,2)；limit_up/limit_down 为入库预计算派生列（rules 层
-- 语义源，R0-G1：撮合内核只比较不推导）。hive 列 year/month 透出供分区裁剪。
--
-- CREATE OR REPLACE VIEW silver_prices_1min AS
-- SELECT
--     asset_id,
--     ts,
--     CAST(open AS DECIMAL(18,6)) AS open,
--     CAST(high AS DECIMAL(18,6)) AS high,
--     CAST(low AS DECIMAL(18,6)) AS low,
--     CAST(close AS DECIMAL(18,6)) AS close,
--     CAST(volume AS BIGINT) AS volume,
--     CAST(amount AS DECIMAL(24,2)) AS amount,
--     CAST(limit_up AS DECIMAL(18,6)) AS limit_up,
--     CAST(limit_down AS DECIMAL(18,6)) AS limit_down,
--     CAST(year AS INTEGER) AS year,
--     CAST(month AS INTEGER) AS month
-- FROM read_parquet('data/lake/silver/prices/freq=1m/*/*/*.parquet',
--                   hive_partitioning=true);
--
-- 5m 同构：silver_prices_5min <- freq=5m glob。

-- ── fundflow dataset（L2-T1：THS_HF 25 资金流指标列）───────────────────────
-- 列契约 = connector FUNDFLOW_BAR_COLUMNS（vendor 指标名 1:1，含文档笔误
-- possitive_*——审计零映射）。精度纪律：量(*_volume) BIGINT、额(*_amount
-- 与 large_amt_timeline) DECIMAL(24,2)。25 列全部透出（口径审计需要原始
-- 列，不预聚合——侦察 §7.3）。真实数据小数量列是否存在为凭证后核对项。
--
-- CREATE OR REPLACE VIEW silver_fundflow_1min AS
-- SELECT
--     asset_id,
--     ts,
--     CAST(large_amt_timeline AS DECIMAL(24,2)) AS large_amt_timeline,
--     CAST(active_buy_large_volume AS BIGINT) AS active_buy_large_volume,
--     CAST(active_buy_large_amount AS DECIMAL(24,2)) AS active_buy_large_amount,
--     ...（24 列同构：*_volume → BIGINT、*_amount → DECIMAL(24,2)）
--     CAST(year AS INTEGER) AS year,
--     CAST(month AS INTEGER) AS month
-- FROM read_parquet('data/lake/silver/fundflow/freq=1m/*/*/*.parquet',
--                   hive_partitioning=true);
--
-- 与 prices 的 join 契约（G3 验收）：
--   SELECT p.close, f.large_amt_timeline
--   FROM silver_prices_1min p
--   JOIN silver_fundflow_1min f USING (asset_id, ts);
