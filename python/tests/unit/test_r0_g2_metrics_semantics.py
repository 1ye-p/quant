"""R0-G2 metrics semantics fixes — S07 / S55 / S30 regression gates.

Covers the three R0-ruled fixes (docs/research/2026-12-02-r0-semantic-inventory.md §5):

- S07: metrics annualize by the ACTUAL frequency of the return series
  (ppy inferred from snapshot dates). Daily series must stay bit-identical
  to the legacy fixed-252 behaviour — that equivalence is asserted here as
  a guardrail, not assumed.
- S55: benchmark returns are simple returns (previously log-diff mixed
  with the portfolio's simple returns in beta/IR/TE).
- S30: MultiFactor top_n truncation carries an asset_id tiebreaker
  (aligned with the S1-T7/S29 determinism standard).

The BacktestRunner test at the bottom is the G3 production-assembly smoke:
silver table → run.py assembly → engine → persisted metrics artifact.
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.metrics import (
    compute_metrics,
    infer_periods_per_year,
)
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------- fixtures


class _BuyAndHoldStrategy(Strategy):
    """Always targets a single asset — keeps the NAV path deterministic."""

    def __init__(self, asset_id: str) -> None:
        self._asset_id = asset_id

    @property
    def strategy_id(self) -> str:
        return "buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [self._asset_id],
            "signal_date": [ctx.as_of_date],
            "direction": ["long"],
            "strength": [1.0],
            "confidence": [1.0],
        })


def _make_prices(n_days: int, seed: int = 42) -> pl.DataFrame:
    """Calendar-consecutive trading days (weekends are trading days here).

    This mirrors the existing benchmark fixtures: for the 1w calendar
    (weekday-decrease rule) rebalance fires every Monday, so snapshot gaps
    are exactly 7 calendar days — a clean weekly series for S07 assertions.
    """
    rng = np.random.default_rng(seed)
    dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(n_days)]
    assets = ["SSE:600036", "SSE:000001", "BM:CSI300"]
    rows = []
    price = {a: 100.0 for a in assets}
    for d in dates:
        for a in assets:
            price[a] *= 1 + rng.normal(0.0003, 0.01)
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": price[a], "high": price[a] * 1.01, "low": price[a] * 0.99,
                "close": price[a], "volume": 1_000_000.0, "amount": price[a] * 1_000_000,
                "adj_factor": 1.0, "adj_close": price[a], "is_suspended": False,
            })
    return pl.DataFrame(rows)


# ------------------------------------------------- S07: ppy inference unit


class TestInferPeriodsPerYear:
    def test_daily_gaps_map_to_252(self) -> None:
        dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(30)]
        assert infer_periods_per_year(dates) == 252

    def test_daily_with_weekend_and_holiday_stretches(self) -> None:
        # Typical A-share daily calendar: 1-day gaps, 3-day weekends,
        # one 8-day CNY stretch — median stays 1.
        gaps = [1] * 18 + [3] * 5 + [4] * 3 + [8]
        dates: list[date] = [date(2025, 1, 2)]
        for g in gaps:
            dates.append(dates[-1] + timedelta(days=g))
        assert infer_periods_per_year(pl.Series(dates)) == 252

    def test_weekly_gaps_map_to_52(self) -> None:
        dates = [date(2025, 1, 6) + timedelta(weeks=i) for i in range(20)]
        assert infer_periods_per_year(dates) == 52

    def test_weekly_with_cny_stretch(self) -> None:
        # Weekly snapshot spacing with a holiday-stretched 12-day gap:
        # median stays 7 -> weekly bucket.
        gaps = [7] * 9 + [9, 12, 5, 6]
        dates = [date(2025, 1, 6)]
        for g in gaps:
            dates.append(dates[-1] + timedelta(days=g))
        assert infer_periods_per_year(dates) == 52

    def test_monthly_gaps_map_to_12(self) -> None:
        dates = [date(2025, 1, 2) + timedelta(days=30 * i) for i in range(8)]
        assert infer_periods_per_year(dates) == 12

    def test_fewer_than_two_dates_fall_back_to_252(self) -> None:
        assert infer_periods_per_year([date(2025, 1, 2)]) == 252
        assert infer_periods_per_year([]) == 252

    def test_unsorted_input_is_normalized(self) -> None:
        dates = [date(2025, 1, 6) + timedelta(weeks=i) for i in range(10)]
        shuffled = list(reversed(dates))
        assert infer_periods_per_year(shuffled) == 52

    def test_datetime_input_accepted(self) -> None:
        from datetime import datetime

        dts = [
            datetime(2025, 1, 6) + timedelta(weeks=i) for i in range(6)
        ]
        assert infer_periods_per_year(pl.Series(dts)) == 52


# ------------------------------------- S07: engine-level frequency wiring


class TestS07EngineAnnualization:
    def test_daily_metrics_bit_identical_to_fixed_252(self) -> None:
        """R0-G2 guardrail: daily runs must be numerically unchanged.

        The engine result must equal a compute_metrics call with the
        explicit legacy constant 252 on every field (exact float equality).
        """
        engine = VectorBacktestEngine()
        prices = _make_prices(60)
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 2, 28),
            benchmark_asset_id="BM:CSI300",
        )
        result = engine.run(spec)

        # Inference lands on the daily bucket.
        assert infer_periods_per_year(result.portfolio_returns["trade_date"]) == 252

        legacy = compute_metrics(
            result.portfolio_returns["portfolio_return"],
            risk_free_rate=0.0,
            trading_days_per_year=252,  # explicit legacy constant
            benchmark_returns=None,
            total_fills=len(result.fills) if not result.fills.is_empty() else 0,
        )
        for field in (
            "total_return", "annualized_return", "annualized_volatility",
            "sharpe_ratio", "sortino_ratio", "max_drawdown", "calmar_ratio",
            "win_rate", "profit_factor", "var_95", "cvar_95",
            "omega_ratio", "tail_ratio", "total_trades", "trading_days",
        ):
            assert getattr(result.metrics, field) == getattr(legacy, field), field

    def test_weekly_run_uses_52_not_252(self) -> None:
        engine = VectorBacktestEngine()
        prices = _make_prices(120)  # ~17 weeks
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 4, 30),
            rebalance_frequency="1w",
        )
        result = engine.run(spec)

        port_dates = result.portfolio_returns["trade_date"]
        # S07 premise (GAP4): the return series lives on execution days —
        # weekly-spaced, far fewer rows than the daily trade calendar.
        assert len(port_dates) < prices["trade_date"].n_unique()
        assert infer_periods_per_year(port_dates) == 52

        # Wiring: engine metrics == explicit 52-annualization of the very
        # same return series.
        expected = compute_metrics(
            result.portfolio_returns["portfolio_return"],
            risk_free_rate=0.0,
            trading_days_per_year=52,
            total_fills=len(result.fills) if not result.fills.is_empty() else 0,
        )
        assert result.metrics.annualized_volatility == expected.annualized_volatility
        assert result.metrics.sharpe_ratio == expected.sharpe_ratio
        assert result.metrics.annualized_return == expected.annualized_return

        # And the fix actually changed the scale (52 != 252 annualization).
        legacy = compute_metrics(
            result.portfolio_returns["portfolio_return"],
            risk_free_rate=0.0,
            trading_days_per_year=252,
        )
        assert result.metrics.annualized_volatility != legacy.annualized_volatility

    def test_weekly_hand_formula_matches(self) -> None:
        """Hand-calculation cross-check on the engine-produced series.

        vol_1w   = std(r, ddof=1) * sqrt(52)
        sharpe   = mean(r) / (std(r, ddof=1) + 1e-12) * sqrt(52)
        ann_ret  = (1 + total_return) ** (52 / n) - 1
        """
        engine = VectorBacktestEngine()
        prices = _make_prices(120, seed=7)
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 4, 30),
            rebalance_frequency="1w",
        )
        result = engine.run(spec)

        r = result.portfolio_returns["portfolio_return"].to_numpy()
        n = len(r)
        std = float(np.std(r, ddof=1))
        mean = float(np.mean(r))
        total_return = float((1 + r).prod() - 1)

        assert result.metrics.annualized_volatility == pytest.approx(
            std * math.sqrt(52), rel=1e-15
        )
        assert result.metrics.sharpe_ratio == pytest.approx(
            mean / (std + 1e-12) * math.sqrt(52), rel=1e-15
        )
        assert result.metrics.annualized_return == pytest.approx(
            (1 + total_return) ** (52 / n) - 1, rel=1e-12
        )


# ------------------------------------------------ S55: benchmark semantics


class TestS55BenchmarkSimpleReturns:
    def test_beta_te_match_simple_return_convention(self) -> None:
        engine = VectorBacktestEngine()
        prices = _make_prices(80, seed=11)
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 3, 25),
            benchmark_asset_id="BM:CSI300",
        )
        result = engine.run(spec)

        assert result.metrics.beta is not None
        assert result.metrics.tracking_error is not None

        # Independent oracle: simple returns over the same window.
        bm = (
            prices.filter(pl.col("asset_id") == "BM:CSI300")
            .filter(
                (pl.col("trade_date") >= spec.start_date)
                & (pl.col("trade_date") <= spec.end_date)
            )
            .sort("trade_date")
            .with_columns(
                (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("ret")
            )
            .drop_nulls("ret")
        )
        bm_np = bm["ret"].to_numpy()
        port_np = result.portfolio_returns["portfolio_return"].to_numpy()
        assert len(bm_np) == len(port_np)

        cov = np.cov(port_np, bm_np)
        expected_beta = float(cov[0, 1] / cov[1, 1])
        active = port_np - bm_np
        expected_te = float(np.std(active, ddof=1)) * math.sqrt(252)

        assert result.metrics.beta == pytest.approx(expected_beta, rel=1e-12)
        assert result.metrics.tracking_error == pytest.approx(expected_te, rel=1e-12)

    def test_engine_no_longer_uses_log_returns_for_benchmark(self) -> None:
        """The log-diff oracle must NOT match (proves the semantic flip)."""
        engine = VectorBacktestEngine()
        prices = _make_prices(80, seed=13)
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 3, 25),
            benchmark_asset_id="BM:CSI300",
        )
        result = engine.run(spec)
        assert result.metrics.beta is not None

        bm_log = (
            prices.filter(pl.col("asset_id") == "BM:CSI300")
            .filter(
                (pl.col("trade_date") >= spec.start_date)
                & (pl.col("trade_date") <= spec.end_date)
            )
            .sort("trade_date")
            .with_columns(pl.col("close").log().diff().alias("ret"))
            .drop_nulls("ret")
        )
        port_np = result.portfolio_returns["portfolio_return"].to_numpy()
        bm_np = bm_log["ret"].to_numpy()
        cov = np.cov(port_np, bm_np)
        log_beta = float(cov[0, 1] / cov[1, 1])

        # With volatile synthetic closes the two conventions diverge well
        # beyond floating-point noise; the engine now follows simple.
        assert abs(result.metrics.beta - log_beta) > 1e-9


# --------------------------------------------------- S30: MultiFactor ties


def _features_with_tie(trade_date: date) -> pl.DataFrame:
    """Composite ties at the top_n cut boundary.

    ret_20d z-scores rank: 000004 == 000001 (top, tied) > 000002 == 000003
    (cut boundary, tied) > 000000. With top_n=3 the third slot must resolve
    to the lower asset_id of the boundary tie (SSE:000002).
    """
    return pl.DataFrame({
        "asset_id": ["SSE:000000", "SSE:000001", "SSE:000002", "SSE:000003", "SSE:000004"],
        "trade_date": [trade_date] * 5,
        "ret_20d": [0.01, 0.05, 0.03, 0.03, 0.05],
    })


class _StaticCtx:
    def __init__(self, as_of_date: date, features: pl.DataFrame) -> None:
        self.as_of_date = as_of_date
        self.features = features


class TestS30MultiFactorTiebreak:
    def test_boundary_tie_resolves_by_asset_id(self) -> None:
        strat = MultiFactorStrategy(
            "mf_tie", factor_weights={"ret_20d": 1.0}, top_n=3
        )
        ctx = _StaticCtx(date(2025, 3, 3), _features_with_tie(date(2025, 3, 3)))
        signals = strat.generate_signals(ctx)  # type: ignore[arg-type]

        selected = set(signals["asset_id"].to_list())
        assert selected == {"SSE:000001", "SSE:000002", "SSE:000004"}

    def test_repeated_calls_are_identical(self) -> None:
        strat = MultiFactorStrategy(
            "mf_tie", factor_weights={"ret_20d": 1.0}, top_n=3
        )
        ctx = _StaticCtx(date(2025, 3, 3), _features_with_tie(date(2025, 3, 3)))
        first = strat.generate_signals(ctx)  # type: ignore[arg-type]
        second = strat.generate_signals(ctx)  # type: ignore[arg-type]
        assert first.equals(second)

    def test_rank_detail_orders_ties_by_asset_id(self) -> None:
        strat = MultiFactorStrategy(
            "mf_tie", factor_weights={"ret_20d": 1.0}, top_n=5
        )
        strat.generate_signals(_StaticCtx(date(2025, 3, 3), _features_with_tie(date(2025, 3, 3))))  # type: ignore[arg-type]
        detail = strat.last_score_detail
        assert detail is not None
        top2 = detail.head(2)["asset_id"].to_list()
        assert top2 == ["SSE:000001", "SSE:000004"]  # tied score, id-ascending

    def test_all_tied_composites_cut_deterministically(self) -> None:
        # Constant factor column -> z-score NaN -> fill_nan(0) -> every
        # composite ties at 0.0; top_n=2 must pick the two lowest ids.
        features = pl.DataFrame({
            "asset_id": ["SSE:000009", "SSE:000003", "SSE:000007", "SSE:000001"],
            "trade_date": [date(2025, 3, 3)] * 4,
            "ret_20d": [0.02, 0.02, 0.02, 0.02],
        })
        strat = MultiFactorStrategy(
            "mf_flat", factor_weights={"ret_20d": 1.0}, top_n=2
        )
        signals = strat.generate_signals(_StaticCtx(date(2025, 3, 3), features))  # type: ignore[arg-type]
        assert set(signals["asset_id"].to_list()) == {"SSE:000001", "SSE:000003"}


# ----------------------------- G3: production-assembly smoke (run.py path)

_G3_N_DAYS = 112  # ~16 weeks of calendar-consecutive trading days
_G3_FS_VERSION = "r0_g2_fs"
_G3_STOCKS = ["SSE:600000", "SSE:600036"]
_G3_BENCH = "BM:CSI300"


def _g3_price_rows() -> list[dict]:
    rng = np.random.default_rng(42)
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(_G3_N_DAYS)]
    rows: list[dict] = []
    p = {a: 50.0 for a in _G3_STOCKS + [_G3_BENCH]}
    for d in dates:
        for a in _G3_STOCKS + [_G3_BENCH]:
            p[a] *= 1 + rng.normal(0.001, 0.01)
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p[a], "high": p[a] * 1.01, "low": p[a] * 0.99,
                "close": p[a], "volume": 1e6, "amount": p[a] * 1e6,
                "adj_factor": 1.0, "adj_close": p[a], "is_suspended": False,
                "source": "test",
            })
    return rows


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()

    df = pl.DataFrame(_g3_price_rows())
    conn = cat._get_conn()
    conn.register("_s", df.to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _s
    """)
    conn.unregister("_s")

    # StaticTopN 特征面（ret_5d）——生产装配要求 gold_factor_values 在库。
    feature_rows = []
    for row in _g3_price_rows():
        if row["asset_id"] in _G3_STOCKS:
            feature_rows.append((
                _G3_FS_VERSION, "ret_5d", row["trade_date"],
                row["asset_id"], 0.01,
            ))
    cat.upsert(
        "gold_factor_values",
        ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"],
        feature_rows,
        ["feature_set_version", "factor_name", "trade_date", "asset_id"],
    )
    return cat


class TestG3ProductionAssemblyWeekly:
    def test_runner_weekly_metrics_artifact_uses_52(
        self, catalog: Catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G3 smoke: silver prices + gold features → run.py 装配 → 引擎 →
        持久化 metrics 工件，全程 1w 频率，年化必须落在 52 口径。"""
        monkeypatch.chdir(tmp_path)  # metrics artifact 落 tmp，不污染仓库
        runner = BacktestRunner(catalog)
        spec = BacktestRunSpec(
            dataset_version="test_r0_g2",
            strategy_id="top_weekly",
            strategy_type="StaticTopN",
            start_date=date(2025, 1, 2),
            end_date=date(2025, 1, 2) + timedelta(days=_G3_N_DAYS - 1),
            feature_set_version=_G3_FS_VERSION,
            top_n=1,
            sort_factor="ret_5d",
            custom_asset_ids=list(_G3_STOCKS),
            initial_cash=Decimal("1000000"),
            benchmark_asset_id=_G3_BENCH,
            rebalance_frequency="1w",
        )
        run_id = runner.run(spec)

        # Persisted snapshot series is weekly → ppy 52.
        snaps = catalog.query(
            "SELECT trade_date, portfolio_return, nav FROM gold_portfolio_snapshots "
            "WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )
        assert not snaps.is_empty()
        dates = snaps["trade_date"].to_list()
        assert infer_periods_per_year(dates) == 52
        assert len(dates) < _G3_N_DAYS  # weekly, not the daily calendar

        # Recompute at 52 from the persisted returns — the artifact must
        # match (a 252 regression in any layer would show up here).
        expected = compute_metrics(
            snaps["portfolio_return"],
            risk_free_rate=0.0,
            trading_days_per_year=52,
        )
        artifact = json.loads(
            (Path("data/backtest_artifacts") / f"{run_id}.json").read_text()
        )
        assert artifact["sharpe_ratio"] == pytest.approx(
            expected.sharpe_ratio, rel=1e-15
        )
        assert artifact["annualized_volatility"] == pytest.approx(
            expected.annualized_volatility, rel=1e-15
        )
        assert artifact["annualized_return"] == pytest.approx(
            expected.annualized_return, rel=1e-15
        )
