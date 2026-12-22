"""Portfolio optimization API routes."""

from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING, Literal

import polars as pl
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from cquant.api_server.deps import CatalogDep

if TYPE_CHECKING:
    # Q1: optimizer 变量注解用（四个具体实现均继承此 ABC）
    from cquant.portfolio_opt.base import PortfolioOptimizer

    # Q2-1: _build_constraint_config 返回注解（函数体内懒加载）
    from cquant.portfolio_opt.constraints import ConstraintConfig

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/optimize", tags=["optimize"])


# ── Request / Response schemas ────────────────────────────────────────────────


class CovarianceRequest(BaseModel):
    asset_ids: list[str]
    as_of_date: str = ""  # ISO date, defaults to latest
    method: Literal["historical", "ewma", "ledoit_wolf"] = "historical"
    window: int = 252
    halflife: int = 63


class CovarianceResponse(BaseModel):
    covariance: dict[str, dict[str, float]]
    assets: list[str]
    method: str
    as_of_date: str


class SectorLimitSchema(BaseModel):
    min_weight: float = 0.0
    max_weight: float = 1.0


class FactorExposureLimitSchema(BaseModel):
    min_exposure: float = -1.0
    max_exposure: float = 1.0


class ConstraintConfigSchema(BaseModel):
    """Pydantic schema mirroring ConstraintConfig for API input."""

    # Weight bounds
    long_only: bool = True
    max_weight: float = 1.0
    min_weight: float = 0.0
    min_weights: dict[str, float] = Field(default_factory=dict)
    max_weights: dict[str, float] = Field(default_factory=dict)

    # Turnover
    max_turnover: float | None = None
    turnover_penalty: float = 0.0
    current_weights: dict[str, float] = Field(default_factory=dict)

    # Target return
    target_return: float | None = None

    # Sector limits
    sector_map: dict[str, str] = Field(default_factory=dict)
    sector_limits: dict[str, SectorLimitSchema] = Field(default_factory=dict)

    # Factor exposure limits
    factor_loadings: dict[str, dict[str, float]] = Field(default_factory=dict)
    factor_limits: dict[str, FactorExposureLimitSchema] = Field(default_factory=dict)

    # Tracking error
    max_tracking_error: float | None = None
    benchmark_weights: dict[str, float] = Field(default_factory=dict)

    # Asset exclusion
    exclude_assets: list[str] = Field(default_factory=list)
    exclude_st: bool = False
    st_assets: list[str] = Field(default_factory=list)
    exclude_suspended: bool = False
    suspended_assets: list[str] = Field(default_factory=list)


class ViewSpec(BaseModel):
    """Single investor view for Black-Litterman."""

    asset: str  # primary asset involved in the view
    against: str | None = None  # relative view: asset to go short (None = absolute)
    expected_return: float  # expected excess return for this view
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)  # confidence in [0, 1]


class OptimizeRequest(BaseModel):
    expected_returns: dict[str, float]  # asset_id -> expected annual return
    covariance: dict[str, dict[str, float]]  # asset_id -> {asset_id -> cov}
    optimizer: Literal["mean_variance", "risk_parity", "cost_aware", "black_litterman"] = "mean_variance"
    constraints: dict = Field(default_factory=dict)
    # Structured constraint config (takes precedence over `constraints` dict when provided)
    constraint_config: ConstraintConfigSchema | None = None
    # mean_variance / cost_aware params
    risk_free_rate: float = 0.0
    long_only: bool = True
    # cost_aware params
    cost_rate: float = 0.001
    turnover_penalty: float = 0.0005
    current_weights: dict[str, float] = Field(default_factory=dict)
    # black_litterman params
    market_weights: dict[str, float] | None = None
    views: list[ViewSpec] | None = None
    tau: float = Field(default=0.05, gt=0.0, le=1.0)
    risk_aversion: float = Field(default=2.5, gt=0.0)


class OptimizeResponse(BaseModel):
    weights: dict[str, float]
    expected_return: float
    expected_volatility: float
    sharpe_ratio: float
    metadata: dict


class FrontierRequest(BaseModel):
    assets: list[str]
    constraints: dict | None = None
    n_points: int = Field(default=50, ge=2, le=500)
    risk_free_rate: float = 0.02
    method: Literal["historical", "ewma", "ledoit_wolf"] = "historical"
    window: int = 252
    halflife: int = 63


class FrontierPoint(BaseModel):
    expected_return: float
    volatility: float
    sharpe: float
    weights: dict[str, float]


class IndividualAssetStat(BaseModel):
    asset: str
    expected_return: float
    volatility: float


class FrontierResponse(BaseModel):
    points: list[FrontierPoint]
    min_variance_point: FrontierPoint
    max_sharpe_point: FrontierPoint
    individual_assets: list[IndividualAssetStat]


# ── Helpers ───────────────────────────────────────────────────────────────────


def _build_constraint_config(body: OptimizeRequest) -> ConstraintConfig:  # noqa: C901
    """Build a ConstraintConfig from the request body.

    If `constraint_config` is provided it is used directly; otherwise we
    synthesise one from the flat `constraints` dict and top-level fields.
    """
    from cquant.portfolio_opt.constraints import (
        ConstraintConfig,
        FactorExposureLimit,
        SectorLimit,
    )

    if body.constraint_config is not None:
        cc = body.constraint_config
        sector_limits = {
            label: SectorLimit(min_weight=sl.min_weight, max_weight=sl.max_weight)
            for label, sl in cc.sector_limits.items()
        }
        factor_limits = {
            name: FactorExposureLimit(
                min_exposure=fl.min_exposure, max_exposure=fl.max_exposure
            )
            for name, fl in cc.factor_limits.items()
        }
        return ConstraintConfig(
            long_only=cc.long_only,
            max_weight=cc.max_weight,
            min_weight=cc.min_weight,
            min_weights=cc.min_weights,
            max_weights=cc.max_weights,
            max_turnover=cc.max_turnover,
            turnover_penalty=cc.turnover_penalty,
            current_weights=cc.current_weights,
            target_return=cc.target_return,
            sector_map=cc.sector_map,
            sector_limits=sector_limits,
            factor_loadings=cc.factor_loadings,
            factor_limits=factor_limits,
            max_tracking_error=cc.max_tracking_error,
            benchmark_weights=cc.benchmark_weights,
            exclude_assets=set(cc.exclude_assets),
            exclude_st=cc.exclude_st,
            st_assets=set(cc.st_assets),
            exclude_suspended=cc.exclude_suspended,
            suspended_assets=set(cc.suspended_assets),
        )

    # Fallback: synthesise from legacy dict + top-level fields
    con = dict(body.constraints)
    if body.current_weights:
        con.setdefault("current_weights", body.current_weights)
    con.setdefault("long_only", body.long_only)

    return ConstraintConfig(
        long_only=con.get("long_only", body.long_only),
        max_weight=con.get("max_weight", 1.0),
        min_weight=con.get("min_weight", 0.0),
        min_weights=con.get("min_weights", {}),
        max_weights=con.get("max_weights", {}),
        max_turnover=con.get("max_turnover"),
        turnover_penalty=con.get("turnover_penalty", 0.0),
        current_weights=con.get("current_weights", {}),
        target_return=con.get("target_return"),
        sector_map=con.get("sector_map", {}),
        sector_limits=con.get("sector_limits", {}),
        factor_loadings=con.get("factor_loadings", {}),
        factor_limits=con.get("factor_limits", {}),
        max_tracking_error=con.get("max_tracking_error"),
        benchmark_weights=con.get("benchmark_weights", {}),
        exclude_assets=set(con.get("exclude_assets", [])),
        exclude_st=con.get("exclude_st", False),
        st_assets=set(con.get("st_assets", [])),
        exclude_suspended=con.get("exclude_suspended", False),
        suspended_assets=set(con.get("suspended_assets", [])),
    )


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.post("/covariance", response_model=CovarianceResponse)
async def compute_covariance(body: CovarianceRequest, catalog: CatalogDep) -> dict:
    """Compute covariance matrix for a set of assets from historical prices."""
    if not body.asset_ids:
        raise HTTPException(status_code=422, detail="asset_ids cannot be empty")

    placeholders = ",".join(["?" for _ in body.asset_ids])
    query = (
        f"SELECT asset_id, trade_date, close FROM gold_daily_prices "
        f"WHERE asset_id IN ({placeholders}) ORDER BY trade_date"
    )
    df = catalog.query(query, body.asset_ids)

    if df.is_empty():
        raise HTTPException(status_code=404, detail="No price data found for given assets")

    from cquant.portfolio_opt.covariance import CovarianceEstimator

    estimator = CovarianceEstimator(
        method=body.method,
        window=body.window,
        halflife=body.halflife,
    )

    as_of = date.fromisoformat(body.as_of_date) if body.as_of_date else None
    cov_matrix = estimator.estimate(df, as_of_date=as_of)

    return {
        "covariance": cov_matrix,
        "assets": sorted(cov_matrix.keys()),
        "method": body.method,
        "as_of_date": body.as_of_date or str(df["trade_date"].max()),
    }


@router.post("", response_model=OptimizeResponse)
async def optimize_portfolio(body: OptimizeRequest) -> dict:
    """Run portfolio optimization (MVO, Risk Parity, or Cost-Aware)."""
    if not body.expected_returns:
        raise HTTPException(status_code=422, detail="expected_returns cannot be empty")

    # Build and validate constraint config
    try:
        cfg = _build_constraint_config(body)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid constraint config: {exc}")

    errors = cfg.validate()
    if errors:
        raise HTTPException(
            status_code=422,
            detail="Constraint validation failed: " + "; ".join(errors),
        )

    # Q1: 四个优化器均继承 PortfolioOptimizer(ABC) —— 显式注解消除分支
    # 重赋值的 assignment 报错（具体类仍在分支内懒加载，零行为）。
    optimizer: PortfolioOptimizer
    if body.optimizer == "mean_variance":
        from cquant.portfolio_opt.mean_variance import MeanVarianceOptimizer

        optimizer = MeanVarianceOptimizer(
            risk_free_rate=body.risk_free_rate,
            long_only=body.long_only,
        )
    elif body.optimizer == "risk_parity":
        from cquant.portfolio_opt.risk_parity import RiskParityOptimizer

        optimizer = RiskParityOptimizer()
    elif body.optimizer == "cost_aware":
        from cquant.portfolio_opt.cost_aware import CostAwareOptimizer

        optimizer = CostAwareOptimizer(
            risk_free_rate=body.risk_free_rate,
            long_only=body.long_only,
            cost_rate=body.cost_rate,
            turnover_penalty=body.turnover_penalty,
        )
    elif body.optimizer == "black_litterman":
        from cquant.portfolio_opt.black_litterman import BlackLittermanOptimizer

        optimizer = BlackLittermanOptimizer(
            risk_aversion=body.risk_aversion,
            tau=body.tau,
            risk_free_rate=body.risk_free_rate,
            long_only=body.long_only,
        )
    else:
        raise HTTPException(status_code=422, detail=f"Unknown optimizer: {body.optimizer}")

    try:
        import numpy as np

        opt_kwargs: dict = {
            "expected_returns": body.expected_returns,
            "covariance": body.covariance,
            "constraints": cfg,
        }

        # Black-Litterman extra arguments
        if body.optimizer == "black_litterman":
            n = len(body.covariance)
            assets = sorted(body.covariance.keys())
            asset_idx = {a: i for i, a in enumerate(assets)}

            opt_kwargs["market_weights"] = body.market_weights

            # Convert views to P matrix and Q vector
            if body.views:
                k = len(body.views)
                P = np.zeros((k, n))
                Q = np.zeros(k)
                confidences = np.zeros(k)
                for vi, view in enumerate(body.views):
                    if view.asset not in asset_idx:
                        raise HTTPException(
                            status_code=422,
                            detail=f"View asset {view.asset!r} not found in covariance matrix",
                        )
                    P[vi, asset_idx[view.asset]] = 1.0
                    if view.against is not None:
                        if view.against not in asset_idx:
                            raise HTTPException(
                                status_code=422,
                                detail=f"View 'against' asset {view.against!r} not found in covariance matrix",
                            )
                        P[vi, asset_idx[view.against]] = -1.0
                    Q[vi] = view.expected_return
                    confidences[vi] = view.confidence
                opt_kwargs["views_P"] = P
                opt_kwargs["views_Q"] = Q
                opt_kwargs["view_confidences"] = confidences

        result = optimizer.optimize(**opt_kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logger.exception("Optimization failed")
        raise HTTPException(status_code=422, detail=f"Optimization failed: {exc}")

    return {
        "weights": result.weights,
        "expected_return": result.expected_return,
        "expected_volatility": result.expected_volatility,
        "sharpe_ratio": result.sharpe_ratio,
        "metadata": result.metadata,
    }


@router.post("/frontier", response_model=FrontierResponse)
async def compute_frontier(body: FrontierRequest, catalog: CatalogDep) -> dict:
    """Compute points along the efficient frontier."""
    import numpy as np

    if not body.assets:
        raise HTTPException(status_code=422, detail="assets cannot be empty")

    # -- Fetch price data (same logic as /covariance) ───────────────────────────
    placeholders = ",".join(["?" for _ in body.assets])
    query = (
        f"SELECT asset_id, trade_date, close FROM gold_daily_prices "
        f"WHERE asset_id IN ({placeholders}) ORDER BY trade_date"
    )
    df = catalog.query(query, body.assets)

    if df.is_empty():
        raise HTTPException(status_code=404, detail="No price data found for given assets")

    from cquant.portfolio_opt.covariance import CovarianceEstimator

    estimator = CovarianceEstimator(
        method=body.method,
        window=body.window,
        halflife=body.halflife,
    )
    cov_matrix = estimator.estimate(df)

    if not cov_matrix:
        raise HTTPException(status_code=422, detail="Failed to compute covariance matrix")

    # -- Compute annualized expected returns from log returns ───────────────────
    wide_df = (
        df.select(["asset_id", "trade_date", "close"])
        .sort(["asset_id", "trade_date"])
        .with_columns(pl.col("close").log().diff().over("asset_id").alias("log_ret"))
        .drop_nulls("log_ret")
    )
    assets_sorted = sorted(cov_matrix.keys())
    mean_returns = (
        wide_df.group_by("asset_id")
        .agg(pl.col("log_ret").mean().alias("mean_ret"))
        .to_dict(as_series=False)
    )
    mean_ret_map = dict(zip(mean_returns["asset_id"], mean_returns["mean_ret"]))
    expected_returns: dict[str, float] = {}
    for a in assets_sorted:
        daily_mean = float(mean_ret_map.get(a, 0.0))
        expected_returns[a] = daily_mean * 252  # annualize

    # -- Build constraint config ────────────────────────────────────────────────
    from cquant.portfolio_opt.constraints import ConstraintConfig

    if body.constraints:
        cfg = ConstraintConfig(
            long_only=body.constraints.get("long_only", True),
            max_weight=body.constraints.get("max_weight", 1.0),
            min_weight=body.constraints.get("min_weight", 0.0),
            min_weights=body.constraints.get("min_weights", {}),
            max_weights=body.constraints.get("max_weights", {}),
            target_return=body.constraints.get("target_return"),
            sector_map=body.constraints.get("sector_map", {}),
            exclude_assets=set(body.constraints.get("exclude_assets", [])),
            exclude_st=body.constraints.get("exclude_st", False),
            st_assets=set(body.constraints.get("st_assets", [])),
            exclude_suspended=body.constraints.get("exclude_suspended", False),
            suspended_assets=set(body.constraints.get("suspended_assets", [])),
        )
    else:
        cfg = ConstraintConfig()

    # Validate constraints
    errors = cfg.validate()
    if errors:
        raise HTTPException(status_code=422, detail="; ".join(errors))

    # -- Compute individual asset stats ─────────────────────────────────────────
    individual_assets = [
        IndividualAssetStat(
            asset=a,
            expected_return=expected_returns.get(a, 0.0),
            volatility=float(np.sqrt(cov_matrix.get(a, {}).get(a, 0.0))),
        )
        for a in assets_sorted
    ]

    # -- Determine target return range ──────────────────────────────────────────
    from cquant.portfolio_opt.mean_variance import MeanVarianceOptimizer

    optimizer = MeanVarianceOptimizer(risk_free_rate=body.risk_free_rate)

    # Determine feasible return range from individual asset returns
    mu_arr = np.array([expected_returns[a] for a in assets_sorted])
    min_ret = float(mu_arr.min())
    max_ret = float(mu_arr.max())

    # Clamp range to something feasible
    target_returns = np.linspace(min_ret, max_ret, body.n_points)

    # -- Compute frontier points ────────────────────────────────────────────────
    frontier_points: list[FrontierPoint] = []

    from dataclasses import replace
    for t_ret in target_returns:
        point_cfg = replace(cfg, target_return=float(t_ret))
        try:
            result = optimizer.optimize(
                expected_returns=expected_returns,
                covariance=cov_matrix,
                constraints=point_cfg,
            )
            vol = result.expected_volatility
            ret = result.expected_return
            sharpe = (ret - body.risk_free_rate) / vol if vol > 1e-10 else 0.0
            frontier_points.append(FrontierPoint(
                expected_return=ret,
                volatility=vol,
                sharpe=sharpe,
                weights=result.weights,
            ))
        except Exception:
            logger.debug("Frontier point infeasible for target_return=%.4f", t_ret, exc_info=True)
            continue

    if not frontier_points:
        raise HTTPException(status_code=422, detail="No feasible frontier points found")

    # -- Find special points ────────────────────────────────────────────────────
    min_var_point = min(frontier_points, key=lambda p: p.volatility)
    max_sharpe_point = max(frontier_points, key=lambda p: p.sharpe)

    return {
        "points": [p.model_dump() for p in frontier_points],
        "min_variance_point": min_var_point.model_dump(),
        "max_sharpe_point": max_sharpe_point.model_dump(),
        "individual_assets": [a.model_dump() for a in individual_assets],
    }
