"""R3-P1 单遍 day-ctx 预计算 —— 与逐日路径的位级等价闸门。

任务卡 ``docs/plans/2026-12-12-r3p1-ctx-single-pass.md`` 的唯一验收标准：
``_precompute_day_ctx``（全帧一次表达式 + partition_by + 一次 suspended
group_by）与 ``_build_tradability_today`` / 逐日 suspended filter 在每个
调仓日上 ``.equals()`` 位级一致——不是容差制。

覆盖面：
- 乱序帧（row-order 保持：partition_by 与 filter 同序）；
- NaN 边界（S16 scalar 语义：NaN 参与列强制 False——与
  test_tradability_vectorized 同一构造口径）；
- 新上市（无 prev_close）、首交易日全 False；
- prev_close 列缺失时的 on-the-fly fallback；
- dates 子集口径：未请求的日期查回 None（调用方契约：必须传入所有
  将查询的日期）；
- suspended 名单集合等价 + 下游 is_in 过滤结果 ``.equals()``；
- ``_generate_day_signals`` 端到端：带缓存 vs 不带缓存的 ctx.tradability /
  ctx.prices / signals 逐位一致；
- 真实 ``engine.run`` 级：缓存启用 vs 禁用（monkeypatch 返回 None），
  ctx 快照与 NAV 逐位一致。
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.engine import (
    ENGINE_PREV_CLOSE_COL,
    DayCtxCache,
    VectorBacktestEngine,
)

_REPO_CONSTRUCT = "shared with test_tradability_vectorized fixtures"


def _synthetic_frame(n_days: int = 40, n_assets: int = 6) -> pl.DataFrame:
    """乱序帧：含停牌行、涨停/跌停边界行、ST 命名资产、新上市资产。"""
    rng = np.random.default_rng(11)
    rows = []
    assets = [f"SSE:{600000 + i:06d}" for i in range(n_assets - 2)] + [
        "SSE:ST特别处理",  # ST 命名 → 无 ST 分支，仍按 MAIN ±10%
        "SZSE:000001",  # 新上市（仅后半段有行）
    ]
    for ai, aid in enumerate(assets):
        p = 10.0 + ai
        first_day = n_days // 2 if ai == len(assets) - 1 else 0
        for di in range(first_day, n_days):
            r = rng.normal(0.001, 0.02)
            p *= 1 + r
            c = round(p, 4)
            suspended = (ai == 0 and di % 7 == 0)  # 第一资产零星停牌
            if ai == 1 and di % 5 == 0:
                hi = lo = c  # 触发 close==high==low 联合条件
            else:
                hi, lo = round(c * 1.01, 4), round(c * 0.99, 4)
            rows.append({
                "asset_id": aid,
                "trade_date": date(2025, 1, 2) + timedelta(days=di),
                "open": c, "high": hi, "low": lo, "close": c,
                "volume": 1e6, "amount": c * 1e6,
                "is_suspended": suspended,
            })
    df = pl.DataFrame(rows)
    return df.sample(fraction=1.0, shuffle=True, seed=13)  # 乱序：考验行序保持


def _nan_frame(nan_col: str) -> pl.DataFrame:
    """两日帧：目标日 ASSET_NAN 的 *nan_col* 为 NaN（其余恰好 ±10% 板）。"""
    nan = float("nan")
    prev_day, td = date(2024, 1, 1), date(2024, 1, 2)
    up = {"open": 11.0, "high": 11.0, "low": 9.0, "close": 11.0}
    down = {"open": 9.0, "high": 11.0, "low": 9.0, "close": 9.0}
    rows = []
    for aid, ohlc in (("SSE:000001", up), ("SSE:000002", down)):
        rows.append({"asset_id": aid, "trade_date": prev_day,
                     "is_suspended": False, "open": 10.0, "high": 10.0,
                     "low": 10.0, "close": 10.0})
        row = {"asset_id": aid, "trade_date": td, "is_suspended": False, **ohlc}
        if nan_col in row:
            row[nan_col] = nan
        rows.append(row)
    prices = pl.DataFrame(rows, schema_overrides={
        "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64})
    if nan_col == "prev_close":
        prices = prices.with_columns(
            pl.when(pl.col("trade_date") == prev_day)
            .then(nan).otherwise(pl.col("close")).alias("close"))
    return prices


def _all_days(prices: pl.DataFrame) -> list[date]:
    return sorted(prices["trade_date"].unique().to_list())


# ── tradability：逐日 .equals() 位级闸门 ────────────────────────────────────

def test_tradability_bit_equal_every_day_shuffled_frame() -> None:
    prices = _synthetic_frame()
    with_prev = VectorBacktestEngine._with_prev_close(prices)
    cache = VectorBacktestEngine._precompute_day_ctx(with_prev, _all_days(prices))
    assert cache is not None
    for d in _all_days(prices):
        expected = VectorBacktestEngine._build_tradability_today(with_prev, d)
        got = cache.tradability_by_date.get(d)
        assert (expected is None) == (got is None), d
        if expected is not None:
            assert expected.equals(got), f"tradability mismatch on {d}"


def test_tradability_bit_equal_without_prev_close_column() -> None:
    """prev_close 列缺失：预计算 on-the-fly fallback 与逐日路径一致。"""
    prices = _synthetic_frame(12, 3)
    assert ENGINE_PREV_CLOSE_COL not in prices.columns
    cache = VectorBacktestEngine._precompute_day_ctx(prices, _all_days(prices))
    assert cache is not None
    for d in _all_days(prices):
        expected = VectorBacktestEngine._build_tradability_today(prices, d)
        got = cache.tradability_by_date.get(d)
        assert expected is not None and got is not None
        assert expected.equals(got), f"fallback mismatch on {d}"


def test_tradability_bit_equal_on_engine_sorted_frame() -> None:
    """引擎实际形状：sort(trade_date, asset_id) + rechunk 后的帧。"""
    prices = _synthetic_frame().sort(["trade_date", "asset_id"])
    prices = VectorBacktestEngine._with_prev_close(prices).rechunk()
    cache = VectorBacktestEngine._precompute_day_ctx(prices, _all_days(prices))
    assert cache is not None
    for d in _all_days(prices):
        expected = VectorBacktestEngine._build_tradability_today(prices, d)
        got = cache.tradability_by_date.get(d)
        assert expected is not None and got is not None
        assert expected.equals(got), f"sorted-frame mismatch on {d}"


@pytest.mark.parametrize(
    "nan_col,up_limit_up,down_limit_down",
    [
        ("close", False, False),
        ("prev_close", False, False),
        ("high", False, True),
        ("low", True, False),
    ],
)
def test_tradability_nan_boundaries_bit_equal(
    nan_col: str, up_limit_up: bool, down_limit_down: bool,
) -> None:
    """NaN 参与列只压制它喂的 flag（S16 scalar 语义）——两条路径同判。"""
    prices = _nan_frame(nan_col)
    td = date(2024, 1, 2)
    cache = VectorBacktestEngine._precompute_day_ctx(prices, [td])
    assert cache is not None
    expected = VectorBacktestEngine._build_tradability_today(prices, td)
    got = cache.tradability_by_date.get(td)
    assert expected is not None and got is not None
    assert expected.equals(got), f"NaN {nan_col} mismatch"
    up_row = got.filter(pl.col("asset_id") == "SSE:000001")
    down_row = got.filter(pl.col("asset_id") == "SSE:000002")
    assert up_row["is_limit_up"][0] is up_limit_up
    assert down_row["is_limit_down"][0] is down_limit_down


def test_new_listing_and_first_day_flags_false_both_paths() -> None:
    prices = _synthetic_frame()
    with_prev = VectorBacktestEngine._with_prev_close(prices)
    days = _all_days(prices)
    cache = VectorBacktestEngine._precompute_day_ctx(with_prev, days)
    assert cache is not None
    # 全帧首日：所有资产无 prev_close → 双 flag False
    first = cache.tradability_by_date[days[0]]
    assert not first["is_limit_up"].any() and not first["is_limit_down"].any()
    # 新上市资产首行同样 False（行存在、flag False）
    new_aid = prices["asset_id"].unique().sort()[-1]
    first_new_day = prices.filter(pl.col("asset_id") == new_aid)["trade_date"].min()
    row = cache.tradability_by_date[first_new_day].filter(pl.col("asset_id") == new_aid)
    assert row.height == 1
    assert not row["is_limit_up"][0] and not row["is_limit_down"][0]


def test_dates_subset_cache_contract() -> None:
    """只请求子集日期：未请求的日期查回 None（调用方契约）。"""
    prices = _synthetic_frame(20, 3)
    days = _all_days(prices)
    subset = days[::3]
    cache = VectorBacktestEngine._precompute_day_ctx(prices, subset)
    assert cache is not None
    assert set(cache.tradability_by_date) == set(subset)
    for d in days:
        if d not in subset:
            assert cache.tradability_by_date.get(d) is None
            assert cache.suspended_by_date.get(d) is None
    for d in subset:
        expected = VectorBacktestEngine._build_tradability_today(prices, d)
        assert expected is not None
        assert expected.equals(cache.tradability_by_date[d])


def test_empty_dates_and_missing_column_short_circuits() -> None:
    prices = _synthetic_frame(10, 2)
    cache = VectorBacktestEngine._precompute_day_ctx(prices, [])
    assert isinstance(cache, DayCtxCache)
    assert cache.tradability_by_date == {} and cache.suspended_by_date == {}
    assert cache.tradability_by_date == {} and cache.suspended_by_date == {}
    none_cache = VectorBacktestEngine._precompute_day_ctx(
        prices.drop("is_suspended"), _all_days(prices))
    assert none_cache is None  # 与 _build_tradability_today 同一短路


def test_absent_from_frame_dates_return_none() -> None:
    """请求了帧中不存在的日期：与逐日路径的空日 None 短路一致。"""
    prices = _synthetic_frame(10, 2)
    absent = date(1990, 1, 1)
    cache = VectorBacktestEngine._precompute_day_ctx(prices, [absent])
    assert cache is not None
    assert cache.tradability_by_date.get(absent) is None
    assert VectorBacktestEngine._build_tradability_today(prices, absent) is None


# ── suspended 名单：集合等价 + 下游 is_in 过滤 .equals() ─────────────────────

def test_suspended_map_set_equal_and_filter_equivalent() -> None:
    prices = _synthetic_frame()
    with_prev = VectorBacktestEngine._with_prev_close(prices)
    days = _all_days(prices)
    cache = VectorBacktestEngine._precompute_day_ctx(with_prev, days)
    assert cache is not None
    any_suspended = False
    for d in days:
        expected = (
            with_prev.filter((pl.col("trade_date") == d) & pl.col("is_suspended"))
            ["asset_id"].unique().to_list()
        )
        got = cache.suspended_by_date.get(d, [])
        assert set(got) == set(expected), f"suspended set mismatch on {d}"
        assert len(got) == len(set(got)), "duplicates in cached list"
        any_suspended = any_suspended or bool(expected)
        # 下游：ctx.prices 的 is_in 过滤结果逐位一致
        ctx_end = with_prev.get_column("trade_date").search_sorted(d, side="right")
        base = with_prev.slice(0, ctx_end).drop(ENGINE_PREV_CLOSE_COL)
        legacy = base.filter(~pl.col("asset_id").is_in(expected)) if expected else base
        cached = base.filter(~pl.col("asset_id").is_in(got)) if got else base
        assert legacy.equals(cached), f"suspended downstream mismatch on {d}"
    assert any_suspended, "fixture must exercise the suspended branch"


# ── _generate_day_signals：带缓存 vs 不带缓存 ────────────────────────────────

class _Recorder:
    """记录每次调用的 ctx.tradability / ctx.prices，回固定单资产信号。"""

    def __init__(self) -> None:
        self.tradability: list[pl.DataFrame | None] = []
        self.prices: list[pl.DataFrame] = []

    @property
    def strategy_id(self) -> str:
        return "day_ctx_recorder"

    def generate_signals(self, ctx) -> pl.DataFrame:
        self.tradability.append(ctx.tradability)
        self.prices.append(ctx.prices)
        return pl.DataFrame({
            "asset_id": ["SSE:600000"],
            "signal_date": [ctx.as_of_date],
            "direction": ["long"],
            "strength": [1.0],
            "confidence": [1.0],
        })


def _run_generate(spec_prices, start, end, with_cache: bool):
    from cquant.backtest_vector.engine import BacktestSpec

    rec = _Recorder()
    spec = BacktestSpec(strategy=rec, prices=spec_prices,
                        start_date=start, end_date=end)
    engine = VectorBacktestEngine()
    prices = spec.prices.filter(
        (pl.col("trade_date") >= spec.start_date)
        & (pl.col("trade_date") <= spec.end_date)
    ).sort(["trade_date", "asset_id"])
    trade_dates = sorted(prices["trade_date"].unique().to_list())
    # 周频调仓日（每周首个交易日）
    rebalance, last_wk = [], None
    for d in trade_dates:
        wk = d.isocalendar()[1] + d.year * 100
        if last_wk is None or wk != last_wk:
            rebalance.append(d)
        last_wk = wk
    prices = VectorBacktestEngine._with_prev_close(prices).rechunk()
    ctx_dates = prices.get_column("trade_date")
    cache = (
        VectorBacktestEngine._precompute_day_ctx(prices, rebalance)
        if with_cache else None
    )
    for td in rebalance:
        engine._generate_day_signals(spec, prices, td, ctx_dates, day_ctx=cache)
    return rec


def test_generate_day_signals_cache_vs_nocache_bit_equal() -> None:
    frame = _synthetic_frame()
    start = sorted(frame["trade_date"].unique().to_list())[5]
    end = frame["trade_date"].max()
    a = _run_generate(frame, start, end, with_cache=False)
    b = _run_generate(frame, start, end, with_cache=True)
    assert len(a.tradability) == len(b.tradability) > 0
    for i, (ta, tb) in enumerate(zip(a.tradability, b.tradability)):
        assert (ta is None) == (tb is None), i
        if ta is not None:
            assert ta.equals(tb), f"ctx.tradability mismatch at call {i}"
    for i, (pa, pb) in enumerate(zip(a.prices, b.prices)):
        assert pa.equals(pb), f"ctx.prices mismatch at call {i}"


# ── engine.run 级：缓存启用 vs 禁用 ─────────────────────────────────────────

def test_engine_run_with_and_without_cache_bit_equal(monkeypatch) -> None:
    from cquant.backtest_vector.engine import BacktestSpec

    frame = _synthetic_frame(45, 5)
    days = sorted(frame["trade_date"].unique().to_list())
    start, end = days[10], days[-1]

    results = {}
    recorders = {}
    for label, disable in (("cache", False), ("nocache", True)):
        if disable:
            monkeypatch.setattr(
                VectorBacktestEngine, "_precompute_day_ctx",
                staticmethod(lambda prices, dates: None),
            )
        rec = _Recorder()
        spec = BacktestSpec(strategy=rec, prices=frame,
                            start_date=start, end_date=end)
        engine = VectorBacktestEngine()
        result = engine.run(spec)
        results[label] = result
        recorders[label] = rec
        if disable:
            monkeypatch.undo()

    a, b = results["cache"], results["nocache"]
    assert a.portfolio_returns.equals(b.portfolio_returns), "NAV curve diverged"
    assert a.fills.select(
        [c for c in a.fills.columns if c != "fill_id"]
    ).equals(b.fills.select([c for c in b.fills.columns if c != "fill_id"]))
    assert a.positions.equals(b.positions)
    ra, rb = recorders["cache"], recorders["nocache"]
    assert len(ra.tradability) == len(rb.tradability) > 0
    for ta, tb in zip(ra.tradability, rb.tradability):
        assert (ta is None) == (tb is None)
        if ta is not None:
            assert ta.equals(tb)
    for pa, pb in zip(ra.prices, rb.prices):
        assert pa.equals(pb)
