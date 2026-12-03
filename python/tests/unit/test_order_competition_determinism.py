"""R0-G3 GAP8 gate — S27 signal-row order → buy competition determinism.

S27 (docs/research/2026-12-02-r0-semantic-inventory.md §D): with the
default equal-weight sizing, ``active_assets`` preserves the signal
frame's row order → ``weights_dict`` insertion order → the fill
simulator's buy iteration order. Under the per-buy cash cap
(``buy_value = min(target - current, cash * 0.98)``) the LAST buyer is
the cash-starved one, so the signal row order decides which asset gets
clipped — a deterministic mapping, not just "some asset loses".

Locked here:
1. same input, run twice → fills and NAV series bit-identical;
2. the last-row asset is the starved one (lot count strictly below the
   others) in BOTH orderings — permuting the signal rows permutes the
   victim, which pins the order→fill mapping the Rust engine must
   reproduce.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext

INITIAL_CASH = Decimal("100_000")
ASSETS = ["SSE:700100", "SSE:700200", "SSE:700300"]


def _weekdays(start: date, n: int) -> list[date]:
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


class _OrderedBuyAndHold(Strategy):
    """Always signals the same assets in the construction order."""

    def __init__(self, asset_ids: list[str]) -> None:
        self._asset_ids = asset_ids

    @property
    def strategy_id(self) -> str:
        return "s27_ordered_buy_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        n = len(self._asset_ids)
        return pl.DataFrame({
            "asset_id": list(self._asset_ids),
            "signal_date": [ctx.as_of_date] * n,
            "direction": ["long"] * n,
            "strength": [1.0] * n,
            "confidence": [1.0] * n,
        })


def _prices() -> pl.DataFrame:
    """Two trade days, three assets, all flat at 3.0 — fine lot
    granularity so the cash-cap clip lands on a clean lot boundary;
    volume 1e8 keeps participation/slippage out of the picture."""
    days = _weekdays(date(2025, 1, 6), 2)
    rows = []
    for d in days:
        for aid in ASSETS:
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": 3.0, "high": 3.015, "low": 2.985, "close": 3.0,
                "volume": 1e8, "amount": 3e8, "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _run(order: list[str]):
    prices = _prices()
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_OrderedBuyAndHold(order),
        prices=prices,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
    ))


def _buy_qtys(result) -> dict[str, int]:
    buys = result.fills.filter(pl.col("side") == "buy")
    return dict(zip(buys["asset_id"].to_list(), buys["qty"].to_list()))


class TestS27OrderCompetitionDeterminism:
    def test_same_input_reruns_are_bit_identical(self) -> None:
        first = _run(ASSETS)
        second = _run(ASSETS)
        assert first.fills.equals(second.fills)
        assert first.portfolio_returns.equals(second.portfolio_returns)
        assert first.positions.equals(second.positions)

    def test_last_signal_row_is_the_cash_starved_buyer(self) -> None:
        """Weights are 1/3 each on 100k cash; the first two buys consume
        ~2/3 of the book and the third faces cash*0.98 < target → fewer
        lots. The mapping order→victim must be exactly this."""
        result = _run(ASSETS)
        qtys = _buy_qtys(result)
        assert set(qtys) == set(ASSETS)
        full, starved = 11_100, 10_900
        assert qtys["SSE:700100"] == full
        assert qtys["SSE:700200"] == full
        assert qtys["SSE:700300"] == starved, (
            "the LAST signal row competes last and is clipped by the "
            "0.98 cash cap"
        )

    def test_permuted_order_permutes_the_victim(self) -> None:
        """Same assets, reversed rows → the (new) last row is starved.
        Different result from the original ordering — the order→fills
        mapping is deterministic AND order-sensitive (S27)."""
        result = _run(list(reversed(ASSETS)))
        qtys = _buy_qtys(result)
        full, starved = 11_100, 10_900
        assert qtys["SSE:700300"] == full
        assert qtys["SSE:700200"] == full
        assert qtys["SSE:700100"] == starved

    def test_starved_buy_pays_no_more_per_share_than_full_buy(self) -> None:
        """The starved buy is smaller, not more expensive: same close,
        same cost model — sanity that the clip is quantity-side only."""
        result = _run(ASSETS)
        buys = result.fills.filter(pl.col("side") == "buy")
        assert set(buys["price"].to_list()) == {3.0}
        per_share_costs = (
            (buys["total_cost"] / buys["qty"]).to_list()
        )
        assert max(per_share_costs) - min(per_share_costs) < 1e-4


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
