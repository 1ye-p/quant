"""cquant.backtest_vector.engine — Vectorized backtest engine.

The engine orchestrates the full vectorized backtest pipeline:
  1. Receive prices and signals
  2. Apply position sizing (via riskguard)
  3. Run pre-trade risk checks
  4. Simulate fills with the cost model
  5. Compute portfolio returns and metrics
  6. Return a BacktestResult

The vectorbt integration lives here as an adapter — the public interface
(BacktestSpec / BacktestResult) is engine-agnostic so it can be reused
by the future Rust event-driven engine.
"""

from __future__ import annotations

import bisect
import logging
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.fees import FeeModel, apply_fee_model
from cquant.backtest_vector.fill_simulator import AShareFillSimulator
from cquant.backtest_vector.limit_rules import get_limit_pct
from cquant.backtest_vector.metrics import (
    BacktestMetrics,
    compute_metrics,
    infer_periods_per_year,
)
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.enums import EngineType, OrderSide, RiskDecisionType
from cquant.core.jobs import JobCancelledError
from cquant.core.types import OrderIntent, RiskSnapshot
from cquant.riskguard.policies.forced_exit import ForcedExitPolicy
from cquant.riskguard.policies.stop_loss import TrailingStopLossPolicy
from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy
from cquant.riskguard.policies.base import RiskPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy

if TYPE_CHECKING:
    from cquant.portfolio_opt.base import PortfolioOptimizer
    # Q1: RiskContext 仅为注解名（_build_risk_context 体内已有同源懒加载导入
    # `as _RC`；R0 冻结区零行为修复 —— TYPE_CHECKING 分支运行时不执行）。
    from cquant.riskguard.models import RiskContext
    from cquant.riskguard.sizers.base import PositionSizer

logger = logging.getLogger(__name__)

# Minimum remaining weight after a partial forced exit — anything below this
# is treated as a full exit to avoid dust positions (dust also arises when
# lot-rounding in FillSimulator would leave zero tradable shares).
MIN_REMAINING_WEIGHT = 0.01

# B2 perf (docs/research/2026-12-03-db-assessment.md §2.2.3): precomputed
# prev_close column attached once after data load by
# ``VectorBacktestEngine._with_prev_close`` and consumed per rebalance day by
# ``_build_tradability_today``'s fast path — replaces the per-day
# ``filter(trade_date < td).group_by`` scan (O(D×N) → O(N)).
ENGINE_PREV_CLOSE_COL = "_engine_prev_close"


def _tradability_flag_expressions(limit_pct_map: dict[str, float]) -> list[pl.Expr]:
    """S15/S16 frozen-zone tradability flag expressions (single source).

    The exact expressions behind ``is_limit_up`` / ``is_limit_down`` —
    shared verbatim by ``_build_tradability_today`` (per-day path, the
    bit-frozen reference gated by the perf_equiv fixtures) and
    ``_precompute_day_ctx`` (R3-P1 single-pass path), so the two can never
    drift. All operations are row-local (elementwise arithmetic /
    comparisons on close/high/low, the precomputed prev_close and a
    per-asset limit pct), which is what makes whole-frame evaluation
    bit-identical to per-day evaluation.

    Semantics (S16, replicated as-is — do not "fix"):
    - board via the same ``get_limit_pct`` detect path (every
      exchange-prefixed id → MAIN ±10%, no ST branch);
    - ``-0.005`` absolute band arithmetic;
    - ``close == high`` / ``close == low`` joint conditions;
    - is_finite guards: Polars total ordering (NaN > 0, NaN >= x) must not
      flip flags the old scalar loop's float(nan) comparisons left False;
    - null prev_close (asset has no row before td) / any null input →
      flag False (``fill_null(False)``).
    """
    close = pl.col("close").cast(pl.Float64)
    high = pl.col("high").cast(pl.Float64)
    low = pl.col("low").cast(pl.Float64)
    pct = pl.col("asset_id").replace_strict(limit_pct_map, return_dtype=pl.Float64)
    prev = pl.col(ENGINE_PREV_CLOSE_COL)
    return [
        (
            close.is_finite()
            & prev.is_finite()
            & high.is_finite()
            & (close > 0)
            & (prev > 0)
            & (pct != 0.0)
            & (close >= prev * (1 + pct - 0.005))
            & (close == high)
        )
        .fill_null(False)
        .alias("is_limit_up"),
        (
            close.is_finite()
            & prev.is_finite()
            & low.is_finite()
            & (close > 0)
            & (prev > 0)
            & (pct != 0.0)
            & (close <= prev * (1 - pct + 0.005))
            & (close == low)
        )
        .fill_null(False)
        .alias("is_limit_down"),
    ]


class DayCtxCache:
    """R3-P1 single-pass per-day context precompute.

    Built once per run by ``VectorBacktestEngine._precompute_day_ctx`` and
    consumed per rebalance day by ``_generate_day_signals`` — replaces the
    per-rebalance-day ``filter(trade_date == td)`` full-frame rescans
    (tradability + suspended-today list) with O(1) dict lookups.

    Bit-level contract (gated by test_day_ctx_precompute_equivalence):
    for every requested date *d*,
    ``tradability_by_date.get(d)`` is ``.equals()``-identical to
    ``_build_tradability_today(prices, d)`` (both ``None`` when *d* has no
    rows), and ``suspended_by_date.get(d, [])`` is set-equal to the per-day
    ``filter + unique()`` list (the downstream ``is_in`` filter is
    order-free).
    """

    __slots__ = ("tradability_by_date", "suspended_by_date")

    def __init__(
        self,
        tradability_by_date: dict[date, pl.DataFrame],
        suspended_by_date: dict[date, list[str]],
    ) -> None:
        self.tradability_by_date = tradability_by_date
        self.suspended_by_date = suspended_by_date


class FeaturesCtxCache:
    """R3-P2 per-day features partition precompute.

    Built once per run by ``VectorBacktestEngine._precompute_features_ctx``
    when the spec's strategy opts in (``Strategy.uses_features_by_date``) and
    consumed per rebalance day by ``_generate_day_signals`` — replaces the
    strategies' per-rebalance-day ``filter(trade_date == td)`` full-frame
    rescans over the features table with O(1) dict lookups.

    Bit-level contract (gated by test_mf_features_precompute_equivalence):
    ``frame`` is the benchmark-stripped features frame — ``.equals()``-identical
    to the per-day ``filter(asset_id != benchmark)`` result the legacy path
    computed inside ``_generate_day_signals`` (row-local predicate; filter
    preserves row order) — and every ``by_date[d]`` slice is
    ``.equals()``-identical to ``frame.filter(trade_date == d)``
    (``partition_by`` preserves the source row order within each date, same
    as ``filter``). Dates without rows are absent from ``by_date`` and read
    back ``None`` — matching the per-day filter's empty-day short-circuit.

    R3-P2H contract: ``benchmark_asset_id`` records the strip applied at
    build time and ``_generate_day_signals`` enforces it against the
    consuming spec (mismatch raises); the dict keys are strictly
    ``datetime.date`` — a non-Date trade_date column makes the builder
    return ``None`` (legacy fallback) instead of keying silent misses.
    """

    __slots__ = ("frame", "by_date", "benchmark_asset_id")

    def __init__(
        self,
        frame: pl.DataFrame,
        by_date: dict[date, pl.DataFrame],
        benchmark_asset_id: str = "",
    ) -> None:
        self.frame = frame
        self.by_date = by_date
        # R3-P2H: the benchmark the frame/by_date were stripped of at build
        # time. Consumed by ``_generate_day_signals`` as a same-spec
        # invariant — mismatch there is a wiring bug and fails loud.
        self.benchmark_asset_id = benchmark_asset_id


# C2H (fill 拒单留痕门控): 拒单写 meta_alert_history 的显式 opt-in 标志。
# C2 接线曾把 ``extra['catalog']`` 直连 flush——WF refit 折 / 敏感性 grid
# 等**内部 run**（永不落 gold_backtest_runs）复用 extra.catalog 后向告警
# 表灌未落盘 run 的 critical 行，污染运维通道。现在只有 runner 侧确认
# 「本 engine run 将持久化为 run 行」的路径（_run_single / run_engine）
# 注入此标志；内部 run 诞生处（WalkForwardRefit 折 / GridSearchSensitivity
# 变体）结构性摘除该标志——不依赖每个调用方记得不设。
PERSIST_FILL_TRACE_EXTRA_KEY = "persist_fill_trace"


def merge_fill_rejection_summaries(summaries: list[dict]) -> dict:
    """Merge per-run ``fill_rejection_summary`` dicts (C2H 父聚合).

    ``events`` 按因求和（精确）；``assets`` 按因对各 run 的去重资产数求和
    ——跨 run 重复被拒的资产会重复计数（上界口径；逐 run 明细在各自
    tags / meta_alert_history）。空输入 / 空字典输入 → 空 dict。
    """
    events: dict[str, int] = {}
    assets: dict[str, int] = {}
    for summary in summaries:
        if not summary:
            continue
        for cat, n in (summary.get("events") or {}).items():
            events[cat] = events.get(cat, 0) + int(n)
        for cat, n in (summary.get("assets") or {}).items():
            assets[cat] = assets.get(cat, 0) + int(n)
    return {"events": events, "assets": assets} if events else {}


@dataclass
class BacktestSpec:
    """Full specification for a vectorized backtest run."""

    strategy: Strategy
    prices: pl.DataFrame              # Silver OHLCV: [asset_id, trade_date, open, high, low, close, volume, amount, is_suspended]
    start_date: date
    end_date: date
    initial_cash: Decimal = Decimal("1_000_000")
    cost_model: CostModel = field(default_factory=CostModel.for_cn)
    fee_model: FeeModel | None = None
    sizer: "PositionSizer | None" = None
    risk_policies: list["RiskPolicy"] = field(default_factory=list)
    rebalance_frequency: str = "1d"   # '1d', '1w', '1mo'
    benchmark_asset_id: str = ""
    universe_id: str = ""
    features: pl.DataFrame | None = None
    tags: dict = field(default_factory=dict)
    optimizer: "PortfolioOptimizer | None" = None
    extra: dict = field(default_factory=dict)
    # Regime state machine (P3S-2) — optional; engine holds it and applies
    # position_scale to target weights after the optimizer / before risk
    # checks on each rebalance date. Any object exposing
    # ``evaluate(as_of_date) -> RegimeResult`` works.
    regime_sm: "object | None" = None
    # Local RNG seed for reproducible, concurrency-safe runs. When ``None``,
    # any RNG-using components draw from the global state (legacy behaviour).
    # When set, the same seed yields the same result across runs.
    random_seed: int | None = None
    # Warmup trading days prepended to the price window for strategy context
    # ONLY (e.g. WF fold backtests whose window is shorter than the strategy's
    # lookback). Rebalance calendar, fills and stats still start at start_date.
    warmup_days: int = 0
    # P5 cooperative cancellation — day-loop checkpoint (raise
    # JobCancelledError at the top of each trade date). ``None`` (default)
    # is a zero-cost pass-through: existing behaviour is bit-identical.
    cancel_event: "threading.Event | None" = None
    # P5 staged progress — optional ``Callable[[str], None]`` receiving stage
    # labels ("signals" / "fills") at the same checkpoints. None = no-op.
    # Never passed into Strategy code (Strategy ABC untouched).
    stage_cb: "object | None" = None


def _check_cancel(spec: BacktestSpec) -> None:
    """Cooperative checkpoint — raise if the job's cancel event is set."""
    ev = spec.cancel_event
    if ev is not None and ev.is_set():
        raise JobCancelledError(reason="cancelled")


class StrategyProducedNoSignalsError(ValueError):
    """S1-T5/G5: the strategy produced zero signals over the whole window.

    Historically this condition was raised inside ``_run_impl`` and then
    swallowed by ``run()``'s generic exception handler, which converted it
    into a zero-metrics ``BacktestResult`` that was still persisted — the
    "3 折全零 + completed" silent failure. It now propagates so the runner
    can persist a *failed* run row with an actionable error message.
    """


def _emit_stage(spec: BacktestSpec, stage: str) -> None:
    """Best-effort stage notification for job progress display."""
    cb = spec.stage_cb
    if cb is None:
        return
    try:
        cb(stage)  # type: ignore[operator]
    except Exception:  # pragma: no cover — progress must never break a run
        logger.debug("stage_cb(%s) failed", stage, exc_info=True)


@dataclass
class BacktestResult:
    """Output of a completed backtest run."""

    run_id: str
    engine: EngineType
    strategy_id: str
    spec: BacktestSpec
    metrics: BacktestMetrics
    portfolio_returns: pl.DataFrame   # [trade_date, portfolio_return, nav]
    net_returns: pl.DataFrame         # [trade_date, portfolio_return, net_return, net_nav]; empty when no fee_model
    positions: pl.DataFrame           # [trade_date, asset_id, weight, quantity, market_value]
    fills: pl.DataFrame               # [trade_date, asset_id, side, qty, price, commission, stamp_duty, total_cost]
    started_at: datetime
    completed_at: datetime | None = None
    error: str | None = None
    pretrade_decisions: list[dict] = field(default_factory=list)
    rebalance_dates: list[date] = field(default_factory=list)
    forced_exits: list[dict] = field(default_factory=list)
    # Regime transparency (P3S-2): [trade_date, desired_scale, actual_scale].
    # desired = regime position_scale on that rebalance; actual = realized
    # gross_exposure / nav from the fill simulator (diverges when limit-down /
    # suspension blocks the de-risking sells). Empty when no regime_sm.
    regime_scale_history: pl.DataFrame = field(default_factory=pl.DataFrame)
    # B2 signal-detail capture (read-after-clear): per rebalance date,
    # {"trade_date", "detail", "prev_weights", "new_weights"} where ``detail``
    # is the strategy's optional ``last_score_detail`` snapshot (full ranked
    # cross-section with `_w_{factor}` part columns). Empty for strategies
    # that don't expose the capability (Strategy ABC unaffected).
    signal_details: list[dict] = field(default_factory=list)
    # B2: missing-factor names merged (deduped) across per-rebalance-day
    # snapshots of ``strategy.missing_factors``.
    missing_factors: list[str] = field(default_factory=list)
    # C2 (fill 拒单可见性): fill 层拒单聚合（AShareFillSimulator.
    # rejection_summary）——{"events": {category: n}, "assets": {category:
    # n_distinct}}；空 dict = 无拒单。Runner 落 run tags
    # （fill_rejections / fill_rejection_assets）；逐拒因明细在
    # meta_alert_history（引擎装配处传 catalog 后自动留痕）。
    fill_rejection_summary: dict = field(default_factory=dict)

    def to_summary_dict(self) -> dict:
        """返回回测结果的核心指标摘要字典。

        Returns
        -------
        dict
            包含 run_id、strategy_id 和所有 BacktestMetrics 字段的字典。
        """
        m = self.metrics
        return {
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "total_return": m.total_return,
            "annualized_return": m.annualized_return,
            "annualized_volatility": m.annualized_volatility,
            "sharpe_ratio": m.sharpe_ratio,
            "sortino_ratio": m.sortino_ratio,
            "max_drawdown": m.max_drawdown,
            "calmar_ratio": m.calmar_ratio,
            "win_rate": m.win_rate,
            "profit_factor": m.profit_factor,
            "var_95": m.var_95,
            "cvar_95": m.cvar_95,
            "beta": m.beta,
            "information_ratio": m.information_ratio,
            "tracking_error": m.tracking_error,
            "alpha": m.alpha,
            "omega_ratio": m.omega_ratio,
            "tail_ratio": m.tail_ratio,
            "total_trades": m.total_trades,
            "trading_days": m.trading_days,
            "error": self.error,
        }


class VectorBacktestEngine:
    """Vectorized backtest engine using polars for fast portfolio simulation.

    For MVP, this engine implements a simplified vectorized simulation without
    requiring vectorbt.  A vectorbt adapter will be added in a subsequent step.
    """

    def _compute_expected_returns(
        self,
        signals: pl.DataFrame,
        prices: pl.DataFrame,
        td: date,
        ml_predictions: dict[str, float] | None = None,
        lookback: int = 60,
    ) -> dict[str, float]:
        """Compute expected returns for signal assets.

        Priority order:
          1. ML predictions (if provided) — highest fidelity.
          2. Historical annualized return over the lookback window.
          3. Strength-based fallback (strength * 0.05).

        Parameters
        ----------
        signals:
            DataFrame with at least ``[asset_id, strength]`` columns.
        prices:
            DataFrame with ``[asset_id, trade_date, close]`` columns.
        td:
            As-of date; only price data on or before this date is used.
        ml_predictions:
            Optional mapping ``{asset_id: expected_annual_return}``.
        lookback:
            Number of most-recent trading days to use for historical return.

        Returns
        -------
        dict[str, float]
            Mapping ``{asset_id: expected_annual_return}``.
        """
        asset_ids = signals["asset_id"].to_list()

        # --- Layer 1: ML predictions ---
        if ml_predictions:
            result = {aid: ml_predictions[aid] for aid in asset_ids if aid in ml_predictions}
            if len(result) == len(asset_ids):
                return result
        else:
            result = {}

        # --- Layer 2: Historical annualized returns ---
        missing = [aid for aid in asset_ids if aid not in result]
        if missing:
            hist = prices.filter(
                (pl.col("asset_id").is_in(missing)) & (pl.col("trade_date") <= td)
            ).sort(["asset_id", "trade_date"])

            unique_dates = sorted(hist["trade_date"].unique().to_list())
            if len(unique_dates) >= 10:
                cutoff = unique_dates[-min(lookback, len(unique_dates))]
                hist = hist.filter(pl.col("trade_date") >= cutoff)

                returns = (
                    hist.group_by("asset_id")
                    .agg([
                        (pl.col("close").last() / pl.col("close").first() - 1).alias("raw_return"),
                        pl.col("trade_date").n_unique().alias("days"),
                    ])
                    .with_columns(
                        (pl.col("raw_return") * 252 / pl.col("days")).alias("annualized_return")
                    )
                )
                for row in returns.iter_rows(named=True):
                    result[row["asset_id"]] = float(row["annualized_return"])

        # --- Layer 3: Strength-based fallback ---
        # strength is in [0, 1]; map to 0~5% annualized return as a soft prior
        STRENGTH_ANNUALIZED_SCALE = 0.05
        for aid in asset_ids:
            if aid not in result:
                strength = float(signals.filter(pl.col("asset_id") == aid)["strength"].item())
                result[aid] = strength * STRENGTH_ANNUALIZED_SCALE

        return result

    def _compute_covariance(
        self,
        asset_ids: list[str],
        prices: pl.DataFrame,
        td: date,
    ) -> dict[str, dict[str, float]]:
        """Compute annualized covariance matrix for the given assets.

        Delegates to :class:`CovarianceEstimator` (historical method, 252-day
        window, min 10 periods).  Returns a square nested dict covering only
        the requested *asset_ids*.

        Parameters
        ----------
        asset_ids:
            Assets to include in the covariance matrix.
        prices:
            DataFrame with ``[asset_id, trade_date, close]`` columns.
        td:
            As-of date; only data on or before this date is used.

        Returns
        -------
        dict[str, dict[str, float]]
            ``{asset_id_a: {asset_id_b: cov_value}}``.
        """
        from cquant.portfolio_opt.covariance import CovarianceEstimator

        # Pre-filter to requested assets only — avoids O(N²) computation on full universe
        id_set = set(asset_ids)
        prices_filtered = prices.filter(pl.col("asset_id").is_in(id_set))

        estimator = CovarianceEstimator(method="historical", window=252, min_periods=10)
        cov = estimator.estimate(prices_filtered, as_of_date=td)

        return {
            a: {b: cov.get(a, {}).get(b, 0.0) for b in asset_ids}
            for a in asset_ids
        }

    def _is_rebalance_date(
        self,
        current_date: date,
        prev_date: date | None,
        rebalance_frequency: str,
    ) -> bool:
        """Check if current_date is a rebalance day based on frequency.

        Parameters
        ----------
        current_date:
            The current trading date being evaluated.
        prev_date:
            The previous trading date (None for the first date).
        rebalance_frequency:
            One of '1d'/'daily', '1w'/'weekly', '1mo'/'monthly'.

        Returns
        -------
        bool
            True if signals should be generated on this date.
        """
        if rebalance_frequency in ("1d", "daily"):
            return True

        if rebalance_frequency in ("1w", "weekly"):
            # First trading day of the week: weekday decreased (Mon=0 < Fri=4)
            if prev_date is None:
                return True
            return current_date.weekday() < prev_date.weekday()

        if rebalance_frequency in ("1mo", "monthly"):
            # First trading day of the month
            if prev_date is None:
                return True
            return current_date.month != prev_date.month

        # Unknown frequency: default to daily
        logger.warning("Unknown rebalance_frequency '%s', defaulting to daily", rebalance_frequency)
        return True

    def run(self, spec: BacktestSpec) -> BacktestResult:
        """Execute a vectorized backtest according to *spec*."""
        run_id = str(uuid.uuid4())
        started_at = datetime.now(tz=timezone.utc)

        try:
            result = self._run_impl(spec, run_id, started_at)
        except JobCancelledError:
            # P5: cancellation must propagate (cooperative cancel semantics) —
            # never swallowed into an error-result, otherwise the job thread
            # would keep running to natural completion.
            raise
        except StrategyProducedNoSignalsError:
            # S1-T5/G5: zero signals must NOT be converted into a zero-metrics
            # result — that is the "全零 completed/failed-with-no-reason"
            # silent failure. Propagate so the runner persists a failed run
            # with the actionable message.
            raise
        except Exception as exc:
            logger.exception("Backtest %s failed: %s", run_id, exc)
            empty_metrics = BacktestMetrics(
                total_return=0, annualized_return=0, annualized_volatility=0,
                sharpe_ratio=0, sortino_ratio=0, max_drawdown=0, calmar_ratio=0,
                win_rate=0, profit_factor=0, var_95=0, cvar_95=0, beta=None,
                total_trades=0, trading_days=0,
            )
            result = BacktestResult(
                run_id=run_id,
                engine=EngineType.VECTOR,
                strategy_id=spec.strategy.strategy_id,
                spec=spec,
                metrics=empty_metrics,
                portfolio_returns=pl.DataFrame(),
                net_returns=pl.DataFrame(),
                positions=pl.DataFrame(),
                fills=pl.DataFrame(),
                started_at=started_at,
                completed_at=datetime.now(tz=timezone.utc),
                error=str(exc),
            )

        return result

    @staticmethod
    def _build_price_matrix(prices: pl.DataFrame) -> tuple[pl.DataFrame, dict[date, int]]:
        """Pre-compute price matrix for O(1) lookups.

        Pivots the long-format prices DataFrame into a wide matrix indexed by
        trade_date with one column per asset_id.

        Parameters
        ----------
        prices:
            Long-format DataFrame with ``[asset_id, trade_date, close]`` columns.

        Returns
        -------
        tuple[pl.DataFrame, dict[date, int]]
            ``(price_matrix, date_to_idx)`` where *price_matrix* has
            ``trade_date`` as the first column followed by asset columns,
            and *date_to_idx* maps each trade_date to its row index.
        """
        # Pivot to wide: rows = trade_dates, columns = asset_ids
        price_matrix = prices.pivot(
            index="trade_date", on="asset_id", values="close"
        ).sort("trade_date")

        trade_dates = price_matrix["trade_date"].to_list()
        date_to_idx = {d: i for i, d in enumerate(trade_dates)}

        return price_matrix, date_to_idx

    def _get_price_on_date(
        self,
        asset_id: str,
        td: date,
        date_to_idx: dict[date, int],
        price_matrix: pl.DataFrame,
    ) -> float | None:
        """Get close price for a single asset on a specific date. O(1).

        Parameters
        ----------
        asset_id:
            Asset identifier.
        td:
            Trade date.
        date_to_idx:
            Mapping from date to row index in *price_matrix*.
        price_matrix:
            Wide-format price matrix from :meth:`_build_price_matrix`.

        Returns
        -------
        float | None
            Close price, or ``None`` if asset/date not found.
        """
        idx = date_to_idx.get(td)
        if idx is None:
            return None
        if asset_id not in price_matrix.columns:
            return None
        val = price_matrix.row(idx, named=True).get(asset_id)
        return float(val) if val is not None else None

    def _get_prices_on_date(
        self,
        td: date,
        date_to_idx: dict[date, int],
        price_matrix: pl.DataFrame,
        asset_ids: list[str] | None = None,
    ) -> dict[str, float]:
        """Get prices for multiple assets on a specific date. O(1) per asset.

        Parameters
        ----------
        td:
            Trade date.
        date_to_idx:
            Mapping from date to row index in *price_matrix*.
        price_matrix:
            Wide-format price matrix from :meth:`_build_price_matrix`.
        asset_ids:
            Optional list of asset IDs to filter. If ``None``, returns all.

        Returns
        -------
        dict[str, float]
            Mapping ``{asset_id: close_price}`` for assets with valid prices.
        """
        idx = date_to_idx.get(td)
        if idx is None:
            return {}
        row = price_matrix.row(idx, named=True)
        if asset_ids is not None:
            return {
                aid: float(row[aid])
                for aid in asset_ids
                if aid in row and row[aid] is not None
            }
        return {
            k: float(v)
            for k, v in row.items()
            if k != "trade_date" and v is not None
        }

    def _get_prices_up_to(
        self,
        td: date,
        date_to_idx: dict[date, int],
        price_matrix: pl.DataFrame,
    ) -> pl.DataFrame:
        """Get price matrix slice up to and including *td*. O(1).

        Parameters
        ----------
        td:
            Trade date (inclusive upper bound).
        date_to_idx:
            Mapping from date to row index in *price_matrix*.
        price_matrix:
            Wide-format price matrix from :meth:`_build_price_matrix`.

        Returns
        -------
        pl.DataFrame
            Subset of *price_matrix* with rows ``<= idx``.
        """
        idx = date_to_idx.get(td)
        if idx is None:
            return price_matrix.clear()
        return price_matrix.head(idx + 1)

    def _generate_day_signals(
        self,
        spec: BacktestSpec,
        prices: pl.DataFrame,
        td: date,
        ctx_dates: pl.Series,
        day_ctx: DayCtxCache | None = None,
        features_ctx: FeaturesCtxCache | None = None,
        price_ctx: dict | None = None,
    ) -> tuple[StrategyContext, pl.DataFrame]:
        """Build the rebalance-day StrategyContext and generate signals.

        R2 Step 1 extraction: the ctx-construction block (tradability,
        suspended-today pre-filter, S1-T2 benchmark separation) lifted
        verbatim from ``_run_impl``'s rebalance branch so the Rust engine
        path (``engine_rust.py`` precompute) shares one definition with
        the Python oracle. Behaviour is bit-identical — the call site
        substitutes 1:1 for the former inline block (gated by the
        perf_equiv fixtures + R0-G3 suite).

        R3-P1: when the caller supplies *day_ctx* (the engine's
        single-pass precompute over the rebalance calendar), the
        tradability frame and suspended-today list come from O(1) dict
        lookups instead of per-day full-frame filters. Standalone callers
        without a cache keep the on-the-fly path; both are bit-identical
        (gated by test_day_ctx_precompute_equivalence). The day fed to
        strategies/engine is unchanged bit-for-bit.

        R3-P2: when the caller supplies *features_ctx* (the engine's
        per-day features partitions), ctx.features is the precomputed
        benchmark-stripped frame — replacing the per-day full-frame
        benchmark filter — and ctx.features_by_date carries the per-day
        slices for opt-in strategies. Standalone callers keep the
        on-the-fly path; both are bit-identical (gated by
        test_mf_features_precompute_equivalence).

        Returns ``(ctx, signals)``; the cooldown filter (S39) stays in
        the caller — it depends on engine state, not on the context.
        """
        # Build tradability flags for today
        if day_ctx is not None:
            trad_today = day_ctx.tradability_by_date.get(td)
        else:
            trad_today = self._build_tradability_today(prices, td)

        # Pre-filter suspended stocks from context prices.
        # P3: row-range slice over the pre-sorted trade_date column —
        # semantically identical to filter(trade_date <= td).
        # B2: the internal prev_close precompute column is dropped
        # here so ctx.prices keeps exactly the loaded price schema
        # (strategy-facing contract — gated by
        # test_ctx_incremental_equivalence).
        ctx_end = ctx_dates.search_sorted(td, side="right")
        prices_for_ctx = prices.slice(0, ctx_end).drop(ENGINE_PREV_CLOSE_COL)
        if day_ctx is not None:
            # _precompute_day_ctx returns non-None iff is_suspended is a
            # column, so this guards exactly the former condition.
            suspended_today = day_ctx.suspended_by_date.get(td)
            if suspended_today:
                prices_for_ctx = prices_for_ctx.filter(
                    ~pl.col("asset_id").is_in(suspended_today)
                )
        elif "is_suspended" in prices.columns:
            suspended_today = prices.filter(
                (pl.col("trade_date") == td) & pl.col("is_suspended")
            )["asset_id"].unique().to_list()
            if suspended_today:
                prices_for_ctx = prices_for_ctx.filter(
                    ~pl.col("asset_id").is_in(suspended_today)
                )

        # S1-T2: universe 与基准分离——基准行（S1-T2 由 _load_prices
        # 追查并入 prices，供 metrics/benchmark NAV 消费）绝不进入
        # 选股候选：从策略上下文的 prices 与 features 两侧剔除。
        # R3-P2: features 侧的基准剔除 + 按日分区由 features_ctx 一次
        # 预计算（位级等价——行局部谓词，filter 保序）；prices 侧仍是
        # 逐日 filter（本卡不动）。
        if spec.benchmark_asset_id:
            prices_for_ctx = prices_for_ctx.filter(
                pl.col("asset_id") != spec.benchmark_asset_id
            )
        features_for_ctx: pl.DataFrame | None
        if features_ctx is not None:
            # R3-P2H 契约守卫（fail-loud）：cache 的 frame/by_date 携带构建
            # 时的 benchmark 剔除语义；跨 spec 消费（构建与剔除基准不一致）
            # 会静默泄漏/过度剔除基准行。同 spec 构建+消费是唯一 sanctioned
            # 接线——错配即接线 bug 信号，必须 raise 而非 fallback（G5）。
            if features_ctx.benchmark_asset_id != spec.benchmark_asset_id:
                raise ValueError(
                    "FeaturesCtxCache benchmark mismatch: cache was built "
                    f"with benchmark_asset_id={features_ctx.benchmark_asset_id!r} "
                    f"but consumed under spec.benchmark_asset_id="
                    f"{spec.benchmark_asset_id!r} — the precomputed benchmark "
                    "strip no longer matches the consuming spec (wiring bug; "
                    "rebuild the cache from the consuming spec's features)."
                )
            features_for_ctx = features_ctx.frame
        else:
            features_for_ctx = spec.features
            if spec.benchmark_asset_id:
                if features_for_ctx is not None and not features_for_ctx.is_empty():
                    features_for_ctx = features_for_ctx.filter(
                        pl.col("asset_id") != spec.benchmark_asset_id
                    )

        ctx = StrategyContext(
            as_of_date=td,
            universe_id=spec.universe_id,
            features=features_for_ctx,
            prices=prices_for_ctx,
            tradability=trad_today,
            features_by_date=(
                features_ctx.by_date if features_ctx is not None else None
            ),
            # R3-P3: run-level price precompute artifacts (opt-in strategies
            # only; None keeps the legacy per-day recompute). Merged into a
            # fresh dict per day — never mutated onto spec.extra, which WF
            # fold specs share by reference (a stale artifact from a previous
            # fold window would read wrong values silently).
            extra=(
                {**spec.extra, **price_ctx} if price_ctx is not None
                else spec.extra
            ),
        )
        signals = spec.strategy.generate_signals(ctx)
        return ctx, signals

    def _build_price_ctx(
        self, spec: BacktestSpec, prices: pl.DataFrame,
    ) -> dict | None:
        """R3-P3: one-shot run-level price precompute for opt-in strategies.

        Built once per run over the window + warmup frame (a super-frame of
        every per-day ``ctx.prices`` the day loop will hand out) right after
        the frame is finalized; ``None`` for non-opting strategies (zero
        cost) and when the strategy declines (e.g. missing OHLCV — the
        legacy path then warns and returns no signals, same as before).
        """
        if not getattr(spec.strategy, "uses_price_precompute", False):
            return None
        return spec.strategy.build_price_precompute(prices)

    def _run_impl(
        self,
        spec: BacktestSpec,
        run_id: str,
        started_at: datetime,
    ) -> BacktestResult:
        # R2 dispatch: CQUANT_RUST_ENGINE=1 routes the whole day loop
        # (state machines + inline fill kernel) to the Rust engine_loop
        # when the spec's surface is Rust-representable; anything else
        # falls through to this Python oracle path unchanged.
        from cquant.backtest_vector.engine_rust import try_rust_engine

        rust_result = try_rust_engine(self, spec, run_id, started_at)
        if rust_result is not None:
            return rust_result

        # Filter prices to backtest window, plus an optional warmup prefix of
        # pre-window trading days. Warmup rows feed strategy context only —
        # the rebalance calendar below still starts at spec.start_date, so
        # warmup days never trade.
        warmup = max(int(getattr(spec, "warmup_days", 0) or 0), 0)
        if warmup > 0:
            pre_dates = sorted(
                spec.prices.filter(pl.col("trade_date") < spec.start_date)[
                    "trade_date"
                ].unique().to_list()
            )
            warmup_start = (
                pre_dates[-min(warmup, len(pre_dates))] if pre_dates else spec.start_date
            )
            prices = spec.prices.filter(
                (pl.col("trade_date") >= warmup_start)
                & (pl.col("trade_date") <= spec.end_date)
            ).sort(["trade_date", "asset_id"])
        else:
            prices = spec.prices.filter(
                (pl.col("trade_date") >= spec.start_date)
                & (pl.col("trade_date") <= spec.end_date)
            ).sort(["trade_date", "asset_id"])

        if prices.is_empty():
            raise ValueError("No price data in the specified date range")

        all_dates = sorted(prices["trade_date"].unique().to_list())
        trade_dates = [d for d in all_dates if d >= spec.start_date]

        # Pre-compute price matrices for O(1) lookups
        price_matrix, date_to_idx = self._build_price_matrix(prices)

        # B2 perf (db-assessment §2.2.3): one-time prev_close precompute for
        # the per-rebalance-day tradability scan — the former per-day
        # ``filter(trade_date < td).group_by`` made tradability O(D×N);
        # this single O(N) pass is read back by _build_tradability_today.
        # The trailing rechunk is load-bearing: ``over(..., order_by=...)``
        # emits a single-chunk column, so appending it onto a chunked frame
        # leaves the columns horizontally misaligned and every subsequent
        # per-day filter pays a ~25ms realignment (measured 26.2ms vs
        # 0.42ms on 3000×500). One O(N) copy here keeps the day loop on a
        # single-chunk frame.
        if "is_suspended" in prices.columns:
            prices = self._with_prev_close(prices).rechunk()

        # Generate signals for each rebalance date
        # KEY FIX: signals on day T execute on day T+1 (next-bar execution)
        # This prevents time leakage where we use same-day close for both
        # signal generation and return computation.
        all_weights: list[dict] = []
        pretrade_decisions: list[dict] = []
        rebalance_dates: list[date] = []
        # B2 signal-detail capture state (see BacktestResult.signal_details)
        signal_detail_log: list[dict] = []
        signal_missing_factors: set[str] = set()
        # Track committed weights for building risk context positions
        committed_weights: dict[str, float] = {}
        daily_returns: list[float] = []

        # Drawdown tracking (real NAV comes from FillSimulator after the loop)
        current_drawdown = 0.0
        nav_estimate = 1.0      # normalized NAV (starts at 1.0)
        peak_nav = 1.0          # running peak NAV

        # Forced exit tracking
        forced_exit_policies: list[ForcedExitPolicy] = [
            p for p in spec.risk_policies if isinstance(p, ForcedExitPolicy)
        ]
        forced_exit_log: list[dict] = []
        force_exited_assets: set[str] = set()  # cooldown until next rebalance
        pending_force_exits: dict[str, float] = {}  # re-inject target weight for T+1 blocked sells (asset_id → remaining weight)
        entry_prices: dict[str, float] = {}  # asset_id -> entry price (first commit)

        # State dicts for forced exit policies
        trailing_state: dict = {"peak_prices": {}}
        atr_state: dict = {"atr_values": {}}
        global_stop_state: dict = {"fired_tiers": {}}

        # Regime desired scale per rebalance date (P3S-2) — feeds
        # regime_scale_history (desired vs actual, checklist #3)
        regime_desired: dict[date, float] = {}

        # P3 incremental ctx slicing: prices is pre-sorted by trade_date once
        # above (non-decreasing), so the rebalance-day context
        # ``trade_date <= td`` (inclusive of td) can be expressed as a row
        # range [0, right_idx) via search_sorted instead of a full-table
        # filter per rebalance day. side="right" keeps <= semantics.
        ctx_dates = prices.get_column("trade_date")

        # R3-P1: the rebalance calendar is a pure function of the trade-date
        # sequence — hoisted once so the day-ctx cache below can be scoped
        # to exactly the days the loop will request. The loop reads the same
        # list (is_rebalance = rebalance_flags[i]), so a cache miss is
        # structurally impossible.
        rebalance_flags = [
            self._is_rebalance_date(
                td, trade_dates[i - 1] if i > 0 else None, spec.rebalance_frequency
            )
            for i, td in enumerate(trade_dates)
        ]
        # R3-P1: single-pass tradability + suspended-today precompute over
        # the rebalance days (replaces the per-day full-frame rescans in
        # _generate_day_signals; bit-identical — see DayCtxCache).
        day_ctx = (
            self._precompute_day_ctx(
                prices, [td for td, rb in zip(trade_dates, rebalance_flags) if rb]
            )
            if "is_suspended" in prices.columns
            else None
        )
        # R3-P2: per-day features partitions, only when the strategy opted
        # in (non-consuming strategies never pay the one-time partition_by).
        # Bit-identical to the per-day benchmark strip + day filter it
        # replaces — see FeaturesCtxCache.
        features_ctx = (
            self._precompute_features_ctx(
                spec.features, spec.benchmark_asset_id
            )
            if spec.features is not None
            and getattr(spec.strategy, "uses_features_by_date", False)
            else None
        )
        # R3-P3: run-level price indicator precompute for opt-in strategies
        # (BreakoutPullback: replaces the O(rows-so-far) per-rebalance-day
        # recompute with per-day reads over a frame materialized once —
        # bit-identical, gated by test_breakout_precompute_equivalence.py).
        price_ctx = self._build_price_ctx(spec, prices)

        # P5 staged progress: data is loaded, entering the signal/fill loop.
        _emit_stage(spec, "signals")

        for i, td in enumerate(trade_dates):
            # P5 cooperative-cancel checkpoint (day-loop granularity; None
            # event is a pass-through with zero behavioural difference).
            _check_cancel(spec)
            is_rebalance = rebalance_flags[i]

            weights_dict: dict[str, float] = {}

            if is_rebalance:
                rebalance_dates.append(td)

                _ctx, signals = self._generate_day_signals(
                    spec, prices, td, ctx_dates, day_ctx=day_ctx,
                    features_ctx=features_ctx, price_ctx=price_ctx,
                )
                # B2 read-after-clear capture: snapshot the strategy's optional
                # last_score_detail / missing_factors IMMEDIATELY after the
                # call, then null the attribute so a reused strategy instance
                # (WF folds share one instance across refit runs) can never
                # leak the previous fold's cross-section into the next read.
                detail = getattr(spec.strategy, "last_score_detail", None)
                if hasattr(spec.strategy, "last_score_detail"):
                    spec.strategy.last_score_detail = None
                for _mf in getattr(spec.strategy, "missing_factors", None) or []:
                    signal_missing_factors.add(_mf)
                # Exclude force-exited stocks (cooldown until next rebalance)
                if force_exited_assets:
                    signals = signals.filter(~pl.col("asset_id").is_in(list(force_exited_assets)))

                if not signals.is_empty():
                    # Apply position sizer
                    if spec.sizer is not None:
                        from cquant.riskguard.models import SizingContext
                        sizing_ctx = SizingContext(
                            as_of_date=td,
                            portfolio_nav=spec.initial_cash,
                            universe_ids=[spec.universe_id] if spec.universe_id else [],
                        )
                        target_weights = spec.sizer.target_weights(signals, sizing_ctx)
                        weights_dict = target_weights.weights
                    else:
                        # Default: equal weight for all positive-signal assets
                        active_assets = signals.filter(pl.col("strength") > 0)["asset_id"].to_list()
                        n = len(active_assets)
                        weights_dict = {aid: 1.0 / n for aid in active_assets} if n else {}

                    # Apply portfolio optimizer if set (overrides sizer weights)
                    if spec.optimizer is not None and weights_dict:
                        try:
                            expected_returns = self._compute_expected_returns(
                                signals, prices, td,
                                ml_predictions=spec.extra.get("ml_predictions"),
                            )
                            covariance = self._compute_covariance(
                                list(weights_dict.keys()), prices, td,
                            )
                            opt_result = spec.optimizer.optimize(expected_returns, covariance)
                            if opt_result.weights:
                                weights_dict = opt_result.weights
                        except Exception as _exc:
                            logger.warning("Optimizer skipped for %s: %s", td, _exc)

                # B2 fix: snapshot holdings BEFORE regime evaluation /
                # de-risk clearing so prev reflects the true pre-transition
                # portfolio. Both consumers (signal-detail prev_weights and
                # the turnover estimate) want the pre-transformation state;
                # previously the regime block's `del committed_weights[aid]`
                # erased scale-0 exits from prev entirely (never classified
                # as exit rows, and their sell turnover was under-counted).
                old_weights = committed_weights.copy() if committed_weights else {}

                # Regime scaling (P3S-2, checklist #1): applied after the
                # optimizer and BEFORE pre-trade risk checks, so policies
                # see the de-risked targets.
                #
                # B3: evaluated on EVERY rebalance day, independent of
                # whether the strategy produced signals. This mirrors
                # reevaluate:daily semantics: the state machine advances
                # (and regime_desired gets a same-day entry) even when
                # signals are empty, so a latched scale-0 regime keeps
                # its "regime:" pending sells alive at the cleanup below
                # (the .get(td, 1.0) default would otherwise read as
                # "recovered" and silently drop blocked de-risk sells).
                if spec.regime_sm is not None:
                    rr = spec.regime_sm.evaluate(td)  # type: ignore[attr-defined]
                    regime_desired[td] = rr.position_scale
                    for w in rr.warnings:
                        logger.warning("regime %s: %s", td, w)
                    if rr.position_scale <= 0.0 and (weights_dict or committed_weights):
                        # Full de-risk: scale → 0 means SELL everything.
                        # Today's targets are voided; committed positions
                        # get zero-target sells injected for T+1 with
                        # retry via pending_force_exits ("regime:" prefix,
                        # checklist #2) so limit-down/suspension blocked
                        # sells are re-attempted on subsequent days.
                        weights_dict = {}
                        for aid in list(committed_weights.keys()):
                            pending_force_exits[f"regime:{aid}"] = 0.0
                            # Record the de-risk in the exit feed (backlog
                            # #5): same shape as the forced-exit log below,
                            # so regime de-risking is visible to consumers
                            # of result.forced_exits. No force_exited_assets
                            # entry — regime exits stay cooldown-exempt
                            # (recovery refill is the next rebalance).
                            ep = entry_prices.get(aid, 0)
                            cp = (
                                self._get_price_on_date(aid, td, date_to_idx, price_matrix)
                                or 0
                            )
                            forced_exit_log.append({
                                "date": td,
                                "asset_id": aid,
                                "reason": "regime_risk_off",
                                "urgency": "high",
                                "entry_price": ep,
                                "exit_price": cp,
                                "loss_pct": (cp - ep) / ep if ep else 0,
                            })
                            # Immediately stop counting the position
                            # (mirrors forced-exit full-exit semantics)
                            del committed_weights[aid]
                            entry_prices.pop(aid, None)
                    elif rr.position_scale < 1.0 and weights_dict:
                        # Partial scaling flows through risk checks /
                        # FillSimulator naturally (sell of the difference).
                        # On empty-signal days weights_dict is {} (reset
                        # per day above), so this branch naturally
                        # short-circuits — no stale-weight scaling.
                        weights_dict = {
                            aid: w * rr.position_scale
                            for aid, w in weights_dict.items()
                        }

                # Apply risk policies if configured
                if spec.risk_policies and weights_dict:
                    # Build positions from previously committed weights (O(1) lookup)
                    accumulated_pos = self._build_positions_from_weights(
                        committed_weights, td, prices, spec.initial_cash,
                        date_to_idx=date_to_idx, price_matrix=price_matrix,
                    ) if committed_weights else pl.DataFrame()

                    weights_dict, decisions = self._apply_risk_checks(
                        weights_dict, spec, td, prices,
                        accumulated_positions=accumulated_pos,
                        daily_returns=daily_returns,
                        current_drawdown=current_drawdown,
                        date_to_idx=date_to_idx,
                        price_matrix=price_matrix,
                    )
                    pretrade_decisions.extend(decisions)

                # Update committed weights
                if weights_dict:
                    committed_weights = weights_dict.copy()

                # B2: capture the rebalance's holdings diff alongside the
                # score-detail snapshot (prev = committed before this
                # rebalance's transformations; new = committed after).
                signal_detail_log.append({
                    "trade_date": td,
                    "detail": detail,
                    "prev_weights": old_weights,
                    "new_weights": dict(committed_weights),
                })

                # Deduct estimated turnover cost from NAV estimate
                if weights_dict and nav_estimate > 0:
                    all_assets = set(old_weights.keys()) | set(weights_dict.keys())
                    turnover = sum(
                        abs(weights_dict.get(a, 0) - old_weights.get(a, 0))
                        for a in all_assets
                    )
                    cost_model = spec.cost_model
                    # Estimate cost rate: commission on both sides, slippage on both,
                    # stamp duty on sells only (approximate as half-weight)
                    est_cost_rate = (
                        float(cost_model.commission_rate) * 2
                        + float(cost_model.stamp_duty_rate) * 0.5
                        + float(cost_model.slippage_rate)
                    )
                    nav_estimate *= (1 - turnover * est_cost_rate)
                    peak_nav = max(peak_nav, nav_estimate)

                # Always clear on rebalance, regardless of weights_dict
                force_exited_assets.clear()
                # Regime pending sells survive rebalance re-constitution
                # (checklist #5: regime and forced-exit/cooldown states
                # never clobber each other). Regime keys are dropped only
                # when the regime has recovered (scale > 0) or is absent —
                # checklist #4: recovery refill is just the next
                # rebalance's natural target weights.
                for _k in [k for k in pending_force_exits if not k.startswith("regime:")]:
                    del pending_force_exits[_k]
                if spec.regime_sm is None or regime_desired.get(td, 1.0) > 0.0:
                    for _k in [k for k in pending_force_exits if k.startswith("regime:")]:
                        del pending_force_exits[_k]
                # Rebalance fully re-constitutes positions — reset tier
                # ladders so re-entered assets start fresh
                global_stop_state["fired_tiers"].clear()

            # Track entry prices for new positions (O(1) per asset)
            for aid in committed_weights:
                if aid not in entry_prices:
                    price = self._get_price_on_date(aid, td, date_to_idx, price_matrix)
                    if price is not None:
                        entry_prices[aid] = price

            # Update peak prices for trailing stop
            for aid in committed_weights:
                price = self._get_price_on_date(aid, td, date_to_idx, price_matrix)
                if price is not None:
                    # Initialise peak on first sighting, then track running max.
                    # (Using .get(aid, price) + `>` alone never records the peak
                    #  because price > price is always False on the first call.)
                    if aid not in trailing_state["peak_prices"]:
                        trailing_state["peak_prices"][aid] = price
                    elif price > trailing_state["peak_prices"][aid]:
                        trailing_state["peak_prices"][aid] = price

            # Forced exit check (runs every day, not just rebalance days)
            if forced_exit_policies and committed_weights:
                # Build current prices map for committed positions (O(N) batch)
                current_prices_map = self._get_prices_on_date(
                    td, date_to_idx, price_matrix, list(committed_weights.keys())
                )

                # Compute ATR for committed positions (if any ATR policy is active)
                if any(isinstance(p, ATRStopLossPolicy) for p in forced_exit_policies):
                    from cquant.riskguard.policies.atr_stop_loss import compute_atr
                    atr_prices = prices.filter(
                        (pl.col("trade_date") <= td)
                        & (pl.col("asset_id").is_in(list(committed_weights.keys())))
                    )
                    atr_state["atr_values"] = compute_atr(atr_prices)

                # Build a minimal positions dict (policies only need to iterate keys)
                positions_dict = {aid: {"weight": w} for aid, w in committed_weights.items()}

                for policy in forced_exit_policies:
                    # Determine state dict based on policy type
                    if isinstance(policy, TrailingStopLossPolicy):
                        state = trailing_state
                    elif isinstance(policy, ATRStopLossPolicy):
                        state = atr_state
                    elif isinstance(policy, GlobalStopPolicy):
                        state = global_stop_state
                    else:
                        state = None

                    exits = policy.check_exits(
                        positions_dict, current_prices_map, entry_prices,
                        state=state,
                    )
                    for forced_exit in exits:
                        if forced_exit.asset_id in committed_weights:
                            # Execute forced exit: full (f=1.0) removes from
                            # committed weights; partial scales it down.
                            remaining = self._execute_forced_exit(
                                forced_exit.asset_id, committed_weights,
                                all_weights, td,
                                exit_fraction=getattr(forced_exit, "exit_fraction", 1.0),
                            )
                            is_full_exit = remaining <= 0.0
                            # Add to cooldown set (full exit only — partial
                            # exits keep the remainder tradeable)
                            if is_full_exit:
                                force_exited_assets.add(forced_exit.asset_id)
                            pending_force_exits[forced_exit.asset_id] = remaining
                            # Record the event (read entry price BEFORE popping)
                            ep = entry_prices.get(forced_exit.asset_id, 0)
                            cp = current_prices_map.get(forced_exit.asset_id, 0)
                            forced_exit_log.append({
                                "date": td,
                                "asset_id": forced_exit.asset_id,
                                "reason": forced_exit.reason,
                                "urgency": forced_exit.urgency,
                                "entry_price": ep,
                                "exit_price": cp,
                                "loss_pct": (cp - ep) / ep if ep else 0,
                            })
                            # Clean up entry price after logging (full exit
                            # only — partial keeps tracking/ATR baselines)
                            if is_full_exit:
                                entry_prices.pop(forced_exit.asset_id, None)
                                # Clean up state for force-exited asset
                                trailing_state["peak_prices"].pop(forced_exit.asset_id, None)
                                atr_state["atr_values"].pop(forced_exit.asset_id, None)
                                # Full exit clears both sides' tier ladders
                                # (fired_tiers values are {"sl": set, "tp": set})
                                global_stop_state["fired_tiers"].pop(forced_exit.asset_id, None)

            # Track daily returns for risk decisions (approximate NAV removed;
            # real NAV comes from FillSimulator after the loop)
            if committed_weights and i > 0:
                # Batch fetch prices for all committed assets (O(N) instead of O(N*T))
                asset_list = list(committed_weights.keys())
                day_prices_map = self._get_prices_on_date(
                    td, date_to_idx, price_matrix, asset_list
                )
                prev_td = trade_dates[i - 1]
                prev_prices_map = self._get_prices_on_date(
                    prev_td, date_to_idx, price_matrix, asset_list
                )

                # Compute weighted return for the day
                day_ret = 0.0
                for aid, w in committed_weights.items():
                    p_cur = day_prices_map.get(aid)
                    p_prev = prev_prices_map.get(aid)
                    if p_cur and p_prev and p_prev > 0:
                        day_ret += w * (p_cur - p_prev) / p_prev
                daily_returns.append(day_ret)

                # Incremental NAV estimate (O(1) per day)
                nav_estimate *= (1 + day_ret)
                peak_nav = max(peak_nav, nav_estimate)
                current_drawdown = (nav_estimate - peak_nav) / peak_nav if peak_nav > 0 else 0.0

            # Re-inject target weight for pending force exits (handles T+1 blocked sells)
            if pending_force_exits and i + 1 < len(trade_dates):
                next_td = trade_dates[i + 1]
                for fe_key, fe_weight in list(pending_force_exits.items()):
                    # "regime:{asset}" keys (P3S-2) carry the same retry
                    # semantics; strip the prefix back to the raw asset_id
                    all_weights.append({
                        "trade_date": next_td,
                        "asset_id": fe_key.removeprefix("regime:"),
                        "target_weight": fe_weight,
                    })

            # NEXT-BAR EXECUTION: signal on day T, execute on day T+1
            # Only add weights on rebalance days when new signals were generated
            if is_rebalance and weights_dict and i + 1 < len(trade_dates):
                exec_date = trade_dates[i + 1]
                for asset_id, w in weights_dict.items():
                    all_weights.append({"trade_date": exec_date, "asset_id": asset_id, "target_weight": w})

        if not all_weights:
            raise StrategyProducedNoSignalsError(
                f"策略在窗口 {spec.start_date}~{spec.end_date} 内未产生信号"
                "（常见原因：①因子数据未覆盖该窗口 ②策略门槛条件未满足）"
            )

        weights_df = pl.DataFrame(all_weights)

        # Use fill simulator for realistic A-share execution
        # Pass max_volume_pct from spec.extra if configured
        max_volume_pct = spec.extra.get("max_volume_pct", 0.1)
        fill_sim = AShareFillSimulator(
            cost_model=spec.cost_model,
            max_volume_pct=max_volume_pct,
            # C2 (fill 拒单可见性): catalog 接线——拒单写 meta_alert_history
            # 的既有通道此前从未接通（构造不传 catalog → 全拒 run 零成交
            # completed 无痕，ML-1：155/157 不可交易）。撮合语义零改动，
            # 只接通留痕通道。run.py 侧 extra={"catalog": ...} 已存在。
            # C2H (留痕门控): catalog 不再隐式开启 flush——只有 runner
            # 侧「将持久化的 run」注入的 persist_fill_trace 标志才接通
            # （防 WF 折/敏感性 grid 等内部 run 复用 extra.catalog 灌
            # 未落盘 run 的告警行）；内存聚合（rejection_summary，
            # 即 result.fill_rejection_summary）不受门控影响。
            catalog=(
                spec.extra.get("catalog")
                if spec.extra.get(PERSIST_FILL_TRACE_EXTRA_KEY)
                else None
            ),
            run_id=run_id,
        )
        # P5: stage transition + cancel event handed into the fill day loop
        # (same two-purpose checkpoint pattern as the engine day loop).
        _emit_stage(spec, "fills")
        fills_df, snapshots_df = fill_sim.simulate(
            target_weights=weights_df,
            prices=prices,
            initial_cash=spec.initial_cash,
            cancel_event=spec.cancel_event,
        )

        # Regime transparency (checklist #3): desired_scale (regime decision,
        # forward-filled across snapshot dates) vs actual_scale (realized
        # gross_exposure / nav — diverges when de-risking sells are blocked
        # by limit-down / suspension on the execution day).
        regime_scale_history = self._build_regime_scale_history(
            snapshots_df, regime_desired
        )

        # Compute portfolio returns from fill simulator NAV
        port_returns = self._compute_returns_from_nav(snapshots_df, spec)

        # Compute benchmark returns if a benchmark asset is specified
        benchmark_returns = self._compute_benchmark_returns(port_returns, spec)

        # 计算真实成交笔数
        total_fills = len(fills_df) if not fills_df.is_empty() else 0

        # S07 (R0-G2): annualize by the ACTUAL frequency of the return
        # series. NAV snapshots only exist on execution days, so 1w/1mo
        # runs produce multi-day interval returns; inferring ppy from the
        # snapshot dates maps daily series to exactly 252 (bit-identical
        # legacy behaviour) and weekly/monthly to 52/12.
        periods_per_year = infer_periods_per_year(port_returns["trade_date"])

        metrics = compute_metrics(
            port_returns["portfolio_return"],
            risk_free_rate=0.0,
            trading_days_per_year=periods_per_year,
            benchmark_returns=benchmark_returns,
            total_fills=total_fills,
        )

        completed_at = datetime.now(tz=timezone.utc)

        # Apply net-of-fee model if configured (default None = gross returns).
        net_returns = self._build_net_returns(port_returns, spec)

        return BacktestResult(
            run_id=run_id,
            engine=EngineType.VECTOR,
            strategy_id=spec.strategy.strategy_id,
            spec=spec,
            metrics=metrics,
            portfolio_returns=port_returns,
            net_returns=net_returns,
            positions=weights_df,
            fills=fills_df,
            started_at=started_at,
            completed_at=completed_at,
            pretrade_decisions=pretrade_decisions,
            rebalance_dates=rebalance_dates,
            forced_exits=forced_exit_log,
            regime_scale_history=regime_scale_history,
            signal_details=signal_detail_log,
            missing_factors=sorted(signal_missing_factors),
            fill_rejection_summary=fill_sim.rejection_summary,
        )

    @staticmethod
    def _build_regime_scale_history(
        snapshots: pl.DataFrame,
        regime_desired: dict[date, float],
    ) -> pl.DataFrame:
        """Annotate fill-simulator snapshots with desired/actual regime scale.

        Returns ``[trade_date, desired_scale, actual_scale]`` (empty when no
        regime was evaluated). *desired_scale* is forward-filled from the
        rebalance-date decisions; *actual_scale* is realized gross exposure
        over NAV, clamped to [0, 1].
        """
        empty = pl.DataFrame(schema={
            "trade_date": pl.Date,
            "desired_scale": pl.Float64,
            "actual_scale": pl.Float64,
        })
        if not regime_desired or snapshots.is_empty():
            return empty

        desired_dates = sorted(regime_desired.keys())
        rows: list[dict] = []
        snap_rows = snapshots.sort("trade_date").to_dicts()
        for row in snap_rows:
            td = row["trade_date"]
            idx = bisect.bisect_right(desired_dates, td) - 1
            desired = regime_desired[desired_dates[idx]] if idx >= 0 else 1.0
            nav = row.get("nav") or 0.0
            gross = row.get("gross_exposure") or 0.0
            actual = min(1.0, max(0.0, gross / nav)) if nav > 0 else 0.0
            rows.append({
                "trade_date": td,
                "desired_scale": desired,
                "actual_scale": actual,
            })
        return pl.DataFrame(rows)

    def _apply_risk_checks(
        self,
        weights_dict: dict[str, float],
        spec: BacktestSpec,
        trade_date: date,
        prices: pl.DataFrame,
        accumulated_positions: pl.DataFrame | None = None,
        daily_returns: list[float] | None = None,
        current_drawdown: float = 0.0,
        date_to_idx: dict[date, int] | None = None,
        price_matrix: pl.DataFrame | None = None,
    ) -> tuple[dict[str, float], list[dict]]:
        """Apply risk policies to target weights. Returns adjusted weights and decisions.

        Args:
            weights_dict: Target weights for this rebalance date.
            spec: Backtest specification.
            trade_date: Current evaluation date.
            prices: Full prices DataFrame (used for position building if matrix not provided).
            accumulated_positions: Positions from prior fills (may be empty).
            daily_returns: Returns accumulated so far (for drawdown computation).
            date_to_idx: Optional pre-computed date-to-index mapping for O(1) lookups.
            price_matrix: Optional pre-computed price matrix for O(1) lookups.
        """
        adjusted_weights: dict[str, float] = {}
        decisions: list[dict] = []

        # Build positions from current target weights combined with prior holdings
        current_positions = self._build_positions_from_weights(
            weights_dict, trade_date, prices, spec.initial_cash,
            date_to_idx=date_to_idx, price_matrix=price_matrix,
        )
        if accumulated_positions is not None and not accumulated_positions.is_empty():
            # Merge: keep accumulated positions that aren't in current targets
            current_aids = set(current_positions["asset_id"].to_list()) if not current_positions.is_empty() else set()
            prior_only = accumulated_positions.filter(
                ~pl.col("asset_id").is_in(list(current_aids))
            )
            if not prior_only.is_empty():
                current_positions = pl.concat([current_positions, prior_only])

        # Build risk context with real positions
        ctx = self._build_risk_context(trade_date, current_positions, spec.initial_cash)

        # Use incremental drawdown from NAV estimator (O(1) per call)
        drawdown = current_drawdown

        # Create a risk snapshot with real values.
        # S0-T3: gross/net leverage are computed from the *prior* holdings
        # (accumulated positions) instead of the historical hard-coded 1.0.
        # With the constant, LeverageLimitPolicy rejected every buy
        # (snapshot 1.0 >= any limit <= 1.0) as soon as risk wiring
        # attached a leverage_limit policy; using the merged target
        # positions instead would double-count the candidate order itself.
        if (
            accumulated_positions is not None
            and not accumulated_positions.is_empty()
            and "market_value" in accumulated_positions.columns
        ):
            gross = float(accumulated_positions["market_value"].sum()) / float(spec.initial_cash)
        else:
            gross = 0.0
        snapshot = RiskSnapshot(
            snapshot_ts=datetime.combine(trade_date, datetime.min.time()),
            strategy_id=spec.strategy.strategy_id,
            gross_leverage=gross,
            net_leverage=gross,  # long-only: net == gross
            drawdown=drawdown,
        )

        for asset_id, weight in weights_dict.items():
            # Get current price for this asset (O(1) with matrix)
            if date_to_idx is not None and price_matrix is not None:
                price = self._get_price_on_date(asset_id, trade_date, date_to_idx, price_matrix) or 0.0
            else:
                day_prices = prices.filter(
                    (pl.col("trade_date") == trade_date) & (pl.col("asset_id") == asset_id)
                )
                price = float(day_prices["close"].item()) if not day_prices.is_empty() else 0.0

            # Calculate requested qty from weight
            if price <= 0:
                continue
            target_value = float(spec.initial_cash) * weight
            requested_qty = int(target_value / price)
            requested_qty = (requested_qty // 100) * 100  # Round to lot
            if requested_qty <= 0:
                continue

            # Create order intent
            # (Q1: 移除与模块级 line 40 同源的冗余局部导入，F811；同对象，零行为。)
            candidate = OrderIntent(
                asset_id=asset_id,
                side=OrderSide.BUY,
                requested_qty=Decimal(str(requested_qty)),
            )

            # Evaluate against each policy
            final_qty = requested_qty
            all_reasons: list[str] = []
            all_policies: list[str] = []
            decision_type = RiskDecisionType.APPROVED

            for policy in spec.risk_policies:
                # S0-T3: ForcedExitPolicy instances (e.g. GlobalStopPolicy)
                # act on existing positions via check_exits (daily loop
                # above), not as pre-trade gates — skip them here. Before
                # this guard, mixing policy types crashed with
                # AttributeError ('...GlobalStopPolicy' object has no
                # attribute 'evaluate').
                if not isinstance(policy, RiskPolicy):
                    continue
                # Get price for this asset
                decision = policy.evaluate(candidate, snapshot, ctx)
                all_reasons.extend(decision.reasons)
                all_policies.extend(decision.policy_names)

                if decision.decision == RiskDecisionType.REJECTED:
                    decision_type = RiskDecisionType.REJECTED
                    final_qty = 0
                    break
                elif decision.decision == RiskDecisionType.CLIPPED:
                    decision_type = RiskDecisionType.CLIPPED
                    final_qty = int(decision.approved_qty)

            # Record decision
            decisions.append({
                "decision_id": str(uuid.uuid4()),
                "trade_date": trade_date,
                "strategy_id": spec.strategy.strategy_id,
                "asset_id": asset_id,
                "requested_qty": requested_qty,
                "approved_qty": final_qty,
                "decision": decision_type.value,
                "reasons": all_reasons,
                "policy_names": all_policies,
            })

            # Adjust weight based on approved quantity
            if final_qty > 0:
                adjusted_value = final_qty * price
                adjusted_weight = adjusted_value / float(spec.initial_cash)
                adjusted_weights[asset_id] = adjusted_weight

        return adjusted_weights, decisions

    @staticmethod
    def _compute_benchmark_returns(
        port_returns: pl.DataFrame,
        spec: "BacktestSpec",
    ) -> pl.Series | None:
        """Benchmark simple-return series asof-aligned to the portfolio
        dates (S55 + R0-G3 Sidecar B semantics).

        R2 extraction: lifted verbatim from ``_run_impl`` so the Rust
        engine path (engine_rust.py) shares one definition with the
        Python oracle. For daily runs the alignment is the identity —
        the series (and every derived metric) stays bit-identical.
        """
        if not spec.benchmark_asset_id:
            return None
        bm_prices = spec.prices.filter(
            (pl.col("asset_id") == spec.benchmark_asset_id)
            & (pl.col("trade_date") >= spec.start_date)
            & (pl.col("trade_date") <= spec.end_date)
        ).sort("trade_date")
        if bm_prices.is_empty():
            return None
        bm_close = (
            bm_prices
            .select(["trade_date", "close"])
            .sort("trade_date")
        )
        aligned = (
            port_returns["trade_date"].to_frame()
            .join_asof(bm_close, on="trade_date", strategy="backward")
        )
        first_port = port_returns["trade_date"][0]
        anchor = bm_close.filter(
            pl.col("trade_date") < first_port
        )["close"].to_list()
        closes = anchor + aligned["close"].to_list()
        if len(closes) == port_returns.height + 1 and all(
            c is not None for c in closes
        ):
            return (
                pl.DataFrame({"close": closes})
                .with_columns(
                    (pl.col("close") / pl.col("close").shift(1) - 1.0)
                    .alias("_bm_ret")
                )
                .drop_nulls("_bm_ret")["_bm_ret"]
            )
        return None

    def _compute_returns_from_nav(
        self,
        snapshots: pl.DataFrame,
        spec: BacktestSpec,
    ) -> pl.DataFrame:
        """Compute portfolio returns from fill simulator NAV series."""
        if snapshots.is_empty():
            return pl.DataFrame(schema={
                "trade_date": pl.Date,
                "portfolio_return": pl.Float64,
                "nav": pl.Float64,
            })

        navs = snapshots["nav"].to_list()
        dates = snapshots["trade_date"].to_list()

        returns = [0.0]  # First day has no return
        for i in range(1, len(navs)):
            if navs[i - 1] > 0:
                returns.append((navs[i] - navs[i - 1]) / navs[i - 1])
            else:
                returns.append(0.0)

        return pl.DataFrame({
            "trade_date": dates,
            "portfolio_return": returns,
            "nav": navs,
        })

    @staticmethod
    def _build_net_returns(
        port_returns: pl.DataFrame,
        spec: "BacktestSpec",
    ) -> pl.DataFrame:
        """Apply the spec's fee model to gross portfolio returns.

        Returns a DataFrame ``[trade_date, portfolio_return, net_return,
        net_nav]`` where ``net_return``/``net_nav`` are the net-of-fee series.
        Returns an empty DataFrame (matching the gross schema) when no
        ``fee_model`` is set, preserving the gross-only behaviour for
        existing backtests.
        """
        empty = pl.DataFrame(schema={
            "trade_date": pl.Date,
            "portfolio_return": pl.Float64,
            "net_return": pl.Float64,
            "net_nav": pl.Float64,
        })

        if spec.fee_model is None or port_returns.is_empty():
            return empty

        net_ret = apply_fee_model(port_returns["portfolio_return"], spec.fee_model)

        # Compound net returns into a NAV path starting at 1.0
        net_navs: list[float] = [1.0]
        for r in net_ret.to_list()[1:]:
            net_navs.append(net_navs[-1] * (1.0 + r))

        return pl.DataFrame({
            "trade_date": port_returns["trade_date"],
            "portfolio_return": port_returns["portfolio_return"],
            "net_return": net_ret,
            "net_nav": net_navs,
        })

    def _build_risk_context(
        self,
        trade_date: date,
        positions_df: pl.DataFrame,
        nav: Decimal,
    ) -> RiskContext:
        """Build a RiskContext with real current positions.

        Args:
            trade_date: Current evaluation date.
            positions_df: DataFrame with at least [asset_id, quantity, market_value].
            nav: Current portfolio net asset value.

        Returns:
            RiskContext with properly populated current_positions including weights.
        """
        from cquant.riskguard.models import RiskContext as _RC

        if positions_df.is_empty():
            current_positions = pl.DataFrame(
                schema={
                    "asset_id": pl.Utf8,
                    "quantity": pl.Float64,
                    "market_value": pl.Float64,
                    "weight": pl.Float64,
                }
            )
        else:
            total_mv = positions_df["market_value"].sum()
            if total_mv > 0:
                current_positions = positions_df.with_columns(
                    (pl.col("market_value") / total_mv).alias("weight")
                )
            else:
                current_positions = positions_df.with_columns(
                    pl.lit(0.0).alias("weight")
                )

        return _RC(
            as_of_date=trade_date,
            portfolio_nav=nav,
            current_positions=current_positions,
        )

    def _build_positions_from_weights(
        self,
        weights_dict: dict[str, float],
        trade_date: date,
        prices: pl.DataFrame,
        nav: Decimal,
        date_to_idx: dict[date, int] | None = None,
        price_matrix: pl.DataFrame | None = None,
    ) -> pl.DataFrame:
        """Build a positions DataFrame from target weights and prices.

        Args:
            weights_dict: asset_id -> target weight (fraction of NAV).
            trade_date: Current date for price lookup.
            prices: Full prices DataFrame (fallback if matrix not provided).
            nav: Current portfolio NAV.
            date_to_idx: Optional pre-computed date-to-index mapping for O(1) lookups.
            price_matrix: Optional pre-computed price matrix for O(1) lookups.

        Returns:
            DataFrame with [asset_id, quantity, market_value].
        """
        rows = []
        nav_float = float(nav)

        # Use matrix for O(1) lookups if available
        if date_to_idx is not None and price_matrix is not None:
            prices_on_date = self._get_prices_on_date(
                trade_date, date_to_idx, price_matrix, list(weights_dict.keys())
            )
            for asset_id, weight in weights_dict.items():
                price = prices_on_date.get(asset_id)
                if price is None or price <= 0:
                    continue
                market_value = nav_float * weight
                quantity = market_value / price
                rows.append({
                    "asset_id": asset_id,
                    "quantity": quantity,
                    "market_value": market_value,
                })
        else:
            # Fallback to DataFrame filter
            for asset_id, weight in weights_dict.items():
                day_prices = prices.filter(
                    (pl.col("trade_date") == trade_date) & (pl.col("asset_id") == asset_id)
                )
                if day_prices.is_empty():
                    continue
                price = float(day_prices["close"].item())
                if price <= 0:
                    continue
                market_value = nav_float * weight
                quantity = market_value / price
                rows.append({
                    "asset_id": asset_id,
                    "quantity": quantity,
                    "market_value": market_value,
                })

        if not rows:
            return pl.DataFrame(
                schema={
                    "asset_id": pl.Utf8,
                    "quantity": pl.Float64,
                    "market_value": pl.Float64,
                }
            )
        return pl.DataFrame(rows)

    @staticmethod
    def _with_prev_close(prices: pl.DataFrame) -> pl.DataFrame:
        """Attach the engine's precomputed prev_close column in one O(N) pass.

        ``ENGINE_PREV_CLOSE_COL`` = close of the previous row per asset in
        ``trade_date`` order (= last close strictly before the row's date;
        null on an asset's first row). Row-order agnostic via
        ``over(..., order_by=...)`` so callers may pass unsorted frames.

        Semantics are identical to the former per-day
        ``filter(trade_date < td).group_by(asset_id).agg(
        close.sort_by(trade_date).last())`` — gated bit-for-bit by the
        perf_equiv fixtures (synthetic + real_sample) via
        ``_build_tradability_today``'s on-the-fly fallback path.
        """
        return prices.with_columns(
            pl.col("close").cast(pl.Float64)
            .shift(1).over("asset_id", order_by="trade_date")
            .alias(ENGINE_PREV_CLOSE_COL)
        )

    @staticmethod
    def _build_tradability_today(
        prices: pl.DataFrame,
        td: date,
    ) -> pl.DataFrame | None:
        """Build a tradability DataFrame for the given date (vectorized).

        Computes ``is_limit_up`` and ``is_limit_down`` columns from price data
        and includes the existing ``is_suspended`` column if present.

        Vectorized rewrite of the former per-asset filter loop, gated
        bit-for-bit by the perf_equiv fixtures (synthetic + real_sample):
        same ``get_limit_pct`` board path (every exchange-prefixed id → MAIN
        ±10% — no ST branch, replicated as-is), same ``-0.005`` absolute
        band, same ``close == high`` / ``close == low`` joint conditions,
        assets without a prev_close keep default-False flags.

        B2 perf: prev_close comes from the ``ENGINE_PREV_CLOSE_COL``
        precomputed once after data load (O(N) total) when present, else is
        computed on the fly with the same expression (standalone calls /
        tests) — both paths share one semantic definition.

        Returns
        -------
        pl.DataFrame | None
            DataFrame with columns ``[trade_date, asset_id, is_suspended,
            is_limit_up, is_limit_down]`` for *td*, or ``None`` if the
            ``is_suspended`` column is absent from *prices*.
        """
        if "is_suspended" not in prices.columns:
            logger.debug("Tradability filtering disabled: 'is_suspended' column not in prices")
            return None

        if ENGINE_PREV_CLOSE_COL not in prices.columns:
            prices = VectorBacktestEngine._with_prev_close(prices)

        today_prices = prices.filter(pl.col("trade_date") == td)
        if today_prices.is_empty():
            return None

        # Per-asset limit pct via the same detect_board path the loop used.
        limit_pct_map = {
            aid: get_limit_pct(aid, False)
            for aid in today_prices["asset_id"].unique().to_list()
        }

        # R3-P1: flag expressions lifted verbatim into
        # _tradability_flag_expressions (shared with the single-pass
        # precompute so the two paths cannot drift). NaN semantics comment
        # preserved there; this call site is behaviour-identical.
        return (
            today_prices
            .select(["trade_date", "asset_id", "is_suspended", "close", "high", "low", ENGINE_PREV_CLOSE_COL])
            .with_columns(*_tradability_flag_expressions(limit_pct_map))
            .select(["trade_date", "asset_id", "is_suspended", "is_limit_up", "is_limit_down"])
        )

    @staticmethod
    def _precompute_day_ctx(
        prices: pl.DataFrame,
        dates: Iterable[date],
    ) -> DayCtxCache | None:
        """Build the per-day ctx cache in one pass (R3-P1).

        Computes every requested day's tradability frame and suspended-today
        asset list with a single day-scoped pass over *prices*, replacing the
        per-rebalance-day ``filter(trade_date == td)`` full-frame rescans in
        ``_generate_day_signals``'s day loop (O(rebalance days × total rows)
        → O(total rows)). Scoping the pass to *dates* (the rebalance
        calendar) rather than every trade date keeps the expression +
        partition volume proportional to the rebalance-day count.

        Equivalence with the per-day path rests on two properties, both
        gated bit-for-bit by test_day_ctx_precompute_equivalence:
        the flag expressions are row-local (identical per row whether the
        frame holds one day or all of them — see
        ``_tradability_flag_expressions``), and ``partition_by`` /
        ``filter`` both preserve the source frame's row order within a
        date, so each day's slice matches ``filter(trade_date == d)``
        row-for-row. ``get_limit_pct`` is deterministic per asset_id, so a
        map built over all requested days' assets yields the same per-row
        pct as the per-day map.

        Callers must pass every date they will later look up; days absent
        from *dates* (or from the frame) read back as ``None``/``[]``,
        matching the per-day path's empty-day short-circuit. Returns
        ``None`` when ``is_suspended`` is absent — the same short-circuit
        as ``_build_tradability_today`` (no tradability, no suspended
        pre-filter).
        """
        if "is_suspended" not in prices.columns:
            return None
        if ENGINE_PREV_CLOSE_COL not in prices.columns:
            prices = VectorBacktestEngine._with_prev_close(prices)

        date_list = list(dates)
        if not date_list:
            return DayCtxCache({}, {})
        day_rows = prices.filter(pl.col("trade_date").is_in(date_list))
        if day_rows.is_empty():
            # No requested date has rows: every lookup reads back None/[]
            # (the per-day path's empty-day short-circuit). Guarded because
            # replace_strict with an empty map on an empty string column
            # loses the return dtype and poisons the pct comparisons.
            return DayCtxCache({}, {})

        limit_pct_map = {
            aid: get_limit_pct(aid, False)
            for aid in day_rows["asset_id"].unique().to_list()
        }
        trad_full = (
            day_rows
            .select(["trade_date", "asset_id", "is_suspended", "close", "high", "low", ENGINE_PREV_CLOSE_COL])
            .with_columns(*_tradability_flag_expressions(limit_pct_map))
            .select(["trade_date", "asset_id", "is_suspended", "is_limit_up", "is_limit_down"])
        )
        parts = trad_full.partition_by("trade_date", maintain_order=True, as_dict=True)
        # polars as_dict keys are 1-tuples of the group value — normalise
        # to the scalar date so lookups use the caller's td directly.
        tradability_by_date = {k[0]: v for k, v in parts.items()}

        suspended_by_date: dict[date, list[str]] = {}
        susp_rows = day_rows.filter(pl.col("is_suspended"))
        if not susp_rows.is_empty():
            grouped = susp_rows.group_by("trade_date").agg(pl.col("asset_id").unique())
            for d, aids in grouped.iter_rows():
                suspended_by_date[d] = aids
        return DayCtxCache(tradability_by_date, suspended_by_date)

    @staticmethod
    def _precompute_features_ctx(
        features: pl.DataFrame | None,
        benchmark_asset_id: str = "",
    ) -> FeaturesCtxCache | None:
        """Partition the features frame by trade_date in one pass (R3-P2).

        Replaces the per-rebalance-day full-frame rescans over *features*
        (the S1-T2 benchmark strip inside ``_generate_day_signals`` plus the
        opt-in strategies' ``filter(trade_date == td)`` day slice) with a
        one-time strip + ``partition_by`` (O(rebalance days × total rows) →
        O(total rows) on the strategy side).

        Equivalence rests on two properties, gated bit-for-bit by
        test_mf_features_precompute_equivalence: the benchmark strip is
        row-local (stripping once over the frame yields the same rows in the
        same order as the per-day strip), and ``partition_by`` /
        ``filter`` both preserve the source frame's row order within a
        date, so each day's slice matches ``filter(trade_date == d)``
        row-for-row.

        Returns ``None`` when *features* is ``None``/empty — the caller
        keeps the legacy on-the-fly path (ctx.features = spec.features,
        no partitions), matching the legacy pass-through of empty frames.

        R3-P2H dtype 契约守卫（fail-safe）：dict 路径的键契约是纯
        ``datetime.date``（消费端 ``ctx.as_of_date`` 即 date）。partition_by
        的键 dtype 随列实际 dtype——Datetime 型 trade_date 会产出
        ``datetime`` 键，date 键查找永久 miss → 静默零信号（S1-T5 诚实性
        bug 类）。不满足契约（schema 非 pl.Date，或缺 trade_date 列，或解
        包键意外非纯 date）时 return None 走 legacy filter 路径：polars 超
        类型比较在该场景下可正常匹配（实测验证），即已验证等价的老路。
        """
        if features is None or features.is_empty():
            return None
        # schema.get: 缺 trade_date 列同样回 legacy（在那里的失败属于
        # legacy 既有行为，fail-visible，不由本守卫代答）。
        if features.schema.get("trade_date") != pl.Date:
            return None
        frame = features
        if benchmark_asset_id:
            frame = frame.filter(pl.col("asset_id") != benchmark_asset_id)
        parts = frame.partition_by("trade_date", maintain_order=True, as_dict=True)
        # polars as_dict keys are 1-tuples of the group value — normalise
        # to the scalar date so lookups use the caller's td directly.
        by_date = {k[0]: v for k, v in parts.items()}
        # 双保险：schema 门应已保证纯 date 键（datetime 是 date 的子类，
        # ``type(...) is date`` 才能排除）；防御 dtype 意外漂移，同样
        # fail-safe 回 legacy。
        if not all(type(d) is date for d in by_date):
            return None
        return FeaturesCtxCache(frame, by_date, benchmark_asset_id)

    @staticmethod
    def _execute_forced_exit(
        asset_id: str,
        committed_weights: dict[str, float],
        all_weights: list[dict],
        exit_date: date,
        exit_fraction: float = 1.0,
    ) -> float:
        """Execute a forced exit: remove from committed weights and inject sell order.

        Note: static because it doesn't access instance state; it mutates
        the passed-in dicts directly.

        Full exit (``exit_fraction >= 1.0``, the default): removes the asset
        from *committed_weights* so it stops contributing to NAV, and appends
        a ``target_weight=0`` entry into *all_weights* so FillSimulator will
        generate a proper sell fill.

        Partial exit (``0 < exit_fraction < 1``): scales the committed weight
        down by ``(1 - exit_fraction)`` and injects the remaining weight as
        the new target, so FillSimulator sells only the exited fraction.
        If the remaining weight would fall below ``MIN_REMAINING_WEIGHT``
        (dust), the exit is escalated to a full exit instead.

        Parameters
        ----------
        asset_id:
            Identifier of the asset to liquidate.
        committed_weights:
            Mutable mapping ``{asset_id: weight}`` — the entry for
            *asset_id* is deleted (full) or scaled (partial) in-place.
        all_weights:
            Mutable list of weight dicts consumed by FillSimulator.
            A zero-weight (full) or remaining-weight (partial) entry is
            appended for the forced exit.
        exit_date:
            Trade date on which the forced exit is executed.
        exit_fraction:
            Fraction of the position to close; ``1.0`` = full exit
            (bit-for-bit identical to legacy behavior).

        Returns
        -------
        float
            Remaining weight after the exit (``0.0`` on full exit).
        """
        if asset_id not in committed_weights:
            return 0.0
        if exit_fraction >= 1.0:
            del committed_weights[asset_id]
            # Inject zero-weight entry so FillSimulator will sell
            all_weights.append({"trade_date": exit_date, "asset_id": asset_id, "target_weight": 0.0})
            return 0.0
        remaining = committed_weights[asset_id] * (1.0 - exit_fraction)
        if remaining < MIN_REMAINING_WEIGHT:
            # Dust position — escalate to full exit (also covers lot-rounded
            # zero-share remainders)
            del committed_weights[asset_id]
            all_weights.append({"trade_date": exit_date, "asset_id": asset_id, "target_weight": 0.0})
            return 0.0
        committed_weights[asset_id] = remaining
        # Inject remaining-weight entry so FillSimulator sells only the fraction
        all_weights.append({"trade_date": exit_date, "asset_id": asset_id, "target_weight": remaining})
        return remaining

