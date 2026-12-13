-- gold.sql — Research and analytics mart tables (factor values, signals, runs).

-- ── Universe membership ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_universe_membership (
    universe_id       VARCHAR NOT NULL,
    trade_date        DATE NOT NULL,
    asset_id          VARCHAR NOT NULL,
    weight_hint       DECIMAL(10, 6) DEFAULT 0,  -- Optional target weight hint
    membership_reason VARCHAR,
    PRIMARY KEY (universe_id, trade_date, asset_id)
);

-- ── Factor values ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_factor_values (
    feature_set_version VARCHAR NOT NULL,
    factor_name         VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    asset_id            VARCHAR NOT NULL,
    value               DOUBLE NOT NULL,
    asof_ts             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (feature_set_version, factor_name, trade_date, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_gold_factor_values_date_factor
    ON gold_factor_values (trade_date, factor_name);

-- ── Factor materialization cache ──────────────────────────────────────────────
-- Records the content fingerprint of silver_prices_1d under which a
-- feature_set_version was materialized. A run recomputes the fingerprint (a
-- digest of OHLCV/adj_factor aggregates over the date range) and, if it matches
-- the cached value, reuses the existing factor values instead of recomputing.
-- Auto-invalidates whenever silver_prices_1d content changes (corrections,
-- backfills, adj_factor updates).
CREATE TABLE IF NOT EXISTS gold_factor_cache_meta (
    feature_set_version VARCHAR NOT NULL,
    data_fingerprint    VARCHAR,
    materialized_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (feature_set_version)
);

-- ── Signals ────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_signals (
    signal_set_version  VARCHAR NOT NULL,
    strategy_id         VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    asset_id            VARCHAR NOT NULL,
    signal              DOUBLE NOT NULL,
    direction           VARCHAR,
    confidence          DOUBLE DEFAULT 1.0,
    target_weight       DOUBLE,
    PRIMARY KEY (signal_set_version, strategy_id, trade_date, asset_id)
);

-- ── ML predictions ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_predictions (
    model_version       VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    asset_id            VARCHAR NOT NULL,
    prediction          DOUBLE NOT NULL,
    horizon             VARCHAR NOT NULL,        -- e.g. '1d', '5d', '20d'
    label_name          VARCHAR NOT NULL,        -- e.g. 'ret_5d', 'direction'
    confidence          DOUBLE,
    PRIMARY KEY (model_version, trade_date, asset_id, label_name)
);

-- ── Backtest runs ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_backtest_runs (
    run_id              VARCHAR PRIMARY KEY,
    engine              VARCHAR NOT NULL,        -- 'vector' | 'event'
    strategy_id         VARCHAR NOT NULL,
    dataset_version     VARCHAR NOT NULL,
    signal_set_version  VARCHAR,
    cost_model_config   JSON,
    risk_policy_version VARCHAR,
    started_at          TIMESTAMPTZ NOT NULL,
    completed_at        TIMESTAMPTZ,
    status              VARCHAR DEFAULT 'running',  -- 'running' | 'completed' | 'failed'
    metrics_uri         VARCHAR,                 -- Path to metrics Parquet artifact
    tearsheet_uri       VARCHAR,
    error_message       VARCHAR,
    tags                JSON,
    -- B1 test-debt: run.py _persist_run INSERTs these (runtime ALTERs in
    -- _ensure_run_schema_extensions predate them); DDL 归位 so fresh
    -- catalogs get them at initialize() instead of relying on the
    -- id(catalog)-keyed runtime patch.
    benchmark_asset_id  VARCHAR DEFAULT '',
    strategy_type       VARCHAR DEFAULT '',
    is_walk_forward     BOOLEAN DEFAULT FALSE,
    n_folds             INTEGER,
    aggregated_metrics_json JSON,
    -- S0-T1 R5: walk-forward per-fold failures [{fold_id, error}] (NULL when
    -- all folds succeeded). Populated by _persist_walk_forward_result.
    failed_folds_json   JSON
);

-- ── Pre-trade risk decisions ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_pretrade_decisions (
    decision_id         VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    engine              VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    strategy_id         VARCHAR NOT NULL,
    asset_id            VARCHAR NOT NULL,
    requested_qty       DECIMAL(24, 6),
    approved_qty        DECIMAL(24, 6),
    decision            VARCHAR NOT NULL,        -- 'approved' | 'clipped' | 'rejected'
    reasons             JSON,
    policy_names        JSON
);

-- ── Portfolio risk snapshots ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_risk_snapshots (
    snapshot_id         VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    snapshot_ts         TIMESTAMPTZ NOT NULL,
    strategy_id         VARCHAR NOT NULL,
    gross_leverage      DOUBLE DEFAULT 0,
    net_leverage        DOUBLE DEFAULT 0,
    beta                DOUBLE,
    drawdown            DOUBLE DEFAULT 0,
    var_95              DOUBLE,
    cvar_95             DOUBLE,
    sector_exposure     JSON,
    factor_exposure     JSON
);

-- ── Risk budgets ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_risk_budgets (
    budget_id           VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    strategy_id         VARCHAR NOT NULL,
    risk_budget         DOUBLE,
    capital_budget      DOUBLE,
    turnover_budget     DOUBLE,
    effective_from      DATE,
    effective_to        DATE
);

-- ── Fills (order executions) ─────────────────────────────────────────────────
-- S1-T8: 列集与 python/cquant/backtest_vector/run.py 的 _GOLD_FILLS_COLUMNS
-- 保持同步（新增列时两处同改）。存量库缺列时由 _ensure_fills_schema 在
-- fills 写路径上按清单 diff 自动 ALTER 补齐（CREATE TABLE IF NOT EXISTS
-- 对存量表是 no-op，不会补列）。
CREATE TABLE IF NOT EXISTS gold_fills (
    fill_id             VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    asset_id            VARCHAR NOT NULL,
    side                VARCHAR NOT NULL,        -- 'buy' | 'sell'
    qty                 INTEGER NOT NULL,
    price               DOUBLE NOT NULL,
    notional            DOUBLE NOT NULL,
    commission          DOUBLE DEFAULT 0,
    stamp_duty          DOUBLE DEFAULT 0,
    slippage            DOUBLE DEFAULT 0,
    total_cost          DOUBLE DEFAULT 0,
    raw_close           DOUBLE,                 -- unadjusted execution price (= adjusted close / adj_factor)
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_gold_fills_run_date
    ON gold_fills (run_id, trade_date);

CREATE INDEX IF NOT EXISTS idx_gold_fills_asset_date
    ON gold_fills (asset_id, trade_date);

-- ── Portfolio snapshots ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_portfolio_snapshots (
    snapshot_id         VARCHAR PRIMARY KEY,
    run_id              VARCHAR NOT NULL,
    trade_date          DATE NOT NULL,
    cash                DOUBLE NOT NULL,
    nav                 DOUBLE NOT NULL,
    portfolio_return    DOUBLE,
    positions_count     INTEGER DEFAULT 0,
    gross_exposure      DOUBLE DEFAULT 0,
    net_exposure        DOUBLE DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_gold_portfolio_snapshots_run_date
    ON gold_portfolio_snapshots (run_id, trade_date);

-- ── Share links ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS shares (
    share_id      VARCHAR PRIMARY KEY,
    content_type  VARCHAR NOT NULL,        -- 'backtest', 'strategy', 'factor', 'report'
    content_id    VARCHAR NOT NULL,
    created_by    VARCHAR,
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at    TIMESTAMP
);

-- ── AI research reports (Phase 4 T6) ───────────────────────────────────────
CREATE TABLE IF NOT EXISTS gold_research_reports (
    report_id   VARCHAR PRIMARY KEY,
    run_id      VARCHAR NOT NULL,
    content_md  VARCHAR NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL
);

-- ── Per-asset positions (B4a) ─────────────────────────────────────────────────
-- Point-in-time target weights per (run, date, asset). Consumed by the
-- correlation / factor-exposure / risk-contribution endpoints.
CREATE TABLE IF NOT EXISTS gold_positions (
    run_id     VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    asset_id   VARCHAR NOT NULL,
    weight     DOUBLE,
    PRIMARY KEY (run_id, trade_date, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_gold_positions_run
    ON gold_positions (run_id, trade_date);

-- ── L2 minute indicators (L2-T2, recon 2026-12-11 §3.2) ──────────────────────
-- Minute-granularity L2 indicator mart (sentiment S1-S4 / vendor fundflow
-- M1-M5 / derived D1/D3). Market-level rows use the '__MARKET__' sentinel
-- (S2 convention) and NEVER enter the per-stock factor plane (D1-A).
-- PIT contract: available_at is the *computation* timestamp, not the data
-- ts — backfilled history carries available_at = backfill moment; consumers
-- must gate on available_at <= as_of (load_l2_indicator_series).
-- DDL duplicated in datahub/pipelines/l2_indicators.py:_GOLD_L2_DDL for
-- defensive creation on catalogs initialized before this file (S2-T3 tags
-- migration lesson) — keep the two in sync.
CREATE TABLE IF NOT EXISTS gold_l2_indicators (
    indicator_key VARCHAR NOT NULL,   -- 'ad_ratio' / 'main_net_inflow_1m' / ...
    asset_id      VARCHAR NOT NULL,   -- 市场级 '__MARKET__'（S2 哨兵惯例）
    ts            TIMESTAMP NOT NULL, -- 分钟粒度（与 silver_external_indicators 的 DATE 分野）
    value         DOUBLE NOT NULL,
    available_at  TIMESTAMPTZ NOT NULL,  -- PIT：计算完成时刻（回补=回补时刻，非数据 ts）
    PRIMARY KEY (indicator_key, asset_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_gold_l2_indicators_key_ts
    ON gold_l2_indicators (indicator_key, ts);

-- Indicator metadata registry (recon §3.2: key / formula ref / dependencies /
-- refresh mode). vendor-discipline: M-family carries source='ifind_vendor'
-- (thresholds are undocumented THS-internal buckets, recon V4).
CREATE TABLE IF NOT EXISTS gold_l2_indicator_catalog (
    indicator_key VARCHAR PRIMARY KEY,
    family        VARCHAR NOT NULL,     -- 'S' | 'M' | 'D'
    source        VARCHAR NOT NULL,     -- 'derived' | 'ifind_vendor' | 'derived+ifind_vendor'
    description   VARCHAR,
    requires      VARCHAR,              -- 依赖 dataset，逗号分隔：'prices,fundflow'
    refresh_mode  VARCHAR NOT NULL DEFAULT 'minute_refresh',
    unit          VARCHAR,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Per-run signal details (B2) ───────────────────────────────────────────────
-- Per-run signal detail (score / rank / per-factor weighted scores), optional
-- capability exposed by MultiFactor / DSL strategies via
-- ``strategy.last_score_detail``; persisted by the runner per rebalance date.
CREATE TABLE IF NOT EXISTS gold_bt_signal_details (
    run_id       VARCHAR NOT NULL,
    trade_date   DATE NOT NULL,
    asset_id     VARCHAR NOT NULL,
    score        DOUBLE, rank INTEGER,
    action       VARCHAR,          -- enter | hold | exit | candidate
    prev_weight  DOUBLE, new_weight DOUBLE,
    factor_scores_json JSON,
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (run_id, trade_date, asset_id)
);
CREATE INDEX IF NOT EXISTS idx_gold_bt_signals_run
    ON gold_bt_signal_details (run_id, trade_date);
