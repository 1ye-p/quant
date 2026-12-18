"""cquant.backtest_vector.engine_rust — R2 Rust engine-loop integration.

``CQUANT_RUST_ENGINE=1`` routes ``VectorBacktestEngine._run_impl`` through
the Rust ``cquant_py.engine_loop`` kernel: the full day loop (sizing modes,
regime three-state, pre-trade policy chain, five-fold forced-exit state
machine, NAV estimation) plus the R1.5 fill kernel, in one call.

Division of labour (task card docs/plans/2026-12-06-r2-engine-loop.md):

- Python precomputes everything that must stay in Python/Polars:
  per-rebalance-day signal lists (S59 — strategy rolling kernels are
  1-ULP sensitive), the regime scale timeline (stateful ``evaluate``
  consumed in rebalance order), and the ATR matrix (S43 — Polars
  ``rolling_mean`` over the full frame; the daily per-asset value at row
  T equals the oracle's prefix-filtered recompute bit-for-bit because
  the window is causal).
- Rust runs the state machines + fill loop and returns the weights rows,
  fills, snapshots, exit log, decisions and state-sync vectors.
- Python reassembles the ``BacktestResult`` through the SAME helpers the
  oracle path uses (``_compute_returns_from_nav``,
  ``_compute_benchmark_returns``, ``_build_net_returns``,
  ``_build_regime_scale_history``) so post-processing is shared code.

Declines are honest: any spec surface the Rust side cannot represent
bit-exactly (custom sizers/optimizers/policies, cooperative
cancellation) falls back to the Python oracle with a logged reason and
a probeable status (``last_dispatch_status``) — gates assert engagement
instead of passing vacuously through a silent fallback.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import numpy as np
import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.fill_simulator import AShareFillSimulator
from cquant.core.enums import EngineType

if TYPE_CHECKING:
    from cquant.backtest_vector.engine import BacktestResult, BacktestSpec, VectorBacktestEngine

logger = logging.getLogger(__name__)

_RUST_ENGINE_ENV = "CQUANT_RUST_ENGINE"
_RUST_ENGINE_TRUTHY = ("1", "true", "yes", "on")

# Probe for gates: "off" | "rust" | "declined:<reason>" | "" (never called).
_LAST_STATUS = {"status": ""}


def last_dispatch_status() -> str:
    """What the most recent ``try_rust_engine`` call decided (gate probe)."""
    return _LAST_STATUS["status"]


def rust_engine_requested() -> bool:
    """True when CQUANT_RUST_ENGINE selects the Rust engine for this process.

    Fails loud (G5) when the flag is set but the extension is missing or
    stale — never silently falls back (same contract as the R1 fill flag).
    """
    flag = os.environ.get(_RUST_ENGINE_ENV, "").strip().lower()
    if flag not in _RUST_ENGINE_TRUTHY:
        return False
    try:
        import cquant_py  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            f"{_RUST_ENGINE_ENV}=1 but the cquant_py Rust extension is not "
            "importable. Build it with: conda run -n cQuanty maturin develop "
            "--release --manifest-path rust/crates/cquant-py/Cargo.toml. "
            "Refusing to silently fall back to the Python engine."
        ) from exc
    if not hasattr(cquant_py, "engine_loop"):
        raise RuntimeError(
            f"{_RUST_ENGINE_ENV}=1 but cquant_py lacks engine_loop (stale "
            "wheel) — rebuild via maturin develop."
        )
    return True


# ---------------------------------------------------------------------------
# Spec surface compatibility (exact types — subclasses decline)
# ---------------------------------------------------------------------------

def _serialize_policies(policies: list) -> list[dict] | None:
    """Serialize the policy chain for the Rust kernel.

    Exact-type matching only: scripted/custom subclasses may override any
    method, so they stay on the Python oracle. Returns None (→ decline)
    on any unported type.
    """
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

    out: list[dict] = []
    for p in policies:
        t = type(p)
        if t is FixedStopLossPolicy:
            out.append({"type": "fixed_stop_loss", "stop_pct": float(p._stop_pct),
                        "exit_fraction": float(p._exit_fraction)})
        elif t is TrailingStopLossPolicy:
            out.append({"type": "trailing_stop_loss", "trail_pct": float(p._trail_pct),
                        "exit_fraction": float(p._exit_fraction)})
        elif t is ATRStopLossPolicy:
            out.append({"type": "atr_stop_loss", "n_atr": float(p._n_atr),
                        "exit_fraction": float(p._exit_fraction)})
        elif t is GlobalStopPolicy:
            out.append({
                "type": "global_stop",
                "stop_loss_pct": (None if p._stop_loss_pct is None
                                  else float(p._stop_loss_pct)),
                "take_profit_pct": (None if p._take_profit_pct is None
                                    else float(p._take_profit_pct)),
                "stop_loss_tiers": p._stop_loss_tiers,
                "take_profit_tiers": p._take_profit_tiers,
                "tier_rearm_buffer": float(p._tier_rearm_buffer),
            })
        elif t is DrawdownBreakerPolicy:
            out.append({"type": "drawdown_breaker", "max_drawdown": float(p._max_dd),
                        "levels": p._levels})
        elif t is LeverageLimitPolicy:
            out.append({"type": "leverage_limit",
                        "max_gross_leverage": float(p._max_leverage)})
        elif t is PositionLimitPolicy:
            out.append({"type": "position_limit",
                        "max_position_pct": float(p._max_pct)})
        elif t is SectorLimitPolicy:
            out.append({"type": "sector_limit", "max_sector_pct": float(p._max_pct),
                        "sector_map": dict(p._sector_map)})
        elif t is MaxHoldingDaysPolicy:
            out.append({"type": "max_holding_days", "max_days": int(p._max_days)})
        elif t is FactorExposureLimitPolicy:
            out.append({"type": "factor_exposure_limit",
                        "factor_limits": {str(k): float(v) for k, v in p._limits.items()}})
        else:
            return None
    return out


def _sizing_mode_json(spec: "BacktestSpec") -> str | None:
    import json

    from cquant.riskguard.sizers.equal_weight import EqualWeightSizer

    if spec.sizer is None:
        return json.dumps({"mode": "default"})
    if type(spec.sizer) is EqualWeightSizer:
        return json.dumps({"mode": "equal_weight",
                           "allow_short": bool(spec.sizer._allow_short)})
    return None


# ---------------------------------------------------------------------------
# ATR precompute (S43) — full-frame rolling, aligned to the bridge layout
# ---------------------------------------------------------------------------

def _precompute_atr_flat(
    prices: pl.DataFrame,
    uniq_epoch: list[int],
    categories: list[str],
    n: int = 14,
) -> np.ndarray:
    """Dense [n_dates × n_assets] ATR matrix (raveled), NaN = null.

    Same Polars expressions as ``compute_atr`` over the full frame; the
    value at row T equals the oracle's daily ``filter(<= T)`` recompute
    bit-for-bit (causal rolling window, same kernel, same rows).
    """
    import numpy as np

    if prices.is_empty() or "high" not in prices.columns:
        return np.full(len(uniq_epoch) * len(categories), np.nan)

    df = (
        prices.select(["asset_id", "trade_date", "high", "low", "close"])
        .sort(["asset_id", "trade_date"])
        .with_columns(
            pl.col("close").shift(1).over("asset_id").alias("_prev_close"),
        )
        .with_columns(
            (pl.col("high") - pl.col("low")).alias("_hl"),
            (pl.col("high") - pl.col("_prev_close")).abs().alias("_hc"),
            (pl.col("low") - pl.col("_prev_close")).abs().alias("_lc"),
        )
        .with_columns(pl.max_horizontal(["_hl", "_hc", "_lc"]).alias("_tr"))
        .with_columns(
            pl.col("_tr").rolling_mean(window_size=n).over("asset_id").alias("_atr")
        )
    )

    mat = np.full((len(uniq_epoch), len(categories)), np.nan, dtype=np.float64)
    date_df = pl.DataFrame({"__d": uniq_epoch, "__di": range(len(uniq_epoch))})
    cat_df = pl.DataFrame({"asset_id": categories, "__ai": range(len(categories))})
    coded = (
        df.select(
            "asset_id",
            pl.col("trade_date").cast(pl.Int32).alias("__d"),
            pl.col("_atr").cast(pl.Float64),
        )
        .join(date_df, on="__d", maintain_order="left")
        .join(cat_df, on="asset_id", maintain_order="left")
    )
    di = coded["__di"].to_numpy()
    ai = coded["__ai"].to_numpy()
    vals = coded["_atr"].to_numpy()
    ok = (~np.isnan(di)) & (~np.isnan(ai))
    mat[di[ok].astype(np.int64), ai[ok].astype(np.int64)] = vals[ok]
    return mat.ravel()


# ---------------------------------------------------------------------------
# Dispatch entry (called at the top of _run_impl)
# ---------------------------------------------------------------------------

_EPOCH = date(1970, 1, 1)


def _to_epoch(days: pl.Series) -> np.ndarray:
    return days.cast(pl.Int32).to_numpy()


def _from_epoch(v) -> date:
    return _EPOCH + timedelta(days=int(v))


def try_rust_engine(
    engine: "VectorBacktestEngine",
    spec: "BacktestSpec",
    run_id: str,
    started_at: datetime,
) -> "BacktestResult | None":
    """Run the backtest on the Rust engine loop, or None to fall through.

    Never raises for surface incompatibilities (returns None with a
    logged reason); propagates engine-path errors (S60/S61 semantics are
    the caller ``run()``'s wrappers, identical for both paths).
    """
    if not rust_engine_requested():
        _LAST_STATUS["status"] = "off"
        return None

    if spec.cancel_event is not None:
        _LAST_STATUS["status"] = "declined:cancel_event"
        logger.info(
            "CQUANT_RUST_ENGINE=1 ignored for cancellable run (cooperative "
            "cancel checkpoints live in the Python day loop); using the "
            "Python oracle path."
        )
        return None

    sizing_mode_json = _sizing_mode_json(spec)
    if sizing_mode_json is None:
        _LAST_STATUS["status"] = "declined:sizer"
        logger.info(
            "CQUANT_RUST_ENGINE=1 declined: sizer %r is not Rust-representable; "
            "using the Python oracle path.",
            type(spec.sizer).__name__,
        )
        return None

    if spec.optimizer is not None:
        _LAST_STATUS["status"] = "declined:optimizer"
        logger.info(
            "CQUANT_RUST_ENGINE=1 declined: spec.optimizer requires Python "
            "callbacks; using the Python oracle path."
        )
        return None

    policies_json_list = _serialize_policies(spec.risk_policies)
    if policies_json_list is None:
        _LAST_STATUS["status"] = "declined:policy"
        logger.info(
            "CQUANT_RUST_ENGINE=1 declined: risk policy chain contains a "
            "non-ported type; using the Python oracle path."
        )
        return None

    import json

    import cquant_py

    from cquant.backtest_vector.engine import _emit_stage

    # --- data prep: verbatim _run_impl prologue (warmup window, S62) ---
    warmup = max(int(getattr(spec, "warmup_days", 0) or 0), 0)
    if warmup > 0:
        pre_dates = sorted(
            spec.prices.filter(pl.col("trade_date") < spec.start_date)[
                "trade_date"
            ].unique().to_list()
        )
        warmup_start = (
            pre_dates[-min(warmup, len(pre_dates))] if pre_dates else spec.start_date
        )
        prices = spec.prices.filter(
            (pl.col("trade_date") >= warmup_start)
            & (pl.col("trade_date") <= spec.end_date)
        ).sort(["trade_date", "asset_id"])
    else:
        prices = spec.prices.filter(
            (pl.col("trade_date") >= spec.start_date)
            & (pl.col("trade_date") <= spec.end_date)
        ).sort(["trade_date", "asset_id"])

    if prices.is_empty():
        raise ValueError("No price data in the specified date range")

    all_dates = sorted(prices["trade_date"].unique().to_list())
    trade_dates = [d for d in all_dates if d >= spec.start_date]
    ctx_dates = prices.get_column("trade_date")

    if "is_suspended" in prices.columns:
        prices = engine._with_prev_close(prices).rechunk()
        ctx_dates = prices.get_column("trade_date")

    # --- rebalance calendar (S05, same code as the oracle) ---
    is_rebalance: list[bool] = []
    for i, td in enumerate(trade_dates):
        prev_date = trade_dates[i - 1] if i > 0 else None
        is_rebalance.append(
            engine._is_rebalance_date(td, prev_date, spec.rebalance_frequency)
        )
    rebalance_days = [td for td, rb in zip(trade_dates, is_rebalance) if rb]

    # R3-P1: single-pass tradability + suspended-today precompute over the
    # rebalance calendar (bit-identical to the per-day filters it replaces —
    # see engine.DayCtxCache); consumed by _generate_day_signals below.
    day_ctx = (
        engine._precompute_day_ctx(prices, rebalance_days)
        if "is_suspended" in prices.columns
        else None
    )

    # R3-P2: per-day features partitions for opt-in strategies (bit-identical
    # to the per-day benchmark strip + day filter — see engine.FeaturesCtxCache).
    features_ctx = (
        engine._precompute_features_ctx(spec.features, spec.benchmark_asset_id)
        if spec.features is not None
        and getattr(spec.strategy, "uses_features_by_date", False)
        else None
    )
    # R3-P3: run-level price indicator precompute for opt-in strategies —
    # same helper / same contract as the Python oracle path (this frame here
    # is finalized: window + warmup + prev_close rechunk above).
    price_ctx = engine._build_price_ctx(spec, prices)

    # --- signal precompute (per rebalance day, state-free) ---
    _emit_stage(spec, "signals")
    sig_assets: list[str] = []
    sig_strengths: list[float] = []
    sig_directions: list[int] = []
    sig_offsets: list[int] = [0]
    details: list = []
    missing_factors: set[str] = set()
    need_directions = '"equal_weight"' in sizing_mode_json

    for td in rebalance_days:
        _ctx, signals = engine._generate_day_signals(
            spec, prices, td, ctx_dates, day_ctx=day_ctx, features_ctx=features_ctx,
            price_ctx=price_ctx,
        )
        # B2 read-after-clear capture (verbatim oracle block)
        detail = getattr(spec.strategy, "last_score_detail", None)
        if hasattr(spec.strategy, "last_score_detail"):
            spec.strategy.last_score_detail = None
        for _mf in getattr(spec.strategy, "missing_factors", None) or []:
            missing_factors.add(_mf)
        details.append(detail)

        assets = signals["asset_id"].to_list() if not signals.is_empty() else []
        strengths = (
            signals["strength"].cast(pl.Float64).to_list()
            if not signals.is_empty() else []
        )
        if need_directions and assets:
            dir_map = {"long": 0, "short": 1}
            directions = [
                dir_map.get(d, 2 if d is not None else 3)
                for d in signals["direction"].to_list()
            ]
        else:
            directions = [0] * len(assets)
        sig_assets.extend(assets)
        sig_strengths.extend(float("nan") if s is None else float(s) for s in strengths)
        sig_directions.extend(directions)
        sig_offsets.append(len(sig_assets))

    # --- regime timeline (stateful evaluate consumed in rebalance order) ---
    regime_scales: list[float] = []
    regime_desired: dict[date, float] = {}
    if spec.regime_sm is not None:
        for td in rebalance_days:
            rr = spec.regime_sm.evaluate(td)  # type: ignore[attr-defined]
            regime_desired[td] = rr.position_scale
            regime_scales.append(float(rr.position_scale))
            for w in rr.warnings:
                logger.warning("regime %s: %s", td, w)

    # --- ATR matrix (only when an ATR policy is in the chain) ---
    from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy

    has_atr = any(type(p) is ATRStopLossPolicy for p in spec.risk_policies)

    # --- fill config: reuse AShareFillSimulator's exact construction ---
    max_volume_pct = spec.extra.get("max_volume_pct", 0.1)
    fill_sim = AShareFillSimulator(
        cost_model=spec.cost_model, max_volume_pct=max_volume_pct
    )
    from cquant.market_calendar import load_market_config

    mc = load_market_config(fill_sim._market) or {}
    pl_cfg = mc.get("price_limits", {})
    der = mc.get("derivation", {})
    fill_config = {
        "granularity": "daily",
        "max_volume_pct": fill_sim._max_volume_pct,
        "cost": {
            "commission_rate": str(fill_sim._cost_model.commission_rate),
            "min_commission": str(fill_sim._cost_model.min_commission),
            "stamp_duty_rate": str(fill_sim._cost_model.stamp_duty_rate),
            "stamp_duty_side": str(fill_sim._cost_model.stamp_duty_side),
            "slippage_rate": str(fill_sim._cost_model.slippage_rate),
        },
        "limits": {
            "main_board": float(pl_cfg.get("main_board", {}).get("up", 0.10)),
            "chinext": float(pl_cfg.get("chinext", {}).get("up", 0.20)),
            "star": float(pl_cfg.get("star", {}).get("up", 0.20)),
            "st": float(pl_cfg.get("st", {}).get("up", 0.05)),
            "limit_tolerance": float(der.get("limit_tolerance", 0.99)),
        },
    }
    cm = spec.cost_model or CostModel.for_cn()
    est_cost_rate = (
        float(cm.commission_rate) * 2
        + float(cm.stamp_duty_rate) * 0.5
        + float(cm.slippage_rate)
    )

    # --- price raw rows (same bridge contract as fill_simulator) ---
    for key in ("trade_date", "asset_id"):
        if prices[key].null_count():
            raise ValueError(
                f"engine_rust: prices column {key!r} contains nulls — row keys "
                "must be non-null"
            )
    uniq_dates = prices["trade_date"].unique().sort().cast(pl.Int32).to_numpy()
    row_dates = prices["trade_date"].cast(pl.Int32).to_numpy()
    asset_cat = prices["asset_id"].cast(pl.Categorical)
    row_codes = np.ascontiguousarray(
        asset_cat.to_physical().to_numpy(), dtype=np.uint32)
    categories = asset_cat.cat.get_categories().to_list()

    def _raw_col(name: str, default: float):
        if name in prices.columns:
            s = prices[name].cast(pl.Float64)
            vals = np.ascontiguousarray(s.to_numpy(), dtype=np.float64)
            if s.null_count():
                return vals, s.is_null().to_numpy()
            return vals, None
        return np.full(prices.height, default, dtype=np.float64), None

    open_v, open_n = _raw_col("open", 0.0)
    high_v, high_n = _raw_col("high", 0.0)
    low_v, low_n = _raw_col("low", 0.0)
    close_v, close_n = _raw_col("close", 0.0)
    volume_v, volume_n = _raw_col("volume", 0.0)
    adj_v, adj_n = _raw_col("adj_factor", 1.0)

    atr_flat = (
        _precompute_atr_flat(prices, uniq_dates.tolist(), categories)
        if has_atr
        else None
    )

    # --- the one big call ---
    _emit_stage(spec, "fills")
    out = cquant_py.engine_loop(
        np.ascontiguousarray(_to_epoch(pl.Series(trade_dates)), dtype=np.int32),
        np.ascontiguousarray(np.array(is_rebalance, dtype=bool)),
        np.ascontiguousarray(np.array(sig_offsets, dtype=np.uint32)),
        sig_assets,
        np.ascontiguousarray(np.array(sig_strengths, dtype=np.float64)),
        np.ascontiguousarray(np.array(sig_directions, dtype=np.uint8)),
        sizing_mode_json,
        np.ascontiguousarray(np.array(regime_scales, dtype=np.float64)),
        json.dumps(policies_json_list),
        float(spec.initial_cash),
        est_cost_rate,
        spec.strategy.strategy_id,
        atr_flat,
        uniq_dates,
        row_dates,
        row_codes,
        categories,
        open_v, open_n,
        high_v, high_n,
        low_v, low_n,
        close_v, close_n,
        volume_v, volume_n,
        adj_v, adj_n,
        json.dumps(fill_config),
    )
    _LAST_STATUS["status"] = "rust"

    # --- S60: zero signal rows → the oracle's explicit error ---
    if len(out["weights_trade_date"]) == 0:
        from cquant.backtest_vector.engine import StrategyProducedNoSignalsError

        raise StrategyProducedNoSignalsError(
            f"策略在窗口 {spec.start_date}~{spec.end_date} 内未产生信号"
            "（常见原因：①因子数据未覆盖该窗口 ②策略门槛条件未满足）"
        )

    # --- reassemble the BacktestResult (shared post-processing) ---
    weights_df = pl.DataFrame({
        "trade_date": pl.Series(out["weights_trade_date"]).cast(pl.Date),
        "asset_id": pl.Series(out["weights_asset_id"], dtype=pl.Utf8),
        "target_weight": np.asarray(out["weights_target_weight"], dtype=np.float64),
    })

    if len(out["fills_asset_id"]) == 0:
        fills_df = fill_sim._empty_fills()
    else:
        fills_df = pl.DataFrame({
            "trade_date": pl.Series(out["fills_trade_date"]).cast(pl.Date),
            "asset_id": pl.Series(out["fills_asset_id"], dtype=pl.Utf8),
            "side": pl.Series(out["fills_side"], dtype=pl.Utf8),
            "qty": pl.Series(np.asarray(out["fills_qty"], dtype=np.int64)),
            "price": np.asarray(out["fills_price"], dtype=np.float64),
            "notional": np.asarray(out["fills_notional"], dtype=np.float64),
            "commission": np.asarray(out["fills_commission"], dtype=np.float64),
            "stamp_duty": np.asarray(out["fills_stamp_duty"], dtype=np.float64),
            "slippage": np.asarray(out["fills_slippage"], dtype=np.float64),
            "total_cost": np.asarray(out["fills_total_cost"], dtype=np.float64),
            "raw_close": np.asarray(out["fills_raw_close"], dtype=np.float64),
        })
    snapshots_df = pl.DataFrame({
        "trade_date": pl.Series(out["snap_trade_date"]).cast(pl.Date),
        "cash": np.asarray(out["snap_cash"], dtype=np.float64),
        "nav": np.asarray(out["snap_nav"], dtype=np.float64),
        "positions_count": pl.Series(
            np.asarray(out["snap_positions_count"], dtype=np.int64)),
        # Python-oracle dtype quirk: zero-fill runs infer Int64 (see
        # fill_simulator._simulate_rust for the rationale).
        "gross_exposure": (
            np.zeros(len(out["snap_trade_date"]), dtype=np.int64)
            if len(out["fills_asset_id"]) == 0
            else np.asarray(out["snap_gross_exposure"], dtype=np.float64)
        ),
    })

    regime_scale_history = engine._build_regime_scale_history(
        snapshots_df, regime_desired
    )
    port_returns = engine._compute_returns_from_nav(snapshots_df, spec)
    benchmark_returns = engine._compute_benchmark_returns(port_returns, spec)

    total_fills = len(fills_df) if not fills_df.is_empty() else 0
    from cquant.backtest_vector.metrics import (
        compute_metrics,
        infer_periods_per_year,
    )

    periods_per_year = infer_periods_per_year(port_returns["trade_date"])
    metrics = compute_metrics(
        port_returns["portfolio_return"],
        risk_free_rate=0.0,
        trading_days_per_year=periods_per_year,
        benchmark_returns=benchmark_returns,
        total_fills=total_fills,
    )

    completed_at = datetime.now(tz=timezone.utc)
    net_returns = engine._build_net_returns(port_returns, spec)

    pretrade_decisions = [
        {
            "decision_id": str(uuid.uuid4()),
            "trade_date": _from_epoch(td),
            "strategy_id": spec.strategy.strategy_id,
            "asset_id": asset,
            "requested_qty": rq,
            "approved_qty": aq,
            "decision": dec,
            "reasons": list(reasons),
            "policy_names": list(pns),
        }
        for td, asset, rq, aq, dec, reasons, pns in zip(
            out["dec_trade_date"], out["dec_asset_id"], out["dec_requested_qty"],
            out["dec_approved_qty"], out["dec_decision"], out["dec_reasons"],
            out["dec_policy_names"],
        )
    ]

    forced_exit_log = [
        {
            "date": _from_epoch(td),
            "asset_id": asset,
            "reason": reason,
            "urgency": urgency,
            "entry_price": ep,
            "exit_price": cp,
            "loss_pct": lp,
        }
        for td, asset, reason, urgency, ep, cp, lp in zip(
            out["fe_trade_date"], out["fe_asset_id"], out["fe_reason"],
            out["fe_urgency"], out["fe_entry_price"], out["fe_exit_price"],
            out["fe_loss_pct"],
        )
    ]

    # signal_details: Rust supplies prev/new state in rebalance order;
    # the strategy detail snapshots come from the precompute above.
    po, pa = out["sd_prev_offsets"], out["sd_prev_assets"]
    no, na = out["sd_new_offsets"], out["sd_new_assets"]
    signal_detail_log = []
    for k, td in enumerate(rebalance_days):
        prev_pairs = list(zip(pa[po[k]:po[k + 1]], out["sd_prev_weights"][po[k]:po[k + 1]]))
        new_pairs = list(zip(na[no[k]:no[k + 1]], out["sd_new_weights"][no[k]:no[k + 1]]))
        signal_detail_log.append({
            "trade_date": td,
            "detail": details[k] if k < len(details) else None,
            "prev_weights": dict(prev_pairs),
            "new_weights": dict(new_pairs),
        })

    # --- policy-instance state sync (post-run get_state parity) ---
    from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy as _ATRP
    from cquant.riskguard.policies.stop_loss import TrailingStopLossPolicy as _TSLP

    for p in spec.risk_policies:
        if type(p) is _TSLP:
            # Replicate the pre-trade evaluate peak pollution (the oracle's
            # evaluate writes peak 0.0 for every evaluated asset because the
            # engine never passes a price).
            for aid in out["trailing_pollution_order"]:
                if aid not in p._peak_prices:
                    p._peak_prices[aid] = 0.0
                else:
                    p._peak_prices[aid] = max(p._peak_prices[aid], 0.0)
        elif type(p) is _ATRP:
            p._last_atr_values = dict(
                zip(out["final_atr_assets"], out["final_atr_values"])
            )

    from cquant.backtest_vector.engine import BacktestResult

    return BacktestResult(
        run_id=run_id,
        engine=EngineType.VECTOR,
        strategy_id=spec.strategy.strategy_id,
        spec=spec,
        metrics=metrics,
        portfolio_returns=port_returns,
        net_returns=net_returns,
        positions=weights_df,
        fills=fills_df,
        started_at=started_at,
        completed_at=completed_at,
        pretrade_decisions=pretrade_decisions,
        rebalance_dates=list(rebalance_days),
        forced_exits=forced_exit_log,
        regime_scale_history=regime_scale_history,
        signal_details=signal_detail_log,
        missing_factors=sorted(missing_factors),
    )
