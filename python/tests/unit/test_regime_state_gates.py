"""R0-G3 GAP11 gate — S42 regime state-machine contracts.

S42 (docs/research/2026-12-02-r0-semantic-inventory.md §E): the regime
scaling block runs on EVERY rebalance day (independently of whether the
strategy produced signals) with three scale regimes:

- scale <= 0 (full de-risk): today's targets are voided, committed
  positions get "regime:"-prefixed pending sells (0.0 target) that
  SURVIVE rebalance re-constitution while the scale stays latched —
  including across an empty-signal rebalance day (the B3 fix) — and are
  dropped only when the regime recovers (scale > 0); committed weights
  are deleted immediately; the exit feed records "regime_risk_off";
- 0 < scale < 1: target weights are multiplied by the scale;
- recovery: the next rebalance's natural targets refill the book.

Also locked: regime de-risking is COOLDOWN-EXEMPT (S39 carve-out) — the
exited asset re-enters at the very next (recovered) rebalance, unlike
forced-exit cooldown which would filter it from that day's signals.
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.strategy_dsl.regime import RegimeResult

INITIAL_CASH = 1_000_000
X = "SSE:600100"
Y = "SSE:600200"


def _weekdays(start: date, n: int) -> list[date]:
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _day_names(n: int) -> dict[str, date]:
    days = _weekdays(date(2025, 1, 6), n)
    names = []
    for w in range(n // 5 + 1):
        names += [f"M{w}", f"T{w}", f"W{w}", f"Th{w}", f"F{w}"]
    return {names[i]: days[i] for i in range(n)}


class _ScriptedSignals(Strategy):
    """asset list per date; unlisted dates fall back to *default_assets*
    (empty list = deliberate empty-signal rebalance day)."""

    def __init__(self, plan: dict[date, list[str]], default_assets: list[str]) -> None:
        self._plan = plan
        self._default = list(default_assets)

    @property
    def strategy_id(self) -> str:
        return "s42_scripted"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        assets = self._plan.get(ctx.as_of_date, self._default)
        n = len(assets)
        return pl.DataFrame({
            "asset_id": assets,
            "signal_date": [ctx.as_of_date] * n,
            "direction": ["long"] * n,
            "strength": [1.0] * n,
            "confidence": [1.0] * n,
        })


class _ScriptedRegime:
    """position_scale per date (missing dates -> last seen, like a latch
    for the days the engine only queries on rebalance)."""

    def __init__(self, scale_by_date: dict[date, float]) -> None:
        self._scale = scale_by_date

    def evaluate(self, td: date) -> RegimeResult:
        if td in self._scale:
            return RegimeResult(position_scale=self._scale[td], state=None)
        return RegimeResult(position_scale=1.0, state=None)


def _prices(n_days: int) -> pl.DataFrame:
    days = _weekdays(date(2025, 1, 6), n_days)
    rows = []
    for d in days:
        for aid, p in ((X, 100.0), (Y, 50.0)):
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": p, "high": p * 1.005, "low": p * 0.995, "close": p,
                "volume": 1e8, "amount": p * 1e8, "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _run(scale_by_date, plan=None, default=(X, Y), n_days=15):
    prices = _prices(n_days)
    days = sorted(prices["trade_date"].unique().to_list())
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_ScriptedSignals(plan or {}, list(default)),
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        regime_sm=_ScriptedRegime(scale_by_date),
        rebalance_frequency="1w",
    ))


def _rows(result, asset_id: str) -> list[tuple[date, float]]:
    frame = result.positions.filter(pl.col("asset_id") == asset_id)
    return list(zip(frame["trade_date"].to_list(), frame["target_weight"].to_list()))


def _fill_dates(result, asset_id: str, side: str) -> list[date]:
    fills = result.fills.filter(
        (pl.col("asset_id") == asset_id) & (pl.col("side") == side)
    )
    return fills["trade_date"].to_list()


class TestS42ScaleZeroLatchedThroughEmptySignalDay:
    """scale: M0=1.0, M1=0.0, M2=0.0 (latched, EMPTY signals), M3=0.5."""

    def _scenario(self):
        d = _day_names(20)
        scales = {d["M0"]: 1.0, d["M1"]: 0.0, d["M2"]: 0.0, d["M3"]: 0.5}
        plan = {d["M2"]: []}  # empty-signal rebalance while latched
        result = _run(scales, plan=plan, n_days=20)
        return result, d

    def test_regime_pending_survives_latched_empty_signal_rebalance(self) -> None:
        """Zero-target rows flow EVERY day from the first de-risk exec
        (T1) through M3 inclusive. The empty-signal M2 rebalance must NOT
        clear them: with no evaluation that day, the cleanup's
        regime_desired.get(td, 1.0) default would read "recovered" and
        silently drop the pending sells (the B3 fix this locks). The
        expected set comes from the TRADE CALENDAR, so a regression that
        simply stops emitting rows cannot pass vacuously."""
        result, d = self._scenario()
        zero_dates = {td for td, w in _rows(result, X) if w == 0.0}
        calendar = _weekdays(date(2025, 1, 6), 20)
        expected = {td for td in calendar if d["M1"] < td <= d["M3"]}
        assert expected, "scenario must expect a non-empty retry window"
        assert zero_dates == expected, (
            f"regime pendings must survive the latched empty-signal M2; "
            f"missing {expected - zero_dates}, extra {zero_dates - expected}"
        )

    def test_scale_zero_voids_targets_and_deletes_committed(self) -> None:
        result, d = self._scenario()
        rows = _rows(result, X)
        # Buys only before the de-risk (T0) and after recovery (T3, at the
        # 0.5-scaled weight); no positive targets in between.
        positive = [(td, w) for td, w in rows if w > 0]
        assert positive == [(d["T0"], 0.5), (d["T3"], 0.25)], (
            "M3 partial scale: 1/2 equal-weight × 0.5 = 0.25 exactly"
        )
        # De-risk sells execute at T1 (the first exec day after M1).
        assert _fill_dates(result, X, "sell") == [d["T1"]]
        assert _fill_dates(result, Y, "sell") == [d["T1"]]
        # ...and the book refills after recovery.
        assert d["T3"] in _fill_dates(result, X, "buy")

    def test_exit_feed_records_regime_risk_off_once_per_asset(self) -> None:
        result, d = self._scenario()
        regime_exits = [e for e in result.forced_exits if e["reason"] == "regime_risk_off"]
        assert {(e["asset_id"], e["date"]) for e in regime_exits} == {
            (X, d["M1"]), (Y, d["M1"]),
        }
        # Deletion is immediate: nothing re-triggers on later days.
        assert len(regime_exits) == 2

    def test_regime_scale_history_desired_and_actual(self) -> None:
        result, d = self._scenario()
        hist = result.regime_scale_history.sort("trade_date")
        by_date = dict(zip(hist["trade_date"].to_list(), zip(
            hist["desired_scale"].to_list(), hist["actual_scale"].to_list(),
        )))
        # Desired: 1.0 at T0 (M0 decision), 0.0 through the latched M2,
        # 0.5 from M3. The M2 entry itself is proven by the pending
        # survival test above.
        assert by_date[d["T0"]][0] == 1.0
        assert by_date[d["T1"]][0] == 0.0
        assert by_date[d["M2"]][0] == 0.0
        assert by_date[d["M3"]][0] == 0.5
        assert by_date[d["T3"]][0] == 0.5
        # Actual (realized gross exposure / nav): invested at T0, flat
        # after the T1 sells until the T3 refill.
        assert by_date[d["T0"]][1] > 0.0
        assert by_date[d["T1"]][1] == 0.0
        assert by_date[d["M3"]][1] == 0.0
        assert by_date[d["T3"]][1] > 0.0


class TestS42ImmediateRecoveryAndCooldownExemption:
    """scale: M0=1.0, M1=0.0, M2=1.0 (recovered). X and Y signal every
    Monday — if regime de-risking populated the cooldown set, M2's signal
    filter would drop them (the clear only happens AFTER filtering)."""

    def test_recovered_assets_reenter_at_the_next_rebalance(self) -> None:
        d = _day_names(15)
        scales = {d["M0"]: 1.0, d["M1"]: 0.0, d["M2"]: 1.0}
        result = _run(scales, n_days=15)

        rows = _rows(result, X)
        positive = [(td, w) for td, w in rows if w > 0]
        assert positive == [(d["T0"], 0.5), (d["T2"], 0.5)], (
            "regime exits are cooldown-exempt: X refills at M2's exec "
            "(a cooldown entry would have filtered M2's signals)"
        )
        assert d["T2"] in _fill_dates(result, X, "buy")

    def test_recovery_clears_regime_pendings_at_rebalance(self) -> None:
        d = _day_names(15)
        scales = {d["M0"]: 1.0, d["M1"]: 0.0, d["M2"]: 1.0}
        result = _run(scales, n_days=15)
        zero_dates = {td for td, w in _rows(result, X) if w == 0.0}
        calendar = _weekdays(date(2025, 1, 6), 15)
        expected = {td for td in calendar if d["M1"] < td <= d["M2"]}
        assert expected, "scenario must expect a non-empty retry window"
        assert zero_dates == expected, (
            "pendings must stop at the recovering rebalance (M2 cleanup)"
        )


class TestS42PartialScaling:
    def test_scale_between_zero_and_one_multiplies_targets(self) -> None:
        d = _day_names(10)
        scales = {d["M0"]: 1.0, d["M1"]: 0.6}
        result = _run(scales, n_days=10)
        rows = dict(_rows(result, X))
        assert rows[d["T0"]] == 0.5
        # 1/2 equal-weight × 0.6 — exact float product.
        assert rows[d["T1"]] == 0.5 * 0.6
        # No de-risk events, no pending zero rows.
        assert result.forced_exits == []
        assert all(w > 0 for _, w in _rows(result, X))


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
