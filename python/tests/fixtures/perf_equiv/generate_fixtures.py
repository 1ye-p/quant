"""Equivalence fixture generation — production assembly path (BacktestRunner.run).

Records the three artifacts that the perf-batch equivalence gates (T2/T3/T5)
will compare against after refactoring the tradability / fill / ctx hot paths:

① ``{name}/tradability_all.parquet`` — per-rebalance-day full tradability flags
   ``[trade_date, asset_id, is_suspended, is_limit_up, is_limit_down]``
   captured by wrapping ``VectorBacktestEngine._build_tradability_today``
   *inside* a real production run (so the output shape is exactly what the
   engine sees, day by day).
② ``{name}/fills.parquet`` — persisted ``gold_fills`` rows for the run.
③ ``{name}/nav.parquet`` — ``gold_portfolio_snapshots`` NAV/cash series.

Fixture sets
------------
``synthetic/``
    50 assets × 120 trade days, deterministic (seed=42), with the three
    mandatory boundary constructs:
    - ST-named asset (``SSE:ST0001``) with ±5% daily moves — current logic has
      no ST branch (board detection → MAIN → ±10%), so the fixture locks the
      *current* ±10% behavior.
    - new listing without prev_close (prices start mid-window).
    - ``is_suspended`` column-missing short-circuit (recorded in meta.json as
      the None path; production SQL always emits the column, so this boundary
      is exercised via a direct engine call on a column-dropped frame).
    Plus limit-up / limit-down / suspended-range constructs for flag coverage.
``real_sample/``
    50 real assets × last 120 trade days from ``data/catalog.duckdb``
    (read-only). Requires the real catalog to regenerate; the recorded
    parquet files are the long-term reference.

Usage (from repo root, conda cQuanty)::

    python python/tests/fixtures/perf_equiv/generate_fixtures.py [--only synthetic|real]

Outputs land next to this script. Re-runs are deterministic for ``synthetic``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl

_REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(_REPO_ROOT / "python"))

from cquant.backtest_vector.engine import VectorBacktestEngine  # noqa: E402
from cquant.backtest_vector.run import BacktestRunSpec, BacktestRunner  # noqa: E402
from cquant.datahub.catalog import Catalog  # noqa: E402

FIXTURE_DIR = Path(__file__).resolve().parent
N_DAYS = 120
N_ASSETS = 50
SEED = 42
FEATURE_SET = "perf_equiv"
INITIAL_CASH = Decimal("1_000_000")

# Boundary asset roles (synthetic set). The remaining 44 assets are normal.
ST_ASSET = "SSE:ST0001"          # ST-named; ±5% daily moves; current logic → ±10% branch
LIMIT_UP_ASSET = "SSE:600100"     # at limit-up on even window days (close==high==prev*1.10)
LIMIT_DOWN_ASSET = "SSE:600200"   # at limit-down on even window days
SUSPENDED_ASSET = "SSE:600300"    # is_suspended=True for window days 30..59
NEW_LISTING_ASSET = "SSE:600400"  # prices start at day 60 → no prev_close on day 60
NORMAL_TOP_ASSET = "SSE:600001"   # normal asset ranked into top_n

TOP_N = 6  # top_n == number of boundary assets → every rebalance touches them

DSL_SPEC: dict = {
    "name": "perf_equiv",
    "score": [{"factor": "mom", "weight": 1.0}],
    "position": {"method": "equal_weight"},
}


def _trade_days(n: int, base: date = date(2025, 1, 1)) -> list[date]:
    """First n weekday dates from *base* (approximates trading calendar)."""
    days: list[date] = []
    d = base
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def build_synthetic_prices() -> pl.DataFrame:
    """Deterministic 50×120 OHLCV long table with boundary constructs."""
    days = _trade_days(N_DAYS)
    rng = np.random.default_rng(SEED)

    normals = [f"SSE:{600002 + i:06d}" for i in range(N_ASSETS - 6)]
    assets = [ST_ASSET, LIMIT_UP_ASSET, LIMIT_DOWN_ASSET, SUSPENDED_ASSET,
              NEW_LISTING_ASSET, NORMAL_TOP_ASSET] + normals

    rows: list[dict] = []
    price = {a: float(rng.uniform(10.0, 50.0)) for a in assets}

    for di, d in enumerate(days):
        for ai, a in enumerate(assets):
            prev = price[a]
            if a == NEW_LISTING_ASSET and di < 60:
                continue  # not yet listed → first row (day 60) has no prev_close

            if a == ST_ASSET:
                ret = 0.05 if di % 2 == 0 else -0.05  # ST-sized moves, no ST rule applied
            elif a == LIMIT_UP_ASSET and di >= 20 and di % 2 == 0:
                ret = 0.10  # rounds to the ±10% limit branch
            elif a == LIMIT_DOWN_ASSET and di >= 20 and di % 2 == 0:
                ret = -0.10
            else:
                ret = float(rng.normal(0.0005, 0.015))

            close = round(prev * (1.0 + ret), 2)
            spread = float(rng.uniform(0.002, 0.015))
            if a == LIMIT_UP_ASSET and ret >= 0.10:
                # one-way limit-up bar: open == high == close == limit price
                open_, high, low = close, close, round(close * (1.0 - spread / 2), 2)
            elif a == LIMIT_DOWN_ASSET and ret <= -0.10:
                # one-way limit-down bar: open == low == close == limit price
                open_, low, high = close, close, round(close * (1.0 + spread / 2), 2)
            else:
                open_ = round(close * (1.0 - spread), 2)
                high = round(max(open_, close) * (1.0 + spread / 2), 2)
                low = round(min(open_, close) * (1.0 - spread / 2), 2)
            high = max(high, open_, close)
            low = min(low, open_, close)

            suspended = a == SUSPENDED_ASSET and 30 <= di < 60
            volume = 0.0 if suspended else float(rng.integers(500_000, 20_000_000))
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": open_, "high": high, "low": low, "close": close,
                "volume": volume, "amount": volume * close,
                "adj_factor": 1.0, "adj_close": float(close),
                "is_suspended": suspended, "source": "perf_equiv_synth",
            })
            price[a] = close

    return pl.DataFrame(rows).sort(["asset_id", "trade_date"])


def build_synthetic_factors(prices: pl.DataFrame) -> pl.DataFrame:
    """Factor 'mom': boundary assets strictly top-6, normals strictly below."""
    boundary_rank = {
        ST_ASSET: 6.0, LIMIT_UP_ASSET: 5.5, LIMIT_DOWN_ASSET: 5.0,
        SUSPENDED_ASSET: 4.5, NEW_LISTING_ASSET: 4.0, NORMAL_TOP_ASSET: 3.5,
    }
    others = sorted(a for a in prices["asset_id"].unique().to_list()
                    if a not in boundary_rank)
    other_val = {a: 3.0 - i / 1000.0 for i, a in enumerate(others)}
    rank = {**boundary_rank, **other_val}

    return pl.DataFrame([
        {"feature_set_version": FEATURE_SET, "factor_name": "mom",
         "trade_date": d, "asset_id": a, "value": rank[a]}
        for d in prices["trade_date"].unique().sort().to_list()
        for a in prices["asset_id"].unique().to_list()
    ])


def load_real_sample() -> tuple[pl.DataFrame, pl.DataFrame] | None:
    """50 real assets × last 120 trade days from the real catalog (read-only)."""
    import duckdb

    db = _REPO_ROOT / "data" / "catalog.duckdb"
    if not db.exists():
        return None
    try:
        con = duckdb.connect(str(db), read_only=True)
    except Exception:
        return None

    try:
        dates = [r[0] for r in con.execute(
            "SELECT DISTINCT trade_date FROM silver_prices_1d ORDER BY trade_date DESC LIMIT 120"
        ).fetchall()]
        if not dates:
            # File exists but silver layer is empty (e.g. a cwd-relative
            # catalog auto-created by a test run in a worktree) — treat as
            # unavailable so callers skip instead of crashing (G5-adjacent:
            # degrade visibly, not fatally).
            return None
        dates.reverse()
        start, end = dates[0], dates[-1]

        assets = [r[0] for r in con.execute(
            "SELECT asset_id FROM silver_prices_1d WHERE trade_date = ? "
            "AND is_suspended = FALSE ORDER BY asset_id",
            [start.isoformat()],
        ).fetchall()]
        if len(assets) < N_ASSETS:
            return None
        step = max(1, len(assets) // N_ASSETS)
        picked = assets[::step][:N_ASSETS]

        prices = con.execute(
            "SELECT asset_id, trade_date, open, high, low, close, volume, amount, "
            "       adj_factor, adj_close, is_suspended, source "
            "FROM silver_prices_1d WHERE trade_date BETWEEN ? AND ? "
            "  AND asset_id IN (" + ",".join("?" * len(picked)) + ") "
            "ORDER BY asset_id, trade_date",
            [start.isoformat(), end.isoformat()] + picked,
        ).pl()

        # mom factor: 20-day return from real closes (deterministic given data)
        mom = (prices.sort(["asset_id", "trade_date"])
               .group_by("asset_id", maintain_order=True)
               .agg(pl.col("close").pct_change(20).fill_null(0.0).alias("mom"),
                    pl.col("trade_date").alias("trade_date"))
               .explode(["trade_date", "mom"]))
        factors = prices.join(mom, on=["asset_id", "trade_date"], how="inner").select(
            pl.lit(FEATURE_SET).alias("feature_set_version"),
            pl.lit("mom").alias("factor_name"),
            "trade_date", "asset_id",
            pl.col("mom").cast(pl.Float64).alias("value"),
        )
        return prices, factors
    finally:
        con.close()


def _insert(con, df: pl.DataFrame, table: str, columns: list[str]) -> None:
    con.register("_fixture_view", df.to_arrow())
    con.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns)} FROM _fixture_view"
    )
    con.unregister("_fixture_view")


PRICE_COLS = ["asset_id", "trade_date", "open", "high", "low", "close", "volume",
              "amount", "adj_factor", "adj_close", "is_suspended", "source"]
FACTOR_COLS = ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"]


def run_production_capture(
    prices: pl.DataFrame,
    factors: pl.DataFrame,
    *,
    top_n: int = TOP_N,
) -> dict:
    """Build a sandbox catalog, run BacktestRunner.run (production assembly),
    capture tradability frames + fills + NAV. Returns recorded artifacts.

    ``top_n`` keyword (R0-G1) lets the participation-gate scenario rotate a
    3-of-5 membership without touching the synthetic set's recorded TOP_N=6
    behaviour (default keeps the original value bit-for-bit).
    """
    captured: dict = {"trad_frames": [], "none_days": []}
    # R3-P1: capture point moved from _build_tradability_today to
    # _generate_day_signals — the engine no longer calls the per-day
    # tradability helper on the rebalance loop (single-pass DayCtxCache),
    # so wrapping it recorded nothing. The ctx-construction unit is where
    # the per-rebalance-day tradability frame is resolved on BOTH paths
    # (python oracle and engine_rust precompute) today; fixture content
    # semantics (per-day frames in rebalance-call order) are unchanged.
    orig = VectorBacktestEngine._generate_day_signals

    # R3-P2: **kwargs passthrough — the engine now also passes features_ctx
    # (per-day features partitions); the wrapper stays signature-agnostic so
    # future cache params don't break the capture point.
    def _wrap(self, spec, prices, td, ctx_dates, day_ctx=None, **kwargs):
        ctx, signals = orig(
            self, spec, prices, td, ctx_dates, day_ctx=day_ctx, **kwargs)
        out = ctx.tradability
        if out is None:
            captured["none_days"].append(str(td))
        else:
            captured["trad_frames"].append(out)
        return ctx, signals

    with tempfile.TemporaryDirectory(prefix="perf_equiv_") as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)  # run artifacts land in CWD-relative data/backtest_artifacts
        cat: Catalog | None = None  # B1 #1: must close — leaked checkpoint
        try:  # threads poison the rest of the pytest process
            cat = Catalog(db_path=Path(tmp) / "perf_equiv.duckdb", repo_root=_REPO_ROOT)
            cat.initialize()
            conn = cat._get_conn()
            _insert(conn, prices, "silver_prices_1d", PRICE_COLS)
            _insert(conn, factors, "gold_factor_values", FACTOR_COLS)

            days = sorted(prices["trade_date"].unique().to_list())
            VectorBacktestEngine._generate_day_signals = _wrap
            try:
                runner = BacktestRunner(cat)
                run_id = runner.run(BacktestRunSpec(
                    dataset_version="perf_equiv",
                    strategy_id="perf_equiv",
                    start_date=days[10],
                    end_date=days[-1],
                    feature_set_version=FEATURE_SET,
                    strategy_type="DSL",
                    dsl_spec=DSL_SPEC,
                    top_n=top_n,
                    initial_cash=INITIAL_CASH,
                    random_seed=SEED,
                    warmup_days=5,
                    tags={"perf_equiv": True},
                ))
            finally:
                VectorBacktestEngine._generate_day_signals = orig

            fills = cat.query(
                "SELECT trade_date, asset_id, side, qty, price, notional, "
                "       commission, stamp_duty, slippage, total_cost "
                "FROM gold_fills WHERE run_id = ? "
                "ORDER BY trade_date, asset_id, side",
                [run_id],
            )
            nav = cat.query(
                "SELECT trade_date, nav, cash, portfolio_return "
                "FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
                [run_id],
            )

            # Boundary: is_suspended column missing → short-circuit None.
            # Production SQL always emits the column, so exercise the engine
            # directly on a column-dropped frame (any trade date).
            # (R3-P1: direct call — the wrap above now sits on
            # _generate_day_signals, and _run_impl's cache path returns None
            # for the whole run anyway when the column is absent.)
            no_col = prices.drop("is_suspended")
            missing_col_result = VectorBacktestEngine._build_tradability_today(
                no_col, days[len(days) // 2])
            captured["missing_is_suspended_is_none"] = missing_col_result is None
        finally:
            if cat is not None:
                cat.close()  # B1 #1: stop checkpoint thread + free DuckDB fd
            os.chdir(cwd)

    trad_all = (pl.concat(captured["trad_frames"]) if captured["trad_frames"]
                else pl.DataFrame())
    return {
        "tradability_all": trad_all.sort(["trade_date", "asset_id"]),
        "fills": fills,
        "nav": nav,
        "none_days": captured["none_days"],
        "missing_is_suspended_is_none": captured["missing_is_suspended_is_none"],
        "n_rebalance_days_recorded": len(captured["trad_frames"]),
    }


def _write_set(name: str, prices: pl.DataFrame, factors: pl.DataFrame, meta: dict) -> None:
    print(f"[{name}] prices={prices.height} factors={factors.height}")
    rec = run_production_capture(prices, factors)
    out = FIXTURE_DIR / name
    out.mkdir(parents=True, exist_ok=True)
    rec["tradability_all"].write_parquet(out / "tradability_all.parquet")
    rec["fills"].write_parquet(out / "fills.parquet")
    rec["nav"].write_parquet(out / "nav.parquet")
    meta = {
        **meta,
        "recorded": {
            "n_rebalance_days_recorded": rec["n_rebalance_days_recorded"],
            "tradability_rows": rec["tradability_all"].height,
            "fills_rows": rec["fills"].height,
            "nav_rows": rec["nav"].height,
            "tradability_none_days": rec["none_days"],
            "missing_is_suspended_is_none": rec["missing_is_suspended_is_none"],
        },
    }
    (out / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[{name}] trad={meta['recorded']['tradability_rows']} rows / "
          f"{meta['recorded']['n_rebalance_days_recorded']} days, "
          f"fills={meta['recorded']['fills_rows']}, nav={meta['recorded']['nav_rows']}, "
          f"none_days={rec['none_days']}, "
          f"missing_col_none={rec['missing_is_suspended_is_none']}")


# ── R0-G1 GAP1：参与率闸门场景（S14 参与率 clip + sqrt 滑点从未被 fixture ────
#    触发——合成数据订单量远低于 volume×10%。本区块为位级闸门补场景，
#    仅新增，不改既有场景函数。）
#
# 五资产 × 40 交易日，价格恒 10.0（零涨跌幅 → 不触涨跌停/价格有效性带），
# is_suspended=False。mom 因子排名按 (day_idx + asset_idx) % 5 每日轮换 →
# top-3 成员每日流动 → 买卖两方向的参与率路径都被反复触发。
#   PG_CLIP_ASSET     volume=10_000   → max_qty=round_lot(1_000)=1_000（clip+滑点）
#   PG_PARTIAL_ASSET  volume=25_000   → max_qty=2_500（clip+滑点）
#   PG_TINY_ASSET     volume=900      → max_qty=round_lot(90)=0（整手归零 → 永不成交）
#   PG_ZERO_VOL_ASSET volume=0        → S21 豁免（不 clip、无量能滑点；模拟 ffill 缺口行）
#   PG_CONTROL_ASSET  volume=1e8      → 不 clip、participation<0.01（纯基准滑点对照）

PG_N_DAYS = 40
PG_TOP_N = 3
PG_CLIP_ASSET = "SSE:700100"
PG_PARTIAL_ASSET = "SSE:700200"
PG_TINY_ASSET = "SSE:700300"
PG_ZERO_VOL_ASSET = "SSE:700400"
PG_CONTROL_ASSET = "SSE:700500"
PG_ASSETS = [PG_CLIP_ASSET, PG_PARTIAL_ASSET, PG_TINY_ASSET,
             PG_ZERO_VOL_ASSET, PG_CONTROL_ASSET]
PG_VOLUMES = {
    PG_CLIP_ASSET: 10_000.0,
    PG_PARTIAL_ASSET: 25_000.0,
    PG_TINY_ASSET: 900.0,
    PG_ZERO_VOL_ASSET: 0.0,
    PG_CONTROL_ASSET: 100_000_000.0,
}


def build_participation_gate_prices() -> pl.DataFrame:
    """Deterministic 5×40 participation-boundary frame (see block docstring)."""
    days = _trade_days(PG_N_DAYS)
    rows: list[dict] = []
    for di, d in enumerate(days):
        for aid in PG_ASSETS:
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                "volume": PG_VOLUMES[aid], "amount": PG_VOLUMES[aid] * 10.0,
                "adj_factor": 1.0, "adj_close": 10.0,
                "is_suspended": False, "source": "r0g1_participation_synth",
            })
    return pl.DataFrame(rows).sort(["asset_id", "trade_date"])


def build_participation_gate_factors(prices: pl.DataFrame) -> pl.DataFrame:
    """Rotating strict ranks: value = 4 - ((day_idx + asset_idx) % 5).

    asset_idx 取 PG_ASSETS 序（0..4），每日 (di+ai)% 5 在资产间互异 →
    排名无平值 → top-3 成员每日确定性轮换（买卖循环触发）。
    """
    days = prices["trade_date"].unique().sort().to_list()
    return pl.DataFrame([
        {"feature_set_version": FEATURE_SET, "factor_name": "mom",
         "trade_date": d, "asset_id": aid,
         "value": float(4 - ((di + ai) % 5))}
        for di, d in enumerate(days)
        for ai, aid in enumerate(PG_ASSETS)
    ])


def _write_participation_set() -> None:
    prices = build_participation_gate_prices()
    factors = build_participation_gate_factors(prices)
    print(f"[participation] prices={prices.height} factors={factors.height}")
    rec = run_production_capture(prices, factors, top_n=PG_TOP_N)
    out = FIXTURE_DIR / "participation"
    out.mkdir(parents=True, exist_ok=True)
    rec["tradability_all"].write_parquet(out / "tradability_all.parquet")
    rec["fills"].write_parquet(out / "fills.parquet")
    rec["nav"].write_parquet(out / "nav.parquet")
    git_rev = os.popen("git rev-parse --short HEAD").read().strip()
    meta = {
        "source": "synthetic (deterministic, seed-free constants)",
        "git_rev": git_rev,
        "n_assets": len(PG_ASSETS), "n_days": PG_N_DAYS, "top_n": PG_TOP_N,
        "boundary_assets": {
            "clip": {"asset": PG_CLIP_ASSET, "volume": PG_VOLUMES[PG_CLIP_ASSET],
                     "max_qty": 1000},
            "partial": {"asset": PG_PARTIAL_ASSET,
                        "volume": PG_VOLUMES[PG_PARTIAL_ASSET], "max_qty": 2500},
            "tiny_zero_lot": {"asset": PG_TINY_ASSET,
                              "volume": PG_VOLUMES[PG_TINY_ASSET], "max_qty": 0},
            "zero_volume_exempt": {"asset": PG_ZERO_VOL_ASSET,
                                   "volume": 0.0, "semantics": "S21 exemption"},
            "control": {"asset": PG_CONTROL_ASSET,
                        "volume": PG_VOLUMES[PG_CONTROL_ASSET]},
        },
        "recorded": {
            "n_rebalance_days_recorded": rec["n_rebalance_days_recorded"],
            "tradability_rows": rec["tradability_all"].height,
            "fills_rows": rec["fills"].height,
            "nav_rows": rec["nav"].height,
        },
        "notes": (
            "R0-G1 GAP1 位级闸门冻结参照：S14 参与率 clip + sqrt 量能滑点 + "
            "S21 volume=0 豁免 + 整手归零拒单，经生产装配（BacktestRunner.run）"
            "录制。regenerate: python python/tests/fixtures/perf_equiv/"
            "generate_fixtures.py --only participation"
        ),
    }
    (out / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[participation] fills={meta['recorded']['fills_rows']}, "
          f"nav={meta['recorded']['nav_rows']}, "
          f"trad={meta['recorded']['tradability_rows']}")


# ── S1-T4 parity 扩充：一字板场景构造（仅新增，不改既有函数） ──────────────
#
# 供 python/tests/parity/test_engine_parity.py 使用。构造两类一字板：
# - 一字涨停（open == high == low == close == prev*1.10）：买入应被拒
# - 一字跌停（open == high == low == close == prev*0.90）：卖出应被拒
# 两引擎（EventDrivenEngine / VectorBacktestEngine + AShareFillSimulator）
# 各自的拦截路径不同（event: _is_at_limit_up/_is_at_limit_down 硬编码
# 1.095/0.905；vector: limit_rules + market_calendar 规则层），但 MAIN 板
# ±10% 下阈值等价（1.10-0.005=1.095）。

PARITY_ASSET_A = "SSE:600036"
PARITY_ASSET_B = "SZSE:000858"


def build_limit_board_prices(
    board_day_idx: int,
    kind: str,
    n_days: int = 6,
    base: date = date(2026, 1, 5),
) -> tuple[pl.DataFrame, list[date]]:
    """两资产 × n_days 确定性价格表，第 *board_day_idx* 日对资产 A 构造一字板。

    Args:
        board_day_idx: 一字板出现的交易日下标（0-based）。
        kind: "limit_up"（一字涨停）或 "limit_down"（一字跌停）。
        n_days: 交易日数（工作日序列）。
        base: 首个日历日。

    Returns:
        (prices, days)：长表 OHLCV + 实际交易日列表。资产 B 全程正常
        （+1%/日），volume 恒为 1e8（参与率约束与成交量滑点不触发）。
    """
    if kind not in ("limit_up", "limit_down"):
        raise ValueError(f"kind must be limit_up/limit_down, got {kind!r}")

    days: list[date] = []
    d = base
    while len(days) < n_days:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)

    rows: list[dict] = []
    price = {PARITY_ASSET_A: 50.0, PARITY_ASSET_B: 50.0}
    for i, td in enumerate(days):
        for a in (PARITY_ASSET_A, PARITY_ASSET_B):
            prev = price[a]
            if a == PARITY_ASSET_A and i == board_day_idx:
                ret = 0.10 if kind == "limit_up" else -0.10
            else:
                ret = 0.01
            close = round(prev * (1.0 + ret), 2)
            if a == PARITY_ASSET_A and i == board_day_idx:
                open_, high, low = close, close, close  # 一字板
            else:
                open_ = round(close * 0.999, 2)
                high = round(close * 1.005, 2)
                low = round(close * 0.995, 2)
            rows.append({
                "asset_id": a, "trade_date": td,
                "open": open_, "high": high, "low": low, "close": close,
                "volume": 100_000_000.0, "amount": 100_000_000.0 * close,
                "is_suspended": False, "adj_factor": 1.0,
            })
            price[a] = close
    return pl.DataFrame(rows), days


# ── S1-T7：BreakoutPullback 等价 fixture + 全市场策略层基准 ────────────────
#
# 背景：BreakoutPullback 全市场 WF 一折 ~30 分钟（2026-11-23 生产日志），
# 根因在策略层逐资产 Python 循环 + 每资产全帧 filter + 逐 bar Python 函数
# （_barslast/_dynamic_ref/_dynamic_min/_dynamic_count），每次
# generate_signals 都全历史重算。本区块提供：
#
# ① ``--only breakout``：60 资产 × 260 交易日确定性场景（大阳+缩量回踩
#    触发入场、NULL OHLCV gap 行、短历史 gate 两侧、跳水离场、停牌窗口、
#    无形态负对照），经生产装配（BacktestRunner.run）录制 gold_signals /
#    gold_fills / gold_portfolio_snapshots 到 ``breakout/`` —— 优化前后
#    NAV/fills **逐位一致** 的冻结参照（R 系列 Rust 迁移等价闸门复用）。
# ② ``--bench-breakout``：全市场规模（默认 5000×250）合成数据上直接对
#    BreakoutPullbackStrategy.generate_signals 计时（引擎同形 ctx：
#    trade_date 排序 + 前缀切片），可选 ``--profile`` 输出 cProfile top-N。

BP_SEED = 42
BP_N_DAYS = 260
BP_SCENARIO_ASSETS = 60


def _bp_asset_rng(idx: int, seed: int = BP_SEED) -> np.random.Generator:
    """Per-asset deterministic RNG (independent of iteration order)."""
    return np.random.default_rng(seed * 1_000_003 + idx * 7919)


def _bp_shape(
    n_days: int,
    rng: np.random.Generator,
    d0: int,
    base_price: float,
    drift: float,
    dump_after: int | None = None,
) -> tuple[list[float], list[float], list[float], list[float], list[float]]:
    """Single-asset OHLCV path: drift uptrend + big-yang at *d0* + 9-day
    shrinking-volume pullback (+ optional 3-day crash breaking MA20).

    Mirrors the proven shape from test_breakout_none_hardening with mild
    per-asset parameter jitter so entries spread across the eval window.

    Pattern-day volumes carry per-asset jitter: without it, assets at the
    same pullback phase produce BIT-IDENTICAL strength values, and the
    resulting exact ties at the max_positions cut were decided by
    Polars' unordered ``unique()`` — i.e. the pre-S1-T7 implementation
    was non-reproducible on ties (two runs could select different
    assets). Jitter keeps every condition margin intact (ratios move
    ~3% against thresholds with 2-5x headroom) while making strengths
    unique, so the bit-equivalence gate compares a well-defined output.
    """
    o_, hi, lo, cl, vo = ([0.0] * n_days for _ in range(5))
    c = base_price
    for i in range(n_days):
        prev = c
        if i == d0:
            c2 = prev * 1.07
            o_[i] = round(prev * 1.005, 2)
            cl[i] = round(c2, 2)
            hi[i] = round(c2 + 0.10, 2)
            lo[i] = round(prev * 1.005 * 1.006, 2)  # high wick keeps not_broken
            vo[i] = 3_200_000.0 * rng.uniform(0.97, 1.03)
        elif d0 < i <= d0 + 9:
            k = i - d0
            c2 = prev * 0.997
            cl[i] = round(c2, 2)
            o_[i] = round(prev, 2)
            hi[i] = round(c2 + 0.10, 2)
            lo[i] = round(c2 - 0.25, 2)
            vo[i] = 520_000.0 * (0.8 ** k) * rng.uniform(0.97, 1.03)
        elif dump_after is not None and dump_after < i <= dump_after + 3:
            c2 = prev * 0.93  # hard dump: close breaks MA20 -> sell signal
            cl[i] = round(c2, 2)
            o_[i] = round(prev * 0.99, 2)
            hi[i] = round(prev * 0.995, 2)
            lo[i] = round(c2 * 0.99, 2)
            vo[i] = 2_800_000.0 * rng.uniform(0.97, 1.03)
        else:
            c2 = prev * (1 + drift + rng.normal(0, 0.003))
            spread = rng.uniform(0.002, 0.008)
            o = c2 * (1 - spread)
            cl[i] = round(c2, 2)
            o_[i] = round(o, 2)
            hi[i] = round(max(o, c2) * (1 + spread / 2), 2)
            lo[i] = round(min(o, c2) * (1 - spread / 2), 2)
            vo[i] = 1_050_000.0 * rng.uniform(0.85, 1.15)
        c = cl[i]
    return o_, hi, lo, cl, vo


def _bp_days(n_days: int) -> list[date]:
    return _trade_days(n_days)


def build_breakout_scenario_prices() -> pl.DataFrame:
    """60×260 deterministic scenario exercising every BreakoutPullback branch.

    Asset roles (asset_id prefixes record the role for the test):
      BP0000..BP0039  pattern assets, big-yang day spread over the window
      BP0100..BP0107  pattern + internal gap rows (NULL OHLCV after reindex)
      BP0200..BP0201  short history (170 rows < 180 gate)  -> never evaluated
      BP0202..BP0203  late-ok history (192 rows >= gate)   -> evaluated
      BP0300..BP0303  pattern + post-pullback dump -> sell signal
      BP0400..BP0401  pattern + is_suspended window (engine drops from ctx)
      BP0500..BP0501  negative control: plain drift, no pattern
    """
    days = _bp_days(BP_N_DAYS)
    rows: list[dict] = []

    def emit(idx: int, asset_id: str, d0: int, base: float, drift: float,
             first_day: int = 0, skip_days: set[int] | None = None,
             dump_after: int | None = None, suspended_days: set[int] | None = None):
        rng = _bp_asset_rng(idx)
        o, h, l, c, v = _bp_shape(BP_N_DAYS, rng, d0, base, drift, dump_after)
        for j, d in enumerate(days):
            if j < first_day:
                continue
            if skip_days and j in skip_days:
                continue  # missing rows -> reindexed NULL OHLCV in production
            rows.append({
                "asset_id": asset_id, "trade_date": d,
                "open": o[j], "high": h[j], "low": l[j], "close": c[j],
                "volume": v[j], "amount": v[j] * c[j], "adj_factor": 1.0,
                "adj_close": c[j],
                "is_suspended": bool(suspended_days and j in suspended_days),
                "source": "s1t7_breakout_synth",
            })

    for i in range(40):
        emit(i, f"SSE:BP{i:04d}", d0=200 + (i % 45), base=8.0 + (i % 53) * 1.1,
             drift=0.002 + (i % 5) * 0.001)
    for i in range(8):
        emit(100 + i, f"SSE:BP01{i:02d}", d0=205 + (i % 40), base=12.0 + i * 2.3,
             drift=0.003, skip_days=set(range(148, 153)))
    for i in range(2):
        emit(200 + i, f"SSE:BP020{i}", d0=240, base=15.0 + i, drift=0.003,
             first_day=90)   # 170 rows at day 259 -> below gate
    for i in range(2):
        emit(210 + i, f"SSE:BP021{i}", d0=243, base=18.0 + i, drift=0.003,
             first_day=68)   # 192 rows at day 259 -> above gate
    for i in range(4):
        d0 = 210 + (i % 20)
        emit(300 + i, f"SSE:BP030{i}", d0=d0, base=9.0 + i * 3.7, drift=0.003,
             dump_after=d0 + 9)
    for i in range(2):
        emit(400 + i, f"SSE:BP040{i}", d0=220 + (i % 10), base=11.0 + i * 4.1,
             drift=0.003, suspended_days=set(range(230, 234)))
    for i in range(2):
        emit(500 + i, f"SSE:BP050{i}", d0=-1, base=20.0 + i * 6.0, drift=0.003)

    return pl.DataFrame(rows).sort(["trade_date", "asset_id"])


def build_breakout_full_market_prices(
    n_assets: int = 5000, n_days: int = 250, seed: int = BP_SEED
) -> pl.DataFrame:
    """Scaled synthetic frame for the strategy-layer wall benchmark.

    Realistic mix: ~85% pattern assets mid-cycle (big-yang/pullback windows
    spread so every as_of evaluates full condition stacks), ~10% gap assets
    (NULL OHLCV rows), ~5% short-history assets (gate-skipped).
    """
    days = _bp_days(n_days)
    rows: list[dict] = []
    for i in range(n_assets):
        rng = _bp_asset_rng(i, seed=seed)
        role = i % 20
        if role < 17:       # pattern
            d0 = 160 + (i * 7) % max(1, n_days - 170)
            first_day, skip = 0, None
        elif role < 19:     # gap rows
            d0 = 170 + (i * 3) % max(1, n_days - 180)
            first_day, skip = 0, set(range(120, 125))
        else:               # short history
            d0 = n_days - 5
            first_day, skip = max(0, n_days - 150), None
        o, h, l, c, v = _bp_shape(n_days, rng, d0, 8.0 + (i % 53) * 1.1,
                                  0.002 + (i % 5) * 0.001)
        for j, d in enumerate(days):
            if j < first_day or (skip and j in skip):
                continue
            rows.append({
                "asset_id": f"SSE:FM{i:05d}", "trade_date": d,
                "open": o[j], "high": h[j], "low": l[j], "close": c[j],
                "volume": v[j], "amount": v[j] * c[j], "adj_factor": 1.0,
                "adj_close": c[j], "is_suspended": False,
                "source": "s1t7_breakout_full_market",
            })
    return pl.DataFrame(rows).sort(["trade_date", "asset_id"])


def run_breakout_capture(prices: pl.DataFrame, max_positions: int = 5) -> dict:
    """Production-assembly run (BacktestRunner.run) over the scenario frame.

    Returns gold_signals / gold_fills / gold_portfolio_snapshots for the run
    plus rebalance-day count — the bit-level equivalence artifacts.
    """
    with tempfile.TemporaryDirectory(prefix="bp_equiv_") as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)
        cat: Catalog | None = None  # B1 #1: must close — leaked checkpoint
        try:  # threads poison the rest of the pytest process
            cat = Catalog(db_path=Path(tmp) / "bp_equiv.duckdb", repo_root=_REPO_ROOT)
            cat.initialize()
            conn = cat._get_conn()
            _insert(conn, prices, "silver_prices_1d", PRICE_COLS)

            days = sorted(prices["trade_date"].unique().to_list())
            runner = BacktestRunner(cat)
            run_id = runner.run(BacktestRunSpec(
                dataset_version="perf_equiv_bp",
                strategy_id="perf_equiv_bp",
                start_date=days[210],
                end_date=days[-1],
                strategy_type="BreakoutPullback",
                breakout_config={"max_positions": max_positions},
                initial_cash=INITIAL_CASH,
                random_seed=SEED,
                tags={"perf_equiv_bp": True},
            ))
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
                "FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
                [run_id],
            )
            return {"signals": signals, "fills": fills, "nav": nav, "run_id": run_id}
        finally:
            if cat is not None:
                cat.close()  # B1 #1: stop checkpoint thread + free DuckDB fd
            os.chdir(cwd)


def _write_breakout_set() -> None:
    prices = build_breakout_scenario_prices()
    print(f"[breakout] scenario prices={prices.height} "
          f"assets={prices['asset_id'].n_unique()} days={BP_N_DAYS}")
    rec = run_breakout_capture(prices)
    out = FIXTURE_DIR / "breakout"
    out.mkdir(parents=True, exist_ok=True)
    rec["signals"].write_parquet(out / "signals.parquet")
    rec["fills"].write_parquet(out / "fills.parquet")
    rec["nav"].write_parquet(out / "nav.parquet")
    git_rev = os.popen("git rev-parse --short HEAD").read().strip()
    meta = {
        "source": "synthetic (deterministic, seed=42 family)",
        "git_rev": git_rev,
        "n_assets": BP_SCENARIO_ASSETS, "n_days": BP_N_DAYS,
        "run_window": {"start_index": 210, "end_index": BP_N_DAYS - 1},
        "warmup_trading_days": 180,  # inferred from required_history_days
        "recorded": {
            "signals_rows": rec["signals"].height,
            "fills_rows": rec["fills"].height,
            "nav_rows": rec["nav"].height,
            "n_long_signals": rec["signals"].filter(
                pl.col("direction") == "long").height if rec["signals"].height else 0,
            "n_distinct_assets": rec["signals"]["asset_id"].n_unique()
                if rec["signals"].height else 0,
        },
        "notes": (
            "S1-T7 等价闸门冻结参照：优化前后（及 R 系列 Rust 迁移）对同一场景"
            "生产装配运行的 signals/fills/nav 必须逐位一致。"
            "regenerate（会覆盖冻结基线，仅在语义故意变更时执行）: "
            "python python/tests/fixtures/perf_equiv/generate_fixtures.py --only breakout"
        ),
    }
    (out / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[breakout] signals={meta['recorded']['signals_rows']} "
          f"(long={meta['recorded']['n_long_signals']}, "
          f"assets={meta['recorded']['n_distinct_assets']}), "
          f"fills={meta['recorded']['fills_rows']}, nav={meta['recorded']['nav_rows']}")


def bench_breakout(
    dims: list[tuple[int, int]],
    n_probe_days: int = 5,
    profile_top: int | None = None,
) -> list[dict]:
    """Time BreakoutPullbackStrategy.generate_signals on engine-shaped ctx.

    Mimics the engine context exactly: prices sorted by (trade_date, asset_id),
    per-as_of prefix slice via search_sorted, no tradability frame (strategy
    tolerates None). Identical harness pre/post optimization → fair wall diff.
    """
    import time as _time

    from cquant.backtest_vector.strategies.breakout_pullback import (
        BreakoutPullbackStrategy,
    )
    from cquant.backtest_vector.strategy import StrategyContext

    results = []
    for n_assets, n_days in dims:
        t0 = _time.perf_counter()
        prices = build_breakout_full_market_prices(n_assets=n_assets, n_days=n_days)
        gen_s = _time.perf_counter() - t0

        # Engine-shaped ctx (P3 pattern): search_sorted over the FULL
        # trade_date column (sorted non-decreasing because prices is sorted
        # by trade_date) yields the row-prefix ending at as_of; probe days
        # come from the separate unique-date axis (indexing the raw column
        # would pick row #k ≈ day 0, not day k).
        row_dates = prices.get_column("trade_date")
        unique_days = row_dates.unique().sort()
        probe = [n_days - 1 - k for k in reversed(range(n_probe_days))]
        strat = BreakoutPullbackStrategy(strategy_id="bp_bench")

        def _call(probe_i: int) -> pl.DataFrame:
            as_of = unique_days[probe_i]
            ctx_end = row_dates.search_sorted(as_of, side="right")
            ctx = StrategyContext(
                as_of_date=as_of, universe_id="all",
                prices=prices.slice(0, ctx_end),
            )
            return strat.generate_signals(ctx)

        import hashlib

        walls = []
        n_sig = 0
        n_sig_counts: list[int] = []
        sig_digests: list[str] = []
        for probe_i in probe:
            t0 = _time.perf_counter()
            sig = _call(probe_i)
            walls.append(_time.perf_counter() - t0)
            n_sig = sig.height
            n_sig_counts.append(sig.height)
            # content hash: strategy-level equivalence artifact at full scale
            payload = "".join(
                f"{r['asset_id']}|{r['direction']}|"
                f"{r['strength']!r}|{r['confidence']!r}"
                for r in sig.sort(["asset_id", "direction"]).iter_rows(named=True)
            )
            sig_digests.append(hashlib.sha256(payload.encode()).hexdigest()[:16])

        profile_out = None
        if profile_top:
            import cProfile
            import pstats
            import io as _io
            pr = cProfile.Profile()
            pr.enable()
            _call(probe[-1])
            pr.disable()
            s = _io.StringIO()
            pstats.Stats(pr, stream=s).sort_stats("cumulative").print_stats(profile_top)
            profile_out = s.getvalue()

        results.append({
            "n_assets": n_assets, "n_days": n_days,
            "n_price_rows": prices.height,
            "gen_s": round(gen_s, 3),
            "wall_s_per_call": [round(w, 3) for w in walls],
            "wall_s_total": round(sum(walls), 3),
            "n_signals_per_probe": n_sig_counts,
            "signal_digests": sig_digests,
            "profile": profile_out,
        })
        print(f"[bench] {n_assets}x{n_days}: rows={prices.height} "
              f"gen={gen_s:.1f}s wall/call={[f'{w:.2f}' for w in walls]} "
              f"signals(last)={n_sig}")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate perf equivalence fixtures")
    parser.add_argument("--only", choices=["synthetic", "real", "breakout", "participation"],
                        default=None)
    parser.add_argument("--bench-breakout", action="store_true",
                        help="run the scaled BreakoutPullback strategy benchmark")
    parser.add_argument("--bench-dims", default="5000x250",
                        help="comma list of AXD dims for --bench-breakout")
    parser.add_argument("--bench-probe-days", type=int, default=5)
    parser.add_argument("--profile-top", type=int, default=None,
                        help="cProfile top-N (cumulative) for the last probed call")
    parser.add_argument("--bench-out", default=None,
                        help="write bench results JSON to this path")
    args = parser.parse_args(argv)

    git_rev = os.popen("git rev-parse --short HEAD").read().strip()

    if args.bench_breakout:
        dims = []
        for part in args.bench_dims.split(","):
            a, d = part.lower().split("x")
            dims.append((int(a), int(d)))
        results = bench_breakout(
            dims, n_probe_days=args.bench_probe_days, profile_top=args.profile_top)
        if args.bench_out:
            payload = {
                "git_rev": git_rev,
                "mode": "breakout_strategy_generate_signals",
                "probe_days_per_dim": args.bench_probe_days,
                "results": [
                    {k: v for k, v in r.items() if k != "profile"} for r in results
                ],
                "profiles": {f"{r['n_assets']}x{r['n_days']}": r["profile"]
                             for r in results if r.get("profile")},
            }
            out_path = Path(args.bench_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[bench] results written to {out_path}")
        return 0

    if args.only == "breakout":
        _write_breakout_set()
        return 0

    if args.only == "participation":
        _write_participation_set()
        return 0

    if args.only in (None, "synthetic"):
        prices = build_synthetic_prices()
        factors = build_synthetic_factors(prices)
        _write_set("synthetic", prices, factors, {
            "source": "synthetic (seed=42, deterministic)",
            "git_rev": git_rev,
            "seed": SEED,
            "n_assets": N_ASSETS, "n_days": N_DAYS,
            "boundary_assets": {
                "st": ST_ASSET,
                "limit_up": LIMIT_UP_ASSET,
                "limit_down": LIMIT_DOWN_ASSET,
                "suspended": SUSPENDED_ASSET,
                "new_listing_no_prev_close": NEW_LISTING_ASSET,
            },
            "notes": (
                "ST 资产无现行 ST 分支：board 检测 → MAIN → ±10%（fixture 锁定现行行为）。"
                "missing-is_suspended 边界为引擎直调（生产 SQL 恒产出该列）。"
                "regenerate: python python/tests/fixtures/perf_equiv/generate_fixtures.py --only synthetic"
            ),
        })

    if args.only in (None, "real"):
        real = load_real_sample()
        if real is None:
            print("[real] real catalog unavailable (data/catalog.duckdb missing or "
                  "locked) — skipped; synthetic set is the reference")
            return 0
        prices, factors = real
        _write_set("real_sample", prices, factors, {
            "source": "real catalog (data/catalog.duckdb, read-only)",
            "git_rev": git_rev,
            "n_assets": prices["asset_id"].n_unique(),
            "n_days": prices["trade_date"].n_unique(),
            "date_range": [str(prices["trade_date"].min()), str(prices["trade_date"].max())],
            "asset_ids": sorted(prices["asset_id"].unique().to_list()),
            "notes": (
                "regenerate 需要真实 catalog 可读；录制产物是长期对照基准。"
                " mom 因子为真实收盘 20 日收益（确定性给定数据）。"
            ),
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
