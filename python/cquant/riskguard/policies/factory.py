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

from collections.abc import Callable
from typing import Any

from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy
from cquant.riskguard.policies.base import RiskPolicy
from cquant.riskguard.policies.drawdown_breaker import DrawdownBreakerPolicy
from cquant.riskguard.policies.factor_exposure_limit import FactorExposureLimitPolicy
from cquant.riskguard.policies.forced_exit import ForcedExitPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy
from cquant.riskguard.policies.leverage_limit import LeverageLimitPolicy
from cquant.riskguard.policies.max_holding_days import MaxHoldingDaysPolicy
from cquant.riskguard.policies.position_limits import PositionLimitPolicy
from cquant.riskguard.policies.sector_limit import SectorLimitPolicy
from cquant.riskguard.policies.stop_loss import (
    FixedStopLossPolicy,
    TrailingStopLossPolicy,
)


def _coerce_float(params: dict[str, Any], key: str, default: float) -> float:
    """Return ``params[key]`` as float, accepting numeric strings.

    The UI strategy-config editor lets users hand-edit JSON, so numeric
    params can arrive as strings (e.g. ``"0.22"``). Coerce them here —
    once, at the single construction site — instead of letting the engine
    die later on ``'<' not supported between 'str' and 'float'``.

    Raises:
        ValueError: value cannot be interpreted as a number (message names
            the offending parameter; callers translate to HTTP 422).
    """
    raw = params.get(key, default)
    if raw is None:
        raw = default
    if isinstance(raw, bool):
        raise ValueError(
            f"Invalid numeric parameter '{key}': got bool {raw!r} "
            f"(expected a number or numeric string)"
        )
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid numeric parameter '{key}': {raw!r} is not a number "
            f"(expected a number or numeric string)"
        ) from exc


def _coerce_int(params: dict[str, Any], key: str, default: int) -> int:
    """Like :func:`_coerce_float` but requires an integral value."""
    value = _coerce_float(params, key, default)
    iv = int(value)
    if iv != value:
        raise ValueError(
            f"Invalid integer parameter '{key}': {value!r} is not an integer"
        )
    return iv


def _coerce_opt_float(params: dict[str, Any], key: str) -> float | None:
    """Coerce an optional numeric param; ``None``/absent stays ``None``."""
    raw = params.get(key)
    if raw is None:
        return None
    return _coerce_float(params, key, raw)


_REGISTRY: dict[str, Callable[[dict[str, Any]], RiskPolicy | ForcedExitPolicy]] = {
    "fixed_stop_loss": lambda p: FixedStopLossPolicy(
        stop_pct=-abs(_coerce_float(p, "stop_pct", 0.05)),
        exit_fraction=_coerce_float(p, "exit_fraction", 1.0),
    ),
    "trailing_stop_loss": lambda p: TrailingStopLossPolicy(
        trail_pct=-abs(_coerce_float(p, "trail_pct", 0.08)),
        exit_fraction=_coerce_float(p, "exit_fraction", 1.0),
    ),
    "atr_stop_loss": lambda p: ATRStopLossPolicy(
        n_atr=_coerce_float(p, "n_atr", 2.0),
        exit_fraction=_coerce_float(p, "exit_fraction", 1.0),
    ),
    "drawdown_breaker": lambda p: DrawdownBreakerPolicy(
        max_drawdown=_coerce_float(p, "max_drawdown", -0.10),
    ),
    "position_limit": lambda p: PositionLimitPolicy(
        max_position_pct=_coerce_float(p, "max_position_pct", 0.10),
    ),
    "sector_limit": lambda p: SectorLimitPolicy(
        max_sector_pct=_coerce_float(p, "max_sector_pct", 0.30),
        sector_map=p.get("sector_map"),
    ),
    "leverage_limit": lambda p: LeverageLimitPolicy(
        max_gross_leverage=_coerce_float(p, "max_gross_leverage", 1.0),
    ),
    "max_holding_days": lambda p: MaxHoldingDaysPolicy(
        max_days=_coerce_int(p, "max_days", 30),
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
        stop_loss_pct=_coerce_opt_float(p, "stop_loss_pct"),
        take_profit_pct=_coerce_opt_float(p, "take_profit_pct"),
        stop_loss_tiers=p.get("stop_loss_tiers"),
        take_profit_tiers=p.get("take_profit_tiers"),
        tier_rearm_buffer=_coerce_float(p, "tier_rearm_buffer", 0.005),
    ),
}

SUPPORTED_RISK_POLICIES: tuple[str, ...] = tuple(sorted(_REGISTRY))


def build_risk_policy(
    name: str, params: dict[str, Any] | None = None
) -> RiskPolicy | ForcedExitPolicy:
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
