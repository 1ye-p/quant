"""BreakoutPullbackStrategy — 突破回踩选股策略 (回踩优先版).

Translated from TDX formula "突破回踩选股 - 回踩优先版".

Core logic:
  1. Detect a "big yang" breakout candle (启动大阳) within N days
  2. Wait for price to pull back to MA10 with shrinking volume
  3. Validate pullback quality (no broken support, orderly volume)
  4. Enter when all conditions align
  5. Exit via composite rules (MA stop, drawdown stop, trend break)

This strategy operates per-stock (time-series) and then ranks across
the cross-section to select top-N positions.

S1-T7 performance rewrite (bit-equivalent, see
python/tests/unit/test_breakout_perf_equivalence.py):

The original implementation looped over every asset in Python and, for
each asset, filtered the WHOLE context frame (O(assets x rows) scans per
rebalance day), re-dropped NULL rows and re-evaluated all conditions from
Python per-bar loops. At full-market scale (5000 assets x WF warmup) a
single ``generate_signals`` call spent ~70% of its wall time in per-asset
eager Polars operations (cProfile 2026-11-30: 7603 ``collect()`` calls,
4.4 s of 6.3 s at 2000x250).

The rewrite evaluates the whole cross-section in a fixed number of
vectorized passes:

* NULL/NaN OHLCV drop + listing-day gate: one mask pass (S1-T6 semantics
  preserved — the same rows drop, the same assets gate out).
* Rolling indicators run per asset over the FULL post-drop history via
  ``over("asset_id")`` — the same contiguous series extent the historical
  per-asset loop used, which keeps the rolling kernels bit-identical.
  (A tail-truncation variant was measured 2x faster but REJECTED: Polars
  rolling accumulators are not start-invariant, so even unread-window
  cells can shift a read value by 1 ULP and flip the top-N ranking.)
* The TDX dynamic-window helpers (BARSLAST / REF-off-T / LLV-off-T /
  COUNT-off-T) map onto run-length expressions: ``run =
  cum_sum(big_yang)`` segments each asset into "since last big yang"
  runs, then ``first() / cum_min() / cum_sum()`` over
  ``(asset_id, run)`` reproduce the per-bar dynamic windows exactly.
* Only the last row per asset feeds the returned signals; ``_n``
  (post-drop group size) is carried as a column so the listing gate and
  ``barscount > min_list_days`` keep their original absolute-row
  semantics.
* Determinism (behaviour note, values unchanged): the historical loop
  iterated assets in ``unique()`` hash order, so (a) equal-strength ties
  at the max_positions cut and (b) the engine's fill sequence could
  differ between identical runs. The rewrite emits a defined row order
  (buys by strength desc then asset_id, sells by asset_id), making
  runs reproducible bit for bit.

Bit-equivalence gate: NAV/fills/signals on the recorded production
fixture (``python/tests/fixtures/perf_equiv/breakout/``) must match the
pre-rewrite reference exactly; the full-scale benchmark also compares a
sha256 digest of the signal frame before/after.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

import polars as pl

from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.types import SignalFrame

logger = logging.getLogger(__name__)


# ── TDX-style helper functions ────────────────────────────────────────────
#
# Kept as the reference (scalar) implementations: they document the exact
# window semantics the vectorized path reproduces and remain unit-tested
# (python/tests/unit/test_breakout_pullback.py). generate_signals no longer
# calls them — it uses the run-length equivalents described in the module
# docstring.


def _barslast(cond: pl.Series) -> pl.Series:
    """BARSLAST: distance (in bars) to the most recent True in *cond*.

    Returns 9999 for positions before the first True.
    """
    result: list[int] = []
    last_true = -1
    for i in range(len(cond)):
        if bool(cond[i]):
            last_true = i
        result.append(i - last_true if last_true >= 0 else 9999)
    return pl.Series("_barslast", result)


def _dynamic_ref(values: pl.Series, offsets: pl.Series, fill: float = 0.0) -> pl.Series:
    """Dynamic-offset reference: ``result[i] = values[i - offset[i]]``.

    Falls back to *fill* when the offset points before the series start or
    the referenced value is NULL (defensive — NULL rows should already have
    been dropped upstream by :func:`_drop_null_ohlcv_rows`).
    """
    result: list[float] = []
    n = len(values)
    for i in range(n):
        off = int(offsets[i])
        idx = i - off
        v = values[idx] if 0 <= idx < n else None
        # Polars may surface NULL floats as None or NaN — reject both
        if v is not None and v == v:
            result.append(float(v))
        else:
            result.append(fill)
    return pl.Series("_dynamic_ref", result)


def _dynamic_min(low: pl.Series, offsets: pl.Series) -> pl.Series:
    """Dynamic-window rolling min: ``result[i] = min(low[i-offset[i] .. i])``.

    Equivalent to TDX ``LLV(L, T)`` where T varies per bar. NULL values in
    the window are ignored; an all-NULL window yields NaN so downstream
    comparisons degrade to False instead of raising.
    """
    result: list[float] = []
    n = len(low)
    for i in range(n):
        off = int(offsets[i])
        start = max(0, i - off)
        window = low[start : i + 1]
        valid = [v for v in window.to_list() if v is not None and v == v]
        result.append(min(valid) if valid else float("nan"))
    return pl.Series("_dynamic_min", result)


def _dynamic_count(cond: pl.Series, offsets: pl.Series) -> pl.Series:
    """Dynamic-window count: ``result[i] = sum(cond[i-offset[i] .. i])``.

    Equivalent to TDX ``COUNT(cond, T)`` where T varies per bar.
    """
    result: list[int] = []
    n = len(cond)
    for i in range(n):
        off = int(offsets[i])
        start = max(0, i - off)
        window = cond[start : i + 1]
        result.append(int(window.sum()))
    return pl.Series("_dynamic_count", result)


# ── Strategy configuration ────────────────────────────────────────────────


@dataclass
class BreakoutPullbackConfig:
    """All tunable parameters for the breakout-pullback strategy."""

    # Lookback window for big-yang detection
    N: int = 10
    # Position management
    max_positions: int = 10
    # Exit: drawdown stop-loss
    stop_loss_pct: float = 0.08
    # Exit: MA stop period
    ma_stop_period: int = 20
    # Exit: trend stop requires minimum holding days
    trend_hold_days: int = 3
    # Exit: take-profit multiplier (relative to MA20)
    take_profit_mult: float = 1.15
    # Entry: MA10 touch bounds
    touch_ma10_upper: float = 1.015
    touch_ma10_lower: float = 0.96
    touch_close_floor: float = 0.98
    # Entry: volume shrinkage threshold
    shrink_ratio: float = 0.85
    # Entry: big-yang thresholds
    big_yang_gain: float = 0.06
    big_yang_body: float = 0.035
    big_yang_vol_mult: float = 2.0
    # Entry: big-yin thresholds
    big_yin_drop: float = 0.03
    big_yin_vol_mult: float = 1.5
    # Entry: pullback quality
    pullback_depth_floor: float = 0.97
    vol_vs_breakout: float = 0.6
    rise_upper: float = 0.12
    rise_lower: float = -0.06
    # Entry: price / listing filters
    price_min: float = 3.0
    price_max: float = 150.0
    min_list_days: int = 120


DEFAULT_CONFIG = BreakoutPullbackConfig()


# ── Main strategy class ──────────────────────────────────────────────────


class BreakoutPullbackStrategy(Strategy):
    """Breakout-pullback stock selection strategy.

    Parameters
    ----------
    strategy_id : str
        Unique identifier for this strategy instance.
    config : BreakoutPullbackConfig
        Tunable parameters.  Uses ``DEFAULT_CONFIG`` when omitted.
    """

    def __init__(
        self,
        strategy_id: str,
        config: BreakoutPullbackConfig | None = None,
    ) -> None:
        self._strategy_id = strategy_id
        self._cfg = config or DEFAULT_CONFIG
        # generate_signals skips assets whose in-window history is shorter
        # than min_list_days + 60 rows — WF fold warmup must cover this
        # lookback or every fold comes back empty.
        self.required_history_days = self._cfg.min_list_days + 60
        self._gate = self._cfg.min_list_days + 60
        # S1-T7 dropped-rows log aggregation: one INFO per strategy
        # instance (= one backtest run / one WF job), per-call detail at
        # DEBUG. Production logs used to repeat the full-rescan warning on
        # every rebalance day with growing counters.
        self._null_drop_rows = 0
        self._null_drop_assets: set[str] = set()
        self._null_drop_logged = False

    @property
    def strategy_id(self) -> str:
        return self._strategy_id

    # ── Signal generation ─────────────────────────────────────────────

    def generate_signals(self, ctx: StrategyContext) -> SignalFrame:
        """Generate buy/sell signals for the given context.

        Vectorized cross-sectional rewrite (S1-T7); see module docstring
        for the equivalence argument. Signal values (asset set, direction,
        strength floats) are bit-identical to the historical per-asset
        loop; row ORDER is now deterministic (the historical order came
        from Polars' unordered ``unique()`` and varied run to run, which
        made tie-broken top-N selection and the downstream fill sequence
        non-reproducible — see the determinism note at the sort below).
        """
        empty = _empty_signal_frame()

        if ctx.prices is None or ctx.prices.is_empty():
            return empty

        # Get tradable assets on as_of_date (same candidate derivation as
        # the historical loop version; iteration order only affects
        # assembly order, which the deterministic final sort normalizes).
        asset_ids = (
            ctx.prices
            .filter(pl.col("trade_date") == ctx.as_of_date)
            ["asset_id"]
            .unique()
            .to_list()
        )

        # Extract suspended / limit-up / limit-down sets
        suspended: set[str] = set()
        limit_up: set[str] = set()
        limit_down: set[str] = set()
        if ctx.tradability is not None and not ctx.tradability.is_empty():
            flags = ctx.tradability.filter(pl.col("trade_date") == ctx.as_of_date)
            if "is_suspended" in flags.columns:
                suspended = set(flags.filter(pl.col("is_suspended"))["asset_id"].to_list())
            if "is_limit_up" in flags.columns:
                limit_up = set(flags.filter(pl.col("is_limit_up"))["asset_id"].to_list())
            if "is_limit_down" in flags.columns:
                limit_down = set(flags.filter(pl.col("is_limit_down"))["asset_id"].to_list())

        asset_ids = [a for a in asset_ids if a not in suspended]
        if not asset_ids:
            return empty

        missing = [c for c in _OHLCV_COLS if c not in ctx.prices.columns]
        if missing:
            # Historical loop failed per asset (KeyError swallowed into a
            # warning) and returned no signals; fail the same way but with
            # a single visible line (G5).
            logger.warning(
                "Strategy '%s': OHLCV columns %s missing from price frame — "
                "no signals generated", self._strategy_id, missing,
            )
            return empty

        cfg = self._cfg

        # ── 1. Candidate rows: candidate assets, history <= as_of, f64 ──
        frame = (
            ctx.prices
            .filter(
                (pl.col("trade_date") <= ctx.as_of_date)
                & pl.col("asset_id").is_in(asset_ids)
            )
            .select(
                "asset_id", "trade_date",
                *[pl.col(c).cast(pl.Float64) for c in _OHLCV_COLS],
            )
        )

        # ── 2. NULL/NaN OHLCV drop — vectorized _drop_null_ohlcv_rows ──
        bad = pl.any_horizontal(
            pl.col(c).is_null() | pl.col(c).is_nan().fill_null(False)
            for c in _OHLCV_COLS
        )
        n_bad = frame.select(bad.sum().alias("n"))["n"][0]
        if n_bad:
            affected = frame.filter(bad)["asset_id"].unique().to_list()
            self._record_null_drops(int(n_bad), affected)
            frame = frame.filter(~bad)

        # ── 3. Per-asset row index + true (post-drop) size, listing gate ──
        # NB: no tail truncation here. Polars rolling accumulators are not
        # start-invariant (the same window yields 1-ULP-different results
        # depending on where the series starts), so truncating history
        # would break the bit-level equivalence gate — see
        # test_breakout_perf_equivalence.py.
        frame = frame.sort(["asset_id", "trade_date"]).with_columns(
            pl.int_range(pl.len()).over("asset_id").alias("_i"),
            pl.len().over("asset_id").alias("_n"),
        ).filter(pl.col("_n") >= self._gate)
        if frame.is_empty():
            return empty

        # ── 4. Rolling indicators (group-wise, bit-identical kernels) ──
        frame = frame.with_columns(
            pl.col("close").rolling_mean(5).over("asset_id").alias("ma5"),
            pl.col("close").rolling_mean(10).over("asset_id").alias("ma10"),
            pl.col("close").rolling_mean(20).over("asset_id").alias("ma20"),
            pl.col("close").rolling_mean(30).over("asset_id").alias("ma30"),
            pl.col("close").rolling_mean(60).over("asset_id").alias("ma60"),
            pl.col("volume").rolling_mean(5).over("asset_id").alias("v5"),
        )
        frame = frame.with_columns(
            pl.col("close").shift(1).over("asset_id").alias("prev_close"),
            pl.col("v5").shift(1).over("asset_id").alias("prev_v5"),
            pl.col("ma20").shift(5).over("asset_id").alias("ma20_5ago"),
            pl.col("ma30").shift(3).over("asset_id").alias("ma30_3ago"),
            pl.col("volume").shift(1).over("asset_id").alias("prev_volume"),
        )

        # ── 5. Big yang (启动大阳) / big yin (放量大阴线) ──
        frame = frame.with_columns(
            (
                ((pl.col("close") / pl.col("prev_close") - 1) >= cfg.big_yang_gain)
                & (pl.col("close") > pl.col("open"))
                & ((pl.col("close") - pl.col("open")) / pl.col("prev_close") >= cfg.big_yang_body)
                & (pl.col("volume") > cfg.big_yang_vol_mult * pl.col("prev_v5"))
                & (pl.col("close") > pl.col("ma5"))
                & (pl.col("close") > pl.col("ma10"))
                & (pl.col("close") > pl.col("ma20"))
                & (pl.col("close") > pl.col("ma30"))
                & (pl.col("close") > pl.col("ma60"))
                & (pl.col("ma20") >= pl.col("ma20_5ago"))
            ).fill_null(False).alias("_big_yang"),
            (
                (pl.col("close") < pl.col("open"))
                & ((pl.col("open") - pl.col("close")) / pl.col("prev_close") >= cfg.big_yin_drop)
                & (pl.col("volume") > cfg.big_yin_vol_mult * pl.col("v5"))
            ).fill_null(False).alias("_big_yin"),
        )

        # ── 6. BARSLAST(big_yang) + run segmentation ──
        # run = cum_sum(big_yang) segments each asset at every big yang;
        # first()/cum_min()/cum_sum() over (asset_id, run) then reproduce
        # _dynamic_ref/_dynamic_min/_dynamic_count exactly (run 0 = "no
        # big yang yet" -> T=9999 -> reference fill 0.0).
        frame = frame.with_columns(
            pl.when(pl.col("_big_yang")).then(pl.col("_i")).otherwise(None)
            .forward_fill().over("asset_id").alias("_by_idx"),
            pl.col("_big_yang").cast(pl.UInt32).cum_sum().over("asset_id").alias("_run"),
        )
        frame = frame.with_columns(
            (pl.col("_i") - pl.col("_by_idx")).fill_null(9999).alias("T"),
        )
        frame = frame.with_columns(
            pl.when(pl.col("_run") > 0)
            .then(pl.col("close").first().over(["asset_id", "_run"]))
            .otherwise(0.0).alias("by_close"),
            pl.when(pl.col("_run") > 0)
            .then(pl.col("open").first().over(["asset_id", "_run"]))
            .otherwise(0.0).alias("by_open"),
            pl.when(pl.col("_run") > 0)
            .then(pl.col("volume").first().over(["asset_id", "_run"]))
            .otherwise(0.0).alias("by_vol"),
            pl.col("low").cum_min().over(["asset_id", "_run"]).alias("dynamic_llv"),
            pl.col("_big_yin").cast(pl.UInt32).cum_sum()
            .over(["asset_id", "_run"]).alias("big_yin_count"),
        )

        # ── 7. Entry conditions (per bar; only the last bar is read) ──
        frame = frame.with_columns(
            (
                # ① TOUCHMA10: low touches MA10
                (pl.col("low") <= pl.col("ma10") * cfg.touch_ma10_upper)
                & (pl.col("low") >= pl.col("ma10") * cfg.touch_ma10_lower)
                & (pl.col("close") >= pl.col("ma10") * cfg.touch_close_floor)
                # ② SHRINKTODAY: volume < V5 * shrink_ratio
                & (pl.col("volume") < pl.col("v5") * cfg.shrink_ratio)
                # ③ STABLE: close ≈ open OR long lower shadow
                & (
                    (pl.col("close") >= pl.col("open") * 0.99)
                    | ((pl.col("close") - pl.col("low"))
                       / (pl.col("high") - pl.col("low") + 0.001) > 0.5)
                )
                # ④ NOTDUMP: no high-volume bearish dump
                & ~(
                    (pl.col("close") < pl.col("open"))
                    & (pl.col("volume") > pl.col("prev_volume") * 1.5)
                    & ((pl.col("open") - pl.col("close")) / pl.col("open") > 0.025)
                )
                # ⑤ HASBIGYANG: big yang within [2, N] days ago
                & (pl.col("T") >= 2) & (pl.col("T") <= cfg.N)
                # ⑥ NOTBROKEN: pullback low doesn't break breakout midpoint
                & (pl.col("dynamic_llv")
                   >= ((pl.col("by_close") + pl.col("by_open")) / 2)
                   * cfg.pullback_depth_floor)
                # ⑦ VOLOK: today's volume < breakout day volume * threshold
                & (pl.col("volume") < pl.col("by_vol") * cfg.vol_vs_breakout)
                # ⑧ RISEOK: cumulative rise since breakout is reasonable
                & (((pl.col("close") - pl.col("by_close")) / pl.col("by_close")
                    <= cfg.rise_upper)
                   & ((pl.col("close") - pl.col("by_close")) / pl.col("by_close")
                      >= cfg.rise_lower))
                # ⑨ TRENDOK: MA10 > MA20 > MA30, MA30 rising
                & (pl.col("ma10") > pl.col("ma20"))
                & (pl.col("ma20") > pl.col("ma30"))
                & (pl.col("ma30") >= pl.col("ma30_3ago"))
                # ⑩ NOBIGYIN: no big yin during pullback period
                & (pl.col("big_yin_count") == 0)
                # ⑪ PRICEOK: price within bounds
                & (pl.col("close") > cfg.price_min)
                & (pl.col("close") < cfg.price_max)
                # ⑫ LISTOK: enough listing history (absolute row count,
                # from the post-drop group size _n)
                & ((pl.col("_n") - 1) > cfg.min_list_days)
            ).fill_null(False).alias("_entry"),
        )

        # ── 8. Last-bar rows: strength + exit ──
        # Strength = inverse of shrinkage (lower volume/V5 = stronger).
        # Exit: MA stop (close < MA20, null MA20 degrades to close) or
        # take-profit (close > MA20 * mult). trend_stop is computed in the
        # historical code but NOT part of exit_sig — kept out here too
        # (dead-value parity, do not "fix").
        last = frame.filter(pl.col("_i") == pl.col("_n") - 1).with_columns(
            pl.when(pl.col("_entry") & (pl.col("v5") > 0))
            .then((1.0 - pl.col("volume") / pl.col("v5")).clip(0.0))
            .otherwise(1.0).alias("_strength"),
            pl.col("ma20").fill_null(pl.col("close")).alias("_ma20_eff"),
        )
        last = last.with_columns(
            (
                (pl.col("close") < pl.col("_ma20_eff"))
                | (pl.col("close") > pl.col("_ma20_eff") * cfg.take_profit_mult)
            ).fill_null(False).alias("_exit"),
        )

        results = {
            r["asset_id"]: (r["_entry"], r["_exit"], r["_strength"])
            for r in last.iter_rows(named=True)
        }

        # ── 9. Assemble in asset_ids order (buy priority over sell) ──
        buy_frames: list[SignalFrame] = []
        sell_frames: list[SignalFrame] = []
        for asset_id in asset_ids:
            res = results.get(asset_id)
            if res is None:
                continue  # gated out (insufficient history)
            entry_sig, exit_sig, strength = res
            if entry_sig and asset_id not in limit_up:
                buy_frames.append(_signal_row(asset_id, ctx.as_of_date, "long", strength))
            elif exit_sig and asset_id not in limit_down:
                sell_frames.append(_signal_row(asset_id, ctx.as_of_date, "sell", 1.0))

        # Combine: buy takes priority over sell for same asset
        buy_df = _concat(buy_frames)
        sell_df = _concat(sell_frames)

        if buy_df.is_empty() and sell_df.is_empty():
            return empty

        if not buy_df.is_empty() and not sell_df.is_empty():
            buy_assets = set(buy_df["asset_id"].to_list())
            sell_df = sell_df.filter(~pl.col("asset_id").is_in(list(buy_assets)))

        # Rank buy signals by shrinkage score (lower = better)
        if not buy_df.is_empty() and buy_df.height > self._cfg.max_positions:
            buy_df = buy_df.sort("strength", descending=True).head(self._cfg.max_positions)

        # S1-T7 determinism: the historical implementation assembled rows
        # in ``unique()`` hash order, so two runs with identical inputs
        # could emit different row orders — and equal-strength ties at the
        # max_positions cut could select different assets. Signal VALUES
        # are unchanged; row order is now a defined property (buys by
        # strength, ties by asset_id; sells by asset_id) so that the
        # engine's fill sequence — and therefore NAV — is reproducible.
        if not buy_df.is_empty():
            buy_df = buy_df.sort(["strength", "asset_id"], descending=[True, False])
        if not sell_df.is_empty():
            sell_df = sell_df.sort("asset_id")

        parts = [f for f in [buy_df, sell_df] if not f.is_empty()]
        return pl.concat(parts) if parts else empty

    # ── S1-T7: dropped-rows log aggregation (<=1 INFO per run) ────────

    def _record_null_drops(self, rows: int, affected_assets: list[str]) -> None:
        """Aggregate S1-T6 NULL/NaN drop stats; first event logs one INFO,
        subsequent events only DEBUG (per-call detail)."""
        self._null_drop_rows += rows
        self._null_drop_assets.update(affected_assets)
        first = not self._null_drop_logged
        self._null_drop_logged = True
        if first:
            logger.info(
                "Strategy '%s': dropped NULL/NaN OHLCV rows (suspended/vendor-gap "
                "days); affected assets evaluated on remaining valid rows — "
                "further drops aggregate silently (DEBUG), run totals available "
                "via null_drop_stats", self._strategy_id,
            )
        logger.debug(
            "Strategy '%s': dropped %d NULL/NaN OHLCV rows across %d assets this "
            "call (run totals: %d rows, %d assets)",
            self._strategy_id, rows, len(affected_assets),
            self._null_drop_rows, len(self._null_drop_assets),
        )

    @property
    def null_drop_stats(self) -> dict:
        """Run-to-date NULL/NaN drop aggregate (rows/assets) for callers
        that want the final totals without scraping logs."""
        return {
            "rows": self._null_drop_rows,
            "assets": len(self._null_drop_assets),
            "logged_info": self._null_drop_logged,
        }


# ── Helpers ───────────────────────────────────────────────────────────────

_OHLCV_COLS = ("open", "high", "low", "close", "volume")


def _drop_null_ohlcv_rows(hist: pl.DataFrame) -> pl.DataFrame:
    """Drop rows whose OHLCV columns contain NULL or NaN.

    S1-T6: the run-level price preparation reindexes each asset onto the
    full union of trade dates (to recover suspended-day gaps) but only
    forward-fills ``close`` — the synthetic gap rows keep NULL
    open/high/low/volume, and silver-layer ``strict=False`` casts can also
    produce NULLs. Those rows used to crash the per-asset ``float()`` calls;
    drop them instead so the asset survives on its valid rows.

    S1-T7: ``generate_signals`` now applies the equivalent predicate as a
    vectorized mask; this scalar helper stays as the tested reference.
    """
    subset = [c for c in _OHLCV_COLS if c in hist.columns]
    if not subset:
        return hist
    # NaN check via Float64 cast: silver data can arrive with Decimal dtypes
    # where `is_nan` is unsupported; the cast is only for detection, the
    # kept rows are the original values.
    return hist.drop_nulls(subset=subset).filter(
        ~pl.any_horizontal(
            pl.col(c).cast(pl.Float64, strict=False).is_nan() for c in subset
        )
    )


def _empty_signal_frame() -> SignalFrame:
    return pl.DataFrame(
        schema={
            "asset_id": pl.Utf8,
            "signal_date": pl.Date,
            "direction": pl.Utf8,
            "strength": pl.Float64,
            "confidence": pl.Float64,
        }
    )


def _signal_row(
    asset_id: str,
    signal_date: date,
    direction: str,
    strength: float = 1.0,
    confidence: float = 1.0,
) -> SignalFrame:
    return pl.DataFrame({
        "asset_id": [asset_id],
        "signal_date": [signal_date],
        "direction": [direction],
        "strength": [strength],
        "confidence": [confidence],
    })


def _concat(frames: list[SignalFrame]) -> SignalFrame:
    non_empty = [f for f in frames if not f.is_empty()]
    if not non_empty:
        return _empty_signal_frame()
    return pl.concat(non_empty)
