"""Shared helpers for the R0 gate test files (B1 test-debt dedup).

Nine gate files (forced-exit / entry-price / delisting / order-competition /
policy-chain / risk-snapshot / regime / signal-edge / benchmark-alignment)
each inlined the same ``_weekdays`` / ``_ScriptedSignals`` / ``_PctStop`` /
``_lot_weight`` helpers. They now live here, extracted verbatim; file-specific
frame builders and engine runners stay in their owning test modules.

Import as::

    from tests.unit._r0_gates_helpers import weekdays as _weekdays
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.riskguard.policies.forced_exit import ForcedExit, ForcedExitPolicy


def weekdays(start: date, n: int) -> list[date]:
    """First *n* weekdays from *start* (Monday starts are used by callers)."""
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def signal_frame(asset_ids: list[str], as_of: date) -> pl.DataFrame:
    """Schema'd long signals frame (empty-list input yields a typed empty frame)."""
    n = len(asset_ids)
    return pl.DataFrame({
        "asset_id": asset_ids,
        "signal_date": [as_of] * n,
        "direction": ["long"] * n,
        "strength": [1.0] * n,
        "confidence": [1.0] * n,
    })


class ScriptedSignals(Strategy):
    """Signals per rebalance date from a fixed plan; unlisted dates fall
    back to *default_assets* (empty list = deliberate empty-signal day)."""

    def __init__(
        self,
        plan: dict[date, list[str]],
        default_assets: list[str],
        strategy_id: str = "scripted_signals",
    ) -> None:
        self._plan = plan
        self._default = list(default_assets)
        self._strategy_id = strategy_id

    @property
    def strategy_id(self) -> str:
        return self._strategy_id

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        assets = self._plan.get(ctx.as_of_date, self._default)
        return signal_frame(assets, ctx.as_of_date)


class PctStop(ForcedExitPolicy):
    """Scripted stop: full-exit every position whose P&L vs entry breaches
    *stop_pct*. Not a RiskPolicy → the engine's pre-trade gate is a no-op
    and target weights pass through unmodified (engine.py guards with
    isinstance(policy, RiskPolicy))."""

    def __init__(self, stop_pct: float = -0.05) -> None:
        self._stop_pct = stop_pct

    def check_exits(
        self,
        positions: dict,
        current_prices: dict[str, float],
        entry_prices: dict[str, float],
        state: dict | None = None,
    ) -> list[ForcedExit]:
        exits: list[ForcedExit] = []
        for aid in positions:
            ep = entry_prices.get(aid)
            cp = current_prices.get(aid)
            if not ep or ep <= 0 or cp is None:
                continue
            pnl = (cp - ep) / ep
            if pnl <= self._stop_pct:
                exits.append(ForcedExit(
                    asset_id=aid,
                    reason=f"pct_stop: P&L {pnl:.2%} <= {self._stop_pct:.2%}",
                    urgency="high",
                    exit_fraction=1.0,
                ))
        return exits


def lot_weight(weight: float, price: float, cash: float = 1_000_000.0) -> float:
    """Lot-quantized weight — mirrors _apply_risk_checks' adjusted weight
    (the pre-trade gate runs whenever risk_policies is non-empty)."""
    qty = int(cash * weight / price)
    qty = (qty // 100) * 100
    return qty * price / cash
