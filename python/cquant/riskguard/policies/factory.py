"""Shared risk-policy factory (S0-T3).

Single construction site for every risk policy used by the platform:

- ``api_server/routes/risk.py`` (interactive /risk/check endpoint)
- ``api_server/routes/backtests.py`` (strategy config ``risk_policies``
  assembly into ``BacktestRunSpec.risk_policies``)

Extracted from risk.py's inline registry and extended with the
``global_stop`` key (UI StrategyBuilder quick-fill writes this shape —
parameters align 1:1 with :class:`GlobalStopPolicy`).

Unknown names raise :class:`ValueError` — callers translate to HTTP 422
(fail at request time, never inside the async backtest job).
"""
from __future__ import annotations

from typing import Any, Callable

from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy
from cquant.riskguard.policies.drawdown_breaker import DrawdownBreakerPolicy
from cquant.riskguard.policies.factor_exposure_limit import FactorExposureLimitPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy
from cquant.riskguard.policies.leverage_limit import LeverageLimitPolicy
from cquant.riskguard.policies.max_holding_days import MaxHoldingDaysPolicy
from cquant.riskguard.policies.position_limits import PositionLimitPolicy
from cquant.riskguard.policies.sector_limit import SectorLimitPolicy
from cquant.riskguard.policies.stop_loss import (
    FixedStopLossPolicy,
    TrailingStopLossPolicy,
)

_REGISTRY: dict[str, Callable[[dict[str, Any]], Any]] = {
    "fixed_stop_loss": lambda p: FixedStopLossPolicy(
        stop_pct=-abs(p.get("stop_pct", 0.05)),
        exit_fraction=p.get("exit_fraction", 1.0),
    ),
    "trailing_stop_loss": lambda p: TrailingStopLossPolicy(
        trail_pct=-abs(p.get("trail_pct", 0.08)),
        exit_fraction=p.get("exit_fraction", 1.0),
    ),
    "atr_stop_loss": lambda p: ATRStopLossPolicy(
        n_atr=p.get("n_atr", 2.0),
        exit_fraction=p.get("exit_fraction", 1.0),
    ),
    "drawdown_breaker": lambda p: DrawdownBreakerPolicy(
        max_drawdown=p.get("max_drawdown", -0.10),
    ),
    "position_limit": lambda p: PositionLimitPolicy(
        max_position_pct=p.get("max_position_pct", 0.10),
    ),
    "sector_limit": lambda p: SectorLimitPolicy(
        max_sector_pct=p.get("max_sector_pct", 0.30), sector_map=p.get("sector_map"),
    ),
    "leverage_limit": lambda p: LeverageLimitPolicy(
        max_gross_leverage=p.get("max_gross_leverage", 1.0),
    ),
    "max_holding_days": lambda p: MaxHoldingDaysPolicy(
        max_days=p.get("max_days", 30),
    ),
    "factor_exposure_limit": lambda p: FactorExposureLimitPolicy(
        factor_limits=p.get("factor_limits", {}),
    ),
    # S0-T3: GlobalStopPolicy was previously unreachable from both the API
    # factory and backtest assembly (UI wrote `global_stop` into strategy
    # config but nothing read it). Params pass through unchanged — the UI
    # GlobalRiskConfig already stores the signs the constructor expects
    # (stop_loss_pct <= 0, take_profit_pct >= 0).
    "global_stop": lambda p: GlobalStopPolicy(
        stop_loss_pct=p.get("stop_loss_pct"),
        take_profit_pct=p.get("take_profit_pct"),
        stop_loss_tiers=p.get("stop_loss_tiers"),
        take_profit_tiers=p.get("take_profit_tiers"),
        tier_rearm_buffer=p.get("tier_rearm_buffer", 0.005),
    ),
}

SUPPORTED_RISK_POLICIES: tuple[str, ...] = tuple(sorted(_REGISTRY))


def build_risk_policy(name: str, params: dict[str, Any] | None = None) -> Any:
    """Build a risk policy instance by registry name.

    Raises:
        ValueError: unknown policy name, or invalid constructor params
            (propagated from the policy constructor).
    """
    factory = _REGISTRY.get(name)
    if factory is None:
        raise ValueError(
            f"Unknown risk policy: '{name}'. "
            f"Supported: {', '.join(SUPPORTED_RISK_POLICIES)}"
        )
    return factory(params or {})
