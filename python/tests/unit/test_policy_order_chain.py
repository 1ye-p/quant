"""R0-G3 GAP9 gate — S33 risk-policy chain order semantics.

S33 (docs/research/2026-12-02-r0-semantic-inventory.md §E): pre-trade
policies are evaluated in ``spec.risk_policies`` order with three rules
the R1 Rust port must reproduce exactly:

- REJECT short-circuits the chain (later policies are never consulted);
- CLIPPED sets the running quantity; a LATER APPROVED does not restore
  it (no "un-clipping");
- a later CLIPPED overrides an earlier one (last clip wins).

Consequence: permuting the policy list changes the approved quantity —
locked here with a two-clip permutation pair. Assertions run through
the engine's real ``_apply_risk_checks`` path (pretrade_decisions plus
the lot-adjusted weights rows), not a stubbed reimplementation.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.enums import OrderSide, RiskDecisionType
from cquant.core.types import OrderIntent, RiskDecision, RiskSnapshot
from cquant.riskguard.models import RiskContext
from cquant.riskguard.policies.base import RiskPolicy

INITIAL_CASH = Decimal("1_000_000")
X = "SSE:600100"  # price 100.0 → requested qty = lot(0.5 * 1e6 / 100) = 5000
Y = "SSE:600200"  # price 50.0  → requested qty = lot(0.5 * 1e6 / 50) = 10000


def _weekdays(start: date, n: int) -> list[date]:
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
        return "s33_buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [X, Y],
            "signal_date": [ctx.as_of_date, ctx.as_of_date],
            "direction": ["long", "long"],
            "strength": [1.0, 1.0],
            "confidence": [1.0, 1.0],
        })


class _ScriptedPolicy(RiskPolicy):
    """Per-asset scripted decision: {"approve"} | {"clip", qty} |
    {"reject"}. Records every evaluate() call (asset ids, in order) so
    the short-circuit rule is observable."""

    def __init__(self, name: str, rules: dict[str, tuple]) -> None:
        self._name = name
        self._rules = rules
        self.eval_log: list[tuple[date, str]] = []

    @property
    def name(self) -> str:
        return self._name

    def evaluate(
        self, candidate: OrderIntent, snapshot: RiskSnapshot, ctx: RiskContext,
        price: float = 0.0,
    ) -> RiskDecision:
        self.eval_log.append((ctx.as_of_date, candidate.asset_id))
        action, qty = self._rules.get(candidate.asset_id, ("approve", 0))
        if action == "reject":
            return RiskDecision(
                decision=RiskDecisionType.REJECTED,
                original_qty=candidate.requested_qty,
                approved_qty=Decimal(0),
                reasons=[f"{self._name}:rejected"],
                policy_names=[self._name],
            )
        if action == "clip":
            return RiskDecision(
                decision=RiskDecisionType.CLIPPED,
                original_qty=candidate.requested_qty,
                approved_qty=Decimal(qty),
                reasons=[f"{self._name}:clip->{qty}"],
                policy_names=[self._name],
            )
        return RiskDecision(
            decision=RiskDecisionType.APPROVED,
            original_qty=candidate.requested_qty,
            approved_qty=candidate.requested_qty,
            reasons=[f"{self._name}:approved"],
            policy_names=[self._name],
        )


def _prices() -> pl.DataFrame:
    days = _weekdays(date(2025, 1, 6), 2)
    rows = []
    for d in days:
        for aid, p in ((X, 100.0), (Y, 50.0)):
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": p, "high": p * 1.005, "low": p * 0.995, "close": p,
                "volume": 1e8, "amount": p * 1e8, "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _run(policies: list[_ScriptedPolicy]):
    prices = _prices()
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_BuyAndHold(),
        prices=prices,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        risk_policies=policies,
    ))


def _decision_for(result, asset_id: str) -> dict:
    """The decision from the FIRST rebalance day (d0). With 1d frequency
    d1 also runs risk checks, but its weights are dropped by S04 — only
    d0's decisions reach the weights rows compared here."""
    first_day = min(d["trade_date"] for d in result.pretrade_decisions)
    matches = [
        d for d in result.pretrade_decisions
        if d["asset_id"] == asset_id and d["trade_date"] == first_day
    ]
    assert len(matches) == 1, f"expected one first-day decision for {asset_id}"
    return matches[0]


def _first_day_calls(policy: _ScriptedPolicy, result) -> list[str]:
    first_day = min(d["trade_date"] for d in result.pretrade_decisions)
    return [aid for td, aid in policy.eval_log if td == first_day]


class TestS33PolicyChainOrder:
    def test_approved_only_passes_requested_qty(self) -> None:
        pol = _ScriptedPolicy("ok", {})
        result = _run([pol])
        for aid, requested in ((X, 5000), (Y, 10000)):
            dec = _decision_for(result, aid)
            assert dec["requested_qty"] == requested
            assert dec["approved_qty"] == requested
            assert dec["decision"] == "approved"

    def test_clip_then_approve_does_not_restore(self) -> None:
        clip = _ScriptedPolicy("clip2500", {X: ("clip", 2500)})
        approve = _ScriptedPolicy("late_ok", {})
        result = _run([clip, approve])
        dec = _decision_for(result, X)
        assert dec["approved_qty"] == 2500
        assert dec["decision"] == "clipped", (
            "a later APPROVED must not un-clip an earlier CLIPPED"
        )
        # Weight row reflects the clipped quantity: 2500 * 100 / 1e6.
        rows = result.positions.filter(pl.col("asset_id") == X)
        assert rows["target_weight"].to_list() == [0.25]

    def test_approve_then_clip_clips(self) -> None:
        approve = _ScriptedPolicy("early_ok", {})
        clip = _ScriptedPolicy("clip2000", {X: ("clip", 2000)})
        result = _run([approve, clip])
        dec = _decision_for(result, X)
        assert dec["approved_qty"] == 2000
        assert dec["decision"] == "clipped"

    def test_later_clip_overrides_earlier_clip(self) -> None:
        first = _ScriptedPolicy("clip6000", {X: ("clip", 6000)})
        second = _ScriptedPolicy("clip2000", {X: ("clip", 2000)})
        result = _run([first, second])
        dec = _decision_for(result, X)
        assert dec["approved_qty"] == 2000, "last CLIPPED wins"
        assert dec["decision"] == "clipped"
        # Both policies were consulted (no short-circuit on CLIPPED).
        assert _first_day_calls(first, result).count(X) == 1
        assert _first_day_calls(second, result).count(X) == 1
        # Reasons accumulate in chain order.
        assert dec["policy_names"] == ["clip6000", "clip2000"]

    def test_clip_permutation_changes_approved_qty(self) -> None:
        """[clip 1000, clip 3000] → 3000, but [clip 3000, clip 1000] →
        1000: the policy ORDER is semantically load-bearing (S33)."""
        a = _ScriptedPolicy("a", {X: ("clip", 1000)})
        b = _ScriptedPolicy("b", {X: ("clip", 3000)})
        assert _decision_for(_run([a, b]), X)["approved_qty"] == 3000
        assert _decision_for(_run([b, a]), X)["approved_qty"] == 1000

    def test_reject_short_circuits_the_chain(self) -> None:
        reject = _ScriptedPolicy("hard_no", {X: ("reject", 0)})
        clip = _ScriptedPolicy("never_reached", {X: ("clip", 2500)})
        result = _run([reject, clip])

        dec = _decision_for(result, X)
        assert dec["decision"] == "rejected"
        assert dec["approved_qty"] == 0
        # The later policy was consulted for Y but NEVER for X.
        assert X not in _first_day_calls(clip, result)
        assert Y in _first_day_calls(clip, result)
        # Rejected asset produces no weights row; the survivor does.
        assert result.positions.filter(pl.col("asset_id") == X).is_empty()
        y_rows = result.positions.filter(pl.col("asset_id") == Y)
        assert y_rows.height == 1
        # Y untouched by either policy: full requested quantity.
        assert _decision_for(result, Y)["approved_qty"] == 10000

    def test_reasons_accumulate_in_chain_order(self) -> None:
        a = _ScriptedPolicy("first", {X: ("clip", 4000)})
        b = _ScriptedPolicy("second", {X: ("clip", 3000)})
        result = _run([a, b])
        dec = _decision_for(result, X)
        assert dec["reasons"] == ["first:clip->4000", "second:clip->3000"]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
