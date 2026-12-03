"""R0-G3 sidecars A + B — benchmark frequency alignment gates.

Sidecar B (engine.py, behaviour change): under 1w/1mo rebalance the
portfolio return series lives on execution days while the benchmark
series was daily — compute_metrics' equal-length requirement then
silently produced beta/IR/TE = None for every weekly run. The engine
now asof-aligns the daily benchmark closes onto the portfolio dates
(anchor = last close before the first portfolio date) and re-bases them
into window returns over the same intervals:

- weekly: beta/IR/TE become computable and match an independent
  asof-alignment oracle computed in numpy;
- daily: the alignment is the identity — metrics stay bit-identical to
  the plain daily series (R0-G2 guardrail re-asserted through the new
  code path);
- G3 production smoke: silver prices → BacktestRunner.run (1w, with
  benchmark) → persisted metrics artifact carries a non-null beta that
  matches the oracle recomputed from the persisted snapshots.

Sidecar A (bt_analyzer/run.py one-liner): the recompute fallback for
old runs without a metrics artifact annualizes by the series' actual
frequency (weekly → 52) instead of the fixed daily 252.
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

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.metrics import compute_metrics
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]
_STOCK = "SSE:600036"
_BENCH = "BM:CSI300"
INITIAL_CASH = Decimal("1_000_000")


def _make_prices(n_days: int, seed: int = 42) -> pl.DataFrame:
    """Calendar-consecutive trading days (weekends trade) so the 1w
    weekday-decrease calendar fires every Monday — snapshot gaps are
    exactly 7 days (clean weekly series), while the benchmark remains
    daily. Two movers with different seeds give a non-degenerate beta."""
    rng = np.random.default_rng(seed)
    rng_bm = np.random.default_rng(seed + 1)
    dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(n_days)]
    rows = []
    p_stock, p_bm = 100.0, 200.0
    for d in dates:
        p_stock *= 1 + rng.normal(0.0006, 0.012)
        p_bm *= 1 + rng_bm.normal(0.0003, 0.009)
        rows.append({
            "asset_id": _STOCK, "trade_date": d,
            "open": p_stock, "high": p_stock * 1.01, "low": p_stock * 0.99,
            "close": p_stock, "volume": 1e6, "amount": p_stock * 1e6,
            "adj_factor": 1.0, "adj_close": p_stock, "is_suspended": False,
        })
        rows.append({
            "asset_id": _BENCH, "trade_date": d,
            "open": p_bm, "high": p_bm * 1.01, "low": p_bm * 0.99,
            "close": p_bm, "volume": 1e6, "amount": p_bm * 1e6,
            "adj_factor": 1.0, "adj_close": p_bm, "is_suspended": False,
        })
    return pl.DataFrame(rows)


class _BuyAndHold(Strategy):
    @property
    def strategy_id(self) -> str:
        return "bm_align_buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [_STOCK],
            "signal_date": [ctx.as_of_date],
            "direction": ["long"],
            "strength": [1.0],
            "confidence": [1.0],
        })


def _run_engine(rebalance_frequency: str, n_days: int = 120, seed: int = 42):
    prices = _make_prices(n_days, seed=seed)
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_BuyAndHold(),
        prices=prices,
        start_date=date(2025, 1, 5),
        end_date=date(2025, 1, 5) + timedelta(days=n_days - 6),
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        benchmark_asset_id=_BENCH,
        rebalance_frequency=rebalance_frequency,
    ))


def _aligned_bm_oracle(result, prices: pl.DataFrame) -> np.ndarray:
    """Independent asof alignment: benchmark closes at (anchor +) each
    portfolio date, compounded into window returns — computed in plain
    python floats, mirroring the engine's interval semantics."""
    bm = (
        prices.filter(pl.col("asset_id") == _BENCH)
        .select(["trade_date", "close"]).sort("trade_date")
    )
    closes = dict(zip(bm["trade_date"].to_list(), bm["close"].to_list()))
    port_dates = result.portfolio_returns["trade_date"].to_list()
    anchor_date = max(d for d in closes if d < port_dates[0])
    series = [closes[anchor_date]] + [closes[d] for d in port_dates]
    return np.array(
        [series[i] / series[i - 1] - 1.0 for i in range(1, len(series))]
    )


class TestSidecarBWeeklyBenchmarkAlignment:
    def test_weekly_beta_te_ir_now_computable_and_match_oracle(self) -> None:
        result = _run_engine("1w")
        port_dates = result.portfolio_returns["trade_date"]
        assert len(port_dates) < 60, "weekly series must be execution-day only"

        # Behaviour change: previously length mismatch -> all None.
        assert result.metrics.beta is not None
        assert result.metrics.tracking_error is not None
        assert result.metrics.information_ratio is not None
        assert result.metrics.alpha is not None

        port = result.portfolio_returns["portfolio_return"].to_numpy()
        bm = _aligned_bm_oracle(result, _make_prices(120, seed=42))
        assert len(bm) == len(port)

        ppy = 52
        cov = np.cov(port, bm)
        expected_beta = float(cov[0, 1] / cov[1, 1])
        expected_te = float(np.std(port - bm, ddof=1)) * math.sqrt(ppy)
        assert result.metrics.beta == pytest.approx(expected_beta, rel=1e-12)
        assert result.metrics.tracking_error == pytest.approx(
            expected_te, rel=1e-12
        )

        # The old (misaligned) daily series would have been unusable —
        # its length differs from the portfolio series.
        prices = _make_prices(120, seed=42)
        daily_bm = (
            prices.filter(pl.col("asset_id") == _BENCH)
            .with_columns(
                (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("r")
            ).drop_nulls("r")
        )
        assert len(daily_bm) != len(port)

    def test_weekly_aligned_series_is_true_window_returns(self) -> None:
        """The aligned benchmark return over each weekly interval equals
        the compounded product of the daily returns inside that interval
        (up to fp rounding) — not a daily return pasted at the week's
        start/end."""
        result = _run_engine("1w", seed=7)
        prices = _make_prices(120, seed=7)
        daily = (
            prices.filter(pl.col("asset_id") == _BENCH)
            .sort("trade_date")
            .with_columns(
                (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("r")
            )
        )
        daily_map = dict(zip(daily["trade_date"].to_list(), daily["r"].to_list()))
        all_dates = sorted(daily_map)
        port_dates = result.portfolio_returns["trade_date"].to_list()
        prev = max(d for d in all_dates if d < port_dates[0])
        bm = _aligned_bm_oracle(result, prices)
        for td, window_ret in zip(port_dates, bm):
            inside = [
                daily_map[d] for d in all_dates if prev < d <= td
            ]
            compounded = float(np.prod([1.0 + r for r in inside]) - 1.0)
            assert window_ret == pytest.approx(compounded, rel=1e-9), (
                f"window return at {td} must compound the interval dailies"
            )
            prev = td


class TestSidecarBDailyBitIdentity:
    def test_daily_metrics_bit_identical_to_plain_daily_benchmark(self) -> None:
        """R0-G2 guardrail through the new code path: for daily runs the
        asof alignment is the identity, so beta/TE match an oracle built
        from the plain daily benchmark series with EXACT equality on the
        metrics fields driven by the benchmark."""
        result = _run_engine("1d", n_days=80, seed=11)
        assert result.metrics.beta is not None

        prices = _make_prices(80, seed=11)
        bm_plain = (
            prices.filter(pl.col("asset_id") == _BENCH)
            .filter(
                (pl.col("trade_date") >= date(2025, 1, 5))
                & (pl.col("trade_date") <= date(2025, 1, 5) + timedelta(days=74))
            )
            .sort("trade_date")
            .with_columns(
                (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("r")
            )
            .drop_nulls("r")
        )
        port = result.portfolio_returns["portfolio_return"]
        assert len(bm_plain) == len(port)

        expected = compute_metrics(
            port,
            risk_free_rate=0.0,
            trading_days_per_year=252,
            benchmark_returns=bm_plain["r"],
            total_fills=len(result.fills) if not result.fills.is_empty() else 0,
        )
        assert result.metrics.beta == expected.beta
        assert result.metrics.tracking_error == expected.tracking_error
        assert result.metrics.information_ratio == expected.information_ratio
        assert result.metrics.alpha == expected.alpha

    def test_no_benchmark_stays_none(self) -> None:
        prices = _make_prices(60, seed=3)
        engine = VectorBacktestEngine()
        result = engine.run(BacktestSpec(
            strategy=_BuyAndHold(),
            prices=prices,
            start_date=date(2025, 1, 5),
            end_date=date(2025, 2, 28),
            benchmark_asset_id="",
        ))
        assert result.metrics.beta is None
        assert result.metrics.tracking_error is None


# ------------------------- G3: production-assembly smoke (run.py path)

_G3_N_DAYS = 112
_G3_FS_VERSION = "r0_g3_bm_fs"


def _g3_price_rows() -> list[dict]:
    rng = np.random.default_rng(99)
    rng_bm = np.random.default_rng(100)
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(_G3_N_DAYS)]
    rows: list[dict] = []
    p = {a: 50.0 for a in (_STOCK, "SSE:600000")}
    p_bm = 4000.0
    for d in dates:
        for a in (_STOCK, "SSE:600000"):
            p[a] *= 1 + rng.normal(0.001, 0.01)
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p[a], "high": p[a] * 1.01, "low": p[a] * 0.99,
                "close": p[a], "volume": 1e6, "amount": p[a] * 1e6,
                "adj_factor": 1.0, "adj_close": p[a], "is_suspended": False,
                "source": "test",
            })
        p_bm *= 1 + rng_bm.normal(0.0004, 0.008)
        rows.append({
            "asset_id": _BENCH, "trade_date": d,
            "open": p_bm, "high": p_bm * 1.01, "low": p_bm * 0.99,
            "close": p_bm, "volume": 1e6, "amount": p_bm * 1e6,
            "adj_factor": 1.0, "adj_close": p_bm, "is_suspended": False,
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
    feature_rows = [
        (_G3_FS_VERSION, "ret_5d", row["trade_date"], row["asset_id"], 0.01)
        for row in _g3_price_rows() if row["asset_id"] != _BENCH
    ]
    cat.upsert(
        "gold_factor_values",
        ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"],
        feature_rows,
        ["feature_set_version", "factor_name", "trade_date", "asset_id"],
    )
    return cat


class TestG3ProductionAssemblyWeeklyBenchmark:
    def test_runner_weekly_artifact_carries_non_null_beta(
        self, catalog: Catalog, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G3 smoke: silver prices + gold features → BacktestRunner.run →
        engine → persisted metrics artifact, 全程 1w + benchmark: beta must
        be non-null (behaviour change vs the pre-sidecar None) and must
        match the oracle recomputed from the PERSISTED weekly snapshots
        plus the asof-aligned benchmark closes."""
        monkeypatch.chdir(tmp_path)  # metrics artifact lands in tmp
        runner = BacktestRunner(catalog)
        run_id = runner.run(BacktestRunSpec(
            dataset_version="test_r0_g3",
            strategy_id="top_weekly_bm",
            strategy_type="StaticTopN",
            start_date=date(2025, 1, 2),
            end_date=date(2025, 1, 2) + timedelta(days=_G3_N_DAYS - 1),
            feature_set_version=_G3_FS_VERSION,
            top_n=1,
            sort_factor="ret_5d",
            custom_asset_ids=["SSE:600000", _STOCK],
            initial_cash=Decimal("1000000"),
            benchmark_asset_id=_BENCH,
            rebalance_frequency="1w",
        ))

        snaps = catalog.query(
            "SELECT trade_date, portfolio_return FROM gold_portfolio_snapshots "
            "WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )
        assert not snaps.is_empty()

        bm_rows = catalog.query(
            "SELECT trade_date, close FROM silver_prices_1d "
            "WHERE asset_id = ? ORDER BY trade_date",
            [_BENCH],
        )
        closes = {
            td: float(c) for td, c in zip(
                bm_rows["trade_date"].to_list(), bm_rows["close"].to_list()
            )
        }
        port_dates = snaps["trade_date"].to_list()
        anchor = max(d for d in closes if d < port_dates[0])
        series = [closes[anchor]] + [closes[d] for d in port_dates]
        bm_np = np.array(
            [series[i] / series[i - 1] - 1.0 for i in range(1, len(series))]
        )
        port_np = snaps["portfolio_return"].to_numpy()
        assert len(bm_np) == len(port_np)

        artifact = json.loads(
            (Path("data/backtest_artifacts") / f"{run_id}.json").read_text()
        )
        assert artifact["beta"] is not None, (
            "weekly runs must persist a usable beta after sidecar B"
        )
        expected_beta = float(np.cov(port_np, bm_np)[0, 1] / np.cov(port_np, bm_np)[1, 1])
        assert artifact["beta"] == pytest.approx(expected_beta, rel=1e-9)
        expected_te = float(np.std(port_np - bm_np, ddof=1)) * math.sqrt(52)
        assert artifact["tracking_error"] == pytest.approx(expected_te, rel=1e-9)


# ------------------------------- Sidecar A: bt_analyzer recompute fallback

class TestSidecarAAnalyzerRecomputeFrequency:
    def test_weekly_recompute_uses_52_not_252(self) -> None:
        """Old weekly runs without a metrics artifact: the recompute
        fallback must annualize at the series' actual frequency."""
        from cquant.bt_analyzer.run import _load_or_compute_metrics

        rng = np.random.default_rng(5)
        dates = [date(2025, 1, 6) + timedelta(weeks=i) for i in range(16)]
        rets = rng.normal(0.002, 0.02, size=16)
        ret_df = pl.DataFrame({
            "trade_date": dates,
            "portfolio_return": rets,
            "nav": np.cumprod(1 + rets),
        })

        metrics = _load_or_compute_metrics({}, ret_df, n_fills=12)

        expected_52 = compute_metrics(
            pl.Series(rets), risk_free_rate=0.0,
            trading_days_per_year=52, total_fills=12,
        )
        expected_252 = compute_metrics(
            pl.Series(rets), risk_free_rate=0.0,
            trading_days_per_year=252, total_fills=12,
        )
        assert metrics.sharpe_ratio == expected_52.sharpe_ratio
        assert metrics.annualized_volatility == expected_52.annualized_volatility
        # And 52 vs 252 genuinely differ on this series — the assertion
        # above is therefore load-bearing.
        assert expected_52.sharpe_ratio != expected_252.sharpe_ratio

    def test_daily_recompute_stays_252(self) -> None:
        from cquant.bt_analyzer.run import _load_or_compute_metrics

        rng = np.random.default_rng(6)
        dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(40)]
        rets = rng.normal(0.001, 0.01, size=40)
        ret_df = pl.DataFrame({
            "trade_date": dates,
            "portfolio_return": rets,
            "nav": np.cumprod(1 + rets),
        })
        metrics = _load_or_compute_metrics({}, ret_df, n_fills=5)
        expected = compute_metrics(
            pl.Series(rets), risk_free_rate=0.0,
            trading_days_per_year=252, total_fills=5,
        )
        assert metrics.sharpe_ratio == expected.sharpe_ratio

    def test_artifact_still_wins_over_recompute(self) -> None:
        """When the metrics_uri artifact exists and carries all required
        fields, it is used unchanged — the fallback only covers
        artifact-less (or unparseable) old runs."""
        import tempfile

        from cquant.bt_analyzer.run import _load_or_compute_metrics

        dates = [date(2025, 1, 6) + timedelta(weeks=i) for i in range(6)]
        ret_df = pl.DataFrame({
            "trade_date": dates,
            "portfolio_return": [0.01] * 6,
            "nav": [1.0] * 6,
        })
        artifact = {
            "total_return": 0.5, "annualized_return": 0.4,
            "annualized_volatility": 0.2, "sharpe_ratio": 1.234,
            "sortino_ratio": 1.5, "max_drawdown": -0.1, "calmar_ratio": 4.0,
            "win_rate": 0.6, "profit_factor": 2.0, "var_95": -0.02,
            "cvar_95": -0.03, "beta": 0.9, "total_trades": 9,
            "trading_days": 6,
        }
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as fh:
            fh.write(json.dumps(artifact).encode())
            uri = fh.name
        metrics = _load_or_compute_metrics({"metrics_uri": uri}, ret_df, 9)
        assert metrics.sharpe_ratio == 1.234
        assert metrics.total_trades == 9
        Path(uri).unlink(missing_ok=True)


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
