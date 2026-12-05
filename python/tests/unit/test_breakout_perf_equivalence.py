"""S1-T7: BreakoutPullback 向量化重写的位级等价 + 性能回归门禁。

Three gates (all must hold for the performance rewrite to count):

1. **Production-assembly bit equivalence (G3)** — rebuild the recorded
   scenario deterministically, run it through ``BacktestRunner.run`` (real
   catalog + engine + fill simulator + persistence, exactly like
   ``generate_fixtures.py --only breakout`` did on the pre-optimization
   code) and compare signals / fills / NAV against the frozen reference
   parquet **bit for bit**. Any float drifting in the strategy layer
   surfaces as a fill price / NAV divergence here.
2. **Full-scale signal digest** — same generator, 1000×250 frame, sha256
   over the strategy's signal frame on the last three trade days; digests
   were recorded from the pre-optimization implementation (main:1cdb0b6)
   and must not change.
3. **Wall tripwire** — one ``generate_signals`` call on the 1000×250
   frame at the last trade day must stay far below the pre-optimization
   cost (measured 10.2 s at this scale/day; bound set to 5 s ≈ 2x head
   room so CI jitter cannot trip it while a real algorithmic regression
   — e.g. reintroducing a per-asset Python loop — will, at ~30x).

Plus the dropped-rows log aggregation contract (<= 1 INFO per run).
"""

from __future__ import annotations

import hashlib
import logging
import sys
import time
from pathlib import Path

import polars as pl
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FIXTURE_DIR = _REPO_ROOT / "python" / "tests" / "fixtures" / "perf_equiv"
for _p in (_REPO_ROOT / "python", _FIXTURE_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import generate_fixtures as gf  # noqa: E402

from cquant.backtest_vector.strategy import StrategyContext  # noqa: E402
from cquant.backtest_vector.strategies.breakout_pullback import (  # noqa: E402
    BreakoutPullbackStrategy,
)

# Recorded from the pre-optimization implementation (main:1cdb0b6) via
# bench_breakout([(1000, 250)], n_probe_days=3) — probes are trade days
# 247/248/249 of the deterministic full-market frame.
PRE_OPT_DIGESTS_1000x250 = [
    "b167b5032fd7acdf",
    "c77c8f860824e0a2",
    "7af1e3a9fd6eb8b4",
]

# Pre-optimization wall at this scale/day: 10.2 / 10.4 / 10.1 s (same
# recording session; post-optimization measured 0.16-0.31 s ≈ 50x).
PRE_OPT_WALL_1000x250_S = 10.2
WALL_TRIPWIRE_S = 5.0


def _assert_bit_equal(left: pl.DataFrame, right: pl.DataFrame, label: str) -> None:
    """Exact, bit-level frame comparison (null- and NaN-aware)."""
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
                f"{label}.{c}: {bad.sum()} cells differ bit-wise"
            )
        else:
            assert l.equals(r), f"{label}.{c}: values differ"


def _signal_digest(sig: pl.DataFrame) -> str:
    payload = "".join(
        f"{r['asset_id']}|{r['direction']}|{r['strength']!r}|{r['confidence']!r}"
        for r in sig.sort(["asset_id", "direction"]).iter_rows(named=True)
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


class TestProductionBitEquivalence:
    """G3: end-to-end through BacktestRunner vs frozen pre-opt parquet."""

    def test_signals_fills_nav_bit_identical(self):
        prices = gf.build_breakout_scenario_prices()
        rec = gf.run_breakout_capture(prices)
        ref_dir = _FIXTURE_DIR / "breakout"
        for name in ("signals", "fills", "nav"):
            ref = pl.read_parquet(ref_dir / f"{name}.parquet")
            _assert_bit_equal(rec[name], ref, name)
        # sanity: the reference itself must stay non-trivial
        meta = gf.json.loads((ref_dir / "meta.json").read_text())
        assert meta["recorded"]["fills_rows"] > 0
        assert meta["recorded"]["nav_rows"] > 0

    def test_signals_fills_nav_bit_identical_rust_fill(self, monkeypatch):
        """R1 Rust 内核路径（GC-rust）：CQUANT_RUST_FILL=1 下同场景生产装配，
        signals/fills/NAV 仍与冻结参照逐位一致。"""
        import pytest  # noqa: F401  (needed for importorskip symmetry)

        pytest.importorskip(
            "cquant_py", reason="Rust cquant_py wheel not built (maturin develop)")
        monkeypatch.setenv("CQUANT_RUST_FILL", "1")
        monkeypatch.setenv("CQUANT_CHECKPOINT_INTERVAL_SEC", "0")  # thread-budget: see GA-rust note
        prices = gf.build_breakout_scenario_prices()
        rec = gf.run_breakout_capture(prices)
        ref_dir = _FIXTURE_DIR / "breakout"
        for name in ("signals", "fills", "nav"):
            ref = pl.read_parquet(ref_dir / f"{name}.parquet")
            _assert_bit_equal(rec[name], ref, name)


@pytest.fixture(scope="module")
def full_market_1000() -> pl.DataFrame:
    return gf.build_breakout_full_market_prices(n_assets=1000, n_days=250)


class TestFullScaleEquivalence:
    def test_signal_digests_match_pre_opt(self, full_market_1000):
        days = full_market_1000["trade_date"].unique().sort()
        strat = BreakoutPullbackStrategy(strategy_id="equiv_1000")
        digests = []
        for k in (len(days) - 3, len(days) - 2, len(days) - 1):
            ctx = StrategyContext(
                as_of_date=days[k], universe_id="all", prices=full_market_1000
            )
            digests.append(_signal_digest(strat.generate_signals(ctx)))
        assert digests == PRE_OPT_DIGESTS_1000x250, (
            f"signal frame drifted from pre-optimization reference: {digests}"
        )


class TestWallTripwire:
    def test_last_day_generate_signals_wall(self, full_market_1000):
        days = full_market_1000["trade_date"].unique().sort()
        strat = BreakoutPullbackStrategy(strategy_id="bench_1000")
        ctx = StrategyContext(
            as_of_date=days[-1], universe_id="all", prices=full_market_1000
        )
        t0 = time.perf_counter()
        strat.generate_signals(ctx)
        wall = time.perf_counter() - t0
        assert wall < WALL_TRIPWIRE_S, (
            f"generate_signals wall {wall:.2f}s >= {WALL_TRIPWIRE_S}s "
            f"(pre-opt was {PRE_OPT_WALL_1000x250_S}s — algorithmic regression?)"
        )


class TestDroppedRowsLogAggregation:
    def test_single_info_per_run_instance(self, caplog):
        import numpy as np  # noqa: F401  (scenario builder needs numpy)

        prices = gf.build_breakout_scenario_prices()
        # scenario gap assets (BP0100..) carry missing days -> NULL OHLCV
        # rows only after the run-level reindex; emulate directly by
        # nulling a slice of one asset's rows.
        dirty = prices.filter(pl.col("asset_id") == "SSE:BP0000").with_columns(
            pl.when(pl.col("trade_date").is_in(
                prices["trade_date"].unique().sort().slice(150, 3).to_list()
            )).then(None).otherwise(pl.col("open")).alias("open")
        )
        frame = pl.concat([
            prices.filter(pl.col("asset_id") != "SSE:BP0000"), dirty
        ]).sort(["trade_date", "asset_id"])
        days = frame["trade_date"].unique().sort()

        strat = BreakoutPullbackStrategy(strategy_id="log_agg")
        with caplog.at_level(logging.DEBUG, logger="cquant.backtest_vector."
                                "strategies.breakout_pullback"):
            for k in (240, 245, 250):
                strat.generate_signals(StrategyContext(
                    as_of_date=days[k], universe_id="all", prices=frame))

        infos = [r for r in caplog.records if r.levelno == logging.INFO]
        debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
        assert len(infos) == 1, f"expected exactly 1 INFO, got {len(infos)}"
        assert len(debugs) >= 2, "per-call detail should land at DEBUG"
        stats = strat.null_drop_stats
        assert stats["rows"] > 0 and stats["assets"] == 1
