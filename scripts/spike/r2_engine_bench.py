"""R2 engine-loop benchmark — Python oracle vs Rust engine, wall comparison.

Full-engine scenario (default 5000 assets × 500 days, weekly rebalance,
top-50 equal weight via a constant-membership strategy so the signal
precompute is O(1) per rebalance day and the measurement isolates the
engine day loop + fill path). Same seeds/data for both engines.

    conda run -n cQuanty env CQUANT_API_KEY= PYTHONPATH=python \
        python scripts/spike/r2_engine_bench.py [--assets 5000] [--days 500]

Measures ``VectorBacktestEngine.run`` end-to-end:
Python = oracle day loop + fill simulator (Python or R1 kernel per
CQUANT_RUST_FILL); Rust = precompute + cquant_py.engine_loop (day loop +
state machines + inlined fill kernel). Outputs are cross-checked for
bit-equality (positions/fills/NAV/metrics) — wall numbers are only
meaningful when the values match.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date
from decimal import Decimal

sys.path.insert(0, "python")

import numpy as np
import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine


class TopNStrategy:
    """Constant top-N membership (deterministic, O(1) per call)."""

    def __init__(self, assets: list[str]) -> None:
        self._assets = assets
        self.required_history_days = 0

    @property
    def strategy_id(self) -> str:
        return "r2_bench_topn"

    def generate_signals(self, ctx):
        n = len(self._assets)
        return pl.DataFrame({
            "asset_id": self._assets,
            "signal_date": [ctx.as_of_date] * n,
            "direction": ["long"] * n,
            "strength": [1.0] * n,
            "confidence": [1.0] * n,
        })


def build_prices(n_assets: int, n_days: int) -> pl.DataFrame:
    rng = np.random.default_rng(42)
    epoch_days = (date(2025, 1, 1) - date(1970, 1, 1)).days
    day_ords = np.arange(epoch_days, epoch_days + n_days, dtype=np.int64)
    close = 5.0 + rng.random((n_days, n_assets)).cumsum(axis=0) * 0.05
    open_ = close * (1.0 + rng.random((n_days, n_assets)) * 0.002)
    high = np.maximum(open_, close) * 1.001
    low = np.minimum(open_, close) * 0.999
    volume = 1.0e6 + rng.random((n_days, n_assets)) * 1.0e6
    assets = np.array([f"SSE:{i:06d}" for i in range(n_assets)])
    rows = {
        "trade_date": np.repeat(day_ords, n_assets),
        "asset_id": np.tile(assets, n_days),
        "open": open_.ravel(),
        "high": high.ravel(),
        "low": low.ravel(),
        "close": close.ravel(),
        "volume": volume.ravel(),
        "adj_factor": np.ones(n_days * n_assets),
        "is_suspended": np.zeros(n_days * n_assets, dtype=bool),
    }
    return pl.DataFrame(rows).with_columns(
        pl.from_epoch(pl.col("trade_date"), time_unit="d").alias("trade_date"))


def run_once(prices: pl.DataFrame, top: list[str]) -> object:
    days = sorted(prices["trade_date"].unique().to_list())
    spec = BacktestSpec(
        strategy=TopNStrategy(top),
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=Decimal("10000000"),
        cost_model=CostModel.for_cn(),
        rebalance_frequency="1w",
    )
    return VectorBacktestEngine().run(spec)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--assets", type=int, default=5000)
    ap.add_argument("--days", type=int, default=500)
    ap.add_argument("--top", type=int, default=50)
    args = ap.parse_args()

    prices = build_prices(args.assets, args.days)
    rng = np.random.default_rng(7)
    top = [f"SSE:{i:06d}" for i in rng.choice(args.assets, args.top, replace=False)]
    print(f"scenario: {args.assets} assets × {args.days} days, top-{args.top} weekly")

    os.environ.pop("CQUANT_RUST_ENGINE", None)
    t0 = time.perf_counter()
    py = run_once(prices, top)
    t_py = time.perf_counter() - t0

    os.environ["CQUANT_RUST_ENGINE"] = "1"
    from cquant.backtest_vector.engine_rust import last_dispatch_status

    t0 = time.perf_counter()
    rust = run_once(prices, top)
    t_rust = time.perf_counter() - t0
    status = last_dispatch_status()

    ok = (
        py.positions.equals(rust.positions)
        and py.fills.equals(rust.fills)
        and py.portfolio_returns.equals(rust.portfolio_returns)
        and py.metrics == rust.metrics
    )
    print(f"python engine : {t_py:8.2f}s")
    print(f"rust engine   : {t_rust:8.2f}s   (status={status})")
    print(f"speedup       : {t_py / t_rust:8.1f}x")
    print(f"bit-equal     : {ok}")
    print(f"fills         : py={py.fills.height} rust={rust.fills.height} "
          f"snapshots: py={py.portfolio_returns.height} rust={rust.portfolio_returns.height}")
    if not ok or status != "rust":
        sys.exit(1)


if __name__ == "__main__":
    main()
