"""cquant.backtest_vector.run — Backtest runner with DuckDB persistence.

Loads data from silver/gold layers, runs VectorBacktestEngine, persists
results to gold_backtest_runs.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import (
    PERSIST_FILL_TRACE_EXTRA_KEY,
    BacktestSpec,
    VectorBacktestEngine,
    merge_fill_rejection_summaries,
)
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.types import SignalFrame
from cquant.datahub.catalog import Catalog
from cquant.riskguard.policies.base import RiskPolicy

if TYPE_CHECKING:
    # Q1: threading 仅为注解名（BacktestSpec.cancel_event 引号注解；
    # R0 冻结区零行为修复 —— TYPE_CHECKING 分支运行时不执行）。
    import threading

logger = logging.getLogger(__name__)

_schema_ensured_for: set[int] = set()


def _forward_fill_long_prices(prices: pl.DataFrame) -> pl.DataFrame:
    """Forward-fill ``close`` per asset across missing trade dates.

    The silver layer only returns rows that physically exist, so an asset that
    skipped a trade date (suspended mid-window, vendor gap) is simply *absent*
    for that date — the long DataFrame has no NULL cell to fill. To recover the
    missing day we first reindex each asset onto the full union of trade dates
    (so the gap becomes a NULL ``close`` cell), then forward-fill within each
    asset group.

    Behaviour contract:

    - Internal gaps are filled (asset skipped a date that other assets have).
    - The first day of an asset is **not** back-filled: a leading NULL stays
      NULL (no earlier observation to carry forward).
    - Delisted assets are **not** tail-filled: an asset whose last observation
      is before the backtest end keeps NULL cells from its last valid date
      onward. We capture each asset's *original* last-valid date before filling
      and drop any reindexed row beyond it, so a carried-forward value never
      leaks past the asset's real data span. See :func:`_handle_delisting` for
      the explicit delisting policy.

    Returns the original DataFrame (sorted) when it is empty or lacks the
    required columns, so the caller is always safe.
    """
    if prices.is_empty():
        return prices
    if "close" not in prices.columns or "asset_id" not in prices.columns:
        return prices

    # Capture each asset's ORIGINAL data span from its real rows (regardless of
    # NULL close) BEFORE reindexing — this anchors the asset's true presence so
    # a carried-forward value cannot leak past the last observed row (delisting)
    # and cannot precede the first observed row (no leading back-fill). A real
    # first-day NULL close is preserved as NULL because forward-fill has no
    # earlier value to carry.
    span = (
        prices.group_by("asset_id")
        .agg(
            pl.col("trade_date").min().alias("_first_row_date"),
            pl.col("trade_date").max().alias("_last_row_date"),
        )
    )

    # Union of all trade dates observed across the universe.
    all_dates = prices.get_column("trade_date").unique(maintain_order=False).to_frame()
    assets = prices.get_column("asset_id").unique(maintain_order=False).to_frame()

    # Reindex: full (asset × all_dates) grid. Missing rows become NULL close.
    grid = assets.join(all_dates, how="cross")
    reindexed = grid.join(
        # Join FULL original rows — open/high/low/volume/amount/is_suspended
        # must survive the reindex or every OHLCV consumer downstream breaks
        # (BreakoutPullback reads hist["open"] per asset and died with
        # ColumnNotFoundError when only close was carried). Grid rows without
        # a real observation become NULL in every column; only close is
        # forward-filled below.
        prices,
        on=["asset_id", "trade_date"],
        how="left",
    )

    # Forward-fill internal gaps within each asset's real data span, then trim
    # to [first_row_date, last_row_date] so neither leading NULLs nor trailing
    # gaps (delisting) survive as synthetic data.
    filled = (
        reindexed.sort(["asset_id", "trade_date"])
        .join(span, on="asset_id", how="left")
        .with_columns(pl.col("close").forward_fill().over("asset_id"))
        .filter(
            (pl.col("trade_date") >= pl.col("_first_row_date"))
            & (pl.col("trade_date") <= pl.col("_last_row_date"))
        )
        .drop("_first_row_date", "_last_row_date")
    )
    return filled


def _handle_delisting(
    prices: pl.DataFrame, end_date: date | None = None
) -> pl.DataFrame:
    """Drop tail-filled rows for delisted assets after their last valid date.

    An asset whose final observation precedes the backtest ``end_date`` is
    considered delisted. :func:`_forward_fill_long_prices` already leaves such
    trailing cells NULL (no row to carry forward), but this helper makes the
    contract explicit and trims any stray tail-filled rows defensively: it
    keeps, for each asset, only rows up to and including the asset's last
    non-NULL ``close``.

    Delisted stocks are therefore **not** tail-filled — once their last valid
    price is reached, the asset simply disappears from the price stream, which
    surfaces as a 0.0 lookup (no-trade) in the FillSimulator, matching the
    intended "settle at last valid price then drop" semantics without
    inventing synthetic prices.
    """
    if prices.is_empty() or "close" not in prices.columns:
        return prices

    # Last valid (non-NULL) trade date per asset.
    last_valid = (
        prices.filter(pl.col("close").is_not_null())
        .sort(["asset_id", "trade_date"])
        .group_by("asset_id", maintain_order=True)
        .agg(pl.col("trade_date").last().alias("_last_valid_date"))
    )

    # Keep rows on/before each asset's last valid date (drops any trailing
    # synthetic rows; no-op when forward-fill left them NULL).
    trimmed = prices.join(last_valid, on="asset_id", how="left").filter(
        pl.col("trade_date") <= pl.col("_last_valid_date")
    )
    return trimmed.drop("_last_valid_date").sort(["asset_id", "trade_date"])


def _ensure_run_schema_extensions(catalog: Catalog) -> None:
    """Add optional columns to gold_backtest_runs once per catalog."""
    cat_id = id(catalog)
    if cat_id in _schema_ensured_for:
        return
    for ddl in [
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS benchmark_asset_id VARCHAR DEFAULT ''",
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS strategy_type VARCHAR DEFAULT ''",
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS is_walk_forward BOOLEAN DEFAULT FALSE",
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS n_folds INTEGER",
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS aggregated_metrics_json JSON",
        # S0-T1 R5: per-fold failures recorded on the WF run row
        # (schema also in sql/duckdb/gold.sql — DDL 归位规范).
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS failed_folds_json JSON",
        # S1-T5: error_message 落库（此前只有 job 行有错误串，run 行恒空）
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS error_message VARCHAR",
        # Q1（预存 bug 修复，非 lint 项）：S2-T3 给 run 行 INSERT 增加了 tags 列
        # （benchmark 留痕/外部指标审计），但漏了本防御清单 —— legacy 表（无 tags）
        # 走到 INSERT 直接 Binder Error。补齐迁移，模式与邻行一致；新建表路径
        # 的 inline CREATE 已含 tags，ALTER 为 no-op。
        "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS tags JSON",
        "ALTER TABLE gold_portfolio_snapshots ADD COLUMN IF NOT EXISTS portfolio_return DOUBLE",
    ]:
        try:
            catalog.execute(ddl)
        except Exception as exc:
            logger.debug("_ensure_run_schema_extensions: %s", exc)
    # Defensive migration for pre-existing gold_wf_folds tables (created before
    # OOS metric columns were added to the inline CREATE TABLE definition).
    for ddl in [
        "ALTER TABLE gold_wf_folds ADD COLUMN IF NOT EXISTS oos_sharpe DOUBLE",
        "ALTER TABLE gold_wf_folds ADD COLUMN IF NOT EXISTS oos_return DOUBLE",
        "ALTER TABLE gold_wf_folds ADD COLUMN IF NOT EXISTS oos_max_drawdown DOUBLE",
        "ALTER TABLE gold_wf_folds ADD COLUMN IF NOT EXISTS oos_ic DOUBLE",
    ]:
        try:
            catalog.execute(ddl)
        except Exception as exc:  # table may not exist yet — inline CREATE handles it
            logger.debug("_ensure_run_schema_extensions wf_folds: %s", exc)
    _schema_ensured_for.add(cat_id)


# S1-T8: gold_fills 列清单（单一事实源）。_persist_fills 的 INSERT 列集与
# sql/duckdb/gold.sql 的 gold_fills DDL 均以此为准——新增列时三处同步改，
# 存量库由 _ensure_fills_schema 按此清单 diff 自动补列。
_GOLD_FILLS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("fill_id", "VARCHAR"),
    ("run_id", "VARCHAR"),
    ("trade_date", "DATE"),
    ("asset_id", "VARCHAR"),
    ("side", "VARCHAR"),
    ("qty", "INTEGER"),
    ("price", "DOUBLE"),
    ("notional", "DOUBLE"),
    ("commission", "DOUBLE DEFAULT 0"),
    ("stamp_duty", "DOUBLE DEFAULT 0"),
    ("slippage", "DOUBLE DEFAULT 0"),
    ("total_cost", "DOUBLE DEFAULT 0"),
    ("raw_close", "DOUBLE"),
)

# B2 gold_bt_signal_details 列清单（单一事实源）：_persist_signal_details 的
# 写入列集与 sql/duckdb/gold.sql 的 DDL 以此为准（列集自 R3-P5 起派生自本
# 常量——此前为 upsert 调用内联清单）。
_SIGNAL_DETAIL_COLUMNS: tuple[str, ...] = (
    "run_id", "trade_date", "asset_id", "score", "rank",
    "action", "prev_weight", "new_weight", "factor_scores_json",
)

# 已完成 gold_fills 自迁移的库（db_path 为 key；id(catalog) 在测试间会被
# GC 复用，按地址缓存会跳过新库的迁移）。
_fills_schema_ensured_for: set[str] = set()


def _ensure_fills_schema(catalog: Catalog) -> list[str]:
    """S1-T8: gold_fills schema 自迁移（INSERT 列集 vs 存量表列集全量 diff）。

    生产证据（run da85dfb8）：存量库的 gold_fills 建表早于 raw_close 列的
    引入，_persist_fills 的 INSERT 带 raw_close → Binder Error → 556 笔成交
    全部丢失持久化（fills_persisted=false）。CREATE TABLE IF NOT EXISTS 对
    存量表是 no-op、_try_alter_add_column 只在 DDL 语句报错时触发——漂移
    无法经 initialize() 自愈，故在写路径上按清单显式补列（用户不应需要
    手工 ALTER）。

    Returns the list of columns actually added (empty = already in sync).
    """
    db_key = str(getattr(catalog, "_db_path", "") or id(catalog))
    if db_key in _fills_schema_ensured_for:
        return []
    try:
        existing = catalog.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'gold_fills'"
        )
    except Exception as exc:
        logger.debug("_ensure_fills_schema introspect: %s", exc)
        return []
    existing_cols = set(existing["column_name"].to_list())
    if not existing_cols:
        # 表尚不存在（DDL initialize 前的裸 catalog）——由 DDL 建全列，无需迁移。
        _fills_schema_ensured_for.add(db_key)
        return []

    added: list[str] = []
    failed: list[str] = []
    for col, ddl_type in _GOLD_FILLS_COLUMNS:
        if col in existing_cols:
            continue
        try:
            catalog.execute(
                f"ALTER TABLE gold_fills ADD COLUMN IF NOT EXISTS {col} {ddl_type}"
            )
            added.append(col)
        except Exception as exc:
            # 单列失败不阻断（G5：随后 upsert 的 Binder 错误会带列名显式落
            # 到 fills_error tag）；不缓存，下次写路径重试迁移。
            failed.append(col)
            logger.warning(
                "_ensure_fills_schema: ALTER gold_fills ADD %s failed: %s", col, exc
            )
    if added:
        logger.info(
            "gold_fills schema self-migration: added %d drifted column(s): %s",
            len(added), ", ".join(added),
        )
    if not failed:
        _fills_schema_ensured_for.add(db_key)
    return added


def _ensure_policy_state_table(catalog: Catalog) -> None:
    """Create gold_risk_policy_states table if it does not exist."""
    catalog.execute("""
        CREATE TABLE IF NOT EXISTS gold_risk_policy_states (
            run_id       VARCHAR NOT NULL,
            policy_name  VARCHAR NOT NULL,
            state_json   JSON    NOT NULL,
            trade_date   VARCHAR,
            PRIMARY KEY (run_id, policy_name)
        )
    """)


# S1-T2: 默认基准（与前端 RunModal 预填一致）。API Body / CLI 空值时回落。
DEFAULT_BENCHMARK_ASSET_ID = "SSE:000300"


@dataclass
class BacktestRunSpec:
    """Specification for a backtest run with DuckDB persistence."""

    dataset_version: str
    strategy_id: str
    start_date: date
    end_date: date
    feature_set_version: str = ""
    benchmark_asset_id: str = ""
    initial_cash: Decimal = Decimal("1_000_000")
    top_n: int = 10
    sort_factor: str = "ret_20d"
    tags: dict = field(default_factory=dict)
    risk_policies: list[RiskPolicy] = field(default_factory=list)
    # ML strategy support
    strategy_type: str = "StaticTopN"
    model_version: str = ""
    label_name: str = "ret_5d"
    # Walk-forward / eval config
    eval_mode: str | None = None  # "train" | "valid" | "test" | "all"
    walk_forward: object | None = None  # WalkForwardConfig | None (avoid import cycle)
    # MarketNeutral params
    short_n: int = 10
    # SectorRotation params
    sector_map: dict[str, str] = field(default_factory=dict)
    top_sectors: int = 3
    top_n_per_sector: int = 3
    # Combo params
    sub_strategy_configs: list[dict] = field(default_factory=list)
    combo_method: str = "equal_weight"
    # Universe filtering
    universe_id: str = "all"
    # S0-T4: 临时自定义股票池（主路径）——显式资产列表，不持久化。
    # 非 None 时优先于 universe_id（路由层已保证两者互斥）；解析走
    # resolve_explicit_assets（跳过预设过滤，仍做指数剔除等清洗）。
    custom_asset_ids: list[str] | None = None
    # P0': rebalance frequency wired through to engine BacktestSpec
    rebalance_frequency: str = "1d"  # '1d' | '1w' | '1mo'
    # Cross-sectional scoring integration
    scoring_run_id: str = ""
    # CustomWeightStrategy
    custom_weights: dict = field(default_factory=dict)
    # IndicatorSignalStrategy params
    entry_conditions: list[str] = field(default_factory=list)
    exit_conditions: list[str] = field(default_factory=list)
    indicator_specs: list[dict] = field(default_factory=list)
    # Warmup trading days prepended to the price window for strategy
    # context (WF folds). 0 = infer from Strategy.required_history_days.
    warmup_days: int = 0
    # MultiFactor missing-factor handling
    missing_factor_strategy: str = "fill_0"
    penalty_per_missing: float = 0.5
    # MultiFactor explicit weights (from UI strategy config). None = legacy
    # single-factor fallback {sort_factor: 1.0} (bit-for-backward-compatible).
    factor_weights: dict[str, float] | None = None
    # BreakoutPullback params
    breakout_config: dict = field(default_factory=dict)
    # L2 DSL strategy (strategy_type="DSL"): raw StrategyDSL dict
    # (schema: cquant.strategy_dsl.schema.StrategyDSL)
    dsl_spec: dict = field(default_factory=dict)
    # Local RNG seed — propagated to BacktestSpec.random_seed for reproducible,
    # concurrency-safe runs (no global seed pollution).
    random_seed: int | None = None
    # P5 cooperative cancellation — propagated to BacktestSpec.cancel_event
    # (day-loop checkpoints). ``None`` (default) = legacy bit-identical path.
    cancel_event: "threading.Event | None" = None
    # P5 staged progress — propagated to BacktestSpec.stage_cb.
    stage_cb: object | None = None


class StaticTopNStrategy(Strategy):
    """Simple cross-sectional momentum strategy: long top N by factor rank.

    Each rebalance date, ranks assets by `sort_factor` descending,
    takes the top `n` assets, and assigns equal signal strength.

    R3-P2: opts into the engine's per-day features partitions
    (``ctx.features_by_date``); standalone callers keep the filter path —
    both bit-identical (test_mf_features_precompute_equivalence).
    """

    uses_features_by_date = True

    def __init__(self, strategy_id: str, top_n: int = 10, sort_factor: str = "ret_20d") -> None:
        self._strategy_id = strategy_id
        self._top_n = top_n
        self._sort_factor = sort_factor

    @property
    def strategy_id(self) -> str:
        return self._strategy_id

    def generate_signals(self, ctx: StrategyContext) -> SignalFrame:
        import polars as pl

        empty = pl.DataFrame(
            schema={"asset_id": pl.Utf8, "signal_date": pl.Date,
                    "direction": pl.Utf8, "strength": pl.Float64, "confidence": pl.Float64}
        )

        if ctx.features is None or ctx.features.is_empty():
            return empty

        # R3-P2: prefer the engine's precomputed per-day partition (O(1)
        # dict lookup) over the per-day full-frame filter; a date with no
        # rows reads back None — the legacy empty-day short-circuit.
        # getattr: ctx is a duck-typed protocol (test doubles may omit the
        # optional field — see MultiFactorStrategy's S30 note).
        features_by_date = getattr(ctx, "features_by_date", None)
        if features_by_date is not None:
            day_features = features_by_date.get(ctx.as_of_date)
            if day_features is None:
                return empty
        else:
            day_features = ctx.features.filter(pl.col("trade_date") == ctx.as_of_date)
            if day_features.is_empty():
                return empty

        if self._sort_factor not in day_features.columns:
            return pl.DataFrame(
                schema={"asset_id": pl.Utf8, "signal_date": pl.Date,
                        "direction": pl.Utf8, "strength": pl.Float64, "confidence": pl.Float64}
            )

        # Rank by factor, take top N
        ranked = (
            day_features
            .drop_nulls([self._sort_factor])
            .sort(self._sort_factor, descending=True)
            .head(self._top_n)
        )

        if ranked.is_empty():
            return pl.DataFrame(
                schema={"asset_id": pl.Utf8, "signal_date": pl.Date,
                        "direction": pl.Utf8, "strength": pl.Float64, "confidence": pl.Float64}
            )

        return ranked.select([
            pl.col("asset_id"),
            pl.lit(ctx.as_of_date).alias("signal_date"),
            pl.lit("long").alias("direction"),
            pl.lit(1.0).alias("strength"),
            pl.lit(1.0).alias("confidence"),
        ])


def _compute_beta(
    portfolio_returns: list[float],
    benchmark_returns: list[float],
    window: int = 60,
) -> float | None:
    """Compute rolling beta from portfolio and benchmark returns."""
    if len(portfolio_returns) < window or len(benchmark_returns) < window:
        return None
    port = np.array(portfolio_returns[-window:])
    bench = np.array(benchmark_returns[-window:])
    cov_matrix = np.cov(port, bench)
    var = cov_matrix[1][1]
    return float(cov_matrix[0][1] / var) if var > 0 else None


def _compute_sector_exposure(
    positions_on_date: pl.DataFrame,
    sector_map: dict[str, str],
) -> dict[str, float]:
    """Compute sector exposure from positions and sector map."""
    if positions_on_date.is_empty() or not sector_map:
        return {}
    exposure: dict[str, float] = {}
    for row in positions_on_date.iter_rows(named=True):
        sector = sector_map.get(row["asset_id"], "Unknown")
        exposure[sector] = exposure.get(sector, 0.0) + abs(row["target_weight"])
    return exposure


def _extract_benchmark_returns(spec: BacktestSpec) -> list[float]:
    """Extract daily benchmark returns from spec prices."""
    if not spec.benchmark_asset_id or spec.prices.is_empty():
        return []
    bench_prices = spec.prices.filter(
        pl.col("asset_id") == spec.benchmark_asset_id
    ).sort("trade_date")
    if len(bench_prices) < 2:
        return []
    closes = bench_prices["close"].to_list()
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]


def _detect_drawdown_periods(
    nav_series: list[tuple],
) -> list[dict]:
    """Detect drawdown periods from NAV time series."""
    if len(nav_series) < 2:
        return []

    periods = []
    peak_nav = nav_series[0][1]
    peak_date = nav_series[0][0]
    in_drawdown = False
    trough_nav = peak_nav
    trough_date = peak_date
    dd_start_date = None

    for i, (td, nav) in enumerate(nav_series):
        if i == 0:
            # Initialize with first point
            peak_nav = nav
            peak_date = td
            continue

        if nav >= peak_nav:
            if in_drawdown:
                periods.append({
                    "start_date": dd_start_date,
                    "trough_date": trough_date,
                    "recovery_date": td,
                    "max_drawdown": (trough_nav - peak_nav) / peak_nav,
                    "duration_days": (td - dd_start_date).days,
                    "recovery_days": (td - trough_date).days,
                    "underwater_days": (td - dd_start_date).days,
                })
                in_drawdown = False
            peak_nav = nav
            peak_date = td
        else:
            if not in_drawdown:
                dd_start_date = peak_date
                trough_nav = nav
                trough_date = td
                in_drawdown = True
            elif nav < trough_nav:
                trough_nav = nav
                trough_date = td

    if in_drawdown:
        last_date = nav_series[-1][0]
        periods.append({
            "start_date": dd_start_date,
            "trough_date": trough_date,
            "recovery_date": None,
            "max_drawdown": (trough_nav - peak_nav) / peak_nav,
            "duration_days": (last_date - dd_start_date).days,
            "recovery_days": -1,
            "underwater_days": (last_date - dd_start_date).days,
        })

    return periods


def _iso_or_none(v: object) -> str | None:
    """Coerce a date/datetime column value to an ISO string (JSON-safe)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    isoformat = getattr(v, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    return str(v)


def _collect_external_indicator_references(
    spec: BacktestRunSpec, strategy: Strategy | None = None
) -> tuple[list[str], list[str]]:
    """S2-T3: 收集本次 run 的 spec 实际引用的外部指标 key（纯函数）。

    Returns ``(regime_keys, cross_sectional_names)``:

    - regime_keys：DSL regime 段 ``indicators`` 的值（alias → indicator_key
      的右值）。regime 求值只读 ``silver_external_indicators``
      （MarketSeriesContext），因此这些 key 是声明式外部引用，无需注册表
      匹配。
    - cross_sectional_names：截面排序/加权候选名 —— ``sort_factor``、
      ``factor_weights`` 键、DSL ``score[].factor``（剥 ``custom:`` 前缀，
      物化名对齐 S2-T1 裸名桥）、combo 子策略 ``sort_factor``。这些名字
      是否真是外部指标，需与 ``silver_external_indicators`` 注册表求交后
      由调用方定论（内置因子同名不误报）。

    ``spec.scoring_run_id`` 置位时跳过 ``sort_factor``（打分模式下排序面
    是 gold_cross_section_scores 的 score 列，不是因子名）。重复名去重
    保序。``strategy``（run_engine 自定义策略路径）为 DSL 策略对象时从
    其 ``spec`` 属性提取同一信息。
    """
    regime_keys: list[str] = []
    cross: list[str] = []

    def _add_regime(mapping: object) -> None:
        # RegimeDef.indicators 本身是 dict[str, str]（alias → indicator_key），
        # dict 与 pydantic 对象两种持有形态都按 dict 处理。
        if isinstance(mapping, dict):
            regime_keys.extend(str(v) for v in mapping.values() if v)

    def _add_score_factor(name: str) -> None:
        if name:
            cross.append(
                name[len("custom:"):] if name.startswith("custom:") else name
            )

    # 1) spec 面（run/_run_single/_run_walk_forward 路径）：dsl_spec 是
    #    StrategyDSL 的 dict 形态。
    dsl_dict = spec.dsl_spec or {}
    if isinstance(dsl_dict, dict):
        regime = dsl_dict.get("regime") or {}
        _add_regime(regime.get("indicators") if isinstance(regime, dict) else None)
        for item in dsl_dict.get("score") or []:
            if isinstance(item, dict):
                _add_score_factor(str(item.get("factor") or ""))

    # 2) 策略对象面（run_engine 路径）：DSLStrategy.spec 是 pydantic 对象。
    dsl_obj = getattr(strategy, "spec", None)
    if dsl_obj is not None:
        regime_obj = getattr(dsl_obj, "regime", None)
        _add_regime(getattr(regime_obj, "indicators", None))
        for score_item in getattr(dsl_obj, "score", None) or []:
            _add_score_factor(str(getattr(score_item, "factor", "") or ""))

    # 3) 截面候选：sort_factor（打分模式除外）/ factor_weights / combo 子策略。
    #    DSL 策略（dsl_spec 或策略对象任一形态）的排序面是 score 段（上面
    #    已收），spec.sort_factor 等排序字段在 DSL 装配分支不被消费 ——
    #    不计引用，避免默认值 ret_20d 与外部 key 撞名时误报。
    if not (dsl_dict or dsl_obj is not None):
        if not spec.scoring_run_id and spec.sort_factor:
            _add_score_factor(spec.sort_factor)
        cross.extend(str(k) for k in (spec.factor_weights or {}))
        for sub in spec.sub_strategy_configs or []:
            if isinstance(sub, dict) and sub.get("sort_factor"):
                _add_score_factor(str(sub["sort_factor"]))

    dedup_regime = list(dict.fromkeys(k for k in regime_keys if k))
    dedup_cross = list(dict.fromkeys(n for n in cross if n))
    return dedup_regime, dedup_cross


class BacktestRunner:
    """Run backtests with data from DuckDB and persist results.

    Usage::

        runner = BacktestRunner(catalog)
        run_id = runner.run(BacktestRunSpec(
            dataset_version="...",
            strategy_id="top10_momentum",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
        ))
    """

    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        self._engine = VectorBacktestEngine()

    def run(self, spec: BacktestRunSpec) -> str:
        """Execute a backtest and persist results. Returns run_id."""
        self._catalog.initialize()
        if spec.walk_forward:
            return self._run_walk_forward(spec)
        return self._run_single(spec)

    def _persist_failed_run(
        self,
        spec: BacktestRunSpec,
        exc: Exception,
        run_id: str | None = None,
        is_walk_forward: bool = False,
        n_folds: int | None = None,
    ) -> str | None:
        """S1-T5/G5: persist a *failed* run row so failures are queryable.

        The job registry already records the error string, but the run row
        historically never did (error_message 恒空). Every runner-level
        failure now leaves a ``status='failed'`` row with ``error_message``.

        When *run_id* is given (the row was already inserted by
        ``_persist_run``), the existing row is UPDATEd instead. Persistence
        errors here are logged but never mask the original exception.
        """
        try:
            _ensure_run_schema_extensions(self._catalog)
            now = datetime.now(tz=timezone.utc).isoformat()
            if run_id is not None:
                self._catalog.execute(
                    "UPDATE gold_backtest_runs SET status = 'failed', "
                    "error_message = ?, completed_at = ? WHERE run_id = ?",
                    [str(exc)[:2000], now, run_id],
                )
                return run_id
            failed_run_id = str(uuid.uuid4())
            self._catalog.execute(
                "INSERT INTO gold_backtest_runs "
                "(run_id, engine, strategy_id, dataset_version, started_at, "
                " completed_at, status, error_message, tags, is_walk_forward, n_folds) "
                "VALUES (?, ?, ?, ?, ?, ?, 'failed', ?, ?, ?, ?)",
                [
                    failed_run_id,
                    "walk_forward" if is_walk_forward else "vector",
                    spec.strategy_id,
                    spec.dataset_version,
                    now, now,
                    str(exc)[:2000],
                    json.dumps(spec.tags),
                    is_walk_forward or None,
                    n_folds,
                ],
            )
            return failed_run_id
        except Exception as persist_exc:
            logger.error(
                "Failed to persist failed-run row for %s: %s",
                spec.strategy_id, persist_exc,
            )
            return None

    def _run_single(self, spec: BacktestRunSpec) -> str:
        """Run a single backtest (existing logic extracted).

        S1-T5/G5: any failure (zero signals, load errors, persistence errors)
        leaves a ``status='failed'`` run row carrying ``error_message`` before
        the exception propagates to the job layer — never a zero-metrics
        run with an empty reason.
        """
        run_id: str | None = None
        try:
            features = self._load_features(spec)

            # When using scoring results, auto-set sort_factor to 'score'
            if spec.scoring_run_id and spec.sort_factor != "score":
                from dataclasses import replace
                spec = replace(spec, sort_factor="score")

            strategy = self._build_strategy(spec)
            # Warmup: strategies with a history gate (e.g. BreakoutPullback's
            # min_list_days+60) need pre-window rows when the window itself is
            # shorter than the lookback — WF fold backtests. Explicit
            # spec.warmup_days wins; otherwise infer from the strategy.
            warmup = spec.warmup_days or getattr(strategy, "required_history_days", 0)
            prices = self._load_prices(spec, warmup_days=warmup)
            if prices.is_empty():
                raise ValueError(f"No price data for {spec.start_date} to {spec.end_date}")
            # S1-T2: 基准缺数据显式留痕（tags.benchmark_data=missing + warning）
            self._stamp_benchmark_presence(spec, prices)
            # S2-T3: 外部指标审计供数（tags.external_indicators）
            self._stamp_external_indicator_audit(spec)

            cost_model = self._detect_cost_model(prices)

            # DSL: position.method → sizer 自动挂载；risk 段在调用方未显式传
            # risk_policies 时默认合并（调用方显式传入的优先）。
            sizer = None
            risk_policies = spec.risk_policies
            if spec.strategy_type == "DSL":
                sizer = strategy.build_sizer()  # type: ignore[attr-defined]
                if not risk_policies:
                    risk_policies = strategy.build_risk_policies()  # type: ignore[attr-defined]

            # B1 装配：DSL spec 含 regime 段时挂载状态机（无 regime 保持 None）
            regime_sm = self._regime_sm_for_strategy(strategy)
            bt_spec = BacktestSpec(
                strategy=strategy,
                prices=prices,
                start_date=spec.start_date,
                end_date=spec.end_date,
                initial_cash=spec.initial_cash,
                cost_model=cost_model,
                features=features,
                tags=spec.tags,
                sizer=sizer,
                risk_policies=risk_policies,
                extra={
                    "catalog": self._catalog,
                    # C2H (留痕门控): 本 engine run 将持久化为 run 行——
                    # 显式 opt-in 拒单留痕（内部 run 不带此标志零写库）。
                    PERSIST_FILL_TRACE_EXTRA_KEY: True,
                },
                random_seed=spec.random_seed,
                rebalance_frequency=spec.rebalance_frequency,
                regime_sm=regime_sm,
                warmup_days=warmup,
                cancel_event=spec.cancel_event,
                stage_cb=spec.stage_cb,
                # S1-T2: benchmark 直达引擎 spec（此前主路径漏传 → 指标恒 null）
                benchmark_asset_id=spec.benchmark_asset_id,
            )

            result = self._engine.run(bt_spec)
            run_id = self._persist_run(result, spec)
            if result.error is not None:
                # Engine converted a non-zero-signal failure into an
                # error-result; the row exists with error_message now —
                # surface it as a failure instead of continuing to persist
                # empty artifacts (G5).
                raise RuntimeError(result.error)
            self._persist_signals(result, run_id, spec)
            self._persist_fills(result, run_id)
            self._stamp_fill_rejections(result, run_id)
            self._persist_positions(result, run_id)
            self._persist_signal_details(result, run_id, spec)
            self._persist_rolling_risk_metrics(result, run_id)
            self._persist_drawdown_periods(result, run_id)
            self._persist_portfolio_snapshots(result, run_id)
            self._persist_risk_snapshots(result, run_id)
            self._persist_regime_scale_history(result, run_id)
            self._persist_risk_policy_states(run_id, risk_policies)
            if result.pretrade_decisions:
                self._persist_pretrade_decisions(result, run_id)
            return run_id
        except Exception as exc:
            self._persist_failed_run(spec, exc, run_id=run_id)
            raise

    def _run_walk_forward(self, spec: BacktestRunSpec) -> str:
        """Run walk-forward backtest with strategy re-fitting per fold.

        Uses WalkForwardRefit for rigorous fold splitting and IS/OOS evaluation,
        while keeping existing persistence logic for fold results.
        """
        from dataclasses import replace

        from cquant.bt_analyzer.walk_forward_refit import WalkForwardRefit

        prices = self._load_prices(spec)
        if prices.is_empty():
            raise ValueError(f"No price data for {spec.start_date} to {spec.end_date}")
        # S1-T2: WF 路径同样显式留痕基准缺数据
        self._stamp_benchmark_presence(spec, prices)
        # S2-T3: WF 主路径同样供数（tags 经 _persist_walk_forward_result 落盘）
        self._stamp_external_indicator_audit(spec)

        features = self._load_features(spec)
        strategy = self._build_strategy(spec)
        cost_model = self._detect_cost_model(prices)

        # B1 装配：walk-forward base_spec 同样挂 regime（fold 内由 refit 回调重建）
        regime_sm = self._regime_sm_for_strategy(strategy)

        bt_spec = BacktestSpec(
            strategy=strategy,
            prices=prices,
            start_date=spec.start_date,
            end_date=spec.end_date,
            initial_cash=spec.initial_cash,
            cost_model=cost_model,
            features=features,
            tags=spec.tags,
            risk_policies=spec.risk_policies,
            # C2H (留痕门控): WF 父 spec 只带 catalog、**不带** persist_
            # fill_trace——WalkForwardRefit 的内部折 run（train/test 评估）
            # 永不落 gold_backtest_runs，不得向 meta_alert_history 灌
            # 未落盘 run 的告警行。折内拒单经 FoldResult.
            # fill_rejection_summary 聚合进父 run tags（见下方
            # _stamp_rejection_summary_tags）。折的持久化 run 由
            # _run_single(fold_spec) 正常带标志留痕。
            extra={"catalog": self._catalog},
            random_seed=spec.random_seed,
            rebalance_frequency=spec.rebalance_frequency,
            regime_sm=regime_sm,
            cancel_event=spec.cancel_event,
            stage_cb=spec.stage_cb,
            # S1-T2: WF 主路径同样接通基准（fold spec 经 replace 继承）
            benchmark_asset_id=spec.benchmark_asset_id,
        )

        # Build refit callback that re-trains ML models per fold
        wf_config = spec.walk_forward
        refit_callback = self._build_refit_callback(spec, features) if spec.model_version else None

        # B1 硬约束：regime 状态机按 fold 重建（各 fold 从 initial 状态开始，
        # 避免上一 fold 的 latch 状态泄漏进下一 fold）。与 ML refit 回调组合。
        if regime_sm is not None:
            def _rebuild_regime(base_spec, train_start, train_end, fold_idx: int = 0):
                sm = self._regime_sm_for_strategy(base_spec.strategy)
                from dataclasses import replace as _replace
                return _replace(base_spec, regime_sm=sm)

            if refit_callback is not None:
                _model_refit = refit_callback

                def refit_callback(base_spec, train_start, train_end, fold_idx: int = 0):
                    fitted = _model_refit(base_spec, train_start, train_end)
                    return _rebuild_regime(fitted, train_start, train_end)
            else:
                refit_callback = _rebuild_regime

        refit = WalkForwardRefit(
            base_spec=bt_spec,
            n_folds=wf_config.n_splits,  # type: ignore[attr-defined]
            # S0-T5 G4: API WalkForwardConfig.train_ratio 直达引擎折叠器
            # （getattr 兜底：CLI/内部调用可能传非 pydantic 的 duck-typed 配置）
            train_ratio=getattr(wf_config, "train_ratio", 0.7),
            gap_days=wf_config.gap_days,  # type: ignore[attr-defined]
            refit_callback=refit_callback,
            engine=self._engine,
            # S0-T1 R3: window_type is now wired through (was a dead field):
            # 'expanding' fixes each fold's train start at the range start,
            # 'sliding' keeps the historical sliding train window.
            window_type=getattr(wf_config, "window_type", "sliding"),
        )

        wf_result = refit.run()

        # S0-T1 R5: fold-level failures must be visible, never silent.
        # S1-T5/G5: 全折失败 → 父 run 行置 failed 并落 error_message 后再上抛
        # （此前父记录直接以 completed 全零指标掩盖折失败）。
        failed_folds = [
            {"fold_id": f.fold_id, "error": f.error}
            for f in wf_result.folds
            if not f.success
        ]
        for ff in failed_folds:
            logger.warning("Fold %d failed: %s", ff["fold_id"], ff["error"])
        if not wf_result.successful_folds:
            all_failed_error = RuntimeError(
                ("All walk-forward folds failed: " if wf_result.folds
                 else "Walk-forward produced zero folds: ")
                + "; ".join(
                    f"fold {ff['fold_id']}: {ff['error']}" for ff in failed_folds
                )
            )
            self._persist_failed_run(
                spec, all_failed_error,
                is_walk_forward=True,
                n_folds=len(wf_result.folds),
            )
            raise all_failed_error

        # Persist individual fold backtest runs for downstream consumers
        fold_results = []
        for fold in wf_result.folds:
            if not fold.success:
                continue

            # Run a full single backtest for the OOS period to get persisted fills/positions
            fold_spec = replace(
                spec,
                start_date=fold.test_start,
                end_date=fold.test_end,
                eval_mode="test",
                walk_forward=None,  # prevent recursion
            )
            fold_run_id = self._run_single(fold_spec)
            # Extract per-fold OOS metrics from folds_df (test_* columns)
            oos_metrics = self._extract_oos_metrics(wf_result.folds_df, fold.fold_id)
            fold_results.append({
                "fold_id": fold.fold_id,
                "train_start": fold.train_start.isoformat(),
                "train_end": fold.train_end.isoformat(),
                "test_start": fold.test_start.isoformat(),
                "test_end": fold.test_end.isoformat(),
                "run_id": fold_run_id,
                **oos_metrics,
            })

        # Use WalkForwardRefit aggregated metrics (OOS-based, not just slice)
        aggregated = wf_result.summary()
        # S1-T5/G5: 单折失败时 summary 必须标记 degraded——不允许以
        # "全折成功" 的全零/均值指标面貌呈现 completed。
        if failed_folds:
            aggregated = {
                **aggregated,
                "degraded": True,
                "successful_folds": len(fold_results),
                "failed_folds": len(failed_folds),
            }
        run_id = self._persist_walk_forward_result(
            spec, fold_results, aggregated, failed_folds=failed_folds,
        )
        # C2H (父聚合，闭合 C2 风险②「WF 折内不汇总」): 内部折 run
        # （train+test 评估）不写告警表后，其拒单汇总聚合进父 run tags——
        # 研究者在父 run 行即可看到「整个 WF 窗口拒了多少、什么因」，
        # 不需要逐折翻内部结果。assets 为折间求和上界口径（见
        # merge_fill_rejection_summaries）。
        parent_rejections = merge_fill_rejection_summaries(
            [f.fill_rejection_summary for f in wf_result.folds if f.success]
        )
        self._stamp_rejection_summary_tags(parent_rejections, run_id)
        return run_id

    @staticmethod
    def _extract_oos_metrics(folds_df: pl.DataFrame, fold_id: int) -> dict:
        """Extract OOS metrics for one fold from WalkForwardResult.folds_df.

        folds_df stores OOS metrics with a ``test_`` prefix (from
        FoldResult.test_metrics). Map to the gold_wf_folds oos_* columns.
        Missing columns / fold rows yield None values.
        """
        mapping = {
            "test_sharpe_ratio": "oos_sharpe",
            "test_total_return": "oos_return",
            "test_max_drawdown": "oos_max_drawdown",
            "test_ic": "oos_ic",
            "test_information_coefficient": "oos_ic",
        }
        result: dict = {col: None for col in mapping.values()}
        if folds_df is None or folds_df.is_empty() or "fold_id" not in folds_df.columns:
            return result
        row = folds_df.filter(pl.col("fold_id") == fold_id)
        if row.is_empty():
            return result
        for src, dst in mapping.items():
            if src in folds_df.columns:
                value = row[src][0]
                result[dst] = float(value) if value is not None else None
        return result

    def _build_refit_callback(
        self, spec: BacktestRunSpec, features: pl.DataFrame | None
    ):
        """Build a refit callback that re-trains ML models per fold.

        Returns a callable (base_spec, train_start, train_end) -> modified_spec
        suitable for WalkForwardRefit.refit_callback.
        """
        def _refit(base_spec: BacktestSpec, train_start, train_end, fold_idx: int = 0) -> BacktestSpec:
            from dataclasses import replace as dc_replace
            import copy

            # Train a model for this fold
            model_id = self._train_fold_model(spec, train_start, train_end, fold_idx)

            # Clone strategy to avoid mutating the shared base_spec.strategy
            strategy = copy.deepcopy(base_spec.strategy)
            if hasattr(strategy, "_model_version"):
                strategy._model_version = model_id

            # Update features to training window
            fold_features = None
            if features is not None and not features.is_empty():
                fold_features = features.filter(
                    (pl.col("trade_date") >= train_start)
                    & (pl.col("trade_date") <= train_end)
                )

            return dc_replace(
                base_spec,
                strategy=strategy,
                features=fold_features,
            )

        return _refit

    def _train_fold_model(
        self, spec: BacktestRunSpec, train_start: date, train_end: date, fold_id: int
    ) -> str:
        """Train a model for a walk-forward fold."""
        from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

        features = self._load_features_for_range(spec, train_start, train_end)
        if features.is_empty():
            raise ValueError(f"No features for training period {train_start} to {train_end}")

        model_id = run_ml_prediction_pipeline(
            catalog=self._catalog,
            features=features,
            target_col=spec.label_name,
            model_id_prefix=f"{spec.strategy_id}_fold{fold_id}",
            n_splits=1,
            gap_days=0,
        )
        return model_id

    def _load_features_for_range(
        self, spec: BacktestRunSpec, start: date, end: date
    ) -> pl.DataFrame:
        """Load factor values for a specific date range."""
        if not spec.feature_set_version:
            return pl.DataFrame()
        df = self._catalog.query(
            "SELECT asset_id, trade_date, factor_name, value "
            "FROM gold_factor_values "
            "WHERE feature_set_version = ? AND trade_date >= ? AND trade_date <= ?",
            [spec.feature_set_version, start.isoformat(), end.isoformat()],
        )
        if df.is_empty():
            return pl.DataFrame()
        if df["trade_date"].dtype == pl.Utf8:
            df = df.with_columns(pl.col("trade_date").str.to_date())
        wide = df.pivot(
            index=["asset_id", "trade_date"],
            on="factor_name",
            values="value",
        )
        # S0-T4: WF 折内训练特征同样收敛到自定义池
        pool = self._custom_pool_assets(spec)
        if pool is not None:
            wide = wide.filter(pl.col("asset_id").is_in(pool))
        return wide

    def _aggregate_fold_metrics(self, fold_results: list[dict]) -> dict:
        """Aggregate metrics across walk-forward folds."""
        all_metrics = []
        for fold in fold_results:
            metrics = self.get_run_metrics(fold["run_id"])
            if metrics:
                all_metrics.append(metrics)

        if not all_metrics:
            return {}

        keys = ["sharpe_ratio", "total_return", "max_drawdown", "win_rate", "calmar_ratio"]
        aggregated = {}
        for k in keys:
            vals = [m.get(k, 0) for m in all_metrics if m.get(k) is not None]
            if vals:
                aggregated[f"avg_{k}"] = sum(vals) / len(vals)
                aggregated[f"min_{k}"] = min(vals)
                aggregated[f"max_{k}"] = max(vals)
        aggregated["n_folds"] = len(all_metrics)
        return aggregated

    def _persist_walk_forward_result(
        self,
        spec: BacktestRunSpec,
        fold_results: list[dict],
        aggregated: dict,
        failed_folds: list[dict] | None = None,
    ) -> str:
        """Persist walk-forward result to gold_backtest_runs + gold_wf_folds.

        S0-T1 R1/G5: a walk-forward run with zero successful folds must never
        be persisted as ``status='completed'`` — that is the silent-empty-result
        bug. R5: partially failed folds are recorded in
        ``gold_backtest_runs.failed_folds_json`` instead of being dropped.
        """
        if not fold_results:
            raise RuntimeError(
                f"Walk-forward run for strategy {spec.strategy_id} produced zero "
                "successful folds — refusing to persist as completed "
                f"(failed folds: {failed_folds or 'unknown'})"
            )

        run_id = str(uuid.uuid4())
        now = datetime.now(tz=timezone.utc).isoformat()

        _ensure_run_schema_extensions(self._catalog)

        self._catalog.execute(
            "INSERT INTO gold_backtest_runs "
            "(run_id, engine, strategy_id, dataset_version, started_at, completed_at, status, "
            " is_walk_forward, n_folds, aggregated_metrics_json, strategy_type, "
            " failed_folds_json, tags) "
            "VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?)",
            [
                run_id, "walk_forward", spec.strategy_id, spec.dataset_version,
                now, now, True, len(fold_results), json.dumps(aggregated),
                spec.strategy_type or "",
                json.dumps(failed_folds) if failed_folds else None,
                # S2-T3: WF 父 run 行同样落 tags（外部指标审计等留痕此前
                # 只在单段 _persist_run 通道生效，WF 行恒 NULL）
                json.dumps(spec.tags),
            ],
        )

        self._catalog.execute("""
            CREATE TABLE IF NOT EXISTS gold_wf_folds (
                run_id VARCHAR, fold_id INTEGER,
                train_start VARCHAR, train_end VARCHAR,
                test_start VARCHAR, test_end VARCHAR,
                fold_run_id VARCHAR,
                oos_sharpe        DOUBLE,
                oos_return        DOUBLE,
                oos_max_drawdown  DOUBLE,
                oos_ic            DOUBLE,
                PRIMARY KEY (run_id, fold_id)
            )
        """)
        # Per-fold OOS metrics (optional: only present when callers enrich
        # fold_results from WalkForwardResult.folds_df, whose test_* columns
        # map to oos_* here). Missing keys fall back to None.
        wf_rows = [
            (
                run_id, fold["fold_id"], fold["train_start"], fold["train_end"],
                fold["test_start"], fold["test_end"], fold["run_id"],
                fold.get("oos_sharpe"),
                fold.get("oos_return"),
                fold.get("oos_max_drawdown"),
                fold.get("oos_ic"),
            )
            for fold in fold_results
        ]
        if wf_rows:
            self._catalog.upsert(
                "gold_wf_folds",
                ["run_id", "fold_id", "train_start", "train_end",
                 "test_start", "test_end", "fold_run_id",
                 "oos_sharpe", "oos_return", "oos_max_drawdown", "oos_ic"],
                wf_rows,
                ["run_id", "fold_id"],
            )

        return run_id

    def run_engine(
        self,
        strategy,
        start_date,
        end_date,
        initial_cash=None,
        dataset_version: str = "custom",
        benchmark_asset_id: str = "",
        risk_policies=None,
        tags=None,
        rebalance_frequency: str = "1d",
    ) -> str:
        """使用自定义策略运行回测并持久化结果。

        与 ``run()`` 不同，此方法接受任意 ``Strategy`` 对象，
        绕过内置的 ``StaticTopNStrategy`` 限制。

        Parameters
        ----------
        strategy:
            任意实现了 ``Strategy`` ABC 的策略实例。
        start_date, end_date:
            回测日期范围（``date`` 类型）。
        initial_cash:
            初始资金 ``Decimal``，默认从 backtest.toml 加载（100 万）。
        dataset_version:
            写入 ``gold_backtest_runs.dataset_version`` 的标识。
        benchmark_asset_id:
            基准资产 ID，用于计算 IR/TE/Alpha。
        risk_policies:
            可选的风控 Policy 列表。
        tags:
            额外标签 dict。

        Returns
        -------
        回测运行 ID（``run_id``）。
        """
        from decimal import Decimal
        from cquant.backtest_vector.engine import BacktestSpec
        from cquant.core.toml_config import get_backtest_defaults

        if initial_cash is None:
            defaults = get_backtest_defaults()
            initial_cash = Decimal(str(defaults.get("initial_cash", 1_000_000)))

        self._catalog.initialize()

        # 构建最小化 BacktestRunSpec 用于持久化（不实际用于策略构建）
        persist_spec = BacktestRunSpec(
            dataset_version=dataset_version,
            strategy_id=strategy.strategy_id,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            tags=tags or {},
            rebalance_frequency=rebalance_frequency,
            # S1-T2: 自定义策略路径同样接通基准数据链（_load_prices 追查依据）
            benchmark_asset_id=benchmark_asset_id,
        )

        warmup = persist_spec.warmup_days or getattr(
            strategy, "required_history_days", 0
        )
        prices = self._load_prices(persist_spec, warmup_days=warmup)
        if prices.is_empty():
            raise ValueError(f"No price data for {start_date} to {end_date}")
        self._stamp_benchmark_presence(persist_spec, prices)
        # S2-T3: 自定义策略路径同样审计（DSL 策略对象从 strategy.spec 提取引用）
        self._stamp_external_indicator_audit(persist_spec, strategy=strategy)

        cost_model = self._detect_cost_model(prices)

        bt_spec = BacktestSpec(
            strategy=strategy,
            prices=prices,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            cost_model=cost_model,
            risk_policies=risk_policies or [],
            benchmark_asset_id=benchmark_asset_id,
            tags=tags or {},
            random_seed=persist_spec.random_seed,
            rebalance_frequency=persist_spec.rebalance_frequency,
            # B1 装配：DSL 策略含 regime 段时挂载状态机（无 regime 保持 None）
            regime_sm=self._regime_sm_for_strategy(strategy),
            warmup_days=warmup,
            cancel_event=persist_spec.cancel_event,
            stage_cb=persist_spec.stage_cb,
            # C2: 自定义策略路径同样接通 fill 拒单留痕通道（与 _run_single
            # 对齐——此前本路径漏传 extra，拒单在此静默无痕）。
            # C2H: 本路径的 run 同样持久化——带显式留痕标志。
            extra={
                "catalog": self._catalog,
                PERSIST_FILL_TRACE_EXTRA_KEY: True,
            },
        )

        run_id: str | None = None
        try:
            result = self._engine.run(bt_spec)
            run_id = self._persist_run(result, persist_spec)
            if result.error is not None:
                raise RuntimeError(result.error)
            self._persist_signals(result, run_id, persist_spec)
            self._persist_fills(result, run_id)
            self._stamp_fill_rejections(result, run_id)
            self._persist_positions(result, run_id)
            self._persist_signal_details(result, run_id, persist_spec)
            self._persist_rolling_risk_metrics(result, run_id)
            self._persist_drawdown_periods(result, run_id)
            self._persist_portfolio_snapshots(result, run_id)
            self._persist_risk_snapshots(result, run_id)
            self._persist_regime_scale_history(result, run_id)
            if result.pretrade_decisions:
                self._persist_pretrade_decisions(result, run_id)
            self._persist_risk_policy_states(run_id, risk_policies or [])

            logger.info("run_engine 完成: run_id=%s strategy=%s", run_id, strategy.strategy_id)
            return run_id
        except Exception as exc:
            # S1-T5/G5: run_engine 与 _run_single 同样落 failed run 行
            self._persist_failed_run(persist_spec, exc, run_id=run_id)
            raise

    def get_run_metrics(self, run_id: str) -> dict | None:
        """从 DuckDB 和 JSON 文件加载指定回测运行的完整指标字典。

        Parameters
        ----------
        run_id:
            回测运行 ID（来自 ``gold_backtest_runs.run_id``）。

        Returns
        -------
        包含所有持久化指标的字典，如果 run_id 不存在则返回 ``None``。
        """
        result = self._catalog.query(
            "SELECT metrics_uri FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
        if result.is_empty():
            return None

        metrics_uri = result["metrics_uri"][0]
        if not metrics_uri:
            return None

        metrics_path = Path(metrics_uri)
        if not metrics_path.exists():
            logger.warning("指标文件不存在：%s", metrics_path)
            return None

        return json.loads(metrics_path.read_text(encoding="utf-8"))

    def list_runs(
        self,
        limit: int = 20,
        strategy_id: str | None = None,
    ) -> "pl.DataFrame":
        """查询最近的回测运行历史。

        Parameters
        ----------
        limit:
            返回最多 N 条记录，按开始时间降序排列。
        strategy_id:
            按策略 ID 过滤，None 则返回所有策略的运行记录。

        Returns
        -------
        包含 run_id、strategy_id、status、started_at 等字段的 DataFrame。
        """
        if strategy_id is not None:
            return self._catalog.query(
                """
                SELECT run_id, engine, strategy_id, dataset_version,
                       status, started_at, completed_at, tags
                FROM gold_backtest_runs
                WHERE strategy_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                [strategy_id, limit],
            )
        return self._catalog.query(
            """
            SELECT run_id, engine, strategy_id, dataset_version,
                   status, started_at, completed_at, tags
            FROM gold_backtest_runs
            ORDER BY started_at DESC
            LIMIT ?
            """,
            [limit],
        )

    def compute_kelly_win_rates(
        self,
        run_id: str,
        min_trades: int = 5,
    ) -> dict[str, float]:
        """从指定回测运行的成交记录计算 Kelly 历史胜率。

        结果可直接传入 ``KellySizer`` 的 ``ctx.extra["win_rates"]`` 字段。

        Parameters
        ----------
        run_id:
            已完成回测运行的 ID。
        min_trades:
            计入结果的最小配对成交笔数。

        Returns
        -------
        ``dict[asset_id, win_rate]``，空字典表示无成交记录或数据不足。
        """
        from cquant.ml_lab.win_rate_utils import compute_win_rates_from_fills

        fills = self._catalog.query(
            "SELECT asset_id, side, qty, price, trade_date, total_cost "
            "FROM gold_fills WHERE run_id = ?",
            [run_id],
        )
        if fills.is_empty():
            return {}
        return compute_win_rates_from_fills(fills, min_trades=min_trades)

    def _load_prices(self, spec: BacktestRunSpec, warmup_days: int = 0) -> pl.DataFrame:
        from cquant.backtest_vector.prices import adjusted_ohlc_sql
        from cquant.backtest_vector.universe import (
            resolve_explicit_assets,
            resolve_universe,
        )

        universe_id = getattr(spec, 'universe_id', None) or "all"
        # S0-T4: 显式资产列表（临时池）优先于 universe_id 预设解析。
        # resolve_explicit_assets 对空结果显式抛错（G5：禁止静默跑空）。
        custom_ids = getattr(spec, "custom_asset_ids", None)
        if custom_ids:
            asset_ids = resolve_explicit_assets(self._catalog, custom_ids)
        else:
            asset_ids = resolve_universe(self._catalog, universe_id)  # type: ignore[assignment]

        # Warmup prefix: fetch extra calendar days before start_date so the
        # engine can hand the strategy `warmup_days` TRADING days of history
        # (1.6x calendar buffer + slack; engine trims the exact count).
        load_start = spec.start_date
        if warmup_days > 0:
            load_start = spec.start_date - timedelta(
                days=int(warmup_days * 1.6) + 10
            )

        # Shared helper returns fully-adjusted OHLC (close = adj_close or
        # close × adj_factor). Engine still reads values="close", but that
        # column is now the adjusted close, so backtests are split/dividend
        # safe without any engine change.
        query = (
            adjusted_ohlc_sql()
            + " WHERE trade_date >= ? AND trade_date <= ?"
        )
        params: list = [load_start.isoformat(), spec.end_date.isoformat()]

        if asset_ids is not None:
            if not asset_ids:
                return pl.DataFrame()
            placeholders = ",".join(["?" for _ in asset_ids])
            query += f" AND asset_id IN ({placeholders})"
            params.extend(asset_ids)

        query += " ORDER BY asset_id, trade_date"
        df = self._catalog.query(query, params)
        if not df.is_empty() and df["trade_date"].dtype == pl.Utf8:
            df = df.with_columns(pl.col("trade_date").str.to_date())

        # S1-T2: 基准行追查——基准（如宽基指数 SSE:000300）不在选股资产集时
        # 单独查行并入 prices，仅供 metrics/benchmark NAV 消费。选股分离在
        # 引擎侧完成（StrategyContext 构建时剔除基准，见 engine.py）——基准
        # 绝不进选股候选。
        df = self._append_benchmark_rows(df, spec, load_start)

        # Forward-fill missing trade dates per asset before the price matrix
        # and FillSimulator share this DataFrame (one fix covers both). Internal
        # gaps are filled; first-day NULL and delisted tails are preserved.
        if not df.is_empty():
            df = _forward_fill_long_prices(df)
            df = _handle_delisting(df, spec.end_date)
        return df

    def _append_benchmark_rows(
        self, df: pl.DataFrame, spec: BacktestRunSpec, load_start: date
    ) -> pl.DataFrame:
        """S1-T2: 追查基准价格行并在缺失于资产集时并入 prices。

        基准行只喂 metrics/benchmark NAV（``_extract_benchmark_returns`` 与
        引擎 benchmark_returns），选股分离由引擎在 StrategyContext 构建时
        剔除基准保证。基准在库中无行时原样返回（由调用方负责显式留痕，
        不许静默 null）。
        """
        bench_id = getattr(spec, "benchmark_asset_id", "") or ""
        if not bench_id:
            return df
        if not df.is_empty() and bench_id in df["asset_id"].unique().to_list():
            return df
        from cquant.backtest_vector.prices import adjusted_ohlc_sql

        bench_df = self._catalog.query(
            adjusted_ohlc_sql()
            + " WHERE trade_date >= ? AND trade_date <= ? AND asset_id = ?"
            + " ORDER BY asset_id, trade_date",
            [load_start.isoformat(), spec.end_date.isoformat(), bench_id],
        )
        if bench_df.is_empty():
            return df
        if bench_df["trade_date"].dtype == pl.Utf8:
            bench_df = bench_df.with_columns(pl.col("trade_date").str.to_date())
        if df.is_empty():
            return bench_df
        return pl.concat([df, bench_df]).sort(["asset_id", "trade_date"])

    def _stamp_benchmark_presence(
        self, spec: BacktestRunSpec, prices: pl.DataFrame
    ) -> None:
        """S1-T2/S1-T8: 基准数据缺失与部分覆盖显式留痕（G5：不许静默 null）。

        - 请求了基准但 prices 中无行（或窗口内无行）→ tags 记
          ``benchmark_data=missing`` 并 warning；
        - S1-T8: 基准行在库但未覆盖整个回测窗口（生产案例：SSE:000300
          仅覆盖 2025-02-05 起，窗口 1 月起）→ tags 记
          ``benchmark_data=partial`` + ``benchmark_coverage_from/to``（含
          覆盖起止）并 warning。metrics 的严格等长对齐（len(bm)==n）使
          部分覆盖下 beta/IR/TE/alpha 为 null——null 的原因从「无痕」
          变「有痕」。
        """
        bench_id = getattr(spec, "benchmark_asset_id", "") or ""
        if not bench_id:
            return

        def _tag_missing(detail: str) -> None:
            spec.tags["benchmark_data"] = "missing"
            logger.warning(
                "Benchmark %s has no rows in silver_prices_1d for %s..%s (%s) — "
                "beta/IR/TE/alpha will be null (tagged benchmark_data=missing)",
                bench_id, spec.start_date, spec.end_date, detail,
            )

        if prices.is_empty() or bench_id not in prices["asset_id"].unique().to_list():
            _tag_missing("absent from loaded prices")
            return

        # 窗口数学需要真日期列（prices 可能带 warmup 前缀， Utf8 时归一化）。
        df = prices
        if df["trade_date"].dtype == pl.Utf8:
            df = df.with_columns(pl.col("trade_date").str.to_date())
        window = df.filter(
            (pl.col("trade_date") >= spec.start_date)
            & (pl.col("trade_date") <= spec.end_date)
        )
        bench_win = window.filter(pl.col("asset_id") == bench_id)
        if bench_win.is_empty():
            # 行只存在于 warmup 前缀、窗口内无行——对 metrics 等同缺失。
            _tag_missing("rows only outside the backtest window")
            return

        # 覆盖度基准历：股票面窗口内首末交易日（而非 spec 日期——start_date
        # 落在非交易日时， 基准与股票同日开盘不该误报 partial）。
        stocks_win = window.filter(pl.col("asset_id") != bench_id)
        if stocks_win.is_empty():
            first_trade, last_trade = spec.start_date, spec.end_date
        else:
            first_trade = stocks_win["trade_date"].min()  # type: ignore[assignment]
            last_trade = stocks_win["trade_date"].max()  # type: ignore[assignment]
        bench_first = bench_win["trade_date"].min()
        bench_last = bench_win["trade_date"].max()
        if bench_first > first_trade or bench_last < last_trade:  # type: ignore[operator]
            spec.tags["benchmark_data"] = "partial"
            spec.tags["benchmark_coverage_from"] = bench_first.isoformat()  # type: ignore[union-attr]
            spec.tags["benchmark_coverage_to"] = bench_last.isoformat()  # type: ignore[union-attr]
            logger.warning(
                "Benchmark %s covers %s..%s but the backtest window trades "
                "%s..%s — strict length alignment makes beta/IR/TE/alpha null "
                "(tagged benchmark_data=partial, coverage_from=%s)",
                bench_id, bench_first, bench_last, first_trade, last_trade,
                bench_first.isoformat(),  # type: ignore[union-attr]
            )

    # ── S2-T3: 外部指标审计供数 ─────────────────────────────────────────────

    def _stamp_external_indicator_audit(
        self, spec: BacktestRunSpec, strategy: Strategy | None = None
    ) -> None:
        """S2-T3/G5: 把 spec 实际引用的外部指标元数据留痕到 tags。

        仿 S1-T2 ``tags.benchmark_data`` 留痕模式，写入
        ``tags.external_indicators = {key: {source, rule, imported_at,
        coverage_from, coverage_to, level, n_assets?, source_type?}}``。

        固定语义（测试锚定）：
        - **无引用 → 整个 key 不写**（旧 run 与无外部引用 run 同貌，前端
          锚点位退化显示 —，不显示空壳）。
        - regime 段 ``indicators`` 的值是声明式外部引用
          （MarketSeriesContext 只读 silver_external_indicators），无论
          注册表可读与否都计入。
        - 截面引用（sort_factor / factor_weights / DSL score / combo 子策略
          sort_factor）需与 ``silver_external_indicators`` 的
          DISTINCT indicator_key 注册表求交后才算外部引用。
        - 有引用但元数据查不到（表缺失 / key 无行 / catalog 行缺失）→
          对应字段为 null（诚实 unknown），不吞错、不造数据；查询异常
          记 warning 后降级，绝不让审计失败拖垮回测。
        """
        regime_keys, cross_names = _collect_external_indicator_references(
            spec, strategy
        )
        if not regime_keys and not cross_names:
            return

        registry = self._external_indicator_registry_keys()
        cross_refs = [n for n in cross_names if registry is not None and n in registry]
        keys = sorted(set(regime_keys) | set(cross_refs))
        if not keys:
            return

        spec.tags["external_indicators"] = self._external_indicator_metadata(keys)

    def _external_indicator_registry_keys(self) -> frozenset[str] | None:
        """外部指标注册表（DISTINCT indicator_key）。

        Returns ``None`` when the table is missing/unreadable — 审计降级为
        「截面引用不可判」（G5：留痕由调用方负责，这里只报原因）。
        """
        try:
            df = self._catalog.query(
                "SELECT DISTINCT indicator_key FROM silver_external_indicators"
            )
            return frozenset(df["indicator_key"].to_list())
        except Exception as exc:
            logger.warning(
                "external-indicator audit: registry unreadable, cross-sectional "
                "reference detection degraded: %s",
                exc,
            )
            return None

    def _external_indicator_metadata(self, keys: list[str]) -> dict[str, dict]:
        """每个引用 key 的审计元数据（全部 JSON 安全标量）。

        数据面 ``silver_external_indicators``：source（最近一次写入的
        来源，arg_max 语义与 load_external_series 一致）、覆盖起止、
        imported_at（MAX(updated_at)）、个股级 distinct asset 数。
        目录面 ``silver_external_indicator_catalog``：对齐规则
        available_date_rule（A=当日可见 / B=次交易日可见）+ source_type。
        任一面缺失 → 对应字段 null，不吞错。
        """
        meta: dict[str, dict] = {
            k: {
                "source": None,
                "source_type": None,
                "rule": None,
                "imported_at": None,
                "coverage_from": None,
                "coverage_to": None,
                "level": None,
            }
            for k in keys
        }
        placeholders = ", ".join("?" for _ in keys)

        try:
            df = self._catalog.query(
                "SELECT indicator_key, "
                "min(trade_date) AS coverage_from, "
                "max(trade_date) AS coverage_to, "
                "max(updated_at) AS imported_at, "
                "arg_max(source, updated_at) AS source, "
                "count(DISTINCT CASE WHEN asset_id <> '__MARKET__' "
                "  THEN asset_id END) AS n_assets, "
                "count(DISTINCT CASE WHEN asset_id = '__MARKET__' "
                "  THEN asset_id END) AS n_market "
                f"FROM silver_external_indicators WHERE indicator_key IN ({placeholders}) "
                "GROUP BY indicator_key",
                keys,
            )
            for row in df.to_dicts():
                entry = meta.get(row["indicator_key"])
                if entry is None:
                    continue
                n_assets = row.get("n_assets") or 0
                n_market = row.get("n_market") or 0
                entry.update({
                    "source": row.get("source"),
                    "imported_at": _iso_or_none(row.get("imported_at")),
                    "coverage_from": _iso_or_none(row.get("coverage_from")),
                    "coverage_to": _iso_or_none(row.get("coverage_to")),
                    # 个股级行存在 → stock（即使同时混有 __MARKET__ 行）；
                    # 仅市场级行 → market；一面都查不到时保持 null。
                    "level": "stock" if n_assets else ("market" if n_market else None),
                })
                if n_assets:
                    entry["n_assets"] = int(n_assets)
        except Exception as exc:
            logger.warning(
                "external-indicator audit: data-plane metadata unavailable "
                "(table missing / columns missing): %s",
                exc,
            )

        try:
            cat = self._catalog.query(
                "SELECT indicator_key, available_date_rule, source_type, "
                "source_name, last_refresh_at "
                f"FROM silver_external_indicator_catalog WHERE indicator_key IN ({placeholders})",
                keys,
            )
            for row in cat.to_dicts():
                entry = meta.get(row["indicator_key"])
                if entry is None:
                    continue
                entry["rule"] = row.get("available_date_rule")
                entry["source_type"] = row.get("source_type")
                # imported_at 优先数据面 MAX(updated_at)；数据面缺行时退到
                # catalog.last_refresh_at（仍比 null 诚实）。
                if entry["imported_at"] is None:
                    entry["imported_at"] = _iso_or_none(
                        row.get("last_refresh_at")
                    )
                if entry["source"] is None:
                    entry["source"] = row.get("source_name")
        except Exception as exc:
            logger.warning(
                "external-indicator audit: catalog-plane metadata unavailable "
                "(alignment rule will show unknown): %s",
                exc,
            )

        return meta

    def _custom_pool_assets(self, spec: BacktestRunSpec) -> list[str] | None:
        """S0-T4: 自定义池（临时/保存）解析出的资产集合；非自定义池返回 None。

        供 prices 与 features 两处共用同一解析（features 不过滤时，权重/
        排序面仍会是全市场——「接了线还是跑全市场」的另一半）。
        """
        from cquant.backtest_vector.universe import (
            resolve_explicit_assets,
            resolve_universe,
        )

        if spec.custom_asset_ids:
            return resolve_explicit_assets(self._catalog, spec.custom_asset_ids)
        uid = getattr(spec, "universe_id", "all") or "all"
        if uid.startswith("custom_"):
            resolved = resolve_universe(self._catalog, uid)
            return resolved or None
        return None

    def _load_features(self, spec: BacktestRunSpec) -> pl.DataFrame | None:
        # If scoring_run_id is set, load from cross-sectional scores
        if spec.scoring_run_id:
            df = self._catalog.query(
                "SELECT asset_id, trade_date, score FROM gold_cross_section_scores "
                "WHERE run_id = ? AND trade_date >= ? AND trade_date <= ?",
                [spec.scoring_run_id, spec.start_date.isoformat(), spec.end_date.isoformat()],
            )
            if df.is_empty():
                return None
            if df["trade_date"].dtype == pl.Utf8:
                df = df.with_columns(pl.col("trade_date").str.to_date())
            # S0-T4: 打分面同样收敛到自定义池（排序信号不得来自池外）
            pool = self._custom_pool_assets(spec)
            if pool is not None:
                df = df.filter(pl.col("asset_id").is_in(pool))
                if df.is_empty():
                    return None
            return df

        if not spec.feature_set_version:
            return None
        df = self._catalog.query(
            """
            SELECT asset_id, trade_date, factor_name, value
            FROM gold_factor_values
            WHERE feature_set_version = ?
              AND trade_date >= ? AND trade_date <= ?
            """,
            [spec.feature_set_version, spec.start_date.isoformat(), spec.end_date.isoformat()],
        )
        if df.is_empty():
            return None

        # Pivot to wide format: asset_id, trade_date, factor1, factor2, ...
        if df["trade_date"].dtype == pl.Utf8:
            df = df.with_columns(pl.col("trade_date").str.to_date())

        wide = df.pivot(
            index=["asset_id", "trade_date"],
            on="factor_name",
            values="value",
        )
        # S0-T4: 特征面收敛到自定义池——prices 过滤而 features 不过滤时，
        # 排序/权重面仍是全市场（含零权重持仓噪声与池外选股风险）
        pool = self._custom_pool_assets(spec)
        if pool is not None:
            wide = wide.filter(pl.col("asset_id").is_in(pool))
        return wide

    def _dsl_validation_context(self):
        """DSL 校验上下文：因子目录快照（物化 ∪ 内置 ∪ 自定义）。

        known_factors = gold_factor_values distinct ∪ BUILTIN_FACTORS 名；
        custom_factors / factor_registry 来自 meta_custom_factors（复用
        custom_factor_loader，与物化管线同源）。catalog 缺失（纯内存场景）
        返回 (None, {})——schema 层跳过存在性检查。
        """
        from cquant.strategy_dsl.schema import ValidationContext

        if self._catalog is None:
            return None, {}
        from cquant.factorlab.custom_factor_loader import load_custom_factors
        from cquant.factorlab.factors import BUILTIN_FACTORS

        known = {f.name for f in BUILTIN_FACTORS}
        try:
            df = self._catalog.query(
                "SELECT DISTINCT factor_name FROM gold_factor_values"
            )
            if not df.is_empty():
                known.update(df["factor_name"].to_list())
        except Exception as exc:
            logger.debug("gold_factor_values unavailable for DSL validation: %s", exc)
        custom = {f.name: f for f in load_custom_factors(self._catalog)}
        return (
            ValidationContext(known_factors=known, custom_factors=set(custom)),
            custom,
        )

    def _regime_sm_for_strategy(self, strategy: Strategy) -> "object | None":
        """Build a fresh RegimeStateMachine for DSL strategies with a regime segment.

        Returns None for non-DSL / regime-less strategies (zero behaviour change).
        A fresh instance is returned on every call so callers that re-invoke this
        per fold / per run always start from the initial state (no latch leak).
        """
        dsl = getattr(strategy, "spec", None)
        regime = getattr(dsl, "regime", None)
        if regime is None:
            return None
        from cquant.strategy_dsl.market_context import MarketSeriesContext
        from cquant.strategy_dsl.regime import RegimeStateMachine

        return RegimeStateMachine(regime, MarketSeriesContext(self._catalog))

    def _build_strategy(self, spec: BacktestRunSpec, depth: int = 0) -> Strategy:
        """Build a Strategy from spec.

        depth = number of Combo ancestors (top-level = 0). Nested Combo
        strategies beyond depth 3 are rejected (see Combo branch).
        """
        if spec.strategy_type == "StaticTopN":
            return StaticTopNStrategy(
                strategy_id=spec.strategy_id,
                top_n=spec.top_n,
                sort_factor=spec.sort_factor,
            )
        if spec.strategy_type == "MLModelStrategy":
            if not spec.model_version:
                raise ValueError(
                    "model_version is required for MLModelStrategy. "
                    "Please train a model in ML Lab first."
                )
            from cquant.backtest_vector.strategies.ml_strategy import MLModelStrategy
            return MLModelStrategy(
                strategy_id=spec.strategy_id,
                model_version=spec.model_version,
                top_n=spec.top_n,
                label_name=spec.label_name,
            )
        if spec.strategy_type == "DSL":
            from cquant.strategy_dsl.executor import DSLStrategy
            from cquant.strategy_dsl.schema import StrategyDSL

            if not spec.dsl_spec:
                raise ValueError(
                    "dsl_spec is required for DSL strategy (StrategyDSL dict/YAML config)."
                )
            context, factor_registry = self._dsl_validation_context()
            return DSLStrategy(
                spec=StrategyDSL.from_dict(spec.dsl_spec, context=context),
                catalog=self._catalog,
                factor_registry=factor_registry,
                top_n=spec.top_n,
            )
        if spec.strategy_type == "MultiFactor":
            from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy
            # Legacy strategies (no factor_weights): historical single-factor
            # fallback {sort_factor: 1.0}, unchanged.
            if spec.factor_weights is None:
                mf_weights: dict[str, float] = {spec.sort_factor: 1.0}
            else:
                if all(w == 0 for w in spec.factor_weights.values()):
                    raise ValueError(
                        f"factor_weights 全为零: {spec.factor_weights} — "
                        "合成得分恒为 0，请配置非零权重"
                    )
                mf_weights = dict(spec.factor_weights)
            return MultiFactorStrategy(
                strategy_id=spec.strategy_id,
                factor_weights=mf_weights,
                top_n=spec.top_n,
                missing_factor_strategy=spec.missing_factor_strategy,
                penalty_per_missing=spec.penalty_per_missing,
            )
        if spec.strategy_type == "MarketNeutral":
            from cquant.backtest_vector.strategies.market_neutral import MarketNeutralStrategy
            return MarketNeutralStrategy(
                strategy_id=spec.strategy_id,
                factor_col=spec.sort_factor,
                top_n=spec.top_n,
                short_n=spec.short_n,
            )
        if spec.strategy_type == "SectorRotation":
            from cquant.backtest_vector.strategies.sector_rotation import SectorRotationStrategy
            return SectorRotationStrategy(
                strategy_id=spec.strategy_id,
                factor_col=spec.sort_factor,
                sector_map=spec.sector_map or None,
                top_sectors=spec.top_sectors,
                top_n_per_sector=spec.top_n_per_sector,
            )
        if spec.strategy_type == "Combo":
            if depth >= 3:
                raise ValueError(
                    "combo nesting exceeds depth limit 3 "
                    f"(at strategy {spec.strategy_id!r})"
                )
            from cquant.backtest_vector.strategies.combo import CompositeStrategy
            sub_strategies = [
                self._build_strategy_from_config(cfg, idx, depth=depth)
                for idx, cfg in enumerate(spec.sub_strategy_configs)
            ]
            return CompositeStrategy(
                strategy_id=spec.strategy_id,
                strategies=sub_strategies,
                method=spec.combo_method,
            )
        if spec.strategy_type == "CustomWeightStrategy":
            from cquant.backtest_vector.strategies.custom_weight_strategy import CustomWeightStrategy
            return CustomWeightStrategy(
                strategy_id=spec.strategy_id,
                weights=spec.custom_weights or {},
            )
        if spec.strategy_type == "IndicatorSignal":
            from cquant.backtest_vector.strategies.indicator_signal import IndicatorSignalStrategy
            return IndicatorSignalStrategy(
                strategy_id=spec.strategy_id,
                entry_conditions=spec.entry_conditions,
                exit_conditions=spec.exit_conditions,
                indicators=spec.indicator_specs,
                max_positions=spec.top_n,
            )
        if spec.strategy_type == "BreakoutPullback":
            from cquant.backtest_vector.strategies.breakout_pullback import (
                BreakoutPullbackConfig,
                BreakoutPullbackStrategy,
            )
            cfg = BreakoutPullbackConfig(**spec.breakout_config) if spec.breakout_config else BreakoutPullbackConfig()
            cfg.max_positions = spec.top_n
            return BreakoutPullbackStrategy(
                strategy_id=spec.strategy_id,
                config=cfg,
            )
        raise ValueError(f"unknown strategy_type: {spec.strategy_type!r}")

    def _build_strategy_from_config(
        self, cfg: dict, idx: int, depth: int = 0
    ) -> Strategy:
        """Build a sub-strategy from a config dict (used by Combo).

        depth = depth of the *parent* Combo (top-level Combo passes 0).
        Passthrough: fields provided in the child config override the
        strategy defaults; absent/None keeps defaults (None does not
        override — e.g. factor_weights=None keeps the legacy
        {sort_factor: 1.0} MultiFactor fallback).
        """
        stype = cfg.get("strategy_type")
        if not stype:
            raise ValueError(
                f"sub_strategy_configs[{idx}]: 'strategy_type' is required "
                "(silent StaticTopN fallback was removed)"
            )
        sid = f"{cfg.get('strategy_id', 'sub')}_{idx}"
        dsl_spec = cfg.get("dsl_spec") or {}
        if stype == "DSL" and isinstance(dsl_spec, dict) and dsl_spec.get("regime"):
            logger.warning(
                "子策略 %s 的 regime 段被忽略——regime 是组合级语义", sid
            )
        sub_spec = BacktestRunSpec(
            dataset_version="",
            strategy_id=sid,
            start_date=date.today(),
            end_date=date.today(),
            strategy_type=stype,
            top_n=cfg.get("top_n", 10),
            sort_factor=cfg.get("sort_factor", "ret_20d"),
            model_version=cfg.get("model_version", ""),
            label_name=cfg.get("label_name", "ret_5d"),
            short_n=cfg.get("short_n", 10),
            sector_map=cfg.get("sector_map", {}),
            top_sectors=cfg.get("top_sectors", 3),
            top_n_per_sector=cfg.get("top_n_per_sector", 3),
            entry_conditions=cfg.get("entry_conditions", []),
            exit_conditions=cfg.get("exit_conditions", []),
            indicator_specs=cfg.get("indicator_specs", []),
            # ── A2 passthrough (only when provided in child config) ──
            factor_weights=cfg.get("factor_weights"),
            missing_factor_strategy=cfg.get("missing_factor_strategy", "fill_0"),
            penalty_per_missing=cfg.get("penalty_per_missing", 0.5),
            dsl_spec=dsl_spec,
            breakout_config=cfg.get("breakout_config", {}),
            custom_weights=cfg.get("custom_weights", {}),
            sub_strategy_configs=cfg.get("sub_strategy_configs", []),
            combo_method=cfg.get("combo_method", "equal_weight"),
        )
        return self._build_strategy(sub_spec, depth=depth + 1)

    def _detect_cost_model(self, prices: pl.DataFrame) -> CostModel:
        """Detect cost model based on asset_id exchange prefix."""
        if prices.is_empty():
            return CostModel.for_cn()
        sample_ids = prices["asset_id"].head(5).to_list()
        for aid in sample_ids:
            if aid and aid.startswith(("NYSE:", "NASDAQ:", "AMEX:")):
                return CostModel.for_us()
            if aid and aid.startswith("HKEX:"):
                return CostModel.for_hk()
        return CostModel.for_cn()

    @staticmethod
    def _compute_turnover(result) -> float | None:
        """安全计算换手率，无 positions 数据时返回 None。"""
        try:
            from cquant.backtest_vector.metrics import compute_portfolio_turnover
            if result.positions.is_empty():
                return None
            return compute_portfolio_turnover(result.positions)
        except Exception as exc:
            logger.debug("Turnover computation failed: %s", exc)
            return None

    @staticmethod
    def _compute_hhi(result) -> float | None:
        """安全计算 HHI，无 positions 数据时返回 None。"""
        try:
            from cquant.backtest_vector.metrics import compute_hhi
            if result.positions.is_empty():
                return None
            return compute_hhi(result.positions)
        except Exception as exc:
            logger.debug("HHI computation failed: %s", exc)
            return None

    def _persist_run(self, result, spec: BacktestRunSpec) -> str:
        """Write backtest run metadata to gold_backtest_runs."""
        metrics_dict = {
            "total_return": result.metrics.total_return,
            "annualized_return": result.metrics.annualized_return,
            "annualized_volatility": result.metrics.annualized_volatility,
            "sharpe_ratio": result.metrics.sharpe_ratio,
            "sortino_ratio": result.metrics.sortino_ratio,
            "max_drawdown": result.metrics.max_drawdown,
            "calmar_ratio": result.metrics.calmar_ratio,
            "win_rate": result.metrics.win_rate,
            "profit_factor": result.metrics.profit_factor,
            "var_95": result.metrics.var_95,
            "cvar_95": result.metrics.cvar_95,
            "beta": result.metrics.beta,
            "total_trades": result.metrics.total_trades,
            "trading_days": result.metrics.trading_days,
            "information_ratio": result.metrics.information_ratio,
            "tracking_error": result.metrics.tracking_error,
            "alpha": result.metrics.alpha,
            "turnover_pct": self._compute_turnover(result),
            "hhi": self._compute_hhi(result),
        }

        # Write metrics to a JSON artifact
        metrics_dir = Path("data/backtest_artifacts")
        metrics_dir.mkdir(parents=True, exist_ok=True)
        metrics_path = metrics_dir / f"{result.run_id}.json"
        metrics_path.write_text(json.dumps(metrics_dict, indent=2))

        _ensure_run_schema_extensions(self._catalog)
        self._catalog.execute(
            """
            INSERT INTO gold_backtest_runs
                (run_id, engine, strategy_id, dataset_version, signal_set_version,
                 cost_model_config, started_at, completed_at, status, metrics_uri, tags,
                 benchmark_asset_id, strategy_type, error_message)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                result.run_id,
                "vector",
                result.strategy_id,
                spec.dataset_version,
                spec.feature_set_version or None,
                json.dumps({"model": "default"}),
                result.started_at.isoformat(),
                (result.completed_at or datetime.now(tz=timezone.utc)).isoformat(),
                "completed" if result.error is None else "failed",
                str(metrics_path),
                json.dumps(spec.tags),
                spec.benchmark_asset_id or "",
                spec.strategy_type or "",
                # S1-T5/G5: error 落 run 行（此前只有 job 行有错误串）
                result.error,
            ],
        )

        logger.info("Persisted backtest run %s → %s", result.run_id, metrics_path)
        return result.run_id

    def _persist_signals(self, result, run_id: str, spec: BacktestRunSpec) -> None:
        """Write trading signals to gold_signals.

        R3-P0: Arrow batch upsert（DataFrame 直写）。帧构造与旧逐行 tuple
        路径逐值等价：``float(row.get("target_weight", 0) or 0)`` ≡
        ``fill_null(0)``（NaN 两路都原样通过；0/None → 0），``str(trade_date)``
        ≡ Date→Utf8 ISO cast。写出行集/列序由 _GOLD 列清单与 upsert 批量
        路径保证与旧路径一致（等价闸门见 test_upsert_batch_equivalence）。
        """
        positions = result.positions
        if positions.is_empty():
            return

        if "target_weight" in positions.columns:
            weight = pl.col("target_weight").cast(pl.Float64).fill_null(0.0)
        else:
            weight = pl.lit(0.0, dtype=pl.Float64)
        frame = positions.select(
            pl.lit(run_id, dtype=pl.Utf8).alias("signal_set_version"),
            pl.lit(result.strategy_id, dtype=pl.Utf8).alias("strategy_id"),
            pl.col("trade_date").cast(pl.Utf8),
            pl.col("asset_id").cast(pl.Utf8),
            weight.alias("signal"),
            pl.lit("long", dtype=pl.Utf8).alias("direction"),
            pl.lit(1.0, dtype=pl.Float64).alias("confidence"),
            weight.alias("target_weight"),
        )
        try:
            self._catalog.upsert(
                "gold_signals",
                ["signal_set_version", "strategy_id", "trade_date", "asset_id",
                 "signal", "direction", "confidence", "target_weight"],
                frame,
                ["signal_set_version", "strategy_id", "trade_date", "asset_id"],
            )
            logger.info("Persisted %d signals to gold_signals", frame.height)
        except Exception as exc:
            logger.warning("Failed to persist signals: %s", exc)

    def _persist_fills(self, result, run_id: str) -> None:
        """Write order fills to gold_fills.

        Failures are surfaced (error log + ``fills_persisted=false`` stamped
        into the run's tags) instead of being swallowed at warning level.
        """
        fills = result.fills
        if fills.is_empty():
            # W1H: 空早退也盖章——真零成交 run 的 tag 缺席会被前端读成
            # 「旧 run / 未知」，与写失败不可区分。盖 fills_persisted=True +
            # fills_count=0（输出通道先例：S1-T8 成功戳 / B2 三态透出）；
            # 与非空路径同构，盖章自身失败走 _mark_fills_persist_failure（G5）。
            try:
                self._stamp_run_tags(
                    run_id, {"fills_persisted": True, "fills_count": 0}
                )
            except Exception as exc:
                self._mark_fills_persist_failure(run_id, exc)
            return

        import uuid as _uuid

        try:
            # S1-T8: 写前自迁移——存量库缺列（如 raw_close）时先补齐，
            # 否则下方 INSERT 直接 Binder Error（生产 run da85dfb8 教训）。
            _ensure_fills_schema(self._catalog)
            # R3-P0: Arrow batch upsert（DataFrame 直写）。帧构造与旧逐行
            # tuple 路径逐值等价：``or 0`` ≡ fill_null(0)（NaN 原样通过）、
            # ``float(x or 0) or None``（raw_close None/0 → NULL，非零保留）
            # ≡ when(fill_null(0) != 0)、``int(qty)`` ≡ Int64 cast。
            # fill_id 保持逐行 uuid4（值本身按 run 随机，等价闸门在
            # test_upsert_batch_equivalence 以排除 fill_id 的对照覆盖）。
            # 旧 row.get(...) 对缺失的可选列容错（commission 族缺失 → 0、
            # raw_close 缺失 → NULL）；归一化补全空列后下方表达式给出同值。
            for _opt in ("commission", "stamp_duty", "slippage", "total_cost",
                         "raw_close"):
                if _opt not in fills.columns:
                    fills = fills.with_columns(
                        pl.lit(None, dtype=pl.Float64).alias(_opt)
                    )
            fill_ids = pl.Series(
                "fill_id",
                [str(_uuid.uuid4()) for _ in range(fills.height)],
                dtype=pl.Utf8,
            )
            frame = fills.select(
                pl.lit(run_id, dtype=pl.Utf8).alias("run_id"),
                pl.col("trade_date").cast(pl.Utf8),
                pl.col("asset_id").cast(pl.Utf8),
                pl.col("side").cast(pl.Utf8),
                pl.col("qty").cast(pl.Int64),
                pl.col("price").cast(pl.Float64),
                pl.col("notional").cast(pl.Float64),
                pl.col("commission").cast(pl.Float64).fill_null(0.0),
                pl.col("stamp_duty").cast(pl.Float64).fill_null(0.0),
                pl.col("slippage").cast(pl.Float64).fill_null(0.0),
                pl.col("total_cost").cast(pl.Float64).fill_null(0.0),
                pl.when(
                    pl.col("raw_close").cast(pl.Float64).fill_null(0.0) != 0.0
                ).then(pl.col("raw_close").cast(pl.Float64))
                .otherwise(pl.lit(None, dtype=pl.Float64))
                .alias("raw_close"),
            ).with_columns(fill_ids)
            self._catalog.upsert(
                "gold_fills",
                # S1-T8: 列集派生自 _GOLD_FILLS_COLUMNS（与迁移清单单一事实源，
                # 杜绝 INSERT 加列而清单漏改的二次漂移）。
                [col for col, _ in _GOLD_FILLS_COLUMNS],
                frame,
                ["fill_id"],
            )
            logger.info("Persisted %d fills to gold_fills", frame.height)
            # B2: explicit success stamp — absent no longer has to be read as
            # "probably fine"; tags now carry the full true/false tri-state.
            # W1H: fills_count 让前端区分「真零成交」（count=0）与「写成功
            # 读回零」（count>0 但查询为空 → 数据湖/权限异常态）。
            self._stamp_run_tags(
                run_id, {"fills_persisted": True, "fills_count": frame.height}
            )
        except Exception as exc:
            logger.error(
                "Failed to persist %d fills to gold_fills for run %s: %s",
                fills.height, run_id, exc, exc_info=True,
            )
            self._mark_fills_persist_failure(run_id, exc)

    def _mark_fills_persist_failure(self, run_id: str, exc: Exception) -> None:
        """Stamp ``fills_persisted=false`` + error summary into the run's tags."""
        self._mark_persist_failure(run_id, exc, "fills_persisted", "fills_error")

    def _stamp_fill_rejections(self, result, run_id: str) -> None:
        """C2（fill 拒单可见性）: 把 fill 层拒单汇总盖进 run tags。

        来源 ``result.fill_rejection_summary``（引擎侧 AShareFillSimulator
        聚合，逐拒因明细已由模拟器写 meta_alert_history）。盖章键与口径
        见 :meth:`_stamp_rejection_summary_tags`。
        """
        summary = getattr(result, "fill_rejection_summary", None) or {}
        self._stamp_rejection_summary_tags(summary, run_id)

    def _stamp_rejection_summary_tags(self, summary: dict, run_id: str) -> None:
        """把拒单汇总 dict 盖进 run tags（C2 单 run / C2H WF 父聚合共用）。

        - ``fill_rejections``: {category: 拒单事件数}（如 {"untradable": 40}）
        - ``fill_rejection_assets``: {category: 去重资产数}（ML-1 诊断口径：
          「top20 里 155 只不可交易」；WF 父聚合时为折间求和上界）

        无拒单不盖戳（干净 run 零噪音）。盖章失败走 _stamp_run_tags 自身的
        error 日志——拒单汇总是遥测（明细已在 alert 表），不应影响 run 状态。
        """
        events = (summary or {}).get("events") or {}
        if not events:
            return
        updates = {"fill_rejections": events}
        assets = summary.get("assets") or {}
        if assets:
            updates["fill_rejection_assets"] = assets
        self._stamp_run_tags(run_id, updates)

    def _mark_persist_failure(
        self, run_id: str, exc: Exception, flag: str, error_key: str
    ) -> None:
        """Stamp ``<flag>=false`` + error summary into the run's tags.

        Shared by the fills / positions persistence failure paths.

        Defensive on legacy tags values: if the existing tags column holds
        non-dict JSON (a bare string/array — e.g. written by an older
        version), the original value is preserved under ``tags_legacy``
        rather than silently discarded before the new dict is written.
        """
        try:
            tags_row = self._catalog.query(
                "SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id]
            )
            tags: dict = {}
            legacy_value: str | None = None
            if not tags_row.is_empty():
                raw = tags_row["tags"][0]
                if raw:
                    if isinstance(raw, dict):
                        tags = dict(raw)
                    else:
                        try:
                            parsed = json.loads(raw) if isinstance(raw, str) else raw
                            if isinstance(parsed, dict):
                                tags = parsed
                            else:
                                # Valid JSON but not an object (string, list,
                                # number, ...) — keep it instead of dropping.
                                legacy_value = raw if isinstance(raw, str) else json.dumps(parsed)
                        except (TypeError, ValueError):
                            legacy_value = str(raw)
            if legacy_value is not None:
                tags["tags_legacy"] = legacy_value
            tags[flag] = False
            tags[error_key] = f"{type(exc).__name__}: {exc}"[:500]
            self._catalog.execute(
                "UPDATE gold_backtest_runs SET tags = ? WHERE run_id = ?",
                [json.dumps(tags), run_id],
            )
        except Exception as mark_exc:
            logger.error(
                "Failed to stamp %s=false for run %s: %s", flag, run_id, mark_exc
            )

    # ------------------------------------------------------------------
    # B2: per-run signal details (gold_bt_signal_details)
    # ------------------------------------------------------------------

    def _persist_signal_details(self, result, run_id: str, spec=None) -> None:
        """Write per-rebalance signal details to gold_bt_signal_details (B2).

        Sources ``result.signal_details`` — the engine's read-after-clear
        capture of the strategy's optional ``last_score_detail`` plus the
        rebalance's prev/new holding sets. Per date, each scored asset is
        classified (enter / hold / exit / candidate) against the two holding
        sets; boundary trim (D2-A) keeps holdings + exits + top candidates
        by rank with a hard ``4 x top_n`` rows-per-day cap.

        R3-P5: per-record classification/trim is vectorised (Polars) and the
        write goes through the R3-P0 Arrow batch upsert — one frame for the
        whole run instead of per-row tuple executemany. Written rows are
        row-for-row identical to the former per-row Python build (order,
        truncation set, factor JSON formatting included); gated by
        test_signal_details_batch_equivalence (fuzz oracle vs the legacy
        per-row logic) + A/B full-assembly digests.

        Missing factors (merged daily snapshots from the engine) are stamped
        into the run's tags as ``signals_missing_factors`` (JSON list); the
        key is omitted when nothing is missing.

        Failures follow the fills pattern: ``signals_persisted=false`` +
        error summary in tags — the run's status is unaffected.
        """
        try:
            records = getattr(result, "signal_details", None) or []
            top_n = max(int(getattr(spec, "top_n", 10) or 10), 1)
            frames: list[pl.DataFrame] = []
            for rec in records:
                frame = self._signal_detail_frame(rec, run_id, top_n)
                if frame is not None:
                    frames.append(frame)
            if frames:
                merged = frames[0] if len(frames) == 1 else pl.concat(frames)
                self._catalog.upsert(
                    "gold_bt_signal_details",
                    list(_SIGNAL_DETAIL_COLUMNS),
                    merged,
                    ["run_id", "trade_date", "asset_id"],
                )
                logger.info(
                    "Persisted %d signal detail rows to gold_bt_signal_details",
                    merged.height,
                )
            missing = sorted(set(getattr(result, "missing_factors", None) or []))
            if missing:
                self._stamp_run_tags(
                    run_id, {"signals_missing_factors": json.dumps(missing)}
                )
        except Exception as exc:
            logger.error(
                "Failed to persist signal details for run %s: %s",
                run_id, exc, exc_info=True,
            )
            self._mark_persist_failure(run_id, exc, "signals_persisted", "signals_error")

    @staticmethod
    def _signal_detail_frame(
        rec: dict, run_id: str, top_n: int,
    ) -> pl.DataFrame | None:
        """Vectorised classification of one rebalance record (R3-P5).

        Semantics contract — bit-for-bit the legacy per-row build
        (``_signal_detail_rows`` oracle in test_signal_details_batch_equivalence):

        Actions (detail asset set vs prev/new holding sets):
        - enter: in new holdings, not in prev
        - hold:  in both holding sets
        - exit:  in prev, not in new (scored exits keep their factor parts;
                 unscored exits get NULL score/rank/factor json)
        - candidate: scored but in neither holding set

        Boundary trim (D2-A): keep the full holding set + the day's exits +
        the best-ranked candidates, with a hard cap of 4 x top_n rows.
        Candidates beyond the budget are dropped best-rank-first-kept; ties
        and NULL ranks resolve in cross-section row order (stable sort).
        On cap breach (holdings + exits alone exceed 4 x top_n) rows are
        trimmed exits/holds first, then by rank — never a blind head slice.

        Duplicate asset_id rows collapse to the LAST occurrence's values at
        the FIRST occurrence's position (Python dict semantics of the legacy
        ``classified`` build). NULL asset_id raises (the legacy path crashed
        downstream on ``sorted(keep)`` — surfaced as signals_persisted=false;
        here the failure is raised explicitly instead of ever writing
        NULL-keyed rows).

        ``factor_scores_json`` stays Python ``json.dumps`` over the kept
        rows only (NOT a Polars string build): json's float repr
        (``1e-05`` / ``Infinity``) differs from Polars' cast formatting
        (``0.00001`` / ``inf``) — formatting parity is part of the gate.
        """
        detail = rec.get("detail")
        if detail is None or (hasattr(detail, "is_empty") and detail.is_empty()):
            return None

        td = rec.get("trade_date")
        prev: dict[str, float] = rec.get("prev_weights") or {}
        new: dict[str, float] = rec.get("new_weights") or {}
        cap = 4 * top_n
        weight_cols = [c for c in detail.columns if c.startswith("_w_")]

        if detail["asset_id"].null_count():
            raise ValueError(
                f"signal-detail cross-section for {td} contains NULL asset_id "
                "rows; refusing to persist malformed detail"
            )

        # Normalise consumed columns: absent score/rank → NULL (legacy
        # iter_rows ``.get`` semantics); factor parts coerced to Float64
        # (legacy ``float()``).
        det = detail.select(
            pl.col("asset_id").cast(pl.Utf8),
            (pl.col("score").cast(pl.Float64) if "score" in detail.columns
             else pl.lit(None, dtype=pl.Float64).alias("score")),
            (pl.col("rank").cast(pl.Int64) if "rank" in detail.columns
             else pl.lit(None, dtype=pl.Int64).alias("rank")),
            *[pl.col(c).cast(pl.Float64) for c in weight_cols],
        )
        if det["asset_id"].is_duplicated().any():
            det = (
                det.with_row_index("__pos")
                .group_by("asset_id", maintain_order=True)
                .agg(pl.exclude("asset_id", "__pos").sort_by("__pos").last())
            )
        det_ids = set(det["asset_id"].to_list())

        prev_keys = list(prev.keys())
        new_keys = list(new.keys())
        keep_ids = set(new_keys) | (set(prev_keys) - set(new_keys))
        budget = max(cap - len(keep_ids), 0)

        det = det.with_columns(
            pl.when(pl.col("asset_id").is_in(new_keys) & ~pl.col("asset_id").is_in(prev_keys))
            .then(pl.lit("enter"))
            .when(pl.col("asset_id").is_in(new_keys))
            .then(pl.lit("hold"))
            .when(pl.col("asset_id").is_in(prev_keys))
            .then(pl.lit("exit"))
            .otherwise(pl.lit("candidate"))
            .alias("__action")
        )
        held = det.filter(pl.col("__action") != "candidate")
        candidates = (
            det.filter(pl.col("__action") == "candidate")
            # best rank first, NULLs last, stable in cross-section order —
            # the legacy ``sorted(key=(rank is None, rank or 0))`` over the
            # classified dict's insertion order
            .sort("rank", nulls_last=True, maintain_order=True)
            .head(budget)
        )
        scored = pl.concat([held, candidates])

        names = [c[len("_w_"):] for c in weight_cols]
        if names:
            part_lists = [scored[c].to_list() for c in weight_cols]
            factor_json = [
                json.dumps(dict(zip(names, vals))) for vals in zip(*part_lists)
            ]
        else:
            factor_json = ["{}"] * scored.height
        scored = scored.select(
            pl.col("asset_id"), pl.col("score"), pl.col("rank"),
            pl.col("__action"), pl.Series(
                "factor_scores_json", factor_json, dtype=pl.Utf8),
        )

        # unscored keep-members (in prev/new holdings but not in the day's
        # cross-section): exit when held-and-dropped, else enter/hold by
        # membership — NULL score/rank/factor json
        unscored_rows = []
        for aid in sorted(keep_ids - det_ids):
            if aid in prev and aid not in new:
                action = "exit"
            elif aid in prev:
                action = "hold"
            else:
                action = "enter"
            unscored_rows.append((aid, action))
        if unscored_rows:
            unscored = pl.DataFrame(
                {
                    "asset_id": [a for a, _ in unscored_rows],
                    "score": [None] * len(unscored_rows),
                    "rank": [None] * len(unscored_rows),
                    "__action": [t for _, t in unscored_rows],
                    "factor_scores_json": [None] * len(unscored_rows),
                },
                schema={
                    "asset_id": pl.Utf8, "score": pl.Float64, "rank": pl.Int64,
                    "__action": pl.Utf8, "factor_scores_json": pl.Utf8,
                },
            )
            kept = pl.concat([scored, unscored])
        else:
            kept = scored

        # prev/new weights, missing → 0.0 (legacy ``float(d.get(aid, 0.0))``);
        # values are float()-coerced at frame build (a None weight raises,
        # same visible failure as the legacy per-row float(None))
        pw = pl.DataFrame(
            {"asset_id": prev_keys, "prev_weight": [float(w) for w in prev.values()]},
            schema={"asset_id": pl.Utf8, "prev_weight": pl.Float64},
        )
        nw = pl.DataFrame(
            {"asset_id": new_keys, "new_weight": [float(w) for w in new.values()]},
            schema={"asset_id": pl.Utf8, "new_weight": pl.Float64},
        )
        kept = (
            kept.join(pw, on="asset_id", how="left")
            .join(nw, on="asset_id", how="left")
            .with_columns(
                pl.col("prev_weight").fill_null(0.0),
                pl.col("new_weight").fill_null(0.0),
            )
        )

        # legacy row order: ``sorted(keep)`` — asset_id ascending per record
        kept = kept.sort("asset_id")
        if kept.height > cap:
            logger.warning(
                "signal-detail cap breached (%d > %d) — trimming (exits first, "
                "then rank); check sizer/max_positions overrides vs top_n",
                kept.height, cap,
            )
            # Rows arrive in asset_id order; a blind [:cap] slice would keep
            # alphabetically-first assets and could drop exit rows that
            # document a position close. Prioritize exits/holds, then rank.
            kept = (
                kept.with_columns(
                    pl.when(pl.col("__action") == "exit").then(pl.lit(0, dtype=pl.Int8))
                    .when(pl.col("__action") == "hold").then(pl.lit(1, dtype=pl.Int8))
                    .when(pl.col("__action") == "enter").then(pl.lit(2, dtype=pl.Int8))
                    .otherwise(pl.lit(3, dtype=pl.Int8))
                    .alias("__prio")
                )
                .sort(["__prio", "rank"], nulls_last=True, maintain_order=True)
                .head(cap)
                .drop("__prio")
            )

        # trade_date 走 ``str(td)`` + Utf8 → DuckDB DATE 隐转（与旧 tuple
        # 参数路径及 R3-P0 fills 批量路径同通道；tuple API 逐值=旧实现）
        return kept.select(
            pl.lit(run_id, dtype=pl.Utf8).alias("run_id"),
            pl.lit(str(td), dtype=pl.Utf8).alias("trade_date"),
            pl.col("asset_id"), pl.col("score"), pl.col("rank"),
            pl.col("__action").alias("action"),
            pl.col("prev_weight"), pl.col("new_weight"),
            pl.col("factor_scores_json"),
        )

    @staticmethod
    def _signal_detail_rows(rec: dict, run_id: str, top_n: int) -> list[tuple]:
        """Legacy tuple view of ``_signal_detail_frame`` (R3-P5 compat).

        The persist path writes the frame via the Arrow batch upsert; this
        tuple API is kept for direct consumers (tests, ad-hoc inspection)
        with identical row order/values.
        """
        frame = BacktestRunner._signal_detail_frame(rec, run_id, top_n)
        return [] if frame is None else list(frame.iter_rows())

    def _stamp_run_tags(self, run_id: str, updates: dict) -> None:
        """Merge ``updates`` into the run's tags (JSON dict) column.

        Defensive on legacy non-dict tags values (preserved under
        ``tags_legacy``), mirroring ``_mark_persist_failure``.
        """
        tags: dict = {}
        try:
            tags_row = self._catalog.query(
                "SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id]
            )
            if not tags_row.is_empty():
                raw = tags_row["tags"][0]
                if raw:
                    if isinstance(raw, dict):
                        tags = dict(raw)
                    else:
                        try:
                            parsed = json.loads(raw) if isinstance(raw, str) else raw
                            if isinstance(parsed, dict):
                                tags = parsed
                            elif parsed is not None:
                                tags["tags_legacy"] = (
                                    raw if isinstance(raw, str) else json.dumps(parsed)
                                )
                        except (TypeError, ValueError):
                            tags["tags_legacy"] = str(raw)
            tags.update(updates)
            self._catalog.execute(
                "UPDATE gold_backtest_runs SET tags = ? WHERE run_id = ?",
                [json.dumps(tags), run_id],
            )
        except Exception as exc:
            logger.error("Failed to stamp tags for run %s: %s", run_id, exc)

    def _persist_portfolio_snapshots(self, result, run_id: str) -> None:
        """Write portfolio snapshots to gold_portfolio_snapshots."""
        if result.portfolio_returns.is_empty():
            return


        snapshots = []
        nav = float(result.spec.initial_cash)
        peak_nav = nav

        for row in result.portfolio_returns.iter_rows(named=True):
            ret = row.get("portfolio_return", 0.0) or 0.0
            nav *= (1 + ret)
            peak_nav = max(peak_nav, nav)

            # Compute actual positions data for this date
            day_positions = pl.DataFrame()
            if not result.positions.is_empty() and "trade_date" in result.positions.columns:
                day_positions = result.positions.filter(
                    pl.col("trade_date") == row["trade_date"]
                )

            if not day_positions.is_empty() and "target_weight" in day_positions.columns:
                weights = day_positions["target_weight"].to_list()
                gross_exp = sum(abs(w) for w in weights if w is not None) * nav
                net_exp = sum(w for w in weights if w is not None) * nav
                pos_count = sum(1 for w in weights if w is not None and abs(w) > 0.001)
            else:
                gross_exp = 0.0
                net_exp = 0.0
                pos_count = 0

            snapshots.append({
                "snapshot_id": f"{run_id}_{row['trade_date']}",
                "run_id": run_id,
                "trade_date": row["trade_date"],
                "cash": max(0.0, nav - gross_exp),
                "nav": nav,
                "portfolio_return": ret,
                "positions_count": pos_count,
                "gross_exposure": gross_exp,
                "net_exposure": net_exp,
            })

        if not snapshots:
            return

        rows = []
        for s in snapshots:
            rows.append((
                s["snapshot_id"], s["run_id"], str(s["trade_date"]),
                s["cash"], s["nav"], s["portfolio_return"], s["positions_count"],
                s["gross_exposure"], s["net_exposure"],
            ))
        try:
            self._catalog.upsert(
                "gold_portfolio_snapshots",
                ["snapshot_id", "run_id", "trade_date", "cash", "nav",
                 "portfolio_return", "positions_count", "gross_exposure",
                 "net_exposure"],
                rows,
                ["snapshot_id"],
            )
            logger.info("Persisted %d portfolio snapshots", len(rows))
        except Exception as exc:
            logger.warning("Failed to persist portfolio snapshots: %s", exc)

    def _persist_positions(self, result, run_id: str) -> None:
        """Write per-asset positions + risk snapshots.

        Two sinks:
        - ``gold_positions``: per-asset point-in-time target weights
          (consumed by the correlation / factor-exposure / risk-contribution
          endpoints). Idempotent on (run_id, trade_date, asset_id).
        - ``gold_risk_snapshots``: per-date aggregate risk snapshot
          (leverage / beta / drawdown / VaR / CVaR).

        Failures are surfaced (error log + ``positions_persisted=false``
        stamped into the run's tags) instead of being swallowed at warning
        level.
        """
        if result.portfolio_returns.is_empty():
            return

        # Per-asset positions — engine weights_df columns:
        # [trade_date, asset_id, target_weight].
        if not result.positions.is_empty():
            try:
                # R3-P0: Arrow batch upsert（DataFrame 直写）。与旧逐行 tuple
                # 路径逐值等价：``float(w) if w is not None else None`` ≡
                # Float64 cast（NULL 原样保留为 NULL——注意与 _persist_signals
                # 的 fill_null(0) 语义不同，此处 None 权重写 NULL）；
                # ``str(trade_date)`` ≡ Date→Utf8 ISO cast。
                if "target_weight" in result.positions.columns:
                    weight = pl.col("target_weight").cast(pl.Float64)
                else:
                    weight = pl.lit(None, dtype=pl.Float64)
                pos_frame = result.positions.select(
                    pl.lit(run_id, dtype=pl.Utf8).alias("run_id"),
                    pl.col("trade_date").cast(pl.Utf8),
                    pl.col("asset_id").cast(pl.Utf8),
                    weight.alias("weight"),
                )
                self._catalog.upsert(
                    "gold_positions",
                    ["run_id", "trade_date", "asset_id", "weight"],
                    pos_frame,
                    ["run_id", "trade_date", "asset_id"],
                )
                logger.info(
                    "Persisted %d positions to gold_positions", pos_frame.height
                )
            except Exception as exc:
                logger.error(
                    "Failed to persist %d positions to gold_positions for run %s: %s",
                    result.positions.height, run_id, exc, exc_info=True,
                )
                self._mark_persist_failure(
                    run_id, exc, "positions_persisted", "positions_error"
                )

        # Get benchmark returns for beta calculation
        benchmark_returns = _extract_benchmark_returns(result.spec)

        # Get sector map
        sector_map = result.spec.extra.get("sector_map", {}) if hasattr(result.spec, 'extra') and result.spec.extra else {}

        # Build per-date positions lookup — O(P) via partition_by
        positions_by_date: dict = {}
        if not result.positions.is_empty():
            positions_by_date = result.positions.partition_by("trade_date", as_dict=True)

        snapshots = []
        nav = float(result.spec.initial_cash)
        peak_nav = nav
        all_returns: list[float] = []
        bench_returns_so_far: list[float] = []

        for i, row in enumerate(result.portfolio_returns.iter_rows(named=True)):
            ret = row.get("portfolio_return", 0.0) or 0.0
            all_returns.append(ret)
            if i < len(benchmark_returns):
                bench_returns_so_far.append(benchmark_returns[i])

            nav *= (1 + ret)
            peak_nav = max(peak_nav, nav)
            dd = (nav - peak_nav) / peak_nav if peak_nav > 0 else 0.0

            # VaR/CVaR
            var_95 = None
            cvar_95 = None
            if len(all_returns) > 1:
                rets = np.array(all_returns)
                sorted_rets = np.sort(rets)
                var_idx = max(0, int(np.floor(0.05 * len(sorted_rets))))
                var_95 = float(sorted_rets[var_idx])
                cvar_95 = float(np.mean(sorted_rets[:var_idx + 1])) if var_idx > 0 else var_95

            td = row["trade_date"]

            # Real leverage from positions
            gross_lev = 1.0
            net_lev = 1.0
            if td in positions_by_date:
                pos = positions_by_date[td]
                weights = pos["target_weight"].to_list()
                gross_lev = sum(abs(w) for w in weights)
                net_lev = sum(weights)

            # Real beta
            beta = _compute_beta(all_returns, bench_returns_so_far, window=60)

            # Real sector exposure
            sec_exp = None
            if td in positions_by_date and sector_map:
                exp = _compute_sector_exposure(positions_by_date[td], sector_map)
                sec_exp = exp if exp else None

            snapshots.append({
                "snapshot_id": f"{run_id}_{td}",
                "run_id": run_id,
                "snapshot_ts": f"{td}T15:00:00Z",
                "strategy_id": result.strategy_id,
                "gross_leverage": gross_lev,
                "net_leverage": net_lev,
                "beta": beta,
                "drawdown": dd,
                "var_95": var_95,
                "cvar_95": cvar_95,
                "sector_exposure": sec_exp,
                "factor_exposure": None,
            })

        if not snapshots:
            return

        rows = []
        for s in snapshots:
            rows.append((
                s["snapshot_id"], s["run_id"], s["snapshot_ts"],
                s["strategy_id"], s["gross_leverage"], s["net_leverage"],
                s["beta"], s["drawdown"], s["var_95"], s["cvar_95"],
                s["sector_exposure"], s["factor_exposure"],
            ))
        try:
            self._catalog.upsert(
                "gold_risk_snapshots",
                ["snapshot_id", "run_id", "snapshot_ts", "strategy_id",
                 "gross_leverage", "net_leverage", "beta", "drawdown",
                 "var_95", "cvar_95", "sector_exposure", "factor_exposure"],
                rows,
                ["snapshot_id"],
            )
            logger.info("Persisted %d risk snapshots", len(rows))
        except Exception as exc:
            logger.error(
                "Failed to persist %d risk snapshots to gold_risk_snapshots "
                "for run %s: %s",
                len(rows), run_id, exc, exc_info=True,
            )
            self._mark_persist_failure(
                run_id, exc, "positions_persisted", "positions_error"
            )

    def _persist_rolling_risk_metrics(self, result, run_id: str) -> None:
        """Compute and persist rolling risk metrics for multiple windows."""
        if result.portfolio_returns.is_empty():
            return

        windows = [20, 60, 252]
        returns = result.portfolio_returns.sort("trade_date")

        # Get benchmark returns
        benchmark_returns = _extract_benchmark_returns(result.spec)

        ret_list = returns["portfolio_return"].to_list()
        date_list = returns["trade_date"].to_list()
        rows = []

        for w in windows:
            for i in range(len(ret_list)):
                if i < w - 1:
                    continue

                window_returns = ret_list[i - w + 1: i + 1]
                rets = np.array(window_returns)

                rolling_var = float(np.percentile(rets, 5))
                var_mask = rets <= rolling_var
                rolling_cvar = float(np.mean(rets[var_mask])) if var_mask.any() else rolling_var
                rolling_vol = float(np.std(rets) * np.sqrt(252))
                mean_ret = float(np.mean(rets))
                std_ret = float(np.std(rets))
                rolling_sharpe = (mean_ret / std_ret * np.sqrt(252)) if std_ret > 0 else 0.0

                rolling_beta = None
                if len(benchmark_returns) > i:
                    bench_window = benchmark_returns[i - w + 1: i + 1]
                    if len(bench_window) == w:
                        cov_matrix = np.cov(rets, np.array(bench_window))
                        var_bench = cov_matrix[1][1]
                        if var_bench > 0:
                            rolling_beta = float(cov_matrix[0][1] / var_bench)

                rows.append((
                    run_id, date_list[i], w,
                    rolling_var, rolling_cvar, rolling_vol,
                    rolling_sharpe, rolling_beta,
                ))

        if not rows:
            return

        try:
            self._catalog.upsert(
                "gold_risk_rolling",
                ["run_id", "trade_date", '"window"', "rolling_var", "rolling_cvar",
                 "rolling_vol", "rolling_sharpe", "rolling_beta"],
                rows,
                ["run_id", "trade_date", '"window"'],
            )
            logger.info("Persisted %d rolling risk metric rows", len(rows))
        except Exception as exc:
            logger.warning("Failed to persist rolling risk metrics: %s", exc)

    def _persist_drawdown_periods(self, result, run_id: str) -> None:
        """Detect and persist drawdown periods."""
        if result.portfolio_returns.is_empty():
            return

        returns = result.portfolio_returns.sort("trade_date")
        nav_series = list(zip(
            returns["trade_date"].to_list(),
            returns["nav"].to_list(),
        ))

        periods = _detect_drawdown_periods(nav_series)
        if not periods:
            return

        rows = []
        for i, p in enumerate(periods):
            rows.append((
                run_id, i,
                p["start_date"].isoformat() if p["start_date"] else None,
                p["trough_date"].isoformat() if p["trough_date"] else None,
                p["recovery_date"].isoformat() if p["recovery_date"] else None,
                p["max_drawdown"],
                p["duration_days"],
                p["recovery_days"],
                p["underwater_days"],
            ))

        try:
            self._catalog.upsert(
                "gold_drawdown_periods",
                ["run_id", "period_id", "start_date", "trough_date", "recovery_date",
                 "max_drawdown", "duration_days", "recovery_days", "underwater_days"],
                rows,
                ["run_id", "period_id"],
            )
            logger.info("Persisted %d drawdown periods", len(rows))
        except Exception as exc:
            logger.warning("Failed to persist drawdown periods: %s", exc)

    def _persist_risk_snapshots(self, result, run_id: str) -> None:
        """Persist portfolio_returns as a Parquet artifact for tearsheet."""
        if result.portfolio_returns.is_empty():
            return

        artifact_dir = Path("data/backtest_artifacts")
        artifact_dir.mkdir(parents=True, exist_ok=True)
        nav_path = artifact_dir / f"{run_id}_nav.parquet"
        result.portfolio_returns.write_parquet(nav_path)
        logger.info("Persisted NAV series → %s", nav_path)

        # Persist net-of-fee series when a fee model was applied.
        if not result.net_returns.is_empty():
            net_path = artifact_dir / f"{run_id}_net_returns.parquet"
            result.net_returns.write_parquet(net_path)
            logger.info("Persisted net-fee series → %s", net_path)

    def _persist_regime_scale_history(self, result, run_id: str) -> None:
        """Persist regime desired/actual scale history as a Parquet artifact.

        Empty for non-regime runs (nothing written; the regime-timeline API
        then reports ``applicable=false``).
        """
        if result.regime_scale_history.is_empty():
            return
        artifact_dir = Path("data/backtest_artifacts")
        artifact_dir.mkdir(parents=True, exist_ok=True)
        regime_path = artifact_dir / f"{run_id}_regime.parquet"
        result.regime_scale_history.write_parquet(regime_path)
        logger.info("Persisted regime scale history → %s", regime_path)

    def _persist_pretrade_decisions(self, result, run_id: str) -> None:
        """Write pre-trade risk decisions to gold_pretrade_decisions."""
        if not result.pretrade_decisions:
            return

        rows = []
        for d in result.pretrade_decisions:
            rows.append((
                d.get("decision_id", str(uuid.uuid4())),
                run_id,
                "vector",
                str(d["trade_date"]),
                d["strategy_id"],
                d["asset_id"],
                d.get("requested_qty"),
                d.get("approved_qty"),
                d["decision"],
                json.dumps(d.get("reasons", [])),
                json.dumps(d.get("policy_names", [])),
            ))
        try:
            self._catalog.upsert(
                "gold_pretrade_decisions",
                ["decision_id", "run_id", "engine", "trade_date", "strategy_id",
                 "asset_id", "requested_qty", "approved_qty", "decision",
                 "reasons", "policy_names"],
                rows,
                ["decision_id"],
            )
            logger.info("Persisted %d pretrade decisions", len(rows))
        except Exception as exc:
            logger.warning("Failed to persist pretrade decisions: %s", exc)

    def _persist_risk_policy_states(
        self, run_id: str, risk_policies: list[RiskPolicy], trade_date: str | None = None
    ) -> None:
        """Persist serializable risk policy states to gold_risk_policy_states."""
        _ensure_policy_state_table(self._catalog)
        rows = []
        for policy in risk_policies:
            if hasattr(policy, "get_state"):
                try:
                    state = policy.get_state()
                    rows.append((
                        run_id,
                        type(policy).__name__,
                        json.dumps(state),
                        trade_date,
                    ))
                except Exception as exc:
                    logger.warning(
                        "Failed to serialize state for %s: %s",
                        type(policy).__name__, exc,
                    )
        if not rows:
            return
        try:
            self._catalog.upsert(
                "gold_risk_policy_states",
                ["run_id", "policy_name", "state_json", "trade_date"],
                rows,
                ["run_id", "policy_name"],
            )
            logger.info("Persisted %d risk policy states", len(rows))
        except Exception as exc:
            logger.warning("Failed to persist risk policy states: %s", exc)

    def _restore_risk_policy_states(
        self, run_id: str, risk_policies: list[RiskPolicy]
    ) -> None:
        """Restore risk policy states from gold_risk_policy_states if available.

        TODO: Wire into run_engine before executing to restore state from prior runs.
        Currently only persisted (by _persist_risk_policy_states) but never consumed.
        """
        for policy in risk_policies:
            if not hasattr(policy, "set_state"):
                continue
            policy_name = type(policy).__name__
            try:
                df = self._catalog.query(
                    "SELECT state_json FROM gold_risk_policy_states "
                    "WHERE run_id = ? AND policy_name = ?",
                    [run_id, policy_name],
                )
                if df.is_empty():
                    continue
                state_json = df["state_json"][0]
                state = json.loads(state_json) if isinstance(state_json, str) else state_json
                policy.set_state(state)
                logger.info("Restored state for %s from run %s", policy_name, run_id)
            except Exception as exc:
                logger.warning(
                    "Failed to restore state for %s: %s", policy_name, exc
                )
