"""R1/R1.5 fill kernel benchmark — Python oracle vs Rust kernel wall comparison.

Synthetic full-market scenario (default 5000 assets x 250 days, weekly-ish
rebalance every 5 days over the last 200 days, top-50 equal weight), same
seeds for both engines. Run:

    conda run -n cQuanty env CQUANT_API_KEY= PYTHONPATH=python \
        python scripts/spike/r1_fill_bench.py [--assets 5000] [--days 250]

Outputs per-engine wall for the full simulate() call (minus import time):
Python = _ArrayPriceLookup.build (Polars) + Python day loop; Rust = raw
row extraction + kernel-side lookup build + Rust day loop (R1 moved the
day loop, R1.5 the lookup build). Fills/snapshots row counts must match;
values are bit-checked by test_rust_fill_parity.py.

R1.5 reference (5000x500, 2026-12-05): rust path 1.42s -> 0.26s (~5.5x);
--daily variant 2.60s -> 0.39s (~6.8x).
"""

from __future__ import annotations

import argparse
import time
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
import polars as pl

from cquant.backtest_vector.fill_simulator import AShareFillSimulator


def build_prices(n_assets: int, n_days: int) -> pl.DataFrame:
    rng = np.random.default_rng(42)
    # unix-epoch days (pl.from_epoch(time_unit="d") convention)
    epoch_days = (date(2025, 1, 1) - date(1970, 1, 1)).days
    day_ords = np.arange(epoch_days, epoch_days + n_days, dtype=np.int64)
    close = 5.0 + rng.random((n_days, n_assets)).cumsum(axis=0) * 0.05
    open_ = close * (1.0 + rng.random((n_days, n_assets)) * 0.002)
    high = np.maximum(open_, close) * 1.001
    low = np.minimum(open_, close) * 0.999
    volume = 1.0e6 + rng.random((n_days, n_assets)) * 1.0e6
    assets = np.array([f"SSE:{i:06d}" for i in range(n_assets)])
    rows = {
        # day-major alignment: date repeated per asset-block row, assets tiled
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


def build_weights(prices: pl.DataFrame, top_n: int = 50, daily: bool = False) -> pl.DataFrame:
    rng = np.random.default_rng(7)
    days = sorted(prices["trade_date"].unique().to_list())
    rebalance_days = days[-200:] if daily else days[-200::5]
    assets = prices["asset_id"].unique().to_list()
    rows = []
    for td in rebalance_days:
        pick = rng.choice(len(assets), size=top_n, replace=False)
        for i in pick:
            rows.append({"trade_date": td, "asset_id": assets[i],
                         "target_weight": 1.0 / top_n})
    return pl.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--assets", type=int, default=5000)
    ap.add_argument("--days", type=int, default=250)
    ap.add_argument("--daily", action="store_true",
                    help="daily rebalance (heavy day-loop load) instead of 5-day")
    args = ap.parse_args()

    prices = build_prices(args.assets, args.days)
    weights = build_weights(prices, daily=args.daily)
    print(f"scenario: {args.assets} assets x {args.days} days "
          f"({'daily' if args.daily else '5-day'} rebalance), "
          f"weights rows={weights.height}")

    sim = AShareFillSimulator()

    # warmup (imports, rules layer init)
    sim.simulate(target_weights=weights.head(5), prices=prices.head(500),
                 initial_cash=Decimal("10_000_000"))

    t0 = time.perf_counter()
    f_py, s_py = sim.simulate(target_weights=weights, prices=prices,
                              initial_cash=Decimal("10_000_000"))
    t_py = time.perf_counter() - t0

    import os
    os.environ["CQUANT_RUST_FILL"] = "1"
    t0 = time.perf_counter()
    f_ru, s_ru = sim.simulate(target_weights=weights, prices=prices,
                              initial_cash=Decimal("10_000_000"))
    t_ru = time.perf_counter() - t0
    os.environ.pop("CQUANT_RUST_FILL", None)

    assert f_py.height == f_ru.height and s_py.height == s_ru.height
    assert f_py.equals(f_ru) and s_py.equals(s_ru), "BENCH FRAMES DRIFTED"
    print(f"python : {t_py:8.2f}s  fills={f_py.height:6d} snaps={s_py.height}")
    print(f"rust   : {t_ru:8.2f}s  fills={f_ru.height:6d} snaps={s_ru.height}")
    print(f"speedup: {t_py / t_ru:8.1f}x  (frames bit-equal)")


if __name__ == "__main__":
    main()
