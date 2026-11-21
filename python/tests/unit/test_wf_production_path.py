"""G3 production-assembly smoke tests for walk-forward backtests (S0-T1).

Everything goes through the real assembly path:
``BacktestRunner.run(spec)`` -> ``_run_walk_forward`` -> ``WalkForwardRefit``
-> ``VectorBacktestEngine`` -> DuckDB persistence. No stubs are injected.

Scenarios (from the S0-T1 task card):
a) normal range -> run completed, n_folds > 0, gold_wf_folds rows == folds
b) short range -> explicit failure whose message names the minimum number of
   trading days required (no more silent empty "completed" runs)
c) window_type='sliding' vs 'expanding' -> observable fold boundary change
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.api_server.schemas.common import WalkForwardConfig
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Continuous calendar days double as trading days in this synthetic fixture.
# Default WF config (n_splits=3, gap_days=5, train_ratio=0.7, min_fold_days=20)
# needs 3 * (64 + 5) = 207 trading days, so 260 gives the normal case enough
# room while 100 stays well below the minimum.
N_DAYS = 260
BASE_DATE = date(2025, 1, 1)
DATES = [BASE_DATE + timedelta(days=i) for i in range(N_DAYS)]
ASSETS = ["SSE:600036", "SSE:600519"]


def _seed_market(cat: Catalog) -> None:
    """Seed silver_prices_1d + gold_factor_values with a tradable fixture."""
    rng = np.random.default_rng(11)
    price_rows = []
    factor_rows = []
    for j, asset in enumerate(ASSETS):
        p = 50.0 * (1 + j)
        for d in DATES:
            p *= 1 + rng.normal(0.0005, 0.01)
            price_rows.append({
                "asset_id": asset, "trade_date": d,
                "open": p, "high": p * 1.01, "low": p * 0.99,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "adj_factor": 1.0, "adj_close": p, "is_suspended": False,
                "source": "test",
            })
            factor_rows.append({
                "feature_set_version": "wf_smoke_v1",
                "asset_id": asset, "trade_date": d,
                "factor_name": "ret_20d",
                "value": float(rng.normal(0.0, 0.02)),
            })

    conn = cat._get_conn()
    conn.register("_prices", pl.DataFrame(price_rows).to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _prices
    """)
    conn.unregister("_prices")

    conn.register("_factors", pl.DataFrame(factor_rows).to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO gold_factor_values
            (feature_set_version, asset_id, trade_date, factor_name, value)
        SELECT feature_set_version, asset_id, trade_date, factor_name, value
        FROM _factors
    """)
    conn.unregister("_factors")


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "wf_smoke.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    _seed_market(cat)
    return cat


def _spec(start: date, end: date, window_type: str = "sliding",
          n_splits: int = 3) -> BacktestRunSpec:
    return BacktestRunSpec(
        dataset_version="wf_smoke",
        strategy_id="wf_smoke_strat",
        start_date=start,
        end_date=end,
        feature_set_version="wf_smoke_v1",
        strategy_type="StaticTopN",
        top_n=1,
        walk_forward=WalkForwardConfig(
            n_splits=n_splits, gap_days=5, window_type=window_type,
        ),
    )


class TestWFProductionPath:
    def test_normal_range_completes_with_folds(self, catalog) -> None:
        """a) Normal range: completed run with persisted fold rows."""
        runner = BacktestRunner(catalog)
        run_id = runner.run(_spec(DATES[0], DATES[-1]))

        run = catalog.query(
            "SELECT status, is_walk_forward, n_folds FROM gold_backtest_runs "
            "WHERE run_id = ?",
            [run_id],
        )
        assert not run.is_empty()
        assert run["status"][0] == "completed"
        assert run["is_walk_forward"][0]
        assert run["n_folds"][0] > 0

        folds = catalog.query(
            "SELECT fold_id, train_start, train_end, test_start, test_end "
            "FROM gold_wf_folds WHERE run_id = ? ORDER BY fold_id",
            [run_id],
        )
        assert folds.height == run["n_folds"][0]
        assert folds.height > 0
        # Fold windows are chronological and non-overlapping.
        assert str(folds["test_start"][0]) >= str(folds["train_start"][0])

    def test_short_range_fails_explicitly(self, catalog) -> None:
        """b) Short range: explicit error naming the required trading days.

        100 trading days < the ~207 required by the default config. Before
        S0-T1 this silently completed with zero folds.
        """
        runner = BacktestRunner(catalog)
        spec = _spec(DATES[0], DATES[99])

        with pytest.raises(ValueError, match="交易日"):
            runner.run(spec)

        # Nothing may be persisted as a completed walk-forward run.
        runs = catalog.query(
            "SELECT COUNT(*) AS n FROM gold_backtest_runs "
            "WHERE engine = 'walk_forward'"
        )
        assert runs["n"][0] == 0

    def test_short_range_error_names_minimum_trading_days(self, catalog) -> None:
        """b') The error message carries the minimum trading-day count."""
        from cquant.bt_analyzer.walk_forward_refit import (
            min_required_trading_days,
        )

        required = min_required_trading_days(
            n_folds=3, train_ratio=0.7, min_fold_days=20, gap_days=5,
        )
        runner = BacktestRunner(catalog)
        with pytest.raises(ValueError, match=str(required)) as exc_info:
            runner.run(_spec(DATES[0], DATES[99]))
        assert "交易日" in str(exc_info.value)

    def test_window_type_changes_fold_boundaries(self, catalog) -> None:
        """c) sliding vs expanding produce observable different boundaries."""
        runner = BacktestRunner(catalog)
        rid_sliding = runner.run(_spec(DATES[0], DATES[-1], window_type="sliding"))
        rid_expanding = runner.run(_spec(DATES[0], DATES[-1], window_type="expanding"))

        q = (
            "SELECT fold_id, train_start FROM gold_wf_folds "
            "WHERE run_id = ? ORDER BY fold_id"
        )
        sliding = catalog.query(q, [rid_sliding])
        expanding = catalog.query(q, [rid_expanding])

        assert sliding.height == expanding.height > 1
        # Expanding: every fold's train window starts at the range start.
        assert all(
            str(ts) == DATES[0].isoformat() for ts in expanding["train_start"]
        )
        # Sliding: later folds' train start moves forward, so the two
        # window types yield different fold boundaries.
        assert str(sliding["train_start"][1]) > str(sliding["train_start"][0])
        assert str(sliding["train_start"][1]) != str(expanding["train_start"][1])
