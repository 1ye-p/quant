"""R3-P3: BreakoutPullback precompute-once 位级等价 + 接线激活闸门.

Gates for docs/plans/2026-12-18-r3p3-breakout-precompute-spike.md (verdict:
equivalent + >=2x, integrated). The engine now builds the run-level
indicator frame ONCE per run (S43 ATR pattern) for opt-in strategies and
hands it to ``generate_signals`` via ``ctx.extra['breakout_precompute']``;
these gates keep that wiring honest:

1. **Kernel end-invariance (the heart)** — for random frames across many
   seeds and per-asset shapes, ``build_breakout_precompute(prefix)`` must
   equal ``build_breakout_precompute(full).filter(trade_date <= d)`` on
   every indicator column, every row, bitwise. This is the direct probe of
   the S1-T7 trap: Polars rolling kernels are NOT start-invariant (a
   tail-truncated series shifts reads by 1 ULP — the rejected S1-T7
   optimization) but are end-invariant (extending the series after the
   read row does not change the read), as S43 evidenced for ATR and R3-P3
   verified for the full Breakout stack.
2. **Signal equivalence** — legacy per-day recompute vs the artifact read
   path must emit ``.equals()``-identical frames INCLUDING row order (S29:
   buys strength desc + asset_id asc, sells by asset_id) across probe
   days and seeds, on pattern-firing frames (non-vacuous outputs) and
   noise; without the artifact the strategy must behave exactly as before
   (standalone fallback).
3. **Full-scale digest** — on the 1000x250 deterministic full-market frame
   the read path must reproduce the legacy signal digests on the last
   three trade days (legacy digests are frozen vs pre-optimization
   main:1cdb0b6 in test_breakout_perf_equivalence.py).
4. **Production assembly + wiring-fires (G3)** — the frozen breakout
   fixture (signals/fills/NAV parquet, 216 fills) must reproduce
   bit-for-bit through the REAL engine with NO test-side injection, AND
   the precompute artifact must actually reach the strategy on every
   rebalance day (guards the "implemented correctly, wired incompletely"
   failure mode — a silently dead artifact would leave the legacy path
   running and this assertion would count zero hits).
5. **Config fingerprint guard (G5)** — an artifact built under a
   different config must fail loud, not read wrong values silently.
"""

from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FIXTURE_DIR = _REPO_ROOT / "python" / "tests" / "fixtures"
for _p in (_REPO_ROOT / "python", _FIXTURE_DIR / "perf_equiv"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import numpy as np  # noqa: E402
import polars as pl  # noqa: E402
import pytest  # noqa: E402

import generate_fixtures as gf  # noqa: E402

from cquant.backtest_vector.engine import VectorBacktestEngine  # noqa: E402
from cquant.backtest_vector.strategy import StrategyContext  # noqa: E402
from cquant.backtest_vector.strategies.breakout_pullback import (  # noqa: E402
    BreakoutPullbackConfig,
    BreakoutPullbackStrategy,
    build_breakout_precompute,
)

_PC_KEY = "breakout_precompute"

_N_SEEDS = 12
# entry windows (T in [2, N=10] after a big yang) and 3-day dump windows are
# narrow — a coarse stride makes the non-vacuousness assertion flaky.
_DAYS_STRIDE = 3


def _assert_bit_equal(left: pl.DataFrame, right: pl.DataFrame, label: str) -> None:
    """Exact, bit-level, ORDER-SENSITIVE frame comparison (null/NaN-aware)."""
    assert left.columns == right.columns, f"{label}: column drift {left.columns}"
    assert left.height == right.height, (
        f"{label}: row drift {left.height} vs {right.height}"
    )
    for c, dtype in zip(left.columns, left.dtypes):
        l, r = left[c], right[c]
        assert l.dtype == r.dtype, f"{label}.{c}: dtype drift {l.dtype} vs {r.dtype}"
        if l.dtype == pl.Float64:
            eq = (
                (l == r)
                | (l.is_nan() & r.is_nan())
                | (l.is_null() & r.is_null())
            )
            bad = ~eq.fill_null(False)
            assert not bad.any(), (
                f"{label}.{c}: {bad.sum()} cells differ bit-wise; "
                f"first: {[(i, l[i], r[i]) for i in bad.arg_true()[:3]]}"
            )
        else:
            assert l.equals(r), f"{label}.{c}: values differ"


# ── fuzz frame generator ──────────────────────────────────────────────────


def _fuzz_frame(seed: int) -> pl.DataFrame:
    """Deterministic mixed-shape frame: pattern assets (entries fire —
    _bp_shape proven to exercise the full condition stack), random-walk
    noise assets, missing-day gaps, present-but-NULL rows, short histories.

    Every asset gets a DIFFERENT row extent/date alignment so per-asset
    prefix indexing and the last-row read are stressed, not just values.
    """
    rng = np.random.default_rng(seed)
    n_assets = int(rng.integers(4, 11))
    n_days = int(rng.integers(240, 320))
    days = gf._bp_days(n_days)
    rows: list[dict] = []
    for i in range(n_assets):
        role = i % 5
        first_day = 0
        skip: set[int] | None = None
        null_days: set[int] | None = None
        if role == 3:   # short history — below/near the 180 gate
            first_day = int(rng.integers(n_days - 175, n_days - 120))
        elif role == 4:  # gaps: missing rows AND present-but-NULL rows
            skip = set(range(140, 140 + int(rng.integers(1, 6))))
            null_days = set(range(180, 180 + int(rng.integers(1, 4))))
        if role <= 1:   # pattern assets (fire entries/exits)
            d0 = int(rng.integers(n_days - 90, n_days - 20))
            dump_after = d0 + 9 if role == 1 else None
            o, h, l, c, v = gf._bp_shape(
                n_days, gf._bp_asset_rng(i, seed=seed + 1), d0,
                8.0 + (i % 53) * 1.1, 0.002 + (i % 5) * 0.001, dump_after)
        else:           # random walk noise
            arng = np.random.default_rng(100_003 * seed + 7919 * i)
            o, h, l, c, v = ([0.0] * n_days for _ in range(5))
            cc = 6.0 + (i % 9) * 1.7
            for j in range(n_days):
                prev = cc
                cc = prev * (1 + arng.normal(0.003, 0.018))
                oo = prev * (1 + arng.normal(0.0, 0.005))
                o[j] = round(oo, 2)
                c[j] = round(cc, 2)
                h[j] = round(max(oo, cc) * (1 + abs(arng.normal(0, 0.004)) + 0.002), 2)
                l[j] = round(min(oo, cc) * (1 - abs(arng.normal(0, 0.004)) - 0.002), 2)
                v[j] = 1_050_000.0 * arng.uniform(0.4, 2.8)
        for j, d in enumerate(days):
            if j < first_day or (skip and j in skip):
                continue
            if null_days and j in null_days:
                rows.append({
                    "asset_id": f"FZ:{i:03d}", "trade_date": d,
                    "open": None, "high": None, "low": None, "close": None,
                    "volume": None,
                })
                continue
            rows.append({
                "asset_id": f"FZ:{i:03d}", "trade_date": d,
                "open": o[j], "high": h[j], "low": l[j], "close": c[j],
                "volume": v[j],
            })
    return pl.DataFrame(rows).sort(["trade_date", "asset_id"])


def _probe_days(frame: pl.DataFrame) -> list[date]:
    days = frame["trade_date"].unique().sort()
    # cross the 180-row gate and cover the tail densely
    return days[180::_DAYS_STRIDE].to_list() + days[-3:].to_list()


# ── gate 1: kernel end-invariance ─────────────────────────────────────────


class TestKernelEndInvariance:
    def test_prefix_build_equals_full_frame_read(self):
        """build(prefix) == build(full).filter(<= d) on ALL indicator
        columns, all rows, bitwise — for every fuzz seed/probe day. This is
        the direct S43-pattern proof at the kernel level (and the place a
        1-ULP failure would surface with a concrete diff sample)."""
        n_checks = 0
        for seed in range(_N_SEEDS):
            frame = _fuzz_frame(seed)
            pc = build_breakout_precompute(frame)
            cols = [c for c in pc.columns if c != "_pc_next_date"]
            for d in _probe_days(frame):
                prefix_pc = build_breakout_precompute(
                    frame.filter(pl.col("trade_date") <= d))
                full_pc = pc.filter(pl.col("trade_date") <= d).select(cols)
                _assert_bit_equal(
                    prefix_pc.select(cols), full_pc,
                    f"seed={seed} day={d}",
                )
                n_checks += 1
        assert n_checks >= 100, f"suspiciously few checks: {n_checks}"


# ── gate 2: signal equivalence ────────────────────────────────────────────


class TestSignalEquivalence:
    def test_artifact_reads_equal_legacy_signals(self):
        n_checks = 0
        n_nonempty = 0
        for seed in range(_N_SEEDS):
            frame = _fuzz_frame(seed)
            strat = BreakoutPullbackStrategy(strategy_id="equiv")
            art = strat.build_price_precompute(frame)
            assert art is not None, "fuzz frames carry OHLCV — artifact expected"
            fresh = BreakoutPullbackStrategy(strategy_id="equiv_legacy")
            for d in _probe_days(frame):
                end = frame["trade_date"].search_sorted(d, side="right")
                ctxp = frame.slice(0, end)
                s_leg = fresh.generate_signals(StrategyContext(
                    as_of_date=d, universe_id="all", prices=ctxp))
                s_art = strat.generate_signals(StrategyContext(
                    as_of_date=d, universe_id="all", prices=ctxp, extra=art))
                _assert_bit_equal(s_leg, s_art, f"seed={seed} day={d}")
                n_checks += 1
                n_nonempty += int(s_leg.height > 0)
        # the gate must not be vacuous: pattern assets must fire somewhere
        assert n_nonempty >= _N_SEEDS, (
            f"only {n_nonempty}/{n_checks} probe days produced signals — "
            "fuzz frames no longer exercise the entry/exit branches"
        )

    def test_fallback_without_artifact_equals_legacy(self):
        frame = gf.build_breakout_scenario_prices()
        days = frame["trade_date"].unique().sort()
        legacy = BreakoutPullbackStrategy(strategy_id="leg")
        wired = BreakoutPullbackStrategy(strategy_id="wired")
        for k in (215, 230, 240, 259):
            d = days[k]
            end = frame["trade_date"].search_sorted(d, side="right")
            ctx = StrategyContext(
                as_of_date=d, universe_id="all", prices=frame.slice(0, end))
            _assert_bit_equal(
                legacy.generate_signals(ctx), wired.generate_signals(ctx),
                f"fallback day idx={k}",
            )

    def test_mismatched_config_artifact_fails_loud(self):
        frame = gf.build_breakout_scenario_prices()
        days = frame["trade_date"].unique().sort()
        strat = BreakoutPullbackStrategy(strategy_id="g5")
        art = strat.build_price_precompute(frame)
        assert art is not None
        other = BreakoutPullbackStrategy(
            strategy_id="g5b",
            config=BreakoutPullbackConfig(max_positions=3),
        )
        end = frame["trade_date"].search_sorted(days[-1], side="right")
        ctx = StrategyContext(
            as_of_date=days[-1], universe_id="all",
            prices=frame.slice(0, end), extra=art)
        with pytest.raises(ValueError, match="different BreakoutPullbackConfig"):
            other.generate_signals(ctx)


# ── gate 3: full-scale digest ─────────────────────────────────────────────


class TestFullScaleDigest:
    def test_artifact_digests_equal_legacy_1000x250(self):
        """Artifact reads must reproduce the legacy digests on the 1000x250
        full-market frame (legacy values are themselves frozen vs
        pre-optimization main:1cdb0b6 — see PRE_OPT_DIGESTS_1000x250)."""
        import hashlib

        frame = gf.build_breakout_full_market_prices(n_assets=1000, n_days=250)
        strat = BreakoutPullbackStrategy(strategy_id="dig")
        art = strat.build_price_precompute(frame)
        assert art is not None
        fresh = BreakoutPullbackStrategy(strategy_id="dig_legacy")
        days = frame["trade_date"].unique().sort()
        for k in (len(days) - 3, len(days) - 2, len(days) - 1):
            d = days[k]
            end = frame["trade_date"].search_sorted(d, side="right")
            ctxp = frame.slice(0, end)
            digests = []
            for s, extra in ((fresh, None), (strat, art)):
                sig = s.generate_signals(StrategyContext(
                    as_of_date=d, universe_id="all", prices=ctxp,
                    extra=extra))
                payload = "".join(
                    f"{r['asset_id']}|{r['direction']}|{r['strength']!r}"
                    f"|{r['confidence']!r}"
                    for r in sig.sort(["asset_id", "direction"])
                    .iter_rows(named=True))
                digests.append(hashlib.sha256(payload.encode()).hexdigest()[:16])
            assert digests[0] == digests[1], (
                f"day idx={k}: legacy/artifact digest drift {digests}"
            )
            assert digests[0] in [
                "b167b5032fd7acdf", "c77c8f860824e0a2", "7af1e3a9fd6eb8b4",
            ], (
                f"day idx={k}: digest {digests[0]} drifted from the frozen "
                "pre-optimization reference (regression independent of R3-P3)"
            )


# ── gate 4: production assembly + wiring-fires (G3) ───────────────────────


class TestProductionAssembly:
    def _run_capture(self):
        """BacktestRunner.run over the frozen scenario — NO test-side
        injection: the R3-P3 engine wiring must build and deliver the
        artifact on its own. Returns (signals, fills, nav, wiring)."""
        import os

        from cquant.backtest_vector.run import BacktestRunSpec, BacktestRunner
        from cquant.datahub.catalog import Catalog

        prices = gf.build_breakout_scenario_prices()

        wiring = {"artifact_days": 0, "rebalance_calls": 0}
        orig_gen = BreakoutPullbackStrategy.generate_signals

        def _counting_gen(self, ctx):
            wiring["rebalance_calls"] += 1
            if ctx.extra and _PC_KEY in ctx.extra:
                wiring["artifact_days"] += 1
            return orig_gen(self, ctx)

        with tempfile.TemporaryDirectory(prefix="r3p3_g3_") as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            cat: Catalog | None = None
            try:
                cat = Catalog(db_path=Path(tmp) / "r3p3.duckdb", repo_root=_REPO_ROOT)
                cat.initialize()
                conn = cat._get_conn()
                gf._insert(conn, prices, "silver_prices_1d", gf.PRICE_COLS)

                days = sorted(prices["trade_date"].unique().to_list())
                BreakoutPullbackStrategy.generate_signals = _counting_gen
                try:
                    runner = BacktestRunner(cat)
                    run_id = runner.run(BacktestRunSpec(
                        dataset_version="r3p3_equiv",
                        strategy_id="r3p3_equiv",
                        start_date=days[210],
                        end_date=days[-1],
                        strategy_type="BreakoutPullback",
                        breakout_config={"max_positions": 5},
                        initial_cash=gf.INITIAL_CASH,
                        random_seed=gf.SEED,
                        tags={"r3p3_equiv": True},
                    ))
                finally:
                    BreakoutPullbackStrategy.generate_signals = orig_gen

                signals = cat.query(
                    "SELECT trade_date, asset_id, signal, direction, confidence, "
                    "       target_weight "
                    "FROM gold_signals WHERE signal_set_version = ? "
                    "ORDER BY trade_date, asset_id, direction",
                    [run_id],
                )
                fills = cat.query(
                    "SELECT trade_date, asset_id, side, qty, price, notional, "
                    "       commission, stamp_duty, slippage, total_cost "
                    "FROM gold_fills WHERE run_id = ? "
                    "ORDER BY trade_date, asset_id, side",
                    [run_id],
                )
                nav = cat.query(
                    "SELECT trade_date, nav, cash, portfolio_return "
                    "FROM gold_portfolio_snapshots WHERE run_id = ? "
                    "ORDER BY trade_date",
                    [run_id],
                )
            finally:
                if cat is not None:
                    cat.close()
                os.chdir(cwd)
        return signals, fills, nav, wiring

    def test_signals_fills_nav_bit_identical_and_artifact_fires(self):
        signals, fills, nav, wiring = self._run_capture()

        # wiring-fires: the artifact must reach the strategy on EVERY
        # rebalance day (zero hits = dead wiring silently running legacy)
        assert wiring["rebalance_calls"] > 0
        assert wiring["artifact_days"] == wiring["rebalance_calls"], (
            f"precompute artifact reached the strategy on "
            f"{wiring['artifact_days']}/{wiring['rebalance_calls']} rebalance "
            "days — engine wiring is incomplete"
        )

        ref_dir = _FIXTURE_DIR / "perf_equiv" / "breakout"
        for name, got in (("signals", signals), ("fills", fills), ("nav", nav)):
            ref = pl.read_parquet(ref_dir / f"{name}.parquet")
            _assert_bit_equal(got, ref, name)
        assert fills.height > 0 and nav.height > 0, (
            "frozen scenario must produce fills/NAV for the gate to bind"
        )
