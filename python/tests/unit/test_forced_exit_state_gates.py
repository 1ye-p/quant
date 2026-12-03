"""R0-G3 GAP3 gates — forced-exit & risk state-machine contracts.

Freezes the forced-exit lifecycle semantics from
docs/research/2026-12-02-r0-semantic-inventory.md §E (S37-S41) as
bit-level assertions on ``result.positions`` (the weights rows handed to
the fill simulator) and ``result.fills``:

- S37 forced-exit rows execute SAME-DAY (injected at the trigger date),
  in deliberate contrast with rebalance target rows which execute T+1.
- S38 blocked sells (one-way limit-down bars) retry daily via
  ``pending_force_exits`` until the NEXT rebalance date clears them; the
  forced-exit log records the trigger exactly once (the asset leaves
  ``committed_weights`` immediately, so ``check_exits`` cannot re-fire).
- S39 full-exit cooldown: the asset is excluded from the next rebalance's
  signals (no target row at that rebalance's exec date) and re-enters at
  the following rebalance. Regime de-risking cooldown exemption is gated
  in test_regime_state_gates.py (GAP11).
- S40 partial exits keep a tradable remainder (target row carries the
  remaining weight, not zero).
- S41 GlobalStop tier ladder: the shallowest breached tier fires once
  (ratchet — no re-fire when merely deeper but short of the next tier),
  deeper tiers fire as the move extends, rebalance resets the ladder.

These are the acceptance nets for the R1 Rust state-machine migration:
same inputs → same weights rows, fills and exit log, bit-for-bit.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.riskguard.policies.forced_exit import ForcedExit, ForcedExitPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy

INITIAL_CASH = Decimal("1_000_000")


# ---------------------------------------------------------------- helpers


def _weekdays(start: date, n: int) -> list[date]:
    """First *n* weekdays from *start* (Monday starts are used by callers)."""
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _signal_frame(asset_ids: list[str], as_of: date) -> pl.DataFrame:
    """Schema'd signals frame (empty-list input yields a typed empty frame)."""
    n = len(asset_ids)
    return pl.DataFrame({
        "asset_id": asset_ids,
        "signal_date": [as_of] * n,
        "direction": ["long"] * n,
        "strength": [1.0] * n,
        "confidence": [1.0] * n,
    })


class _ScriptedSignals(Strategy):
    """Signals per rebalance date from a fixed plan; unlisted dates fall
    back to *default_assets* (empty list = deliberate empty-signal day)."""

    def __init__(self, plan: dict[date, list[str]], default_assets: list[str]) -> None:
        self._plan = plan
        self._default = list(default_assets)

    @property
    def strategy_id(self) -> str:
        return "scripted_signals"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        assets = self._plan.get(ctx.as_of_date, self._default)
        return _signal_frame(assets, ctx.as_of_date)


class _PctStop(ForcedExitPolicy):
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


def _bar_rows(
    days: list[date],
    paths: dict[str, list[float]],
    one_way_down_days: dict[str, set[int]] | None = None,
    base_volume: float = 1e8,
) -> pl.DataFrame:
    """Long OHLCV frame from per-asset close paths.

    ``one_way_down_days`` marks day indices where the asset's bar is a
    one-way limit-down board (open == high == low == close == round(prev *
    0.9, 2)) — the rules layer classifies these YIZI_DOWN and blocks both
    buy and sell (market_calendar.limit_detector). All other days get
    ordinary non-limit bars (0.5% wick each side, zero change tolerance).
    """
    one_way_down_days = one_way_down_days or {}
    rows: list[dict] = []
    for aid, closes in paths.items():
        down = one_way_down_days.get(aid, set())
        prev: float | None = None
        for i, (d, close) in enumerate(zip(days, closes)):
            close = round(close, 2)
            if i in down and prev is not None:
                open_, high, low = close, close, close
            else:
                open_ = round(close * 0.999, 2)
                high = round(close * 1.005, 2)
                low = round(close * 0.995, 2)
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": open_, "high": high, "low": low, "close": close,
                "volume": base_volume, "amount": base_volume * close,
                "is_suspended": False,
            })
            prev = close
    return pl.DataFrame(rows)


def _run_engine(
    prices: pl.DataFrame,
    strategy: Strategy,
    *,
    risk_policies: list | None = None,
    rebalance_frequency: str = "1d",
):
    days = sorted(prices["trade_date"].unique().to_list())
    engine = VectorBacktestEngine()
    spec = BacktestSpec(
        strategy=strategy,
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        risk_policies=risk_policies or [],
        rebalance_frequency=rebalance_frequency,
    )
    return engine.run(spec)


def _rows_for(result, asset_id: str) -> list[tuple[date, float]]:
    """(trade_date, target_weight) rows for one asset, in frame order."""
    frame = result.positions.filter(pl.col("asset_id") == asset_id)
    return list(zip(
        frame["trade_date"].to_list(), frame["target_weight"].to_list(),
    ))


def _lot_weight(weight: float, price: float, cash: float = 1_000_000.0) -> float:
    """Lot-quantized weight — mirrors _apply_risk_checks' adjusted weight
    (requested qty = lot(initial_cash * w / price), weight = qty * price /
    initial_cash). The pre-trade gate runs whenever risk_policies is
    non-empty, so positive rebalance rows carry the quantized weight."""
    target_value = cash * weight
    qty = int(target_value / price)
    qty = (qty // 100) * 100
    return qty * price / cash


def _fill_dates(result, asset_id: str, side: str) -> list[date]:
    fills = result.fills.filter(
        (pl.col("asset_id") == asset_id) & (pl.col("side") == side)
    )
    return fills["trade_date"].to_list()


# ------------------------------------------- S37: same-day forced execution


class TestS37ForcedExitExecutesSameDay:
    """The forced-exit sell row is dated the TRIGGER day itself, and the
    sell fill happens on that same day's close — while strategy rebalance
    rows for the same position execute T+1 (S01)."""

    X = "SSE:600100"

    def test_sell_fills_on_trigger_date_while_buys_fill_t_plus_one(self) -> None:
        days = _weekdays(date(2025, 1, 6), 4)  # d0 Mon .. d3 Thu
        prices = _bar_rows(days, {self.X: [100.0, 100.0, 92.0, 92.0]})
        result = _run_engine(
            prices,
            _ScriptedSignals({}, [self.X]),
            risk_policies=[_PctStop(stop_pct=-0.05)],
        )

        # Entry price is the signal-day close (S35, gated separately):
        # d0 close 100 vs d2 close 92 -> -8% breaches the -5% stop on d2.
        assert len(result.forced_exits) == 1
        exit_event = result.forced_exits[0]
        assert exit_event["asset_id"] == self.X
        assert exit_event["date"] == days[2]
        assert exit_event["entry_price"] == 100.0
        assert exit_event["exit_price"] == 92.0

        # S37: the injected sell row is dated the trigger day (d2), while
        # the strategy's rebalance rows are dated T+1 (d1 = d0's exec).
        rows = _rows_for(result, self.X)
        assert (days[2], 0.0) in rows, f"missing same-day zero row, got {rows}"
        assert (days[1], 1.0) in rows, "rebalance row must be dated exec day T+1"

        # First buy fills at d1 (next-bar exec of the d0 signal); the
        # forced-exit sell fills at d2 == trigger date (same-day exec).
        assert _fill_dates(result, self.X, "buy")[0] == days[1]
        assert _fill_dates(result, self.X, "sell") == [days[2]]
        sell = result.fills.filter(
            (pl.col("asset_id") == self.X) & (pl.col("side") == "sell")
        )
        assert sell["price"].to_list() == [92.0]


# ----------------------- S38/S39: blocked-sell retry + cooldown (1w cadence)


class TestS38BlockedSellRetriesUntilNextRebalance:
    """One-way limit-down bars block the forced-exit sell; the pending exit
    re-injects a zero-target row EVERY day until the next rebalance date,
    where non-regime pendings are cleared. The exit log keeps exactly one
    entry (S38), and the eventual sell fills at the first tradable bar."""

    X = "SSE:600100"
    Y = "SSE:600200"

    def _scenario(self):
        # 3 weeks: M0 T0 W0 Th0 F0 | M1 .. F1 | M2 .. F2
        days = _weekdays(date(2025, 1, 6), 15)
        d = {"M0": days[0], "T0": days[1], "W0": days[2], "Th0": days[3],
             "F0": days[4], "M1": days[5], "T1": days[6], "M2": days[10],
             "T2": days[11]}
        # X crashes on W0 (entry = M0 close 100 -> -10% vs stop -5%) and
        # stays limit-down (one-way bars) through F0; M1 is a normal bar.
        x_closes = (
            [100.0, 100.0]                       # M0, T0
            + [90.0, 81.0, 72.9]                 # W0, Th0, F0 (one-way)
            + [75.0] + [75.0] * 4                # M1 .. F1
            + [75.0] * 5                         # M2 .. F2
        )
        prices = _bar_rows(
            days,
            {self.X: x_closes, self.Y: [50.0] * 15},
            one_way_down_days={self.X: {2, 3, 4}},
        )
        result = _run_engine(
            prices,
            _ScriptedSignals({}, [self.X, self.Y]),
            risk_policies=[_PctStop(stop_pct=-0.05)],
            rebalance_frequency="1w",
        )
        return result, d

    def test_zero_target_rows_retried_daily_until_rebalance(self) -> None:
        result, d = self._scenario()
        zero_dates = {td for td, w in _rows_for(result, self.X) if w == 0.0}
        # Same-day row (W0) + daily re-injections Th0, F0, M1 — the M1
        # rebalance then clears the pending, so NOTHING after M1.
        assert zero_dates == {d["W0"], d["Th0"], d["F0"], d["M1"]}, (
            f"S38 retry window locked to trigger..next-rebalance, got {zero_dates}"
        )

    def test_exit_logged_once_and_sell_fills_at_first_tradable_bar(self) -> None:
        result, d = self._scenario()
        x_exits = [e for e in result.forced_exits if e["asset_id"] == self.X]
        assert len(x_exits) == 1, (
            "committed_weights deletion must prevent re-triggering (S38)"
        )
        assert x_exits[0]["date"] == d["W0"]

        # W0/Th0/F0 are one-way limit-down bars -> sells blocked; M1 is a
        # normal bar -> the retried pending row finally sells, at M1 close.
        assert _fill_dates(result, self.X, "sell") == [d["M1"]]
        sell = result.fills.filter(
            (pl.col("asset_id") == self.X) & (pl.col("side") == "sell")
        )
        assert sell["price"].to_list() == [75.0]

    def test_s39_cooldown_excludes_next_rebalance_and_clears_after(self) -> None:
        result, d = self._scenario()
        rows = _rows_for(result, self.X)
        # M1's rebalance excludes X from signals (cooldown): no positive X
        # row at M1's exec date T1 — the only M1-window X row is the 0.0
        # retry. M2 re-admits X (cooldown cleared at M1): positive row at T2.
        assert all(td != d["T1"] or w == 0.0 for td, w in rows), (
            "cooldown must keep X out of M1's exec-date targets"
        )
        reentry = _lot_weight(0.5, 75.0)
        assert (d["T2"], reentry) in rows, "cooldown must clear at the next rebalance"

        # Fill-level view: X buys only at T0 (initial) and T2 (re-entry).
        buys = _fill_dates(result, self.X, "buy")
        assert d["T1"] not in buys
        assert set(buys) <= {d["T0"], d["T2"]}
        assert d["T2"] in buys


# ------------------------- S40/S41: GlobalStop tier ladder (1w cadence)


class TestS40S41TierLadderPartialThenFull:
    """GlobalStop tier ladder semantics through the real policy class:

    - tier0 (threshold -5%, fraction 50%) fires once at -6% and leaves a
      tradable remainder (S40: target row carries the remaining weight);
    - the ratchet does NOT re-fire at -7% (deeper than tier0 but short of
      tier1) — no third exit event, no extra zero row (S41);
    - tier1 (-10%, fraction 100%) fires at -12% and exits the remainder
      fully (dust escalation n/a here — remainder was 0.5);
    - the rebalance resets the ladder and clears cooldown: M2 re-enters.
    """

    X = "SSE:600100"

    def _scenario(self):
        days = _weekdays(date(2025, 1, 6), 15)
        d = {"M0": days[0], "T0": days[1], "W0": days[2], "Th0": days[3],
             "F0": days[4], "M1": days[5], "T1": days[6], "M2": days[10],
             "T2": days[11]}
        # Entry = M0 close 100 (S35). P&L: W0 -6% (tier0), Th0 -7%
        # (ratchet holds), F0 -12% (tier1), then flat 88.
        x_closes = [100.0, 100.0, 94.0, 93.0, 88.0] + [88.0] * 10
        prices = _bar_rows(days, {self.X: x_closes})
        policy = GlobalStopPolicy(stop_loss_tiers=[
            {"threshold": -0.05, "fraction": 0.5},
            {"threshold": -0.10, "fraction": 1.0},
        ])
        result = _run_engine(
            prices,
            _ScriptedSignals({}, [self.X]),
            risk_policies=[policy],
            rebalance_frequency="1w",
        )
        return result, d

    def test_weights_rows_freeze_the_full_ladder(self) -> None:
        result, d = self._scenario()
        assert _rows_for(result, self.X) == [
            (d["T0"], _lot_weight(1.0, 100.0)),  # M0 rebalance exec (T+1)
            (d["W0"], 0.5),                      # tier0 partial, same-day (S37/S40)
            (d["Th0"], 0.5),                     # pending re-inject
            (d["F0"], 0.5),                      # pending re-inject
            (d["F0"], 0.0),                      # tier1 full exit (later row wins)
            (d["M1"], 0.0),                      # last pending re-inject; M1 clears
            (d["T2"], _lot_weight(1.0, 88.0)),   # M2 re-entry after reset
        ]

    def test_exit_log_tier_reasons_and_ratchet(self) -> None:
        result, d = self._scenario()
        x_exits = [e for e in result.forced_exits if e["asset_id"] == self.X]
        assert len(x_exits) == 2, (
            "ratchet: tier0 must not re-fire at -7% (Th0); exactly two events"
        )
        assert x_exits[0]["date"] == d["W0"]
        assert "global_stop_tier0" in x_exits[0]["reason"]
        assert x_exits[1]["date"] == d["F0"]
        assert "global_stop_tier1" in x_exits[1]["reason"]

    def test_partial_then_full_sell_fills(self) -> None:
        result, d = self._scenario()
        # S40: tier0 sells ~half at W0 (94.0); tier1 sells the remainder at
        # F0 (88.0). Together they liquidate the whole book: the two sell
        # quantities sum to the initially established position.
        sells = result.fills.filter(
            (pl.col("asset_id") == self.X) & (pl.col("side") == "sell")
        ).sort("trade_date")
        assert sells["trade_date"].to_list() == [d["W0"], d["F0"]]
        assert sells["price"].to_list() == [94.0, 88.0]
        first_qty, rest_qty = sells["qty"].to_list()
        assert first_qty > 0 and rest_qty > 0
        buys = result.fills.filter(
            (pl.col("asset_id") == self.X) & (pl.col("side") == "buy")
        )
        initial_buys = buys.filter(pl.col("trade_date") == d["T0"])["qty"].sum()
        assert first_qty + rest_qty == initial_buys
        # Re-entry after ladder reset + cooldown clear.
        assert d["T2"] in _fill_dates(result, self.X, "buy")


class TestS40DustEscalation:
    """S40 tail: a partial exit whose remainder falls below
    MIN_REMAINING_WEIGHT escalates to a full exit (zero row, not dust)."""

    X = "SSE:600100"

    def test_dust_remainder_escalates_to_full_exit(self) -> None:
        from cquant.backtest_vector.engine import MIN_REMAINING_WEIGHT

        days = _weekdays(date(2025, 1, 6), 4)
        # committed weight 1.0; fraction 0.995 -> remaining 0.005 < 0.01.
        prices = _bar_rows(days, {self.X: [100.0, 100.0, 90.0, 90.0]})

        class _FractionStop(_PctStop):
            def check_exits(self, positions, current_prices, entry_prices,
                            state=None):
                exits = super().check_exits(
                    positions, current_prices, entry_prices, state)
                for e in exits:
                    e.exit_fraction = 0.995
                return exits

        result = _run_engine(
            prices,
            _ScriptedSignals({}, [self.X]),
            risk_policies=[_FractionStop(stop_pct=-0.05)],
        )
        rows = _rows_for(result, self.X)
        # Full exit: a zero row on the trigger day, no dust remainder row
        # (0.005 < MIN_REMAINING_WEIGHT escalates inside the engine).
        assert (days[2], 0.0) in rows
        assert all(w >= MIN_REMAINING_WEIGHT or w == 0.0 for _, w in rows)
        x_exits = [e for e in result.forced_exits if e["asset_id"] == self.X]
        assert len(x_exits) == 1
        assert x_exits[0]["date"] == days[2]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
