"""Risk policy implementations."""

from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy, compute_atr
from cquant.riskguard.policies.base import RiskPolicy
from cquant.riskguard.policies.factory import (
    SUPPORTED_RISK_POLICIES,
    build_risk_policy,
)
from cquant.riskguard.policies.drawdown_breaker import DrawdownBreakerPolicy
from cquant.riskguard.policies.factor_exposure_limit import FactorExposureLimitPolicy
from cquant.riskguard.policies.forced_exit import ForcedExit, ForcedExitPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy
from cquant.riskguard.policies.leverage_limit import LeverageLimitPolicy
from cquant.riskguard.policies.max_holding_days import MaxHoldingDaysPolicy
from cquant.riskguard.policies.position_limits import PositionLimitPolicy
from cquant.riskguard.policies.sector_limit import SectorLimitPolicy
from cquant.riskguard.policies.stop_loss import FixedStopLossPolicy, TrailingStopLossPolicy

__all__ = [
    "ATRStopLossPolicy",
    "DrawdownBreakerPolicy",
    "FactorExposureLimitPolicy",
    "FixedStopLossPolicy",
    "ForcedExit",
    "ForcedExitPolicy",
    "GlobalStopPolicy",
    "LeverageLimitPolicy",
    "MaxHoldingDaysPolicy",
    "PositionLimitPolicy",
    "RiskPolicy",
    "SectorLimitPolicy",
    "SUPPORTED_RISK_POLICIES",
    "TrailingStopLossPolicy",
    "build_risk_policy",
    "compute_atr",
]
