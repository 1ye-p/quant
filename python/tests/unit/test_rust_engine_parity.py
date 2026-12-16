"""R2 dual-path engine parity gates — Python oracle vs Rust engine loop.

``CQUANT_RUST_ENGINE=1`` routes ``VectorBacktestEngine._run_impl`` through
the Rust ``cquant_py.engine_loop`` (day loop + risk state machines +
inlined R1.5 fill kernel). These gates re-play the R0-G3 gate SCENARIOS
with Rust-representable policies and assert the two paths produce
BIT-IDENTICAL observable results:

- positions (weights rows: dates, assets, order, values)
- fills (every column, every row)
- portfolio returns / NAV
- metrics (full dataclass equality)
- forced-exit log (including reason strings — CPython f-string parity)
- pre-trade decisions (modulo the random decision_id)
- rebalance dates / signal-detail state / regime scale history

Scenario provenance (docs/plans/2026-12-03-r0-g3-gate-batch.md):
S37/S38/S39/S40/S41 forced-exit machinery (via FixedStopLossPolicy /
GlobalStopPolicy — the gate files' scripted ``PctStop`` helpers are
exact-type declines by design), S33 policy chain (DrawdownBreaker is
the one pre-trade policy with live price-independent logic), S34
snapshot bases, S42 regime three-state, S04/S63 edge contracts, GAP6
delisting, GAP8 order competition. Scripted/sizer-dependent scenarios
stay Python-only and are covered by their original gate files.

Every Rust-path test first asserts ``last_dispatch_status() == "rust"``
so a silent fallback can never pass vacuously.
"""
from __future__ import annotations

import os
from datetime import date
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.engine_rust import last_dispatch_status
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.riskguard.policies.drawdown_breaker import DrawdownBreakerPolicy
from cquant.riskguard.policies.global_stop import GlobalStopPolicy
from cquant.riskguard.policies.leverage_limit import LeverageLimitPolicy
from cquant.riskguard.policies.stop_loss import (
    FixedStopLossPolicy,
    TrailingStopLossPolicy,
)
from cquant.riskguard.sizers.equal_weight import EqualWeightSizer
from tests.unit._r0_gates_helpers import (
    ScriptedSignals as _ScriptedSignals,
)
from tests.unit._r0_gates_helpers import (
    weekdays as _weekdays,
)

INITIAL_CASH = Decimal("1_000_000")
X = "SSE:600100"
Y = "SSE:600200"


# ---------------------------------------------------------------- helpers


def _bar_rows(
    days: list[date],
    paths: dict[str, list[float]],
    one_way_down_days: dict[str, set[int]] | None = None,
    base_volume: float = 1e8,
) -> pl.DataFrame:
    """Long OHLCV frame from per-asset close paths (test_forced_exit twin)."""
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


def _spec(prices, strategy, *, risk_policies=None, rebalance_frequency="1d",
          regime_sm=None, sizer=None):
    days = sorted(prices["trade_date"].unique().to_list())
    return BacktestSpec(
        strategy=strategy,
        prices=prices,
        start_date=days[0],
        end_date=days[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        risk_policies=risk_policies or [],
        rebalance_frequency=rebalance_frequency,
        regime_sm=regime_sm,
        sizer=sizer,
    )


def _run_both(spec: BacktestSpec):
    """Run the spec through both engine paths; assert the Rust path engaged."""
    engine = VectorBacktestEngine()
    py = engine.run(spec)

    os.environ["CQUANT_RUST_ENGINE"] = "1"
    try:
        rust = engine.run(spec)
    finally:
        os.environ.pop("CQUANT_RUST_ENGINE", None)
    assert last_dispatch_status() == "rust", (
        "Rust engine path did not engage — decline reason leaks would make "
        "the comparisons below vacuous"
    )
    return py, rust


def _assert_results_equal(py, rust) -> None:
    """Full observable-surface bit-equality (decision_id exempt: random)."""
    assert py.positions.equals(rust.positions), "weights rows differ"
    assert py.fills.equals(rust.fills), "fills differ"
    assert py.portfolio_returns.equals(rust.portfolio_returns), "returns differ"
    assert py.net_returns.equals(rust.net_returns), "net returns differ"
    assert py.metrics == rust.metrics, "metrics differ"
    assert py.rebalance_dates == rust.rebalance_dates
    assert py.forced_exits == rust.forced_exits, (
        f"forced-exit logs differ:\n{py.forced_exits}\n{rust.forced_exits}"
    )
    assert py.regime_scale_history.equals(rust.regime_scale_history)
    assert len(py.signal_details) == len(rust.signal_details)
    for a, b in zip(py.signal_details, rust.signal_details):
        assert a["trade_date"] == b["trade_date"]
        assert a["prev_weights"] == b["prev_weights"], (
            f"prev_weights differ on {a['trade_date']}"
        )
        assert a["new_weights"] == b["new_weights"], (
            f"new_weights differ on {a['trade_date']}"
        )
    assert py.missing_factors == rust.missing_factors

    strip = lambda ds: [  # noqa: E731
        {k: v for k, v in d.items() if k != "decision_id"} for d in ds
    ]
    assert strip(py.pretrade_decisions) == strip(rust.pretrade_decisions), (
        "pre-trade decisions differ (incl. reason strings)"
    )


# ----------------------------------------------------- trivial + sizers


class TestDualPathBasics:
    def test_plain_daily_buy_and_hold_bit_identical(self) -> None:
        days = _weekdays(date(2025, 1, 6), 10)
        prices = _bar_rows(days, {X: [100.0] * 10, Y: [50.0] * 10})
        py, rust = _run_both(_spec(prices, _ScriptedSignals({}, [X, Y])))
        _assert_results_equal(py, rust)

    def test_equal_weight_sizer_bit_identical(self) -> None:
        days = _weekdays(date(2025, 1, 6), 8)
        prices = _bar_rows(days, {X: [100.0] * 8, Y: [50.0] * 8})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]), sizer=EqualWeightSizer())
        )
        _assert_results_equal(py, rust)

    def test_weekly_frequency_bit_identical(self) -> None:
        days = _weekdays(date(2025, 1, 6), 15)
        prices = _bar_rows(
            days, {X: [100.0, 101.0, 99.0] * 5, Y: [50.0] * 15}
        )
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]), rebalance_frequency="1w")
        )
        _assert_results_equal(py, rust)

    def test_changing_prices_and_membership(self) -> None:
        days = _weekdays(date(2025, 1, 6), 12)
        x = [100.0, 102.0, 98.0, 97.5, 101.0, 103.0, 99.0, 95.0, 96.0, 100.0, 105.0, 104.0]
        y = [50.0] * 12
        z = [30.0, 31.0, 29.0, 28.0, 30.5, 31.5, 32.0, 31.0, 30.0, 29.5, 30.0, 31.0]
        prices = _bar_rows(days, {X: x, Y: y, "SSE:600300": z})
        plan = {days[3]: [X], days[7]: [X, "SSE:600300"], days[10]: [Y, "SSE:600300"]}
        py, rust = _run_both(_spec(prices, _ScriptedSignals(plan, [X, Y])))
        _assert_results_equal(py, rust)
        assert py.fills.height > 8  # meaningful churn


# ------------------------------------------- S37-S41 forced-exit machinery


class TestForcedExitDualPath:
    def test_s37_same_day_fixed_stop(self) -> None:
        days = _weekdays(date(2025, 1, 6), 4)
        prices = _bar_rows(days, {X: [100.0, 100.0, 92.0, 92.0]})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]),
                  risk_policies=[FixedStopLossPolicy(stop_pct=-0.05)])
        )
        _assert_results_equal(py, rust)
        assert len(py.forced_exits) == 1  # scenario sanity: the stop fired
        assert py.forced_exits[0]["date"] == days[2]

    def test_s38_s39_blocked_retry_and_cooldown(self) -> None:
        days = _weekdays(date(2025, 1, 6), 15)
        x_closes = (
            [100.0, 100.0]
            + [90.0, 81.0, 72.9]
            + [75.0] + [75.0] * 4
            + [75.0] * 5
        )
        prices = _bar_rows(
            days, {X: x_closes, Y: [50.0] * 15},
            one_way_down_days={X: {2, 3, 4}},
        )
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]),
                  risk_policies=[FixedStopLossPolicy(stop_pct=-0.05)],
                  rebalance_frequency="1w")
        )
        _assert_results_equal(py, rust)
        assert [e["date"] for e in py.forced_exits if e["asset_id"] == X] == [days[2]]

    def test_s40_s41_global_stop_tier_ladder(self) -> None:
        days = _weekdays(date(2025, 1, 6), 15)
        x_closes = [100.0, 100.0, 94.0, 93.0, 88.0] + [88.0] * 10
        prices = _bar_rows(days, {X: x_closes})
        policy = GlobalStopPolicy(stop_loss_tiers=[
            {"threshold": -0.05, "fraction": 0.5},
            {"threshold": -0.10, "fraction": 1.0},
        ])
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]),
                  risk_policies=[policy], rebalance_frequency="1w")
        )
        _assert_results_equal(py, rust)
        assert len([e for e in py.forced_exits if e["asset_id"] == X]) == 2

    def test_trailing_stop_dual_path(self) -> None:
        days = _weekdays(date(2025, 1, 6), 10)
        x = [100.0, 110.0, 105.0, 115.0, 112.0, 104.0, 103.0, 102.0, 101.5, 101.0]
        prices = _bar_rows(days, {X: x, Y: [50.0] * 10})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]),
                  risk_policies=[TrailingStopLossPolicy(trail_pct=-0.08)])
        )
        _assert_results_equal(py, rust)
        assert py.forced_exits, "trailing stop scenario must fire"

    def test_partial_exit_fraction(self) -> None:
        days = _weekdays(date(2025, 1, 6), 6)
        prices = _bar_rows(days, {X: [100.0, 100.0, 94.0, 93.0, 93.0, 93.0]})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]),
                  risk_policies=[FixedStopLossPolicy(stop_pct=-0.05,
                                                     exit_fraction=0.4)])
        )
        _assert_results_equal(py, rust)
        assert py.forced_exits[0]["reason"].startswith("fixed_stop_loss")

    def test_dust_escalation_dual_path(self) -> None:
        days = _weekdays(date(2025, 1, 6), 4)
        prices = _bar_rows(days, {X: [100.0, 100.0, 90.0, 90.0]})
        policy = GlobalStopPolicy(stop_loss_tiers=[
            {"threshold": -0.05, "fraction": 0.995},
        ])
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]), risk_policies=[policy])
        )
        _assert_results_equal(py, rust)
        rows = rust.positions.filter(pl.col("asset_id") == X)["target_weight"]
        assert all(w == 0.0 or w >= 0.01 for w in rows.to_list())


# ------------------------------------------------- S33/S34 pre-trade chain


class TestAtrStopDualPath:
    """ATRStopLossPolicy engages the S43 precompute bridge (dense Polars
    rolling_mean matrix) — must match the oracle's daily recompute."""

    def test_atr_stop_bit_identical(self) -> None:
        from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy

        days = _weekdays(date(2025, 1, 6), 25)
        rng_vals = [100.0]
        for i in range(24):
            rng_vals.append(round(rng_vals[-1] * (1.0 + ((-1) ** i) * 0.02), 2))
        # widen the last days to breach a 2-ATR stop
        path = rng_vals[:20] + [round(rng_vals[19] * 0.90, 2),
                                round(rng_vals[19] * 0.82, 2),
                                round(rng_vals[19] * 0.80, 2),
                                round(rng_vals[19] * 0.79, 2),
                                round(rng_vals[19] * 0.78, 2)]
        prices = _bar_rows(days, {X: path, Y: [50.0] * 25})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]),
                  risk_policies=[ATRStopLossPolicy(n_atr=2.0)])
        )
        _assert_results_equal(py, rust)
        assert any(e["asset_id"] == X for e in py.forced_exits), (
            "ATR stop scenario must fire"
        )
        assert rust.forced_exits[0]["reason"].startswith("atr_stop")

    def test_atr_values_synced_to_policy_state(self, monkeypatch) -> None:
        from cquant.riskguard.policies.atr_stop_loss import ATRStopLossPolicy

        days = _weekdays(date(2025, 1, 6), 25)
        x = [100.0] * 10 + [90.0, 88.0, 86.0] + [85.0] * 12
        prices = _bar_rows(days, {X: x})
        pol_py = ATRStopLossPolicy(n_atr=1.5)
        pol_rust = ATRStopLossPolicy(n_atr=1.5)

        engine = VectorBacktestEngine()
        engine.run(_spec(prices, _ScriptedSignals({}, [X]), risk_policies=[pol_py]))

        monkeypatch.setenv("CQUANT_RUST_ENGINE", "1")
        engine.run(_spec(prices, _ScriptedSignals({}, [X]), risk_policies=[pol_rust]))
        assert last_dispatch_status() == "rust"
        assert pol_py.get_state() == pol_rust.get_state(), (
            "post-run policy get_state (persisted to gold_risk_policy_states) "
            "must match between paths"
        )


class TestPreTradeDualPath:
    def test_drawdown_breaker_chain(self) -> None:
        days = _weekdays(date(2025, 1, 6), 10)
        # steadily falling X drives the NAV-estimator drawdown down
        x = [100.0, 99.0, 98.0, 97.0, 96.0, 95.0, 94.0, 93.0, 92.0, 91.0]
        prices = _bar_rows(days, {X: x, Y: [50.0] * 10})
        breaker = DrawdownBreakerPolicy(levels=[(-0.02, 0.0), (-0.005, 0.5)])
        lev = LeverageLimitPolicy(max_gross_leverage=1.5)
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X, Y]),
                  risk_policies=[lev, breaker])
        )
        _assert_results_equal(py, rust)
        decisions = [d for d in rust.pretrade_decisions
                     if d["decision"] != "approved"]
        assert decisions, "drawdown breaker scenario must clip or reject"

    def test_policy_names_and_reasons_recorded(self) -> None:
        days = _weekdays(date(2025, 1, 6), 6)
        prices = _bar_rows(days, {X: [100.0] * 6})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]),
                  risk_policies=[LeverageLimitPolicy(max_gross_leverage=2.0),
                                 FixedStopLossPolicy(stop_pct=-0.05)])
        )
        _assert_results_equal(py, rust)
        first = rust.pretrade_decisions[0]
        assert first["policy_names"] == ["leverage_limit", "fixed_stop_loss"]
        assert first["reasons"] == []


# --------------------------------------------------------- S42 regime


class _ScriptedRegime:
    def __init__(self, scale_by_date: dict[date, float]) -> None:
        self._scale = scale_by_date

    def evaluate(self, td: date):
        from cquant.strategy_dsl.regime import RegimeResult

        return RegimeResult(position_scale=self._scale.get(td, 1.0), state=None)


class TestRegimeDualPath:
    def test_scale_three_states_with_latch(self) -> None:
        days = _weekdays(date(2025, 1, 6), 20)
        prices = _bar_rows(days, {X: [100.0] * 20, Y: [50.0] * 20})
        d = {i: days[i] for i in range(20)}
        scales = {d[0]: 1.0, d[5]: 0.0, d[10]: 0.0, d[15]: 0.5}
        plan = {d[10]: []}  # empty-signal rebalance while latched
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals(plan, [X, Y]),
                  regime_sm=_ScriptedRegime(scales), rebalance_frequency="1w")
        )
        _assert_results_equal(py, rust)
        assert any(e["reason"] == "regime_risk_off" for e in rust.forced_exits)
        assert not rust.regime_scale_history.is_empty()


# ----------------------------------------------- S04/S63 + GAP6 delisting


class TestEdgeContractsDualPath:
    def test_s63_empty_signal_keeps_holdings(self) -> None:
        days = _weekdays(date(2025, 1, 6), 6)
        prices = _bar_rows(days, {X: [100.0] * 6})
        plan = {days[2]: [], days[3]: []}
        py, rust = _run_both(_spec(prices, _ScriptedSignals(plan, [X])))
        _assert_results_equal(py, rust)

    def test_gap6_delisted_asset_nav_zero_path(self) -> None:
        # X's data ends mid-window (delisting): NAV contribution vanishes,
        # the sell is unreachable, ffill does not extrapolate.
        days = _weekdays(date(2025, 1, 6), 8)
        rows = []
        for i, d in enumerate(days):
            for aid, p in ((X, 100.0), (Y, 50.0)):
                if aid == X and i >= 4:
                    continue
                rows.append({
                    "asset_id": aid, "trade_date": d,
                    "open": p, "high": p * 1.005, "low": p * 0.995, "close": p,
                    "volume": 1e8, "amount": p * 1e8, "is_suspended": False,
                })
        prices = pl.DataFrame(rows)
        py, rust = _run_both(_spec(prices, _ScriptedSignals({}, [X, Y])))
        _assert_results_equal(py, rust)

    def test_gap8_order_competition_rerun_determinism(self) -> None:
        # Cash-constrained buy competition: same input → identical fills on
        # both paths (row order decides who fills first).
        days = _weekdays(date(2025, 1, 6), 4)
        many = [f"SSE:{600001 + i:06d}" for i in range(30)]
        paths = {a: [10.0 * (1 + i * 0.01)] * 4 for i, a in enumerate(many)}
        prices = _bar_rows(days, paths)
        py, rust = _run_both(_spec(prices, _ScriptedSignals({}, many)))
        _assert_results_equal(py, rust)
        assert py.fills.filter(pl.col("side") == "buy").height < len(many) * 3


# -------------------------------------------- warmup + benchmark + fees


class TestAssemblySurfacesDualPath:
    def test_warmup_days_bit_identical(self) -> None:
        days = _weekdays(date(2025, 1, 6), 12)
        prices = _bar_rows(days, {X: [100.0 + i for i in range(12)],
                                  Y: [50.0] * 12})
        spec = _spec(prices, _ScriptedSignals({}, [X, Y]))
        spec.start_date = days[4]  # first 4 rows are warmup-only context
        spec.warmup_days = 4
        py, rust = _run_both(spec)
        _assert_results_equal(py, rust)

    def test_benchmark_series_bit_identical(self) -> None:
        days = _weekdays(date(2025, 1, 6), 8)
        prices = _bar_rows(days, {X: [100.0 + i for i in range(8)],
                                  Y: [50.0] * 8,
                                  "SSE:000300": [4000.0 + 10 * i for i in range(8)]})
        spec = _spec(prices, _ScriptedSignals({}, [X, Y]))
        spec.benchmark_asset_id = "SSE:000300"
        py, rust = _run_both(spec)
        _assert_results_equal(py, rust)
        assert py.metrics.beta is not None


# ------------------------------------- production assembly (GA-engine level)


class TestProductionAssemblyDualPath:
    """The perf_equiv synthetic capture through the REAL BacktestRunner
    assembly (DSL strategy + EqualWeightSizer), Rust engine engaged, vs
    the committed frozen fixtures — the production-path counterpart of
    test_perf_equivalence_baseline.py's GA/GA-rust gates."""

    @pytest.fixture(scope="class")
    def _capture(self):
        import importlib.util
        import os
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        spec = importlib.util.spec_from_file_location(
            "perf_equiv_gen_r2", repo / "python/tests/fixtures/perf_equiv/generate_fixtures.py"
        )
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        os.environ["CQUANT_RUST_ENGINE"] = "1"
        os.environ["CQUANT_CHECKPOINT_INTERVAL_SEC"] = "0"
        try:
            prices = gen.build_synthetic_prices()
            factors = gen.build_synthetic_factors(prices)
            rec = gen.run_production_capture(prices, factors)
        finally:
            os.environ.pop("CQUANT_RUST_ENGINE", None)
        assert last_dispatch_status() == "rust", (
            "production assembly must engage the Rust engine (not decline)"
        )
        rec["_fixture_dir"] = gen.FIXTURE_DIR / "synthetic"
        return rec

    def test_fills_match_frozen_fixture(self, _capture) -> None:
        from polars.testing import assert_frame_equal

        fix = pl.read_parquet(_capture["_fixture_dir"] / "fills.parquet").sort(
            ["trade_date", "asset_id", "side"])
        assert_frame_equal(_capture["fills"], fix, check_exact=True)

    def test_nav_matches_frozen_fixture(self, _capture) -> None:
        from polars.testing import assert_frame_equal

        fix = pl.read_parquet(_capture["_fixture_dir"] / "nav.parquet").sort("trade_date")
        assert_frame_equal(_capture["nav"], fix, check_exact=True)


# ------------------------------------------------------ declines are honest


class TestDeclines:
    def test_custom_sizer_declines_with_status(self, monkeypatch) -> None:
        from cquant.core.types import TargetWeights
        from cquant.riskguard.models import SizingContext
        from cquant.riskguard.sizers.base import PositionSizer

        class _FixedSizer(PositionSizer):
            @property
            def name(self) -> str:
                return "fixed"

            def target_weights(self, signals, ctx: SizingContext) -> TargetWeights:
                return TargetWeights(
                    strategy_id="", rebalance_date=ctx.as_of_date,
                    weights={X: 0.5}, sizer_name=self.name,
                )

        days = _weekdays(date(2025, 1, 6), 4)
        prices = _bar_rows(days, {X: [100.0] * 4})
        engine = VectorBacktestEngine()
        monkeypatch.setenv("CQUANT_RUST_ENGINE", "1")
        result = engine.run(_spec(prices, _ScriptedSignals({}, [X]),
                                  sizer=_FixedSizer()))
        assert last_dispatch_status() == "declined:sizer"
        assert result.fills.height > 0  # Python oracle completed the run

    def test_scripted_policy_declines_with_status(self, monkeypatch) -> None:
        from cquant.riskguard.policies.stop_loss import FixedStopLossPolicy

        class _Custom(FixedStopLossPolicy):
            pass

        days = _weekdays(date(2025, 1, 6), 4)
        prices = _bar_rows(days, {X: [100.0] * 4})
        engine = VectorBacktestEngine()
        monkeypatch.setenv("CQUANT_RUST_ENGINE", "1")
        engine.run(_spec(prices, _ScriptedSignals({}, [X]),
                         risk_policies=[_Custom(stop_pct=-0.05)]))
        assert last_dispatch_status() == "declined:policy"

    def test_flag_off_status(self) -> None:
        os.environ.pop("CQUANT_RUST_ENGINE", None)
        days = _weekdays(date(2025, 1, 6), 3)
        prices = _bar_rows(days, {X: [100.0] * 3})
        engine = VectorBacktestEngine()
        engine.run(_spec(prices, _ScriptedSignals({}, [X])))
        assert last_dispatch_status() == "off"


# --------------------------------------- S64 negative-strength default sizing


class _StrengthScripted(Strategy):
    """ScriptedSignals twin emitting per-asset signal strengths.

    R0 S64 gates: the default sizing renormalizes 1/n over the
    positive-strength set — negative strengths neither enter the target
    dict nor count toward n. The historical bug (R3-P2H): the Rust path
    divided by the full emitted count (survivor kept 1/n_all).
    """

    _SCHEMA = {
        "asset_id": pl.Utf8, "signal_date": pl.Date, "direction": pl.Utf8,
        "strength": pl.Float64, "confidence": pl.Float64,
    }

    def __init__(
        self,
        plan: dict[date, list[tuple[str, float]]],
        default_rows: list[tuple[str, float]],
    ) -> None:
        self._plan = plan
        self._default = list(default_rows)

    @property
    def strategy_id(self) -> str:
        return "s64-strength-scripted"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        rows = self._plan.get(ctx.as_of_date, self._default)
        if not rows:
            return pl.DataFrame(schema=self._SCHEMA)
        return pl.DataFrame({
            "asset_id": [a for a, _ in rows],
            "signal_date": [ctx.as_of_date] * len(rows),
            "direction": ["long"] * len(rows),
            "strength": [s for _, s in rows],
            "confidence": [1.0] * len(rows),
        })


class TestS64NegativeStrengthSizingDualPath:
    """Three-state negative-strength sizing gates (R0 S64, R4).

    Each test asserts BOTH (a) full observable bit-equality between the
    Python oracle and the Rust engine path, and (b) the normative weight
    VALUES on each path — equality alone could pass with both sides wrong
    (the R3-P2H lesson: parity gates all used positive-strength signals,
    so the two semantics were indistinguishable).
    """

    def test_single_positive_pick_sizes_to_full_weight(self) -> None:
        # Minimal reproduction (R3-P2H): 2 signals with 1 negative → the
        # positive survivor must target 1.0 (renormalized), never 0.5.
        days = _weekdays(date(2025, 1, 6), 5)
        prices = _bar_rows(days, {X: [100.0] * 5, Y: [50.0] * 5})
        plan = {days[0]: [(X, 0.7), (Y, -0.4)]}
        py, rust = _run_both(_spec(prices, _StrengthScripted(plan, [(X, 1.0)])))
        _assert_results_equal(py, rust)
        for res in (py, rust):
            xw = res.positions.filter(pl.col("asset_id") == X)["target_weight"]
            assert xw.len() > 0 and xw[0] == 1.0, (
                f"S64: single positive pick must weigh 1.0, got {xw.to_list()}"
            )
            assert res.positions.filter(pl.col("asset_id") == Y).is_empty(), (
                "negative-strength asset must never receive a target row"
            )
        # Full allocation actually reached the fills (not just the dict):
        # 1.0 × NAV × 0.98 buffer / ¥100 price → ~9800 shares in lots.
        buy_qty = rust.fills.filter(
            (pl.col("asset_id") == X) & (pl.col("side") == "buy"))["qty"]
        assert 9700 <= buy_qty[0] <= 9800

    def test_multiple_positives_renormalize_with_negatives(self) -> None:
        # 2 positives + 1 negative → each positive weighs exactly 1/2
        # (not 1/3), on both paths.
        days = _weekdays(date(2025, 1, 6), 5)
        z = "SSE:600300"
        prices = _bar_rows(days, {X: [100.0] * 5, Y: [50.0] * 5, z: [30.0] * 5})
        plan = {days[0]: [(X, 0.9), (Y, 0.4), (z, -0.9)]}
        py, rust = _run_both(_spec(prices, _StrengthScripted(plan, [(X, 1.0)])))
        _assert_results_equal(py, rust)
        for res in (py, rust):
            w = dict(zip(
                res.positions.filter(pl.col("trade_date") == days[1])["asset_id"],
                res.positions.filter(pl.col("trade_date") == days[1])["target_weight"],
            ))
            assert w == {X: 0.5, Y: 0.5}, f"S64 renormalization: got {w}"
            assert z not in w

    def test_all_negative_day_empty_targets_keep_committed(self) -> None:
        # Positive days bracket an all-negative rebalance: it must emit NO
        # target rows and NOT liquidate the committed positions (S63
        # downstream of the empty S64 weight set). Empty default keeps
        # unlisted days signal-free; the bracketing positive days keep ≥2
        # return periods so metrics stay NaN-free for the strict
        # metrics == metrics equality in _assert_results_equal.
        days = _weekdays(date(2025, 1, 6), 6)
        prices = _bar_rows(days, {X: [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
                                  Y: [50.0, 50.5, 51.0, 51.5, 52.0, 52.5]})
        plan = {
            days[0]: [(X, 1.0), (Y, 1.0)],
            days[2]: [(X, -0.5), (Y, -0.5)],   # all-negative rebalance
            days[3]: [(X, 1.0), (Y, 1.0)],
            days[4]: [(X, 1.0), (Y, 1.0)],
        }
        py, rust = _run_both(_spec(prices, _StrengthScripted(plan, [])))
        _assert_results_equal(py, rust)
        for res in (py, rust):
            rows_on_exec = res.positions.filter(pl.col("trade_date") == days[3])
            assert rows_on_exec.is_empty(), (
                "all-negative day must produce no target rows "
                f"(got {rows_on_exec}"
            )
            sells = res.fills.filter(pl.col("side") == "sell")
            assert sells.is_empty(), "committed holdings must survive"
            assert res.fills.filter(pl.col("asset_id") == X).height > 0

    def test_mixed_multi_day_churn_bit_identical(self) -> None:
        # Sign-flipping membership across rebalances: renormalization
        # interacts with the 0.001 trigger band and lot rounding — the
        # pre-fix Rust path diverged exactly here (weights off by
        # n_all/n_positive → band crossings differ per asset).
        days = _weekdays(date(2025, 1, 6), 15)
        z = "SSE:600300"
        px = {X: [100.0 + 5 * i for i in range(15)],
              Y: [50.0] * 15,
              z: [30.0 + 0.5 * i for i in range(15)]}
        prices = _bar_rows(days, px)
        plan = {
            days[0]: [(X, 1.0), (Y, -0.3)],              # 1 pos → X @ 1.0
            days[4]: [(X, 0.2), (Y, 0.6), (z, -0.1)],    # 2 pos → 0.5/0.5
            days[8]: [(X, -1.0), (Y, 0.1), (z, 0.9)],    # swap: Y,z @ 0.5
            days[11]: [(X, 0.8), (Y, 0.1), (z, 0.1)],    # 3 pos → 1/3 each
        }
        py, rust = _run_both(_spec(prices, _StrengthScripted(plan, [(X, 1.0)])))
        _assert_results_equal(py, rust)
        # Normative anchors on the rebalance transitions (T+1 exec dates).
        def _w(res, d):
            f = res.positions.filter(pl.col("trade_date") == d)
            return dict(zip(f["asset_id"], f["target_weight"]))
        assert _w(py, days[1]) == {X: 1.0}
        assert _w(py, days[5]) == {X: 0.5, Y: 0.5}
        assert _w(py, days[9]) == {Y: 0.5, z: 0.5}
        assert _w(py, days[12]) == pytest.approx(
            {X: 1 / 3, Y: 1 / 3, z: 1 / 3})
        assert py.fills.height >= 8, "scenario must produce meaningful churn"


# ------------------------- R3-P2 上报② regression: small-universe MF fills


class TestR3P2SmallUniverseMFDualPath:
    """MF fills-count parity on a small asset universe (R3-P2 report item 2).

    MultiFactor strengths are cross-sectional z-score composites — with a
    small universe the top_n picks routinely include negative composites,
    so the default-sizing renormalization is on the critical path. The
    reported symptom (MF fills 37 vs 36 between engines, root cause
    chased in R3-P2H) came from renormalization differences moving
    per-asset weight deltas across the 0.001 trigger band.
    """

    _ASSETS = [X, Y, "SSE:600300", "SSE:600400", "SSE:600500"]

    @staticmethod
    def _features(days: list[date]) -> pl.DataFrame:
        # Per-day mom cross-sections engineered so the top-3 composite
        # picks mix signs across rebalances:
        #   shape A [5, 4, -1, -2, -3]   → 2 positive picks + 1 negative
        #   shape B [5, -1, -2, -3, -4]  → 1 positive pick + zero + negative
        #   shape C [1, 2, 3, -9, -10]   → 3 positive picks
        shapes = [
            [5.0, 4.0, -1.0, -2.0, -3.0],
            [5.0, -1.0, -2.0, -3.0, -4.0],
            [1.0, 2.0, 3.0, -9.0, -10.0],
        ]
        rows = []
        for i, d in enumerate(days):
            shape = shapes[i % 3]
            for aid, mom in zip(TestR3P2SmallUniverseMFDualPath._ASSETS, shape):
                rows.append({"trade_date": d, "asset_id": aid,
                             "mom": mom + 0.01 * i})
        return pl.DataFrame(rows)

    def test_mf_fills_count_and_surface_bit_identical(self) -> None:
        from cquant.backtest_vector.strategies.multi_factor import (
            MultiFactorStrategy,
        )

        days = _weekdays(date(2025, 1, 6), 20)
        px = {a: [20.0 + 3.0 * i for i in range(20)] for a in self._ASSETS}
        prices = _bar_rows(days, px)
        strategy = MultiFactorStrategy(
            strategy_id="r4-mf-small-universe",
            factor_weights={"mom": 1.0},
            top_n=3,
        )
        spec = _spec(prices, strategy, rebalance_frequency="1w")
        spec.features = self._features(days)
        py, rust = _run_both(spec)
        _assert_results_equal(py, rust)

        # The regression core: fills COUNT parity (37 vs 36 pre-fix).
        assert py.fills.height == rust.fills.height, (
            f"R3-P2 regression: MF fills count diverged "
            f"({py.fills.height} vs {rust.fills.height})"
        )
        assert py.fills.height == 8, (
            "oracle fills count drifted — scenario anchor moved; "
            "re-derive expectations alongside any intentional change"
        )
        # The renormalized shapes must actually occur in this scenario
        # (otherwise the gate is vacuous for S64).
        weights_by_day: dict[date, dict[str, float]] = {}
        for d, a, w in zip(
                py.positions["trade_date"], py.positions["asset_id"],
                py.positions["target_weight"]):
            weights_by_day.setdefault(d, {})[a] = w
        renorm_shapes = {
            tuple(sorted(ws.items()))
            for ws in weights_by_day.values()
            if ws
        }
        assert any(
            all(w == 1.0 for _, w in shape) and len(shape) == 1
            for shape in renorm_shapes
        ), "scenario must exercise the single-positive 1.0 shape"
        assert any(
            all(w == pytest.approx(1 / 3) for _, w in shape) and len(shape) == 3
            for shape in renorm_shapes
        ), "scenario must exercise the 3-positive renormalized shape"


# ------------------------------------------------- reason-string formatting


class TestReasonStringParity:
    """Rust reason strings must match CPython f-string rendering."""

    @pytest.mark.parametrize(
        ("value", "precision", "expected"),
        [
            (-0.08, 2, "-8.00%"),
            (0.123456789, 2, "12.35%"),
            (0.1635, 2, "16.35%"),  # scaled-first: 0.1635*100 = 16.350000000000001
            (-0.05, 2, "-5.00%"),
            (1.0, 0, "100%"),
            (0.5, 0, "50%"),
        ],
    )
    def test_percent_format(self, value: float, precision: int, expected: str) -> None:
        # The oracle's formatting reference:
        assert f"{value:.{precision}%}" == expected

    def test_forced_exit_reason_matches_python_template(self) -> None:
        days = _weekdays(date(2025, 1, 6), 4)
        prices = _bar_rows(days, {X: [100.0, 100.0, 92.0, 92.0]})
        py, rust = _run_both(
            _spec(prices, _ScriptedSignals({}, [X]),
                  risk_policies=[FixedStopLossPolicy(stop_pct=-0.05)])
        )
        pnl = (92.0 - 100.0) / 100.0
        expected = f"fixed_stop_loss: P&L {pnl:.2%} < -{-0.05:.2%}"
        assert rust.forced_exits[0]["reason"] == expected
        assert rust.forced_exits[0]["reason"] == py.forced_exits[0]["reason"]


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
