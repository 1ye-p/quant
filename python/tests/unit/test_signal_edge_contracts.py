"""R0-G3 GAP13 gate — S04 last-day drop / S63 empty-signal retention.

Two engine-edge contracts from docs/research/2026-12-02-r0-semantic-
inventory.md (promoted from implicit to explicit assertions):

- S04: signals generated on the window's LAST trade date can never
  execute (the ``i + 1 < len(trade_dates)`` guard) — they are dropped
  silently. Corollary: a strategy that only signals on the final day
  produces zero weights rows → StrategyProducedNoSignalsError (S60
  interplay).
- S63: a rebalance day with EMPTY signals retains the committed book —
  no liquidation rows are injected, the position keeps riding the price
  path; only pending (forced-exit/regime) sell rows would flow on such
  days (their lifecycle is gated in test_forced_exit_state_gates.py and
  test_regime_state_gates.py).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import (
    BacktestSpec,
    StrategyProducedNoSignalsError,
    VectorBacktestEngine,
)
from cquant.backtest_vector.strategy import Strategy, StrategyContext

X = "SSE:600100"
INITIAL_CASH = Decimal("1_000_000")


def _weekdays(start: date, n: int) -> list[date]:
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


class _ScriptedSignals(Strategy):
    """Signals only on the listed dates; all other days are EMPTY."""

    def __init__(self, signal_days: set[date], assets: list[str]) -> None:
        self._days = signal_days
        self._assets = assets

    @property
    def strategy_id(self) -> str:
        return "s04_s63_scripted"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        if ctx.as_of_date not in self._days:
            return pl.DataFrame(schema={
                "asset_id": pl.Utf8, "signal_date": pl.Date,
                "direction": pl.Utf8, "strength": pl.Float64,
                "confidence": pl.Float64,
            })
        n = len(self._assets)
        return pl.DataFrame({
            "asset_id": list(self._assets),
            "signal_date": [ctx.as_of_date] * n,
            "direction": ["long"] * n,
            "strength": [1.0] * n,
            "confidence": [1.0] * n,
        })


def _prices(closes: list[float]) -> pl.DataFrame:
    days = _weekdays(date(2025, 1, 6), len(closes))
    rows = []
    for d, p in zip(days, closes):
        rows.append({
            "asset_id": X, "trade_date": d,
            "open": p, "high": p * 1.005, "low": p * 0.995, "close": p,
            "volume": 1e8, "amount": p * 1e8, "is_suspended": False,
        })
    return pl.DataFrame(rows)


def _lot_weight(weight: float, price: float, cash: float = 1_000_000.0) -> float:
    """Lot-quantized weight — mirrors _apply_risk_checks' adjusted weight
    (the pre-trade gate runs whenever risk_policies is non-empty)."""
    qty = int(cash * weight / price)
    qty = (qty // 100) * 100
    return qty * price / cash


def _run(closes: list[float], signal_days: set[date]):
    prices = _prices(closes)
    days = sorted(prices["trade_date"].unique().to_list())
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_ScriptedSignals(signal_days, [X]),
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
    ))


class TestS04LastDaySignalsAreDropped:
    def test_weights_rows_only_from_pre_final_days(self) -> None:
        """3-day window, signals every day: exec rows exist for d1 (from
        d0) and d2 (from d1); d2's own signals are dropped — nothing can
        execute on d3 (outside the window)."""
        days = _weekdays(date(2025, 1, 6), 3)
        result = _run([100.0, 100.0, 100.0], set(days))
        rows = result.positions.filter(pl.col("asset_id") == X)
        assert rows["trade_date"].to_list() == [days[1], days[2]]
        assert rows["target_weight"].to_list() == [1.0, 1.0]

    def test_signals_only_on_final_day_raise_no_signals_error(self) -> None:
        """Corollary: last-day-only signals → zero weights rows → the
        S60/G5 explicit failure (never a zero-metrics 'completed' run)."""
        days = _weekdays(date(2025, 1, 6), 4)
        with pytest.raises(StrategyProducedNoSignalsError):
            _run([100.0] * 4, {days[3]})

    def test_pending_retry_stops_at_next_rebalance_clear(self) -> None:
        """Daily-frequency flavor of the S38 lifecycle: exit on d1 →
        same-day zero row + one retry at d2; d2's rebalance clears the
        pending (and its own signals are cooldown-filtered), so nothing
        is queued for d3. The i+1 guard additionally bounds every
        injection to the window — the frame never exceeds the last trade
        date."""
        from tests.unit.test_forced_exit_state_gates import _PctStop

        days = _weekdays(date(2025, 1, 6), 4)
        prices = _prices([100.0, 92.0, 92.0, 92.0])
        engine = VectorBacktestEngine()
        result = engine.run(BacktestSpec(
            strategy=_ScriptedSignals(set(days), [X]),
            prices=prices,
            start_date=days[0],
            end_date=days[-1],
            initial_cash=INITIAL_CASH,
            cost_model=CostModel.for_cn(),
            risk_policies=[_PctStop(stop_pct=-0.05)],
        ))
        rows = result.positions.filter(pl.col("asset_id") == X)
        got = list(zip(rows["trade_date"].to_list(), rows["target_weight"].to_list()))
        # d1: {rebalance target 1.0, same-day exit 0.0}; d2: {retry 0.0,
        # d1's pre-exit signal re-queue at the lot-quantized full weight};
        # d3: nothing — d2's rebalance cleared the pending and cooldown
        # filtered d2's signals.
        requeue = _lot_weight(1.0, 92.0)
        assert got == [
            (days[1], 1.0), (days[1], 0.0),
            (days[2], 0.0), (days[2], requeue),
        ]
        assert result.positions["trade_date"].max() <= days[3]


class TestS63EmptySignalRebalanceRetainsBook:
    def test_empty_signal_days_inject_no_liquidation(self) -> None:
        """Signal on d0 only; d1/d2/d3 are empty-signal rebalance days
        (1d frequency): the committed book is retained — exactly ONE
        weights row (d1, from d0) and zero sell fills."""
        days = _weekdays(date(2025, 1, 6), 4)
        result = _run([100.0, 100.0, 100.0, 100.0], {days[0]})
        rows = result.positions.filter(pl.col("asset_id") == X)
        assert rows.height == 1
        assert rows["trade_date"].to_list() == [days[1]]
        assert result.fills.filter(pl.col("side") == "sell").is_empty

    def test_retained_book_keeps_riding_the_price_path(self) -> None:
        """Signals on d0 and d2 (d1/d3 empty): the book bought at d1
        rides ALL the way to the d3 snapshot — cumulative +21% price move
        minus costs, not just the post-d2 leg, and not a liquidated flat
        cash line. NAV snapshots exist only on execution days (S07), so
        the ride is observed at the d3 snapshot: nav == cash + qty·121.0
        exactly (replayed buy arithmetic)."""
        days = _weekdays(date(2025, 1, 6), 4)
        result = _run([100.0, 100.0, 110.0, 121.0], {days[0], days[2]})
        snaps = result.portfolio_returns.sort("trade_date")
        assert snaps["trade_date"].to_list() == [days[1], days[3]]

        buy = result.fills.filter(
            (pl.col("asset_id") == X) & (pl.col("side") == "buy")
        )
        assert buy.height == 1, "d2's signal must NOT trigger a second buy"
        row = buy.to_dicts()[0]
        cash = float(INITIAL_CASH) - (row["notional"] + row["total_cost"])
        expected = cash + row["qty"] * 121.0
        assert snaps["nav"].to_list()[-1] == expected
        total_ret = snaps["portfolio_return"].to_list()[-1]
        assert total_ret == pytest.approx(expected / snaps["nav"][0] - 1.0,
                                          rel=1e-12)
        assert total_ret > 0.15, "the retained book rode 100 -> 121"

    def test_empty_signals_after_exit_leave_book_flat(self) -> None:
        """Empty signals + a previously exited position: nothing re-enters
        (no stale weights), NAV stays at cash after the exit sell."""
        from tests.unit.test_forced_exit_state_gates import _PctStop

        days = _weekdays(date(2025, 1, 6), 4)
        prices = _prices([100.0, 100.0, 92.0, 92.0])
        engine = VectorBacktestEngine()
        result = engine.run(BacktestSpec(
            strategy=_ScriptedSignals({days[0]}, [X]),
            prices=prices,
            start_date=days[0],
            end_date=days[-1],
            initial_cash=INITIAL_CASH,
            cost_model=CostModel.for_cn(),
            risk_policies=[_PctStop(stop_pct=-0.05)],
        ))
        # Buy at d1 @100; exit triggers d2 (basis 100 vs 92, S35) with a
        # same-day sell; d2/d3 empty signals → no re-entry rows at all.
        rows = result.positions.filter(pl.col("asset_id") == X)
        got = list(zip(rows["trade_date"].to_list(), rows["target_weight"].to_list()))
        assert got == [(days[1], 1.0), (days[2], 0.0), (days[3], 0.0)]
        assert result.fills.filter(pl.col("side") == "sell")["trade_date"].to_list() \
            == [days[2]]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
