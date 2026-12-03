"""R0-G3 GAP10 gate — S34 risk-snapshot basis contracts.

S34 (docs/research/2026-12-02-r0-semantic-inventory.md §E, frozen
quirk): the risk snapshot consumed by pre-trade policies is built from
APPROXIMATION bases, not the fill simulator's real NAV:

- drawdown comes from the engine's incremental NAV *estimate* — a
  weighted-return path multiplied by a turnover-cost deduction
  (1 - turnover × est_cost_rate) — never from the fill NAV;
- gross/net leverage come from the PRIOR committed holdings valued at
  initial_cash weights (market_value = initial_cash × w), not from the
  candidate targets and not from real positions;
- the SizingContext NAV (and the RiskContext NAV) is the CONSTANT
  initial_cash, on every rebalance, regardless of realised P&L.

Locked via a recording policy + recording sizer wired through the real
engine path; the drawdown oracle replicates the estimator arithmetic
operation-for-operation (exact float equality).
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.enums import RiskDecisionType
from cquant.core.types import OrderIntent, RiskDecision, RiskSnapshot, TargetWeights
from cquant.riskguard.models import RiskContext, SizingContext
from cquant.riskguard.policies.base import RiskPolicy
from cquant.riskguard.sizers.base import PositionSizer

INITIAL_CASH = Decimal("1_000_000")
A_ID = "SSE:600000"
B_ID = "SSE:600600"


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
        return "s34_buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [A_ID, B_ID],
            "signal_date": [ctx.as_of_date] * 2,
            "direction": ["long"] * 2,
            "strength": [1.0] * 2,
            "confidence": [1.0] * 2,
        })


class _RecordingPolicy(RiskPolicy):
    """Always-approve policy that records each snapshot it evaluates."""

    def __init__(self) -> None:
        self.snapshots: dict[date, RiskSnapshot] = {}

    @property
    def name(self) -> str:
        return "s34_recorder"

    def evaluate(
        self, candidate: OrderIntent, snapshot: RiskSnapshot, ctx: RiskContext,
        price: float = 0.0,
    ) -> RiskDecision:
        self.snapshots[ctx.as_of_date] = snapshot
        return RiskDecision(
            decision=RiskDecisionType.APPROVED,
            original_qty=candidate.requested_qty,
            approved_qty=candidate.requested_qty,
            reasons=[],
            policy_names=[self.name],
        )


class _RecordingSizer(PositionSizer):
    """Fixed per-date weights; records the SizingContext NAV per call."""

    def __init__(self, weights_by_date: dict[date, dict[str, float]]) -> None:
        self._weights = weights_by_date
        self.nav_log: list[tuple[date, Decimal]] = []

    @property
    def name(self) -> str:
        return "s34_recording_sizer"

    def target_weights(self, signals, ctx: SizingContext) -> TargetWeights:
        self.nav_log.append((ctx.as_of_date, ctx.portfolio_nav))
        return TargetWeights(
            strategy_id="s34",
            rebalance_date=ctx.as_of_date,
            weights=dict(self._weights.get(ctx.as_of_date, {})),
            sizer_name=self.name,
        )


def _prices(n_days: int) -> pl.DataFrame:
    """Flat 50.0 closes — daily returns are EXACTLY 0.0, isolating the
    turnover-cost deduction inside the NAV estimate."""
    days = _weekdays(date(2025, 1, 6), n_days)
    rows = []
    for d in days:
        for aid in (A_ID, B_ID):
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": 50.0, "high": 50.25, "low": 49.75, "close": 50.0,
                "volume": 1e8, "amount": 50.0 * 1e8, "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _run(weights_by_date: dict[date, dict[str, float]], n_days: int = 4):
    days = _weekdays(date(2025, 1, 6), n_days)
    prices = _prices(n_days)
    policy = _RecordingPolicy()
    sizer = _RecordingSizer(weights_by_date)
    engine = VectorBacktestEngine()
    result = engine.run(BacktestSpec(
        strategy=_BuyAndHold(),
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        risk_policies=[policy],
        sizer=sizer,
    ))
    return result, policy, sizer, days


def _flat_weights(days: list[date]) -> dict[date, dict[str, float]]:
    """{A: .5, B: .5} every day — turnover 0 except against the empty
    book on d0; keeps the drawdown oracle single-deduction."""
    return {td: {A_ID: 0.5, B_ID: 0.5} for td in days}


def _est_cost_rate() -> float:
    """The engine's turnover-cost estimate rate, replicated exactly:
    commission × 2 (both sides) + stamp × 0.5 (sells, half-weight) +
    slippage (engine.py turnover-deduction block)."""
    cm = CostModel.for_cn()
    return (
        float(cm.commission_rate) * 2
        + float(cm.stamp_duty_rate) * 0.5
        + float(cm.slippage_rate)
    )


class TestS34DrawdownBasis:
    def test_drawdown_is_the_nav_estimator_with_turnover_deduction(self) -> None:
        """d0 commits {A: .5, B: .5} (turnover 1.0 vs empty) → the
        estimator NAV becomes 1·(1−rate); with flat prices day returns are
        0.0, so the snapshot seen on d2 reports dd = (nav−1)/1 EXACTLY —
        the fill NAV (slightly below 1 due to real costs) never enters."""
        days = _weekdays(date(2025, 1, 6), 4)
        plan = _flat_weights(days)
        plan[days[2]] = {A_ID: 0.8, B_ID: 0.5}  # candidate sum 1.3 on d2
        result, policy, sizer, _ = _run(plan)

        rate = _est_cost_rate()
        # Engine arithmetic, replicated op-for-op (engine.py):
        #   nav_estimate = 1.0 * (1 - turnover * rate); dd = (nav - 1.0)/1.0
        expected_nav0 = 1.0 * (1 - 1.0 * rate)
        expected_dd = (expected_nav0 - 1.0) / 1.0

        assert policy.snapshots[days[1]].drawdown == 0.0, (
            "d0 has no prior day for the returns block — dd still initial"
        )
        assert policy.snapshots[days[2]].drawdown == expected_dd, (
            "drawdown must come from the NAV estimator, not the fill NAV"
        )
        # And it is NOT the fill-based drawdown: real fills pay different
        # costs than the rate estimate, so the fill NAV differs.
        fill_nav = result.portfolio_returns["nav"].to_list()[-1]
        self_approx = abs(expected_nav0 * float(INITIAL_CASH) - fill_nav)
        assert self_approx > 1.0, "estimator and fill NAV must diverge here"

    def test_sizing_context_nav_is_constant_initial_cash(self) -> None:
        days = _weekdays(date(2025, 1, 6), 4)
        plan = _flat_weights(days)
        plan[days[2]] = {A_ID: 0.8, B_ID: 0.5}
        result, policy, sizer, _ = _run(plan)
        assert sizer.nav_log, "sizer must have been consulted"
        for td, nav in sizer.nav_log:
            assert nav == INITIAL_CASH, (
                f"SizingContext NAV must be the constant initial_cash at "
                f"{td}, got {nav}"
            )
        # Realised NAV is below initial (costs) — proving the constant is
        # an approximation basis, not reality.
        assert result.portfolio_returns["nav"][-1] < float(INITIAL_CASH)


class TestS34LeverageBasis:
    def test_leverage_is_prior_committed_weights_not_current_targets(self) -> None:
        """d0 commits {A: .5, B: .5} → d2's candidate targets are
        {A: .8, B: .5} (sum 1.3). The snapshot's gross leverage must be
        the PRIOR holdings' sum (1.0), not the candidate sum (1.3); on
        d3 (after committing 1.3) it becomes 1.3."""
        days = _weekdays(date(2025, 1, 6), 4)
        plan = _flat_weights(days)
        plan[days[2]] = {A_ID: 0.8, B_ID: 0.5}
        result, policy, _, _ = _run(plan)

        # Prior holdings {0.5, 0.5}: mv = 500000.0 + 500000.0 exactly.
        assert policy.snapshots[days[1]].gross_leverage == 1.0
        assert policy.snapshots[days[2]].gross_leverage == 1.0, (
            "candidate targets (sum 1.3) must NOT drive the snapshot"
        )
        # After d2's commit, d3 sees the 1.3 book (binary-inexact 0.8 —
        # polars sum order replicated only to fp tolerance).
        assert policy.snapshots[days[3]].gross_leverage == pytest.approx(
            1.3, rel=1e-12
        )
        # Long-only: net == gross.
        for snap in policy.snapshots.values():
            assert snap.net_leverage == snap.gross_leverage

    def test_leverage_zero_when_no_prior_holdings(self) -> None:
        days = _weekdays(date(2025, 1, 6), 2)
        result, policy, _, _ = _run(_flat_weights(days))
        # d0 itself: accumulated positions empty → gross 0.0.
        assert policy.snapshots[days[0]].gross_leverage == 0.0


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
