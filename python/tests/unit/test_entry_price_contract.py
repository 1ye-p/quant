"""R0-G3 GAP5 gate — S35 entry_price basis contract.

S35 (docs/research/2026-12-02-r0-semantic-inventory.md §E): the entry
price tracked for every committed position is the asset's close on the
SIGNAL day T (the day the position entered ``committed_weights``), NOT
the T+1 execution-day close the fill actually traded at. Stop-loss P&L
is therefore measured against a basis that is one bar older than the
real fill — a frozen quirk the R1 Rust engine must reproduce.

Two complementary locks:

1. timing — with entry = signal-day close, a stop configured between the
   two bases fires one day LATER than it would under an execution-day
   basis. The exit date proves which basis is live.
2. bookkeeping — ``forced_exits[i]["entry_price"]`` equals the signal-day
   close exactly and differs from the buy fill price.

Plus the interaction quirk: a stop that breaches on the very execution
day preempts the buy entirely (the same-day zero-target row overrides
the T+1 target row in the fill simulator's dict → the asset never
trades). Locked as-is; do not "fix" without a fresh R0 ruling.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.riskguard.policies.forced_exit import ForcedExit, ForcedExitPolicy

INITIAL_CASH = Decimal("1_000_000")
X = "SSE:600100"


def _weekdays(start: date, n: int) -> list[date]:
    from datetime import timedelta

    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


class _BuyAndHold(Strategy):
    @property
    def strategy_id(self) -> str:
        return "s35_buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [X],
            "signal_date": [ctx.as_of_date],
            "direction": ["long"],
            "strength": [1.0],
            "confidence": [1.0],
        })


class _PctStop(ForcedExitPolicy):
    """Minimal ForcedExitPolicy (not a RiskPolicy — pre-trade gate no-op)."""

    def __init__(self, stop_pct: float) -> None:
        self._stop_pct = stop_pct

    def check_exits(self, positions, current_prices, entry_prices, state=None):
        exits = []
        for aid in positions:
            ep = entry_prices.get(aid)
            cp = current_prices.get(aid)
            if not ep or cp is None:
                continue
            pnl = (cp - ep) / ep
            if pnl <= self._stop_pct:
                exits.append(ForcedExit(
                    asset_id=aid,
                    reason=f"pct_stop: P&L {pnl:.2%} <= {self._stop_pct:.2%}",
                    urgency="high",
                ))
        return exits


def _prices(closes: list[float]) -> pl.DataFrame:
    days = _weekdays(date(2025, 1, 6), len(closes))
    rows = []
    for d, p in zip(days, closes):
        rows.append({
            "asset_id": X, "trade_date": d,
            "open": round(p * 0.999, 2), "high": round(p * 1.005, 2),
            "low": round(p * 0.995, 2), "close": float(p),
            "volume": 1e8, "amount": 1e8 * p, "is_suspended": False,
        })
    return pl.DataFrame(rows)


def _run(closes: list[float], stop_pct: float):
    prices = _prices(closes)
    days = sorted(prices["trade_date"].unique().to_list())
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_BuyAndHold(),
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        risk_policies=[_PctStop(stop_pct)],
    ))


def _lot_weight(weight: float, price: float, cash: float = 1_000_000.0) -> float:
    """Lot-quantized weight — mirrors _apply_risk_checks' adjusted weight."""
    qty = int(cash * weight / price)
    qty = (qty // 100) * 100
    return qty * price / cash


class TestS35EntryPriceBasis:
    def test_entry_basis_is_signal_day_close_not_execution_close(self) -> None:
        """d0 close 100 (signal day, entry basis) → d1 close 99 (execution
        day, buy fill price) → d2 close 94.5.

        d1 P&L vs the signal-day basis: -1% (no trigger). d2 P&L vs the
        signal-day basis: -5.5% → the -5% stop FIRES on d2. d2 P&L vs the
        execution-day basis: (94.5-99)/99 = -4.55% → would NOT fire (and
        never does later: price stays 94.5). The exit date plus the
        logged entry_price therefore pin the basis to the d0 close.
        """
        result = _run([100.0, 99.0, 94.5, 94.5], stop_pct=-0.05)
        days = _weekdays(date(2025, 1, 6), 4)

        assert len(result.forced_exits) == 1
        exit_event = result.forced_exits[0]
        assert exit_event["date"] == days[2]
        assert exit_event["entry_price"] == 100.0
        assert exit_event["exit_price"] == 94.5

        buy = result.fills.filter(
            (pl.col("asset_id") == X) & (pl.col("side") == "buy")
        ).sort("trade_date")
        # S03: the buy fills at the execution-day close (99), which is
        # NOT the stop's basis (100) — one full bar apart.
        assert buy["trade_date"].to_list()[0] == days[1]
        assert buy["price"].to_list()[0] == 99.0
        assert exit_event["entry_price"] != buy["price"][0]

        # The forced-exit sell executes same-day (S37) at the d2 close.
        sell = result.fills.filter(
            (pl.col("asset_id") == X) & (pl.col("side") == "sell")
        )
        assert sell["trade_date"].to_list() == [days[2]]
        assert sell["price"].to_list() == [94.5]

    def test_no_exit_when_neither_basis_breaches(self) -> None:
        """Control: -4% vs the 100 basis, -3% vs the 99 fill — zero exit
        events, zero sells (the signal-day basis is the wider trigger set
        and even it does not breach)."""
        result = _run([100.0, 99.0, 96.0, 96.0, 96.0], stop_pct=-0.05)
        assert result.forced_exits == []
        assert result.fills.filter(
            (pl.col("asset_id") == X) & (pl.col("side") == "sell")
        ).is_empty()


class TestS35SameDayBreachPreemptsBuy:
    def test_crash_on_execution_day_preempts_that_days_buy(self) -> None:
        """d0 close 100 (entry basis) → d1 close 92: the stop breaches on
        the execution day itself. The forced exit injects a same-day (d1)
        zero-target row which — appended after d0's rebalance row for d1 —
        wins the fill simulator's per-day dict, so the d1 buy never
        happens. The preemption lasts exactly one day: d1's own signal
        (generated before the exit fired) queues a fresh full target for
        d2, which fills there. Locked as-is — quirk of S35+S37+S01
        interaction; do not "fix" without a fresh R0 ruling.
        """
        result = _run([100.0, 92.0, 92.0], stop_pct=-0.05)
        days = _weekdays(date(2025, 1, 6), 3)

        assert len(result.forced_exits) == 1
        assert result.forced_exits[0]["date"] == days[1]
        assert result.forced_exits[0]["entry_price"] == 100.0
        assert result.forced_exits[0]["exit_price"] == 92.0

        x_fills = result.fills.filter(pl.col("asset_id") == X)
        assert x_fills["trade_date"].to_list() == [days[2]], (
            "no fill on d1 (zero row overrides); single re-entry buy on d2"
        )
        assert x_fills["side"].to_list() == ["buy"]
        assert x_fills["price"].to_list() == [92.0]

        # Weights rows: d1 = {target 1.0, same-day exit 0.0}; d2 = {pending
        # retry 0.0, d1's re-queue at the lot-quantized full weight}.
        rows = result.positions.filter(pl.col("asset_id") == X)
        got = list(zip(rows["trade_date"].to_list(), rows["target_weight"].to_list()))
        reentry_weight = _lot_weight(1.0, 92.0)
        assert got == [
            (days[1], 1.0),
            (days[1], 0.0),
            (days[2], 0.0),
            (days[2], reentry_weight),
        ]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
