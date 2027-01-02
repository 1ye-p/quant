"""cquant.backtest_vector.fill_simulator — A-share fill simulation engine.

Simulates realistic order execution with A-share market constraints:
- Price limit (涨跌停): bars beyond the limit band (rules-layer
  ``detect_limit``) block BOTH buy and sell sides
- Suspension (停牌): NOT enforced at this layer — the market_calendar
  rules layer receives no suspension lookup here; suspension visibility
  is the engine-side tradability layer's job (S52/S53)
- T+1 settlement: shares bought today cannot be sold until tomorrow
- Lot size (手数): orders must be multiples of 100 shares
- Tick size: price must be multiples of 0.01

Tradability source of truth (R0-G1 / S15 convergence): the
``cquant.market_calendar`` rules layer is the ONLY path; construction
fails loud if it cannot be loaded.

Produces real fills with commission, stamp duty, and slippage costs.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.core.enums import TradabilityReason
from cquant.core.jobs import JobCancelledError
from cquant.market_calendar.rules.base import TradabilityResult

if TYPE_CHECKING:
    # Q1: threading 仅为注解名（cancel_event: "threading.Event | None" 引号注解；
    # R0 冻结区零行为修复 —— TYPE_CHECKING 分支运行时不执行）。
    import threading

logger = logging.getLogger(__name__)

# A-share constants
_LOT_SIZE = 100
_TICK_SIZE = Decimal("0.01")

# C2 (fill 拒单可见性): policy_name → tags 汇总用的稳定分类 slug。
# 精确拒因（suspended / limit_up / …）留在 meta_alert_history 的 message 里。
_REJECTION_CATEGORIES = {
    "tradability": "untradable",
    "T+1": "t_plus_1",
    "price_validity": "price_validity",
}

# R1 Rust fill kernel feature flag (default OFF). When enabled, the day loop
# runs in the Rust kernel (bit-exact port, enforced by
# python/tests/unit/test_rust_fill_parity.py); this Python implementation
# stays the normative oracle and fallback.
_RUST_FILL_ENV = "CQUANT_RUST_FILL"
_RUST_FILL_TRUTHY = ("1", "true", "yes", "on")


def rust_fill_requested() -> bool:
    """True when CQUANT_RUST_FILL selects the Rust kernel for this process.

    Fails loud (G5) when the flag is set but the extension is missing or
    stale — never silently falls back to the Python path, which would make
    runs depend on the build environment (same class of bug as the S15
    dual-tradability-path issue fixed by R0-G1).
    """
    flag = os.environ.get(_RUST_FILL_ENV, "").strip().lower()
    if flag not in _RUST_FILL_TRUTHY:
        return False
    try:
        import cquant_py  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            f"{_RUST_FILL_ENV}=1 but the cquant_py Rust extension is not "
            "importable. Build it with: cd rust && conda run -n cQuanty "
            "maturin develop --release. Refusing to silently fall back to "
            "the Python path."
        ) from exc
    if not hasattr(cquant_py, "fill_simulate"):
        raise RuntimeError(
            f"{_RUST_FILL_ENV}=1 but cquant_py lacks fill_simulate (stale "
            "wheel) — rebuild via maturin develop."
        )
    return True


@dataclass
class FillRecord:
    """A single order fill."""
    trade_date: date
    asset_id: str
    side: str  # "buy" or "sell"
    qty: int
    price: float
    notional: float
    commission: float
    stamp_duty: float
    slippage: float
    total_cost: float


class _ArrayPriceLookup:
    """Columnar price lookup — array-backed twin of the legacy dict lookup.

    Introduced by P2b (2026-10-06, design 2026-08-09 v2.0 方案 A 阶段 1).
    Replaces the per-row Python dict build (``_build_price_lookup``) with
    Polars/NumPy columnar construction; the day-loop algorithm is unchanged
    and talks to this structure through the same accessor semantics:

    - absent (trade_date, asset_id) → same defaults as ``dict.get(..., {})``
      (price 0.0, not suspended, no prev_close …);
    - per-field null/zero coercion identical to the dict path
      (open/high/low/close/volume: null → 0.0; adj_factor: null **or 0** → 1.0);
    - ``prev_close`` = close of the previous *available* row per asset;
      first row per asset = its own close.

    The legacy dict implementation is retained as ``AShareFillSimulator.
    _build_price_lookup`` + ``simulate_reference`` and serves as the parity
    oracle (do not remove).
    """

    __slots__ = (
        "dates", "date_idx", "asset_ids", "asset_idx",
        "_mats", "present", "is_suspended",
    )

    def __init__(self, dates, date_idx, asset_ids, asset_idx, mats, present, is_suspended):
        self.dates = dates
        self.date_idx = date_idx
        self.asset_ids = asset_ids
        self.asset_idx = asset_idx
        self._mats = mats  # field -> np.ndarray [n_dates, n_assets] (float64)
        self.present = present  # bool [n_dates, n_assets]
        self.is_suspended = is_suspended  # bool [n_dates, n_assets]

    @classmethod
    def build(cls, prices: pl.DataFrame, suspension_col: str) -> "_ArrayPriceLookup":
        import numpy as np

        n = prices.height
        asset_ids: list[str] = prices["asset_id"].unique().sort().to_list()
        dates: list[date] = prices["trade_date"].unique().sort().to_list()
        asset_idx = {a: i for i, a in enumerate(asset_ids)}
        date_idx = {d: i for i, d in enumerate(dates)}
        n_dates, n_assets = len(dates), len(asset_ids)

        # Row → (date, asset) matrix coordinates via hash joins (Rust-side,
        # no per-row Python). maintain_order="left" is *load-bearing*: the
        # resulting __di/__ai arrays must stay aligned with per-column
        # ``to_numpy()`` reads taken in frame order.
        coded = prices.select("trade_date", "asset_id")
        coded = coded.join(
            pl.DataFrame({"trade_date": dates, "__di": range(n_dates)}),
            on="trade_date", maintain_order="left",
        ).join(
            pl.DataFrame({"asset_id": asset_ids, "__ai": range(n_assets)}),
            on="asset_id", maintain_order="left",
        )
        di = coded["__di"].to_numpy()
        ai = coded["__ai"].to_numpy()

        def _field(name: str, default: float, zero_to: float | None = None) -> np.ndarray:
            """Columnar twin of ``float(row.get(name, default) or default)``.

            zero_to: when set, a *zero or null* value coerces to it (only
            adj_factor uses 0 → 1.0; the OHLCV fields map 0 → 0, a no-op).
            """
            if name in prices.columns:
                vals = prices[name].cast(pl.Float64).fill_null(default).to_numpy().copy()
                if zero_to is not None:
                    vals[vals == 0.0] = zero_to
            else:
                vals = np.full(n, default, dtype=np.float64)
            mat = np.zeros((n_dates, n_assets), dtype=np.float64)
            mat[di, ai] = vals  # last write wins — same as dict overwrite
            return mat

        mats = {
            "open": _field("open", 0.0),
            "high": _field("high", 0.0),
            "low": _field("low", 0.0),
            "close": _field("close", 0.0),
            "volume": _field("volume", 0.0),
            "adj_factor": _field("adj_factor", 1.0, zero_to=1.0),
        }

        # prev_close: previous *available* row's close per asset; first row
        # per asset = own close. Same semantics as the dict path's per-asset
        # sorted forward walk. Vectorized: stable sort by (asset, date), then
        # shift-by-one within each asset run.
        close_flat = mats["close"][di, ai]
        order = np.lexsort((di, ai))  # stable: preserves row order on ties
        s_ai = ai[order]
        s_close = close_flat[order]
        prev_sorted = np.empty(n, dtype=np.float64)
        prev_sorted[0] = s_close[0]
        if n > 1:
            same_asset = s_ai[1:] == s_ai[:-1]
            prev_sorted[1:] = np.where(same_asset, s_close[:-1], s_close[1:])
        prev_mat = np.zeros((n_dates, n_assets), dtype=np.float64)
        prev_mat[di, ai] = prev_sorted[np.argsort(order, kind="stable")]
        mats["prev_close"] = prev_mat

        if suspension_col in prices.columns:
            susp = prices[suspension_col].fill_null(False).cast(pl.Boolean).to_numpy()
        else:
            susp = np.zeros(n, dtype=bool)
        susp_mat = np.zeros((n_dates, n_assets), dtype=bool)
        susp_mat[di, ai] = susp

        present = np.zeros((n_dates, n_assets), dtype=bool)
        present[di, ai] = True

        return cls(dates, date_idx, asset_ids, asset_idx, mats, present, susp_mat)

    def get_price(self, td: date, asset_id: str, field: str = "close") -> float:
        di = self.date_idx.get(td)
        if di is None:
            return 0.0
        ai = self.asset_idx.get(asset_id)
        if ai is None or not self.present[di, ai]:
            return 0.0
        return float(self._mats[field][di, ai])

    def is_suspended_at(self, td: date, asset_id: str) -> bool:
        di = self.date_idx.get(td)
        if di is None:
            return False
        ai = self.asset_idx.get(asset_id)
        if ai is None or not self.present[di, ai]:
            return False
        return bool(self.is_suspended[di, ai])

    def row(self, td: date, asset_id: str) -> dict | None:
        """8-field row dict (or None when absent) — same shape the legacy
        dict lookup stored per (td, asset_id) key."""
        di = self.date_idx.get(td)
        if di is None:
            return None
        ai = self.asset_idx.get(asset_id)
        if ai is None or not self.present[di, ai]:
            return None
        return {
            "open": float(self._mats["open"][di, ai]),
            "high": float(self._mats["high"][di, ai]),
            "low": float(self._mats["low"][di, ai]),
            "close": float(self._mats["close"][di, ai]),
            "volume": float(self._mats["volume"][di, ai]),
            "is_suspended": bool(self.is_suspended[di, ai]),
            "adj_factor": float(self._mats["adj_factor"][di, ai]),
            "prev_close": float(self._mats["prev_close"][di, ai]),
        }


class AShareFillSimulator:
    """Simulates A-share order execution with market constraints.

    Usage::

        sim = AShareFillSimulator(cost_model=CostModel.for_cn())
        fills = sim.simulate(
            target_weights=weights_df,
            prices=prices_df,
            initial_cash=Decimal("1000000"),
        )
    """

    def __init__(
        self,
        cost_model: CostModel | None = None,
        market: str = "CN",
        adj_type: str = "forward",
        catalog=None,
        max_volume_pct: float = 0.1,
        run_id: str | None = None,
    ) -> None:
        self._cost_model = cost_model or CostModel.for_cn()
        self._market = market
        self._adj_type = adj_type  # DEPRECATED: stored but unused; raw_close now captures unadjusted price
        self._catalog = catalog
        self._run_id = run_id
        self._max_volume_pct = max(0.01, min(1.0, max_volume_pct))
        # C2 (fill 拒单可见性): 拒单内存聚合——(policy_name, reason, asset_id)
        # → {decision, count, first_date, last_date}；simulate 结束时一次性
        # 去重落盘（62 日 × 20 资产 × 每日拒单 → ≤ 20·k 行，防刷屏）。
        self._rejection_agg: dict[tuple[str, str, str], dict] = {}
        # R0-G1 (S15 convergence, R0 decision ①A): the market_calendar rules
        # layer is the ONLY tradability path. Import/config failure must fail
        # loud — the former silent legacy fallback made fills depend on the
        # import environment (same input, different fills). The legacy
        # limit_rules band survives only as the engine-side tradability
        # oracle (S53, engine._build_tradability_today) and its GD tests.
        try:
            from cquant.market_calendar import get_market_rules, load_market_config, StatusTracker
            config = load_market_config(market)
            self._rules = get_market_rules(market, config)
            self._status_tracker = StatusTracker()
            self._rules.set_status_tracker(self._status_tracker)
        except Exception as exc:
            raise RuntimeError(
                f"AShareFillSimulator requires market_calendar rules for market "
                f"{market!r} and no longer falls back to legacy limit_rules "
                f"(R0 decision ①A / S15 environment-dependent-fills fix). "
                f"Check that cquant.market_calendar imports cleanly and "
                f"configs/markets/{market.lower()}.yml exists / the market has "
                f"rules registered. Caused by: {exc!r}"
            ) from exc

    def _emit_risk_alert(
        self, policy_name: str, decision: str, reason: str, asset_id: str, trade_date: date
    ) -> None:
        """Record a fill-layer rejection for end-of-run persistence (C2).

        Rejections accumulate in memory and are flushed ONCE at the end of
        :meth:`simulate` (deduped per ``(run, policy, reason, asset)`` —
        a 62-day × 20-asset all-rejected run writes ≤ 20·k aggregated rows
        instead of one row per day per asset) into ``meta_alert_history``,
        the existing risk-alert channel. Matching semantics are untouched:
        call sites and timing are exactly as before — only the recording
        side changed (the former per-event INSERT with a random uuid made
        ``INSERT OR IGNORE`` dead code and flooded the table).

        Without a catalog (standalone/parity usage) this still aggregates
        in memory so :attr:`rejection_summary` stays meaningful; the flush
        is then a no-op.
        """
        key = (policy_name, reason, asset_id)
        entry = self._rejection_agg.get(key)
        if entry is None:
            self._rejection_agg[key] = {
                "decision": decision,
                "count": 1,
                "first_date": trade_date,
                "last_date": trade_date,
            }
        else:
            entry["count"] += 1
            if trade_date < entry["first_date"]:
                entry["first_date"] = trade_date
            if trade_date > entry["last_date"]:
                entry["last_date"] = trade_date

    def _flush_rejection_alerts(self) -> None:
        """Write aggregated rejection rows to ``meta_alert_history`` (C2).

        - Dedup / idempotence: ``alert_id`` is a deterministic hash of
          ``(run_id, policy, reason, asset_id)`` so ``INSERT OR IGNORE``
          genuinely ignores re-flushes and downstream scans can group by
          run (the message also carries the run_id when known).
        - Schema: the channel's existing columns (api_server.
          alert_checker._ensure_tables DDL); CREATE IF NOT EXISTS covers
          backtest-only catalogs where the alert side never ran.
        - G5: flush failures log at error level (never a bare ``pass``) —
          losing the rejection trace must at least be visible in logs;
          the run itself is unaffected (alerts are telemetry, not fills).
        """
        if not self._rejection_agg or not self._catalog:
            return
        run_tag = f", run: {self._run_id}" if self._run_id else ""
        try:
            self._catalog.execute(
                "CREATE TABLE IF NOT EXISTS meta_alert_history ("
                "alert_id     VARCHAR PRIMARY KEY, "
                "rule_id      VARCHAR NOT NULL, "
                "rule_type    VARCHAR NOT NULL, "
                "severity     VARCHAR DEFAULT 'warning', "
                "message      VARCHAR NOT NULL, "
                "triggered_at TIMESTAMP NOT NULL, "
                "read         BOOLEAN DEFAULT FALSE)"
            )
            rows = []
            for (policy_name, reason, asset_id), entry in self._rejection_agg.items():
                digest = hashlib.md5(
                    f"{self._run_id}|{policy_name}|{reason}|{asset_id}".encode()
                ).hexdigest()[:12]
                # C2H (severity 对齐): REJECTED 不再冒用 critical——fill 层
                # 拒单是回测遥测（涨跌停/停牌/T+1 的正常语义），不是运维
                # critical 事件。REJECTED→warning；非 REJECTED 决策（如
                # CLIPPED 削减）→info 分级。
                severity = "warning" if entry["decision"] == "REJECTED" else "info"
                span = (
                    f"{entry['first_date']}"
                    if entry["first_date"] == entry["last_date"]
                    else f"{entry['first_date']}~{entry['last_date']}"
                )
                message = (
                    f"[{entry['decision']}] {policy_name}: {reason} "
                    f"(资产: {asset_id}, 日期: {span}, 次数: {entry['count']}{run_tag})"
                )
                rows.append((
                    f"fr_{digest}",
                    f"fill_{policy_name}",
                    # C2H (通道分离): fill 层拒单用专用 rule_type，不再冒用
                    # risk_breach——运维侧可按通道过滤/分桶；risk_breach
                    # 归还给真风控（riskguard 拦截）。
                    "fill_rejection",
                    severity,
                    message,
                    datetime.now(tz=timezone.utc).isoformat(),
                    False,
                ))
            self._catalog.executemany(
                "INSERT OR IGNORE INTO meta_alert_history "
                "(alert_id, rule_id, rule_type, severity, message, triggered_at, read) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        except Exception as exc:
            logger.error(
                "Failed to persist %d aggregated fill-rejection alert(s)%s: %s",
                len(self._rejection_agg),
                f" for run {self._run_id}" if self._run_id else "",
                exc,
                exc_info=True,
            )

    @property
    def rejection_summary(self) -> dict:
        """C2: aggregated rejection counts for the run's tags.

        Returns ``{"events": {category: n_events}, "assets": {category:
        n_distinct_assets}}`` (empty dicts when nothing was rejected).
        ``category`` is a stable slug (``untradable`` / ``t_plus_1`` /
        ``price_validity``); exact reasons live in the alert messages.
        """
        events: dict[str, int] = {}
        assets: dict[str, set[str]] = {}
        for (policy_name, _reason, asset_id), entry in self._rejection_agg.items():
            category = _REJECTION_CATEGORIES.get(policy_name, "other")
            events[category] = events.get(category, 0) + entry["count"]
            assets.setdefault(category, set()).add(asset_id)
        return {"events": events, "assets": {k: len(v) for k, v in assets.items()}}

    def simulate(
        self,
        target_weights: pl.DataFrame,
        prices: pl.DataFrame,
        initial_cash: Decimal,
        suspension_col: str = "is_suspended",
        *,
        cancel_event: "threading.Event | None" = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """Simulate fills from target weights and prices.

        Args:
            target_weights: [trade_date, asset_id, target_weight]
            prices: [asset_id, trade_date, open, high, low, close, volume, is_suspended]
            initial_cash: Starting cash amount
            suspension_col: Column name for suspension flag
            cancel_event: P5 cooperative-cancel checkpoint at the day-loop
                top. ``None`` (default) is a zero-cost pass-through —
                behaviour is bit-identical to pre-P5.

        Returns:
            (fills_df, portfolio_snapshots_df)
        """
        if target_weights.is_empty():
            return self._empty_fills(), self._empty_snapshots()

        # R1 dispatch: CQUANT_RUST_FILL=1 routes the day loop to the Rust
        # kernel (bit-exact port; parity gates in test_rust_fill_parity.py).
        # Cancellable runs keep the Python path — the cooperative-cancel
        # checkpoint lives in the Python day loop, and the Rust kernel is a
        # pure function by design (no Python callbacks).
        if rust_fill_requested():
            if cancel_event is not None:
                logger.warning(
                    "CQUANT_RUST_FILL=1 ignored for cancellable run: the "
                    "Rust fill kernel has no cancel checkpoint; using the "
                    "Python oracle path (fills are identical — only "
                    "cancellation responsiveness differs)."
                )
            else:
                return self._simulate_rust(
                    target_weights, prices, initial_cash, suspension_col
                )

        # P2b (2026-10-06): array-backed columnar lookup — same accessor
        # semantics as the legacy dict, algorithm below is unchanged.
        price_lookup = self._build_price_arrays(prices, suspension_col)
        result = self._simulate_impl(
            target_weights, price_lookup, initial_cash, cancel_event=cancel_event
        )
        # C2: 拒单聚合一次性落盘（Rust 内核路径无 Python 回调、聚合恒空，
        # flush 为 no-op——该路径的拒单可见性限制见任务卡说明）。
        self._flush_rejection_alerts()
        return result

    def simulate_reference(
        self,
        target_weights: pl.DataFrame,
        prices: pl.DataFrame,
        initial_cash: Decimal,
        suspension_col: str = "is_suspended",
        *,
        cancel_event: "threading.Event | None" = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """Parity oracle — the legacy per-row dict-lookup path.

        Identical algorithm to :meth:`simulate`, differing *only* in the
        price-lookup representation (dict built row-by-row vs columnar
        arrays). Retained as the D5-B oracle (design 2026-08-09 v2.0 §6.2);
        do not optimise or remove.
        """
        if target_weights.is_empty():
            return self._empty_fills(), self._empty_snapshots()
        price_lookup = self._build_price_lookup(prices, suspension_col)
        return self._simulate_impl(
            target_weights, price_lookup, initial_cash, cancel_event=cancel_event
        )

    def _simulate_rust(
        self,
        target_weights: pl.DataFrame,
        prices: pl.DataFrame,
        initial_cash: Decimal,
        suspension_col: str,
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """R1/R1.5 Rust fill kernel path — bit-exact with ``_simulate_impl``.

        R1 moved the per-day loop to Rust; R1.5 moves the lookup build
        (dense [n_dates x n_assets] matrices + prev_close walk, the
        ``_ArrayPriceLookup.build`` semantics) into the kernel too. The
        Python side now only extracts raw row columns as zero-copy numpy
        views: epoch-day int32 dates, Categorical uint32 asset codes +
        category list, per-field float64 arrays (nulls pre-encoded as NaN)
        with null masks only for columns that actually carry nulls. The
        suspension column never crosses the bridge — it is not consumed at
        this layer (S15); ``suspension_col`` stays in the signature for
        call-site compatibility with the Python paths.
        """
        import json

        import numpy as np
        import cquant_py

        # --- weights (frame order; epoch-day dates) ---
        w_dates = target_weights["trade_date"].cast(pl.Int32).to_numpy()
        w_assets = target_weights["asset_id"].to_list()
        w_weights = target_weights["target_weight"].cast(pl.Float64).to_numpy()

        # --- price rows (frame order; zero-copy views) ---
        # Key nulls fail loud (G5): the legacy Polars-join coding raised on
        # null keys; the Categorical coding would silently coerce NaN → 0.
        for key in ("trade_date", "asset_id"):
            if prices[key].null_count():
                raise ValueError(
                    f"fill_simulator rust path: prices column {key!r} contains "
                    "nulls — (trade_date, asset_id) are row keys and must be "
                    "non-null"
                )
        uniq_dates = prices["trade_date"].unique().sort().cast(pl.Int32).to_numpy()
        row_dates = prices["trade_date"].cast(pl.Int32).to_numpy()
        asset_cat = prices["asset_id"].cast(pl.Categorical)
        row_codes = np.ascontiguousarray(
            asset_cat.to_physical().to_numpy(), dtype=np.uint32)
        categories = asset_cat.cat.get_categories().to_list()

        def _raw_col(name: str, default: float):
            """Raw float64 values (null → NaN via to_numpy) + null mask.

            The mask preserves the null-vs-NaN distinction of the columnar
            oracle: null → default, literal NaN → propagates. Columns
            without nulls skip the mask entirely (common case). A missing
            column degrades to a constant-default array — same as
            ``_ArrayPriceLookup._field``'s missing-column branch.
            """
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

        # CNTradingRules._get_limit_pct fallbacks mirrored here so the Rust
        # side consumes the same values the rules layer would.
        from cquant.market_calendar import load_market_config

        mc = load_market_config(self._market) or {}
        pl_cfg = mc.get("price_limits", {})
        der = mc.get("derivation", {})
        config = {
            "granularity": "daily",
            "max_volume_pct": self._max_volume_pct,
            "cost": {
                "commission_rate": str(self._cost_model.commission_rate),
                "min_commission": str(self._cost_model.min_commission),
                "stamp_duty_rate": str(self._cost_model.stamp_duty_rate),
                "stamp_duty_side": str(self._cost_model.stamp_duty_side),
                "slippage_rate": str(self._cost_model.slippage_rate),
            },
            "limits": {
                "main_board": float(pl_cfg.get("main_board", {}).get("up", 0.10)),
                "chinext": float(pl_cfg.get("chinext", {}).get("up", 0.20)),
                "star": float(pl_cfg.get("star", {}).get("up", 0.20)),
                "st": float(pl_cfg.get("st", {}).get("up", 0.05)),
                "limit_tolerance": float(der.get("limit_tolerance", 0.99)),
            },
        }

        out = cquant_py.fill_simulate(
            w_dates,
            w_assets,
            w_weights,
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
            float(initial_cash),
            json.dumps(config),
        )

        if len(out["fills_asset_id"]) == 0:
            fills_df = self._empty_fills()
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
            # Python-oracle dtype quirk: sum() over an empty positions dict
            # yields int 0, so a run with zero fills infers an Int64 column
            # (any fill makes some snapshot day non-empty -> Float64).
            # Replicate for dtype-level parity.
            "gross_exposure": (
                np.zeros(len(out["snap_trade_date"]), dtype=np.int64)
                if len(out["fills_asset_id"]) == 0
                else np.asarray(out["snap_gross_exposure"], dtype=np.float64)
            ),
        })
        return fills_df, snapshots_df

    def _simulate_impl(
        self,
        target_weights: pl.DataFrame,
        price_lookup,
        initial_cash: Decimal,
        *,
        cancel_event: "threading.Event | None" = None,
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """Shared day loop — works against either lookup representation."""

        # Track portfolio state
        cash = float(initial_cash)
        positions: dict[str, int] = {}  # asset_id -> qty
        buy_dates: dict[str, date] = {}  # asset_id -> date of most recent buy (for T+1)

        fills: list[dict] = []
        snapshots: list[dict] = []

        # Get all trade dates in order
        trade_dates = sorted(target_weights["trade_date"].unique().to_list())

        for td in trade_dates:
            # P5 cooperative-cancel checkpoint (day-loop granularity).
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError(reason="cancelled")
            # Get target weights for this date
            day_weights = target_weights.filter(pl.col("trade_date") == td)
            target_dict = dict(zip(
                day_weights["asset_id"].to_list(),
                day_weights["target_weight"].to_list(),
            ))

            # Calculate current NAV for weight-based sizing.
            # NOTE (quirk, preserved): this is the *pre-sell* NAV — sell/buy
            # sizing below uses the start-of-day portfolio value (recorded
            # 2026-08-09 v2.0); do not "fix".
            nav = self._calculate_nav(cash, positions, td, price_lookup)
            n_fills_before_day = len(fills)

            # Process sells first (to free up cash)
            for asset_id in list(positions.keys()):
                if positions[asset_id] <= 0:
                    continue

                target_w = target_dict.get(asset_id, 0.0)
                current_w = (positions[asset_id] * self._get_price(td, asset_id, price_lookup, "close")) / nav if nav > 0 else 0

                # Need to sell if current weight > target weight
                if current_w > target_w + 0.001:  # 0.1% tolerance
                    sell_qty = self._calculate_sell_qty(
                        positions[asset_id], current_w, target_w, nav,
                        td, asset_id, price_lookup, buy_dates
                    )
                    if sell_qty > 0:
                        fill = self._execute_sell(td, asset_id, sell_qty, price_lookup)
                        if fill:
                            fills.append(fill)
                            cash += fill["notional"] - fill["total_cost"]
                            positions[asset_id] -= fill["qty"]
                            if positions[asset_id] <= 0:
                                del positions[asset_id]

            # Process buys
            for asset_id, target_w in target_dict.items():
                if target_w <= 0:
                    continue

                current_qty = positions.get(asset_id, 0)
                current_w = (current_qty * self._get_price(td, asset_id, price_lookup, "close")) / nav if nav > 0 else 0

                # Need to buy if current weight < target weight
                if current_w < target_w - 0.001:
                    buy_qty = self._calculate_buy_qty(
                        cash, nav, target_w, current_w,
                        td, asset_id, price_lookup
                    )
                    if buy_qty > 0:
                        fill = self._execute_buy(td, asset_id, buy_qty, price_lookup)
                        if fill:
                            fills.append(fill)
                            cash -= fill["notional"] + fill["total_cost"]
                            positions[asset_id] = current_qty + fill["qty"]
                            buy_dates[asset_id] = td

            # Daily snapshot.
            # NAV dedupe: cash/positions are only mutated inside `if fill:`
            # branches above, so on a no-fill day the state at this point is
            # identical to the pre-sell NAV call — _calculate_nav is a pure
            # function of (cash, positions, td, lookup), so reuse is
            # bitwise-identical to recomputing. On any-fill days, recompute.
            if len(fills) > n_fills_before_day:
                nav = self._calculate_nav(cash, positions, td, price_lookup)
            snapshots.append({
                "trade_date": td,
                "cash": cash,
                "nav": nav,
                "positions_count": len(positions),
                "gross_exposure": sum(
                    qty * self._get_price(td, aid, price_lookup, "close")
                    for aid, qty in positions.items()
                ),
            })

        fills_df = pl.DataFrame(fills) if fills else self._empty_fills()
        snapshots_df = pl.DataFrame(snapshots) if snapshots else self._empty_snapshots()

        return fills_df, snapshots_df

    def _build_price_lookup(
        self, prices: pl.DataFrame, suspension_col: str
    ) -> dict[tuple[date, str], dict]:
        """Build lookup dict: (trade_date, asset_id) -> {open, high, low, close, volume, is_suspended, prev_close}"""
        # First pass: collect all data
        raw: dict[tuple[date, str], dict] = {}
        for row in prices.iter_rows(named=True):
            td = row["trade_date"]
            aid = row["asset_id"]
            raw[(td, aid)] = {
                "open": float(row.get("open", 0) or 0),
                "high": float(row.get("high", 0) or 0),
                "low": float(row.get("low", 0) or 0),
                "close": float(row.get("close", 0) or 0),
                "volume": float(row.get("volume", 0) or 0),
                "is_suspended": bool(row.get(suspension_col, False)),
                "adj_factor": float(row.get("adj_factor", 1.0) or 1.0),
            }

        # Second pass: compute prev_close from actual previous day's close.
        # Per asset: sort its dates ONCE, then a single forward walk carrying
        # the previous close — O(D log D) per asset instead of the former
        # per-row sorted()+.index() O(D^2) rescan (93% of simulate cumtime at
        # 5000x500, see artifacts/benchmarks/2026-10-05_pre_perf_fill.json).
        # Semantics unchanged: prev_close = close of the previous *available*
        # date for that asset; first day uses its own close.
        asset_dates: dict[str, list[date]] = {}
        for (td, aid) in raw:
            asset_dates.setdefault(aid, []).append(td)

        lookup: dict[tuple[date, str], dict] = {}
        for aid, dates in asset_dates.items():
            dates.sort()
            prev_close: float | None = None
            for td in dates:
                data = raw[(td, aid)]
                lookup[(td, aid)] = {
                    **data,
                    "prev_close": data["close"] if prev_close is None else prev_close,
                }
                prev_close = data["close"]
        return lookup

    def _build_price_arrays(self, prices: pl.DataFrame, suspension_col: str) -> _ArrayPriceLookup:
        """Columnar array-backed price lookup (P2b). Semantics locked to the
        dict oracle by test_fill_equivalence.py (D5-B)."""
        return _ArrayPriceLookup.build(prices, suspension_col)

    def _get_price(self, td: date, asset_id: str, lookup, field: str = "close") -> float:
        """Get price from lookup, return 0 if not found."""
        if isinstance(lookup, _ArrayPriceLookup):
            return lookup.get_price(td, asset_id, field)
        data = lookup.get((td, asset_id), {})
        return data.get(field, 0.0)

    def _can_sell(self, td: date, asset_id: str, buy_dates: dict) -> bool:
        """Check T+1 constraint: can only sell if bought before today."""
        last_buy = buy_dates.get(asset_id)
        if last_buy is None:
            return True  # Position existed before backtest start
        return last_buy < td  # Must be strictly before today

    def _is_price_valid(self, td: date, asset_id: str, lookup) -> bool:
        """Check if close price is within reasonable range of prev_close.

        Rejects prices that exceed ±30% from prev_close, which catches data quality
        issues (e.g., close=0.01 with high=3.00) while allowing legitimate limit moves.
        The more precise limit_up/limit_down checks handle actual trading constraints.
        """
        if isinstance(lookup, _ArrayPriceLookup):
            data = lookup.row(td, asset_id)
            if data is None:
                return False
            close, prev_close = data["close"], data["prev_close"]
            if prev_close <= 0 or close <= 0:
                return False
            ratio = close / prev_close
            return 0.5 <= ratio <= 2.0
        data = lookup.get((td, asset_id), {})
        if not data:
            return False
        close = data.get("close", 0)
        prev_close = data.get("prev_close", 0)
        if prev_close <= 0 or close <= 0:
            return False
        ratio = close / prev_close
        return 0.5 <= ratio <= 2.0

    def _check_tradability(self, td: date, asset_id: str, lookup) -> TradabilityResult:
        """Tradability via the market_calendar rules layer (unique path since
        R0-G1; ``self._rules`` is a constructor invariant — never None)."""
        if isinstance(lookup, _ArrayPriceLookup):
            data: dict = lookup.row(td, asset_id) or {}
        else:
            data = lookup.get((td, asset_id), {})
        bar = {
            "open": data.get("open", 0),
            "high": data.get("high", 0),
            "low": data.get("low", 0),
            "close": data.get("close", 0),
            "volume": data.get("volume", 0),
            "pre_close": data.get("prev_close", data.get("close", 0)),
        }
        return self._rules.check_tradable(asset_id, td, bar)

    def _round_lot(self, qty: float) -> int:
        """Round down to nearest lot (100 shares)."""
        return int(qty // _LOT_SIZE) * _LOT_SIZE

    def _apply_volume_constraint(
        self, qty: int, td: date, asset_id: str, lookup
    ) -> tuple[int, float]:
        """Apply volume participation constraint to order quantity.

        If order qty exceeds volume * max_volume_pct, clip the order and
        compute additional slippage based on participation rate.

        Returns:
            Tuple of (clipped_qty, volume_slippage_pct)
        """
        if isinstance(lookup, _ArrayPriceLookup):
            volume = lookup.get_price(td, asset_id, "volume")
        else:
            data = lookup.get((td, asset_id), {})
            volume = data.get("volume", 0)

        if volume <= 0 or qty <= 0:
            return qty, 0.0

        max_qty = int(volume * self._max_volume_pct)
        max_qty = self._round_lot(max_qty)

        if max_qty <= 0:
            return 0, 0.0

        clipped_qty = min(qty, max_qty)

        # Volume-based slippage: square-root model
        # Higher participation rate = higher slippage
        participation_rate = clipped_qty / volume
        volume_slippage_pct = 0.0
        if participation_rate > 0.01:  # Only apply if > 1% participation
            volume_slippage_pct = 0.001 * (participation_rate / self._max_volume_pct) ** 0.5
            volume_slippage_pct = min(volume_slippage_pct, 0.01)  # Cap at 1%

        return clipped_qty, volume_slippage_pct

    def _calculate_nav(
        self, cash: float, positions: dict[str, int], td: date, lookup: dict
    ) -> float:
        """Calculate total portfolio NAV."""
        market_value = sum(
            qty * self._get_price(td, aid, lookup, "close")
            for aid, qty in positions.items()
        )
        return cash + market_value

    def _calculate_sell_qty(
        self,
        current_qty: int,
        current_w: float,
        target_w: float,
        nav: float,
        td: date,
        asset_id: str,
        lookup: dict,
        buy_dates: dict,
    ) -> int:
        """Calculate quantity to sell."""
        # Check T+1
        if not self._can_sell(td, asset_id, buy_dates):
            self._emit_risk_alert("T+1", "REJECTED", "T+1 限制，当日买入不可卖出", asset_id, td)
            return 0

        # Tradability via the rules layer (unique path, R0-G1)
        result = self._check_tradability(td, asset_id, lookup)
        if not result.tradable:
            # Handle delist forced liquidation
            if result.reason == TradabilityReason.DELISTED:
                positions = {asset_id: current_qty}
                forced = self._rules.handle_delist(positions, asset_id, td,
                                                   self._get_price(td, asset_id, lookup, "close"))
                if forced:
                    return forced[0].qty
            self._emit_risk_alert("tradability", "REJECTED",
                                  f"不可交易: {result.reason}", asset_id, td)
            return 0

        # Check price validity (reject bad data)
        if not self._is_price_valid(td, asset_id, lookup):
            self._emit_risk_alert("price_validity", "REJECTED", "价格数据异常", asset_id, td)
            return 0

        price = self._get_price(td, asset_id, lookup, "close")
        if price <= 0:
            return 0

        # Calculate target sell quantity
        target_value = target_w * nav
        current_value = current_qty * price
        sell_value = current_value - target_value
        sell_qty = self._round_lot(sell_value / price)

        return min(sell_qty, current_qty)

    def _calculate_buy_qty(
        self,
        cash: float,
        nav: float,
        target_w: float,
        current_w: float,
        td: date,
        asset_id: str,
        lookup: dict,
    ) -> int:
        """Calculate quantity to buy."""
        # Tradability via the rules layer (unique path, R0-G1)
        result = self._check_tradability(td, asset_id, lookup)
        if not result.tradable:
            self._emit_risk_alert("tradability", "REJECTED",
                                  f"不可交易: {result.reason}", asset_id, td)
            return 0

        # Check price validity (reject bad data)
        if not self._is_price_valid(td, asset_id, lookup):
            self._emit_risk_alert("price_validity", "REJECTED", "价格数据异常", asset_id, td)
            return 0

        price = self._get_price(td, asset_id, lookup, "close")
        if price <= 0:
            return 0

        # Calculate target buy quantity
        target_value = target_w * nav
        current_value = current_w * nav
        buy_value = min(target_value - current_value, cash * 0.98)  # Leave 2% buffer
        buy_qty = self._round_lot(buy_value / price)

        return max(buy_qty, 0)

    def _execute_sell(
        self, td: date, asset_id: str, qty: int, lookup: dict
    ) -> dict | None:
        """Execute a sell order and return fill record."""
        price = self._get_price(td, asset_id, lookup, "close")
        if price <= 0 or qty <= 0:
            return None

        # Apply volume participation constraint
        clipped_qty, volume_slippage_pct = self._apply_volume_constraint(
            qty, td, asset_id, lookup
        )
        if clipped_qty <= 0:
            return None

        notional = clipped_qty * price
        commission = float(self._cost_model.commission(Decimal(str(notional))))
        stamp_duty = float(self._cost_model.stamp_duty(Decimal(str(notional)), is_sell=True))
        base_slippage = float(self._cost_model.slippage(Decimal(str(notional))))
        # Add volume-based slippage
        volume_slippage = notional * volume_slippage_pct
        slippage = base_slippage + volume_slippage
        total_cost = commission + stamp_duty + slippage

        # raw_close: unadjusted execution price (price is the adjusted close,
        # so raw_close = price / adj_factor recovers the true traded price).
        adj_factor = self._get_price(td, asset_id, lookup, "adj_factor") or 1.0
        raw_close = price / adj_factor if adj_factor > 0 else price

        return {
            "trade_date": td,
            "asset_id": asset_id,
            "side": "sell",
            "qty": clipped_qty,
            "price": price,
            "notional": notional,
            "commission": commission,
            "stamp_duty": stamp_duty,
            "slippage": slippage,
            "total_cost": total_cost,
            "raw_close": raw_close,
        }

    def _execute_buy(
        self, td: date, asset_id: str, qty: int, lookup: dict
    ) -> dict | None:
        """Execute a buy order and return fill record."""
        price = self._get_price(td, asset_id, lookup, "close")
        if price <= 0 or qty <= 0:
            return None

        # Apply volume participation constraint
        clipped_qty, volume_slippage_pct = self._apply_volume_constraint(
            qty, td, asset_id, lookup
        )
        if clipped_qty <= 0:
            return None

        notional = clipped_qty * price
        commission = float(self._cost_model.commission(Decimal(str(notional))))
        stamp_duty = float(self._cost_model.stamp_duty(Decimal(str(notional)), is_sell=False))
        base_slippage = float(self._cost_model.slippage(Decimal(str(notional))))
        # Add volume-based slippage
        volume_slippage = notional * volume_slippage_pct
        slippage = base_slippage + volume_slippage
        total_cost = commission + stamp_duty + slippage

        # raw_close: unadjusted execution price (price is the adjusted close,
        # so raw_close = price / adj_factor recovers the true traded price).
        adj_factor = self._get_price(td, asset_id, lookup, "adj_factor") or 1.0
        raw_close = price / adj_factor if adj_factor > 0 else price

        return {
            "trade_date": td,
            "asset_id": asset_id,
            "side": "buy",
            "qty": clipped_qty,
            "price": price,
            "notional": notional,
            "commission": commission,
            "stamp_duty": stamp_duty,
            "slippage": slippage,
            "total_cost": total_cost,
            "raw_close": raw_close,
        }

    def _empty_fills(self) -> pl.DataFrame:
        """Return empty fills DataFrame with correct schema."""
        return pl.DataFrame(schema={
            "trade_date": pl.Date,
            "asset_id": pl.Utf8,
            "side": pl.Utf8,
            "qty": pl.Int64,
            "price": pl.Float64,
            "notional": pl.Float64,
            "commission": pl.Float64,
            "stamp_duty": pl.Float64,
            "slippage": pl.Float64,
            "total_cost": pl.Float64,
            "raw_close": pl.Float64,
        })

    def _empty_snapshots(self) -> pl.DataFrame:
        """Return empty snapshots DataFrame with correct schema."""
        return pl.DataFrame(schema={
            "trade_date": pl.Date,
            "cash": pl.Float64,
            "nav": pl.Float64,
            "positions_count": pl.Int64,
            "gross_exposure": pl.Float64,
        })
