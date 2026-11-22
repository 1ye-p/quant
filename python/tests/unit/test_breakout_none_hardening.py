"""S1-T6: BreakoutPullbackStrategy NULL/NaN OHLCV hardening.

Production bug: run-level price preparation reindexes each asset onto the
full union of trade dates (to recover suspended-day gaps) but forward-fills
only ``close`` — the synthetic gap rows keep NULL open/high/low/volume, and
the strategy's per-asset ``float()`` calls died with
``float() argument must be ... not 'NoneType'``, scrapping the whole asset.
"""

from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from cquant.backtest_vector.strategies.breakout_pullback import (
    _drop_null_ohlcv_rows,
    _dynamic_min,
    _dynamic_ref,
    BreakoutPullbackStrategy,
)
from cquant.backtest_vector.strategy import StrategyContext


def _make_signaling_data(asset_id: str, n_days: int = 200) -> pl.DataFrame:
    """Uptrend + big-yang breakout at day 190 + shrinking pullback so the
    full entry condition fires on the LAST bar (day 199).

    min_list_days + 60 = 180 rows required, so the pattern must sit at the
    very end of a >=180-row history.
    """
    start = date(2025, 1, 1)
    dates = [start + timedelta(days=i) for i in range(n_days)]

    close = [10.0 + i * 0.02 for i in range(n_days)]
    open_ = [c - 0.05 for c in close]
    high = [c + 0.15 for c in close]
    low = [c - 0.15 for c in close]
    volume = [500_000.0] * n_days

    big_yang_idx = n_days - 10  # day 190 → T = 9 on the last bar (in [2, N=10])

    prev = close[big_yang_idx - 1]
    close[big_yang_idx] = prev * 1.07
    open_[big_yang_idx] = prev * 1.01
    high[big_yang_idx] = close[big_yang_idx] + 0.1
    # keep the big-yang LOW high: the dynamic LLV window includes the
    # breakout day itself, and a low breakout-day wick would trip
    # `not_broken` on the last bar
    low[big_yang_idx] = open_[big_yang_idx] * 1.005
    volume[big_yang_idx] = 2_000_000.0

    # Pullback: gentle decline, low dips near MA10, volume tapering ~20%/day
    # so `volume < v5 * shrink_ratio` holds on the last bar.
    for k, i in enumerate(range(big_yang_idx + 1, n_days)):
        close[i] = close[i - 1] * 0.997
        open_[i] = close[i - 1]
        high[i] = close[i] + 0.1
        low[i] = close[i] - 0.25
        volume[i] = 500_000.0 * (0.8 ** (k + 1))

    return pl.DataFrame(
        {
            "asset_id": [asset_id] * n_days,
            "trade_date": dates,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


def _inject_null_row(df: pl.DataFrame, at_idx: int) -> pl.DataFrame:
    """Overwrite one row's OHLCV with NULLs (suspended-day shape)."""
    return df.with_columns(
        [
            pl.when(pl.arange(0, df.height) == at_idx)
            .then(None)
            .otherwise(pl.col(c))
            .alias(c)
            for c in ("open", "high", "low", "close", "volume")
        ]
    )


class TestDropNullOhlcvRows:
    def test_drops_null_rows(self):
        df = pl.DataFrame(
            {
                "open": [1.0, None, 3.0],
                "high": [1.5, 2.5, 3.5],
                "low": [0.5, 1.5, 2.5],
                "close": [1.2, 2.2, 3.2],
                "volume": [100.0, None, 300.0],
            }
        )
        out = _drop_null_ohlcv_rows(df)
        assert out.height == 2  # middle row (NULL open + NULL volume) dropped
        assert out["close"].to_list() == [1.2, 3.2]

    def test_drops_nan_rows(self):
        df = pl.DataFrame(
            {
                "open": [1.0, float("nan")],
                "high": [1.5, 2.5],
                "low": [0.5, 1.5],
                "close": [1.2, 2.2],
                "volume": [100.0, 200.0],
            }
        )
        out = _drop_null_ohlcv_rows(df)
        assert out.height == 1

    def test_keeps_clean_frame(self):
        df = _make_signaling_data("SSE:X", n_days=30)
        assert _drop_null_ohlcv_rows(df).height == df.height


class TestHelpersWithNulls:
    def test_dynamic_ref_skips_null(self):
        # NULL floats may surface as NaN in Polars — both must fall to fill
        values = pl.Series([10.0, None, 30.0])
        offsets = pl.Series([0, 1, 1])  # i=1→values[0], i=2→NULL slot
        result = _dynamic_ref(values, offsets, fill=-1.0)
        assert result.to_list() == [10.0, 10.0, -1.0]

    def test_dynamic_ref_skips_nan(self):
        values = pl.Series([10.0, float("nan"), 30.0])
        offsets = pl.Series([0, 1, 1])
        result = _dynamic_ref(values, offsets, fill=-1.0)
        assert result.to_list() == [10.0, 10.0, -1.0]

    def test_dynamic_min_ignores_null(self):
        low = pl.Series([5.0, None, 3.0])
        offsets = pl.Series([0, 1, 2])
        result = _dynamic_min(low, offsets)
        assert result.to_list()[0] == 5.0
        assert result.to_list()[2] == 3.0

    def test_dynamic_min_all_null_window_is_nan(self):
        low = pl.Series([None, None, 3.0])
        offsets = pl.Series([0, 0, 0])
        result = _dynamic_min(low, offsets)
        assert result[0] != result[0]  # NaN


class TestStrategyWithNullRows:
    """Asset with NULL rows must not be scrapped; clean assets still signal."""

    def _ctx(self, prices: pl.DataFrame, as_of: date) -> StrategyContext:
        return StrategyContext(
            as_of_date=as_of,
            universe_id="test",
            prices=prices,
        )

    def _assets(self, signals: pl.DataFrame) -> list[str]:
        return signals["asset_id"].unique().to_list() if signals.height else []

    def test_fixture_signals_on_last_bar(self):
        """Fixture sanity: the clean shape must produce a long signal."""
        prices = _make_signaling_data("SSE:CLEAN")
        strategy = BreakoutPullbackStrategy(strategy_id="test_bp")
        signals = strategy.generate_signals(
            self._ctx(prices, prices["trade_date"].max())
        )
        assert "SSE:CLEAN" in self._assets(signals)
        assert not signals.filter(pl.col("direction") == "long").is_empty()

    def test_null_rows_do_not_kill_asset_or_run(self):
        clean = _make_signaling_data("SSE:CLEAN")
        dirty = _inject_null_row(_make_signaling_data("SSE:DIRTY"), at_idx=100)
        prices = pl.concat([clean, dirty]).sort(["asset_id", "trade_date"])
        strategy = BreakoutPullbackStrategy(strategy_id="test_bp")

        # Must not raise even when NULL rows are present in some assets
        signals = strategy.generate_signals(self._ctx(prices, prices["trade_date"].max()))

        # Clean asset still produces its signal
        assert "SSE:CLEAN" in self._assets(signals)

    def test_null_row_asset_still_evaluated(self):
        """After dropping its injected NULL row the dirty asset is identical
        to the clean shape and must produce the same signal."""
        clean = _make_signaling_data("SSE:CLEAN")
        dirty = _inject_null_row(_make_signaling_data("SSE:DIRTY"), at_idx=5)
        prices = pl.concat([clean, dirty]).sort(["asset_id", "trade_date"])
        strategy = BreakoutPullbackStrategy(strategy_id="test_bp")

        signals = strategy.generate_signals(self._ctx(prices, prices["trade_date"].max()))
        # Both assets share the same shape → both must signal
        assert set(self._assets(signals)) == {"SSE:CLEAN", "SSE:DIRTY"}

    def test_all_null_asset_skipped_without_error(self):
        # volume NULL on every row → all rows dropped → asset skipped
        dirty = _make_signaling_data("SSE:ALLNULL").with_columns(
            pl.lit(None, dtype=pl.Float64).alias("volume")
        )
        clean = _make_signaling_data("SSE:CLEAN")
        prices = pl.concat([clean, dirty]).sort(["asset_id", "trade_date"])
        strategy = BreakoutPullbackStrategy(strategy_id="test_bp")

        signals = strategy.generate_signals(self._ctx(prices, prices["trade_date"].max()))
        assert "SSE:ALLNULL" not in self._assets(signals)
        assert "SSE:CLEAN" in self._assets(signals)

    def test_nan_close_last_row_degrades_gracefully(self):
        """NaN on the evaluated bar is dropped; evaluation falls back to the
        previous bar and must not raise."""
        dirty = _make_signaling_data("SSE:DIRTY").with_columns(
            pl.when(pl.arange(0, pl.len()) == pl.len() - 1)
            .then(float("nan"))
            .otherwise(pl.col("close"))
            .alias("close")
        )
        strategy = BreakoutPullbackStrategy(strategy_id="test_bp")
        signals = strategy.generate_signals(
            self._ctx(dirty, dirty["trade_date"].max())
        )  # must not raise
