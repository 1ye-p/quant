"""Tests for LeverageLimitPolicy and SectorLimitPolicy."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import polars as pl
import pytest

from cquant.core.enums import OrderSide, RiskDecisionType
from cquant.core.types import OrderIntent, RiskSnapshot
from cquant.riskguard.models import RiskContext
from cquant.riskguard.policies.leverage_limit import LeverageLimitPolicy
from cquant.riskguard.policies.sector_limit import SectorLimitPolicy


# ── Helpers ──────────────────────────────────────────────────────────────────

def _make_snapshot(gross_leverage: float = 0.0) -> RiskSnapshot:
    return RiskSnapshot(
        snapshot_ts=datetime(2025, 6, 30, tzinfo=None),
        strategy_id="test",
        gross_leverage=gross_leverage,
    )


def _make_ctx(
    nav: Decimal = Decimal("1000000"),
    sector_exposure: dict[str, float] | None = None,
) -> RiskContext:
    return RiskContext(
        as_of_date=date(2025, 6, 30),
        portfolio_nav=nav,
        current_positions=pl.DataFrame(
            {"asset_id": [], "quantity": [], "market_value": [], "weight": []},
            schema={
                "asset_id": pl.Utf8,
                "quantity": pl.Float64,
                "market_value": pl.Float64,
                "weight": pl.Float64,
            },
        ),
        sector_exposure=sector_exposure or {},
    )


def _make_order(
    asset_id: str = "SSE:600036",
    side: OrderSide = OrderSide.BUY,
    qty: int = 500,
) -> OrderIntent:
    return OrderIntent(
        asset_id=asset_id,
        side=side,
        requested_qty=Decimal(str(qty)),
    )


# ── LeverageLimitPolicy tests ────────────────────────────────────────────────

class TestLeverageLimitPolicy:
    def test_within_limit_approved(self) -> None:
        """Leverage well below max should return APPROVED."""
        policy = LeverageLimitPolicy(max_gross_leverage=1.0)
        snapshot = _make_snapshot(gross_leverage=0.3)
        ctx = _make_ctx(nav=Decimal("1000000"))
        # 500 shares * ~10 price = 5000 notional = 0.005 of NAV
        order = _make_order(qty=500)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.APPROVED
        assert decision.approved_qty == order.requested_qty

    def test_exceeds_limit_rejected(self) -> None:
        """Gross leverage already at max should return REJECTED."""
        policy = LeverageLimitPolicy(max_gross_leverage=1.0)
        snapshot = _make_snapshot(gross_leverage=1.0)
        ctx = _make_ctx(nav=Decimal("1000000"))
        order = _make_order(qty=100)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.REJECTED
        assert decision.approved_qty == Decimal("0")

    def test_clipped_when_would_exceed(self) -> None:
        """Order that would push over limit should be CLIPPED."""
        policy = LeverageLimitPolicy(max_gross_leverage=1.0)
        # Current leverage 0.95, NAV 1000000, buying 10000 shares at 10 = 100000 notional
        # Would push to 0.95 + 0.10 = 1.05 > 1.0
        snapshot = _make_snapshot(gross_leverage=0.95)
        ctx = _make_ctx(nav=Decimal("1000000"))
        order = _make_order(qty=10000)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.CLIPPED
        assert decision.approved_qty < order.requested_qty
        # Allowed additional notional = (1.0 - 0.95) * 1000000 = 50000
        # Max shares = 50000 / 10 = 5000, rounded to lot 100 = 5000
        assert decision.approved_qty == Decimal("5000")

    def test_name(self) -> None:
        policy = LeverageLimitPolicy()
        assert policy.name == "leverage_limit"


# ── SectorLimitPolicy tests ──────────────────────────────────────────────────

class TestSectorLimitPolicy:
    def test_within_sector_limit_approved(self) -> None:
        """Sector exposure below max should return APPROVED."""
        sector_map = {"SSE:600036": "finance"}
        policy = SectorLimitPolicy(max_sector_pct=0.30, sector_map=sector_map)
        snapshot = _make_snapshot()
        ctx = _make_ctx(
            nav=Decimal("1000000"),
            sector_exposure={"finance": 0.10},
        )
        order = _make_order(qty=100)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.APPROVED
        assert decision.approved_qty == order.requested_qty

    def test_sector_exposure_lookup(self) -> None:
        """Policy uses ctx.sector_exposure for current exposure."""
        sector_map = {"SSE:600036": "technology"}
        policy = SectorLimitPolicy(max_sector_pct=0.20, sector_map=sector_map)
        snapshot = _make_snapshot()
        ctx = _make_ctx(
            nav=Decimal("1000000"),
            sector_exposure={"technology": 0.18},
        )
        # 500 * 10 = 5000 notional = 0.005 of NAV → sector would become 0.185
        order = _make_order(qty=500)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.APPROVED

    def test_sector_at_limit_rejected(self) -> None:
        """Sector already at max should return REJECTED."""
        sector_map = {"SSE:600036": "finance"}
        policy = SectorLimitPolicy(max_sector_pct=0.30, sector_map=sector_map)
        snapshot = _make_snapshot()
        ctx = _make_ctx(
            nav=Decimal("1000000"),
            sector_exposure={"finance": 0.30},
        )
        order = _make_order(qty=100)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.REJECTED

    def test_sector_clipped(self) -> None:
        """Order pushing sector over limit should be CLIPPED."""
        sector_map = {"SSE:600036": "finance"}
        policy = SectorLimitPolicy(max_sector_pct=0.30, sector_map=sector_map)
        snapshot = _make_snapshot()
        ctx = _make_ctx(
            nav=Decimal("1000000"),
            sector_exposure={"finance": 0.25},
        )
        # 10000 shares * 10 = 100000 notional = 0.10 → would be 0.35 > 0.30
        order = _make_order(qty=10000)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.CLIPPED
        # Allowed additional = (0.30 - 0.25) * 1000000 = 50000
        # Max shares = 50000 / 10 = 5000
        assert decision.approved_qty == Decimal("5000")

    def test_unknown_sector_approved(self) -> None:
        """Asset not in sector_map should be APPROVED (no info)."""
        policy = SectorLimitPolicy(max_sector_pct=0.30, sector_map={})
        snapshot = _make_snapshot()
        ctx = _make_ctx(nav=Decimal("1000000"))
        order = _make_order(qty=10000)

        decision = policy.evaluate(order, snapshot, ctx, price=10.0)
        assert decision.decision == RiskDecisionType.APPROVED

    def test_name(self) -> None:
        policy = SectorLimitPolicy()
        assert policy.name == "sector_limit"


# ── S1-T1: stop-loss exit semantics revival (check_exits dead-code activation)
#
# Regression context: Fixed/Trailing/ATR stop policies implemented
# ``check_exits`` but were NOT ``ForcedExitPolicy`` subclasses, so the
# engine's daily forced-exit loop (engine.py:579-580) never collected them.
# These tests lock the revived semantics: a mounted stop policy must
# force-close positions via ``result.forced_exits`` / sell fills.

from datetime import timedelta

from cquant.backtest_vector.engine import (
    BacktestResult,
    BacktestSpec,
    VectorBacktestEngine,
)
from cquant.backtest_vector.run import StaticTopNStrategy
from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy
from cquant.riskguard.policies.stop_loss import FixedStopLossPolicy

_TOP_ASSET = "SSE:600000"


def _stop_test_frames(price_path: list[float]) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Build prices + constant-rank features for the stop-exit scenarios.

    ``price_path`` is the close price of every asset per trading day
    (identical cross-section → top-1 pick is always ``_TOP_ASSET``).
    OHLC bands are tight around close so ATR stays ~TR_BAND.
    """
    assets = [_TOP_ASSET, "SSE:600001", "SSE:600002"]
    rows = []
    d = date(2025, 1, 6)  # Monday
    for level in price_path:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        for j, a in enumerate(assets):
            p = level + j * 0.01
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p, "high": p + 0.5, "low": p - 0.5,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "is_suspended": False,
            })
        d += timedelta(days=1)
    prices = pl.DataFrame(rows).sort("trade_date", "asset_id")
    # strict descending rank: _TOP_ASSET is always the top-1 signal
    features = prices.select(["asset_id", "trade_date"]).with_columns(
        pl.when(pl.col("asset_id") == _TOP_ASSET).then(0.30)
        .when(pl.col("asset_id") == "SSE:600001").then(0.20)
        .otherwise(0.10).alias("momentum_60d")
    )
    return prices, features


def _run_stop_backtest(
    prices: pl.DataFrame, features: pl.DataFrame, policies: list,
) -> BacktestResult:
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=StaticTopNStrategy(
            strategy_id="tdd_stop", top_n=1, sort_factor="momentum_60d",
        ),
        prices=prices,
        features=features,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        risk_policies=policies,
    ))


class TestStopLossForcedExitRevival:
    def test_fixed_stop_loss_forces_exit_and_zero_end_weight(self) -> None:
        """fixed_stop_loss(-5%) mounted + -6% crash on the final day →
        the asset appears in forced_exits and ends with weight 0."""
        prices, features = _stop_test_frames([100.0] * 5 + [94.0])
        result = _run_stop_backtest(
            prices, features, [FixedStopLossPolicy(stop_pct=-0.05)],
        )

        exits = [e for e in result.forced_exits if e["asset_id"] == _TOP_ASSET]
        assert exits, (
            "fixed_stop_loss 必须通过 check_exits/forced-exit 循环触发平仓 "
            f"(forced_exits={result.forced_exits})"
        )
        assert "fixed_stop_loss" in exits[0]["reason"]

        # Sell fill for the force-exited asset exists
        sells = result.fills.filter(
            (pl.col("asset_id") == _TOP_ASSET) & (pl.col("side") == "sell")
        )
        assert not sells.is_empty(), "forced exit 必须产生卖出 fill"

        # End-of-run target weight for the asset is zero: positions frame
        # records the forced-exit zero-weight entry on the crash day
        # (columns: [trade_date, asset_id, target_weight]; carry 1.0 + exit 0.0).
        last_day = prices["trade_date"].max()
        end_pos = result.positions.filter(
            (pl.col("trade_date") == last_day) & (pl.col("asset_id") == _TOP_ASSET)
        )
        end_weights = end_pos["target_weight"].to_list()
        assert 0.0 in end_weights, (
            f"期末必须存在权重 0 的 forced-exit 目标 (got {end_weights})"
        )

    def test_atr_stop_loss_forces_exit_with_precomputed_atr(self) -> None:
        """ATRStopLossPolicy mounted → the engine's ATR precompute branch
        (engine.py:856) actually runs and the ATR stop triggers a forced
        exit (needs >=14 prior days for the 14d rolling ATR)."""
        # 18 flat days (ATR ≈ 1.0), then crash to 94: stop = 100 - 2*1 = 98
        prices, features = _stop_test_frames([100.0] * 18 + [94.0, 94.0])
        result = _run_stop_backtest(
            prices, features, [ATRStopLossPolicy(n_atr=2.0)],
        )

        atr_exits = [
            e for e in result.forced_exits
            if e["asset_id"] == _TOP_ASSET and e["reason"].startswith("atr_stop")
        ]
        assert atr_exits, (
            "atr_stop 必须触发 forced exit（证明 atr_values 预计算分支被覆盖） "
            f"(forced_exits={result.forced_exits})"
        )

    def test_fixed_stop_loss_still_rejects_adding_to_loser_pretrade(self) -> None:
        """Pretrade semantics must not regress: a BUY into a position that
        is already -6% (past the -5% stop) is still REJECTED (evaluate path,
        engine.py pretrade loop keeps evaluating RiskPolicy instances)."""
        policy = FixedStopLossPolicy(stop_pct=-0.05)
        ctx = RiskContext(
            as_of_date=date(2025, 1, 10),
            portfolio_nav=Decimal("1_000_000"),
            current_positions=pl.DataFrame({
                "asset_id": [_TOP_ASSET],
                "quantity": [1000.0],
                "market_value": [100000.0],  # avg cost 100
                "weight": [0.1],
            }),
        )
        order = OrderIntent(
            asset_id=_TOP_ASSET,
            side=OrderSide.BUY,
            requested_qty=Decimal("100"),
            limit_price=Decimal("94.0"),  # -6% < -5%
        )
        decision = policy.evaluate(order, _make_snapshot(), ctx, price=94.0)
        assert decision.decision == RiskDecisionType.REJECTED
