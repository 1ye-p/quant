"""R3-P2 MultiFactor 信号形状重构 —— 位级等价闸门。

任务卡 ``docs/plans/2026-12-16-r3p2-mf-signal-shape.md`` 的唯一验收标准：
features 按日预分组（``_precompute_features_ctx`` + ``ctx.features_by_date``）
与逐日 filter 路径在每个调仓日上 ``.equals()`` 位级一致——不是容差制。
S29/S30 打分/tiebreaker/权重逻辑零改动由本文件锁定：

覆盖面：
- 预分区契约：乱序帧/分块帧/基准剔除/空帧/帧外日期——逐日切片与
  ``filter(trade_date == d)`` 全部 ``.equals()``；
- MultiFactor 四种 missing_factor_strategy（fill_0/fill_median/exclude/
  risk_penalty + 未知串回退 fill_0）× 空值/NaN/缺列/全空列——dict 路径
  vs filter 路径 signals/last_score_detail/missing_factors 全等；
- **S30 tiebreaker**：并列 composite 分数在 top_n 截断处的确定性
  （composite desc, asset_id asc）两路径逐位一致；
- 权重边界（零权重/负权重/混合）；
- fill 批量化（R3-P2：逐因子 with_columns → 单次 with_columns）与
  顺序版 legacy 实现的位级对照（测试内联 legacy oracle）；
- StaticTopN 同形状等价；
- ``_generate_day_signals``：带/不带 features_ctx 的 ctx.features /
  ctx.features_by_date / signals 逐位一致（含 benchmark 剔除场景）；
- 引擎装配级：``engine.run``（python oracle + rust 路径）预计算启用 vs
  禁用——fills/NAV/positions 位级一致 + 两条引擎路径实际消费了预分区
  （接线闸门：防「实现正确、接线不全」的静默回退）；
- R3-P2H 契约守卫：Datetime 型 trade_date → fail-safe 回 legacy filter
  路径（双路径位级一致 + dict 路径确未启用）；benchmark 构建/消费错配 →
  fail-loud raise 且基准行不泄漏进策略上下文；
- R3-P2D chunk 布局回归：打分对日截面物理 chunk 布局位级不敏感
  （CI 4-vCPU 独有红的根因——polars 小线程池下 filter 输出多 chunk、
  partition_by 组帧单 chunk，规约按 chunk 分部分和 → 1-3 ulp 漂移）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.engine import (
    BacktestSpec,
    VectorBacktestEngine,
)
from cquant.backtest_vector.run import StaticTopNStrategy
from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy
from cquant.backtest_vector.strategy import StrategyContext

_WEIGHTS = {"f_alpha": 0.5, "f_beta": -0.3, "f_gamma": 0.2}


def _features_frame(n_days: int = 8, n_assets: int = 6, seed: int = 11) -> pl.DataFrame:
    """宽特征帧：含 null/NaN 单元、并列值、乱序行。"""
    rng = np.random.default_rng(seed)
    rows = []
    for di in range(n_days):
        for ai in range(n_assets):
            # 并列值：f_alpha 限定小数集 → 高频并列 composite
            alpha = float(rng.integers(0, 3)) - 1.0
            beta = rng.normal(0.0, 1.0)
            gamma = None if (ai + di) % 5 == 0 else rng.normal(0.0, 1.0)
            if ai == n_assets - 1 and di % 3 == 0:
                beta = float("nan")
            rows.append({
                "asset_id": f"SSE:{600000 + ai:06d}",
                "trade_date": date(2025, 1, 2) + timedelta(days=di),
                "f_alpha": alpha,
                "f_beta": beta,
                "f_gamma": gamma,
            })
    df = pl.DataFrame(rows, schema_overrides={
        "f_alpha": pl.Float64, "f_beta": pl.Float64, "f_gamma": pl.Float64})
    return df.sample(fraction=1.0, shuffle=True, seed=13)


def _all_days(features: pl.DataFrame) -> list[date]:
    return sorted(features["trade_date"].unique().to_list())


# ── 预分区契约：逐日 .equals() 位级闸门 ────────────────────────────────────

def test_partition_slices_bit_equal_every_day() -> None:
    features = _features_frame()
    cache = VectorBacktestEngine._precompute_features_ctx(features)
    assert cache is not None
    assert cache.frame.equals(features)  # 无基准时原帧直通（同一内容）
    for d in _all_days(features):
        expected = features.filter(pl.col("trade_date") == d)
        got = cache.by_date.get(d)
        assert got is not None, d
        assert expected.equals(got), f"slice mismatch on {d}"
    absent = date(1990, 1, 1)
    assert cache.by_date.get(absent) is None
    assert features.filter(pl.col("trade_date") == absent).is_empty()


def test_partition_bit_equal_on_chunked_frame() -> None:
    """DuckDB/Arrow 批次形状：多 chunk 帧的分区切片仍逐位一致。"""
    features = _features_frame(n_days=12, n_assets=4)
    step = max(features.height // 5, 1)
    chunked = pl.concat(
        [features[i:i + step] for i in range(0, features.height, step)],
        rechunk=False,
    )
    assert any(chunked[c].n_chunks() > 1 for c in chunked.columns)
    cache = VectorBacktestEngine._precompute_features_ctx(chunked)
    assert cache is not None
    for d in _all_days(chunked):
        assert chunked.filter(pl.col("trade_date") == d).equals(cache.by_date[d]), d


def test_benchmark_strip_bit_equal_and_excluded_from_slices() -> None:
    features = _features_frame()
    bench = features["asset_id"][0]
    cache = VectorBacktestEngine._precompute_features_ctx(features, bench)
    assert cache is not None
    # 与逐日 legacy 剔除（_generate_day_signals 原形状）位级一致
    expected_frame = features.filter(pl.col("asset_id") != bench)
    assert cache.frame.equals(expected_frame)
    for d in _all_days(features):
        expected = expected_frame.filter(pl.col("trade_date") == d)
        if expected.is_empty():
            assert cache.by_date.get(d) is None, d
        else:
            assert expected.equals(cache.by_date[d]), d
            assert not cache.by_date[d]["asset_id"].str.contains(bench).any()


def test_empty_and_all_benchmark_short_circuits() -> None:
    assert VectorBacktestEngine._precompute_features_ctx(None) is None
    assert VectorBacktestEngine._precompute_features_ctx(
        _features_frame().clear()) is None
    features = _features_frame(n_days=3, n_assets=2)
    cache = VectorBacktestEngine._precompute_features_ctx(
        features, benchmark_asset_id="SSE:999999")
    assert cache is not None  # 剔除后非空（全部资产都在）
    only_one = features.filter(pl.col("asset_id") == features["asset_id"][0])
    cache2 = VectorBacktestEngine._precompute_features_ctx(
        only_one, benchmark_asset_id=only_one["asset_id"][0])
    assert cache2 is not None
    assert cache2.frame.is_empty() and cache2.by_date == {}


# ── MultiFactor：dict 路径 vs filter 路径（四模式 × 边界）───────────────────

def _mf_signals(features: pl.DataFrame, td: date, *, weights: dict | None = None,
                missing: str = "fill_0", top_n: int = 3,
                with_dict: bool = False) -> tuple[pl.DataFrame, object, list[str]]:
    strat = MultiFactorStrategy(
        strategy_id="eq_gate", factor_weights=weights or _WEIGHTS,
        top_n=top_n, missing_factor_strategy=missing,
    )
    cache = (
        VectorBacktestEngine._precompute_features_ctx(features)
        if with_dict else None
    )
    ctx = StrategyContext(
        as_of_date=td, universe_id="u", features=features,
        features_by_date=cache.by_date if cache is not None else None,
    )
    sig = strat.generate_signals(ctx)
    return sig, strat.last_score_detail, list(strat.missing_factors)


@pytest.mark.parametrize("missing", ["fill_0", "fill_median", "exclude",
                                     "risk_penalty", "bogus_mode"])
@pytest.mark.parametrize("with_dict", [False, True])
def test_mf_signals_bit_equal_dict_vs_filter(missing: str, with_dict: bool) -> None:
    """同一策略配置，dict 路径与 filter 路径输出全等（含 detail/missing）。"""
    features = _features_frame()
    for td in _all_days(features):
        a_sig, a_detail, a_missing = _mf_signals(
            features, td, missing=missing, with_dict=False)
        b_sig, b_detail, b_missing = _mf_signals(
            features, td, missing=missing, with_dict=with_dict)
        assert a_sig.equals(b_sig), f"signals mismatch {missing} @ {td}"
        assert (a_detail is None) == (b_detail is None)
        if a_detail is not None:
            assert a_detail.equals(b_detail), f"detail mismatch {missing} @ {td}"
        assert a_missing == b_missing


@pytest.mark.parametrize("with_dict", [False, True])
def test_mf_s30_tiebreaker_bit_equal_at_cut(with_dict: bool) -> None:
    """S30：并列 composite 在 top_n 截断处按 asset_id 升序确定性选取。"""
    n = 12
    rows = []
    td = date(2025, 3, 3)
    for ai in range(n):
        rows.append({
            "asset_id": f"SSE:{600000 + ai:06d}",
            "trade_date": td,
            # 三组并列（每组 4 资产完全同值）→ composite 并列
            "f_tie": float(ai // 4),
            "f_other": 1.0,
        })
    features = pl.DataFrame(rows, schema_overrides={
        "f_tie": pl.Float64, "f_other": pl.Float64})
    weights = {"f_tie": 1.0, "f_other": 0.0}

    for top_n in (1, 2, 3, 4, 5, 8):
        a_sig, a_detail, _ = _mf_signals(
            features, td, weights=weights, top_n=top_n, with_dict=False)
        b_sig, b_detail, _ = _mf_signals(
            features, td, weights=weights, top_n=top_n, with_dict=with_dict)
        assert a_sig.equals(b_sig), f"tie signals mismatch top_n={top_n}"
        assert a_detail is not None and b_detail is not None
        assert a_detail.equals(b_detail)
        # S30 语义断言：composite 降序（f_tie 组 2→1→0），组内并列按
        # asset_id 升序——截断处选取序列逐位确定。
        groups = sorted({ai // 4 for ai in range(n)}, reverse=True)
        expected: list[str] = []
        for g in groups:
            expected.extend(
                sorted(f"SSE:{600000 + ai:06d}" for ai in range(n) if ai // 4 == g)
            )
            if len(expected) >= top_n:
                break
        expected = expected[:top_n]
        assert a_sig["asset_id"].to_list() == expected, (
            f"S30 tie-break selection changed at top_n={top_n}")
        assert b_sig["asset_id"].to_list() == expected


@pytest.mark.parametrize("with_dict", [False, True])
def test_mf_weight_boundaries_bit_equal(with_dict: bool) -> None:
    features = _features_frame()
    for weights in ({"f_alpha": 0.0, "f_beta": 1.0},
                    {"f_alpha": -1.0, "f_beta": -0.5, "f_gamma": 2.0},
                    {"f_alpha": 0.0}):
        for td in _all_days(features)[:3]:
            a_sig, a_detail, _ = _mf_signals(
                features, td, weights=weights, with_dict=False)
            b_sig, b_detail, _ = _mf_signals(
                features, td, weights=weights, with_dict=with_dict)
            assert a_sig.equals(b_sig)
            assert (a_detail is None) == (b_detail is None)
            if a_detail is not None:
                assert a_detail.equals(b_detail)


@pytest.mark.parametrize("with_dict", [False, True])
def test_mf_missing_factor_columns_and_empty_day(with_dict: bool) -> None:
    """权重含帧中不存在的因子列：lit 0.0 补列 + missing_factors 记录。"""
    features = _features_frame()
    weights = {"f_alpha": 0.4, "f_ghost": 0.6}
    td = _all_days(features)[2]
    a_sig, a_detail, a_missing = _mf_signals(
        features, td, weights=weights, with_dict=False)
    b_sig, b_detail, b_missing = _mf_signals(
        features, td, weights=weights, with_dict=with_dict)
    assert a_sig.equals(b_sig)
    assert a_detail is not None and a_detail.equals(b_detail)
    assert a_missing == b_missing == ["f_ghost"]

    # 帧外日期：两路径同样空信号
    absent = date(1999, 12, 31)
    e_sig, e_detail, _ = _mf_signals(features, absent, with_dict=False)
    f_sig, f_detail, _ = _mf_signals(features, absent, with_dict=with_dict)
    assert e_sig.is_empty() and f_sig.is_empty()
    assert e_detail is None and f_detail is None


def test_mf_all_null_column_fill_median_both_paths() -> None:
    """全空列：median None → 0.0 回退（fill_median 分支）。"""
    td = date(2025, 1, 3)
    features = pl.DataFrame({
        "asset_id": [f"SSE:{600000 + i:06d}" for i in range(4)],
        "trade_date": [td] * 4,
        "f_alpha": [1.0, 2.0, None, 4.0],
        "f_dead": [None] * 4,
    }, schema_overrides={"f_alpha": pl.Float64, "f_dead": pl.Float64})
    weights = {"f_alpha": 0.5, "f_dead": 0.5}
    a_sig, a_detail, _ = _mf_signals(features, td, weights=weights,
                                     missing="fill_median", with_dict=False)
    b_sig, b_detail, _ = _mf_signals(features, td, weights=weights,
                                     missing="fill_median", with_dict=True)
    assert a_sig.equals(b_sig)
    assert a_detail is not None and a_detail.equals(b_detail)


def test_mf_randomized_medium_scale_bit_equal() -> None:
    """200 资产 × 40 日随机截面（null/NaN 混合）全量逐日对照。"""
    rng = np.random.default_rng(2024)
    n_assets, n_days = 200, 40
    vals = rng.normal(0.0, 1.0, (n_assets * n_days, 3))
    mask = rng.random((n_assets * n_days, 3)) < 0.05
    vals[mask] = np.nan
    frame = pl.DataFrame({
        "asset_id": np.tile(
            np.array([f"SSE:{600000 + i:06d}" for i in range(n_assets)]), n_days),
        "trade_date": pl.Series(np.repeat(
            np.arange(np.datetime64("2025-01-02", "D"),
                      np.datetime64("2025-01-02", "D") + np.timedelta64(n_days, "D")),
            n_assets)).cast(pl.Date),
        "f_alpha": vals[:, 0], "f_beta": vals[:, 1], "f_gamma": vals[:, 2],
    }).with_columns(
        pl.when(pl.col("f_gamma") < -1.5).then(None).otherwise(pl.col("f_gamma"))
        .alias("f_gamma"),
    )
    weights = {"f_alpha": 0.6, "f_beta": -0.2, "f_gamma": 0.2}
    for missing in ("fill_0", "fill_median", "exclude", "risk_penalty"):
        for td in _all_days(frame)[::4]:
            a_sig, a_detail, _ = _mf_signals(
                frame, td, weights=weights, missing=missing, with_dict=False)
            b_sig, b_detail, _ = _mf_signals(
                frame, td, weights=weights, missing=missing, with_dict=True)
            assert a_sig.equals(b_sig), f"{missing} @ {td}"
            assert (a_detail is None) == (b_detail is None)
            if a_detail is not None:
                assert a_detail.equals(b_detail)


# ── R3-P2D：chunk 布局无关性（CI-only 红的根因回归）────────────────────────

def _two_chunk_day(td: date, features: pl.DataFrame) -> pl.DataFrame:
    """同值日截面，物理上切成 2 个 chunk（rechunk=False 直连）。"""
    day = features.filter(pl.col("trade_date") == td)
    k = max(day.height // 2, 1)
    chunky = pl.concat([day[:k], day[k:]], rechunk=False)
    assert any(chunky[c].n_chunks() > 1 for c in chunky.columns)
    return chunky


@pytest.mark.parametrize("missing", ["fill_0", "fill_median", "exclude",
                                     "risk_penalty"])
def test_mf_signals_chunk_layout_independent(missing: str) -> None:
    """R3-P2D：打分对日截面的物理 chunk 布局位级不敏感。

    根因（容器 POLARS_MAX_THREADS=2/4 复现 CI 8 红后实证）：polars
    ``filter`` 在小线程池（CI runner 4 vCPU）下并行 take 会把输出切成
    多 chunk，而 ``partition_by`` 组帧保持单 chunk；``mean``/``std``/
    ``median`` 规约按 chunk 分部分和再合并 → 同值不同布局的规约结果
    相差 1-3 ulp → z-score/composite/strength 位级漂移 → dict 路径与
    filter 路径 ``.equals()`` False。修复 = 打分链入口 ``rechunk()``
    收敛到规范单 chunk（单 chunk 输入上零拷贝 no-op，本地大池环境
    位级不动）。

    本用例不依赖线程池大小：手工构造 2-chunk 日帧直接经
    features_by_date 喂给策略，与 1-chunk 同值帧对照——任意池大小的
    开发机上修复前即红（值相依天触发），修复后恒绿。
    """
    features = _features_frame()
    for td in _all_days(features):
        day_1c = features.filter(pl.col("trade_date") == td).rechunk()
        day_2c = _two_chunk_day(td, features)
        assert day_1c.equals(day_2c)  # 前置：同值，仅物理布局不同

        outs = []
        for day in (day_1c, day_2c):
            strat = MultiFactorStrategy(
                strategy_id="chunk_gate", factor_weights=_WEIGHTS,
                top_n=3, missing_factor_strategy=missing,
            )
            sig = strat.generate_signals(StrategyContext(
                as_of_date=td, universe_id="u", features=day,
                features_by_date={td: day},
            ))
            outs.append((sig, strat.last_score_detail))
        (a_sig, a_detail), (c_sig, c_detail) = outs
        assert a_sig.equals(c_sig), (
            f"scoring is chunk-layout sensitive {missing} @ {td}")
        assert (a_detail is None) == (c_detail is None)
        if a_detail is not None:
            assert a_detail.equals(c_detail), (
                f"score detail chunk-layout sensitive {missing} @ {td}")


@pytest.mark.parametrize("with_dict", [False, True])
def test_mf_signals_chunky_parent_frame_bit_equal(with_dict: bool) -> None:
    """R3-P2D 端到端形状：2-chunk 特征父帧（DuckDB/Arrow 批次形状）
    与其 1-chunk 同值帧在两条获取路径上信号逐位一致。"""
    features = _features_frame()
    mid = features.height // 3
    chunky = pl.concat([features[:mid], features[mid:]], rechunk=False)
    assert any(chunky[c].n_chunks() > 1 for c in chunky.columns)
    for td in _all_days(features):
        a_sig, a_detail, _ = _mf_signals(
            features, td, with_dict=with_dict)
        c_sig, c_detail, _ = _mf_signals(
            chunky, td, with_dict=with_dict)
        assert a_sig.equals(c_sig), f"chunky parent {with_dict} @ {td}"
        assert (a_detail is None) == (c_detail is None)
        if a_detail is not None:
            assert a_detail.equals(c_detail)


# ── fill 批量化（Change B）：与顺序版 legacy oracle 位级对照 ────────────────

def _legacy_sequential_fill(strat: MultiFactorStrategy,
                            day_features: pl.DataFrame,
                            factor_weights: dict) -> pl.DataFrame:
    """R3-P2 之前的 _handle_missing_factors 逐因子顺序实现（inline oracle）。"""
    mode = strat._missing_factor_strategy
    if mode == "exclude":
        cols = [c for c in factor_weights if c in day_features.columns]
        return day_features.drop_nulls(cols) if cols else day_features
    if mode == "risk_penalty":
        return day_features
    if mode == "fill_median":
        for col in factor_weights:
            if col in day_features.columns:
                median_val = day_features[col].median()
                fill_val = median_val if median_val is not None else 0.0
                day_features = day_features.with_columns(
                    pl.when(pl.col(col).is_null()).then(fill_val)
                    .otherwise(pl.col(col)).alias(col))
        return day_features
    for col in factor_weights:
        if col not in day_features.columns:
            day_features = day_features.with_columns(pl.lit(0.0).alias(col))
        else:
            day_features = day_features.with_columns(
                pl.when(pl.col(col).is_null()).then(0.0)
                .otherwise(pl.col(col)).alias(col))
    return day_features


@pytest.mark.parametrize("missing", ["fill_0", "fill_median", "exclude",
                                     "risk_penalty"])
def test_batched_fill_bit_equal_sequential_legacy(missing: str) -> None:
    features = _features_frame()
    weights = {"f_alpha": 0.5, "f_beta": 0.5, "f_ghost": 0.3}
    strat = MultiFactorStrategy(
        strategy_id="fill_gate", factor_weights=weights,
        missing_factor_strategy=missing,
    )
    for td in _all_days(features):
        day = features.filter(pl.col("trade_date") == td)
        legacy = _legacy_sequential_fill(strat, day, weights)
        batched = strat._handle_missing_factors(day, weights)
        assert legacy.equals(batched), f"{missing} @ {td}"


# ── StaticTopN：dict 路径 vs filter 路径 ────────────────────────────────────

@pytest.mark.parametrize("with_dict", [False, True])
def test_static_topn_signals_bit_equal(with_dict: bool) -> None:
    features = _features_frame()
    cache = (
        VectorBacktestEngine._precompute_features_ctx(features)
        if with_dict else None
    )
    strat_a = StaticTopNStrategy("topn_a", top_n=3, sort_factor="f_alpha")
    strat_b = StaticTopNStrategy("topn_b", top_n=3, sort_factor="f_alpha")
    for td in _all_days(features):
        a = strat_a.generate_signals(StrategyContext(
            as_of_date=td, universe_id="u", features=features))
        b = strat_b.generate_signals(StrategyContext(
            as_of_date=td, universe_id="u", features=features,
            features_by_date=cache.by_date if cache is not None else None))
        assert a.equals(b), f"StaticTopN mismatch @ {td}"


# ── _generate_day_signals：带/不带 features_ctx ─────────────────────────────

class _CtxRecorder(MultiFactorStrategy):
    """记录每次 ctx.features / features_by_date 的 MF 子类（接线探针）。"""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.ctx_features: list[pl.DataFrame | None] = []
        self.ctx_dicts: list[dict | None] = []

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        self.ctx_features.append(ctx.features)
        self.ctx_dicts.append(
            ctx.features_by_date if ctx.features_by_date is None
            else dict(ctx.features_by_date))
        return super().generate_signals(ctx)


def _prices_frame(n_days: int = 10, n_assets: int = 4) -> pl.DataFrame:
    rng = np.random.default_rng(5)
    rows = []
    for di in range(n_days):
        for ai in range(n_assets):
            p = 10.0 + rng.normal(0.0, 0.2)
            rows.append({
                "asset_id": f"SSE:{600000 + ai:06d}",
                "trade_date": date(2025, 1, 2) + timedelta(days=di),
                "open": p, "high": p * 1.01, "low": p * 0.99, "close": p,
                "volume": 1e6, "amount": p * 1e6, "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _run_generate(benchmark: str, with_ctx: bool,
                  features: pl.DataFrame | None = None):
    features = (
        _features_frame(n_days=10, n_assets=4)
        if features is None else features
    )
    prices = _prices_frame()
    rec = _CtxRecorder("rec", factor_weights=_WEIGHTS, top_n=2)
    spec = BacktestSpec(
        strategy=rec, prices=prices,
        start_date=features["trade_date"].min(),
        end_date=features["trade_date"].max(),
        benchmark_asset_id=benchmark,
        features=features,
    )
    engine = VectorBacktestEngine()
    prices_sorted = VectorBacktestEngine._with_prev_close(
        prices.sort(["trade_date", "asset_id"])
    ).rechunk()
    trade_dates = sorted(prices_sorted["trade_date"].unique().to_list())
    ctx_dates = prices_sorted.get_column("trade_date")
    features_ctx = (
        VectorBacktestEngine._precompute_features_ctx(
            spec.features, spec.benchmark_asset_id)
        if with_ctx else None
    )
    out = []
    for td in trade_dates:
        _ctx, signals = engine._generate_day_signals(
            spec, prices_sorted, td, ctx_dates, features_ctx=features_ctx)
        out.append(signals)
    return rec, out


@pytest.mark.parametrize("benchmark", ["", "SSE:600000"])
def test_generate_day_signals_with_without_features_ctx_bit_equal(
    benchmark: str,
) -> None:
    rec_a, sigs_a = _run_generate(benchmark, with_ctx=False)
    rec_b, sigs_b = _run_generate(benchmark, with_ctx=True)
    assert len(rec_a.ctx_features) == len(rec_b.ctx_features) > 0
    for i, (fa, fb) in enumerate(zip(rec_a.ctx_features, rec_b.ctx_features)):
        assert fa.equals(fb), f"ctx.features mismatch at call {i}"
    for i, (sa, sb) in enumerate(zip(sigs_a, sigs_b)):
        assert sa.equals(sb), f"signals mismatch at call {i}"
    # 接线断言：with_ctx 路径每次调用都拿到分区 dict；legacy 路径恒 None
    assert all(d is None for d in rec_a.ctx_dicts)
    assert all(d is not None for d in rec_b.ctx_dicts)
    # dict 内容与 ctx.features 逐日 filter 位级一致
    for fa, d in zip(rec_b.ctx_features, rec_b.ctx_dicts):
        for day_key, slice_frame in d.items():
            assert fa.filter(pl.col("trade_date") == day_key).equals(slice_frame)


# ── 引擎装配级：预计算启用 vs 禁用（python oracle + rust 路径消费接线）──────

def _engine_spec(rec) -> BacktestSpec:
    features = _features_frame(n_days=15, n_assets=4)
    prices = _prices_frame(n_days=15, n_assets=4)
    return BacktestSpec(
        strategy=rec, prices=prices,
        start_date=features["trade_date"].min(),
        end_date=features["trade_date"].max(),
        features=features,
    ), features


def test_engine_run_precompute_vs_disabled_bit_equal(monkeypatch) -> None:
    results = {}
    recorders = {}
    for label, disable in (("cache", False), ("nocache", True)):
        if disable:
            monkeypatch.setattr(
                VectorBacktestEngine, "_precompute_features_ctx",
                staticmethod(lambda features, benchmark_asset_id="": None),
            )
        rec = _CtxRecorder("rec", factor_weights=_WEIGHTS, top_n=2)
        spec, _features = _engine_spec(rec)
        results[label] = VectorBacktestEngine().run(spec)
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
    assert all(d is not None for d in ra.ctx_dicts), "python 路径未消费预分区"
    assert all(d is None for d in rb.ctx_dicts)


def test_composite_strategy_propagates_features_opt_in() -> None:
    """R3-P2 接线完整性：Combo 内嵌 MF 时整个 spec 拿到预分区（否则子策略
    静默退回逐日 filter——正确但慢的「接线不全」形态）。"""
    from cquant.backtest_vector.strategies.combo import CompositeStrategy

    rec = _CtxRecorder("sub_mf", factor_weights=_WEIGHTS, top_n=2)
    plain = StaticTopNStrategy("sub_topn", top_n=2)
    combo = CompositeStrategy("combo", strategies=[rec, plain])
    assert combo.uses_features_by_date is True
    assert CompositeStrategy("empty", strategies=[]).uses_features_by_date is False
    assert CompositeStrategy(
        "plain_only", strategies=[StaticTopNStrategy("s", top_n=2)]
    ).uses_features_by_date is True  # StaticTopN 本身已 opt-in

    spec, _ = _engine_spec(rec)
    spec = BacktestSpec(
        strategy=combo, prices=spec.prices,
        start_date=spec.start_date, end_date=spec.end_date,
        features=spec.features,
    )
    VectorBacktestEngine().run(spec)
    assert len(rec.ctx_dicts) > 0
    assert all(d is not None for d in rec.ctx_dicts), (
        "Combo 内嵌 MF 未消费 features 预分区（opt-in 传播断裂）")


def test_rust_engine_path_consumes_precompute(monkeypatch) -> None:
    """rust 路径接线闸门：features_ctx 传入且被消费，且预计算启用/禁用
    在 rust 路径内位级一致。

    注意：这里不对照 python oracle——本场景（MF z-score strengths + null
    因子 + 小资产数）在 main 上即存在 py/rust 成交差异（信号逐位相同、
    fills 37 vs 36，clean c6f9ddb 复现，与本卡改动无关——禁用预计算后
    NAV 逐位不变），已按「改造前后等价」口径上报 Lead 另行立案。
    """
    import os

    from cquant.backtest_vector.engine_rust import last_dispatch_status

    results = {}
    recorders = {}
    for label, disable in (("cache", False), ("nocache", True)):
        if disable:
            monkeypatch.setattr(
                VectorBacktestEngine, "_precompute_features_ctx",
                staticmethod(lambda features, benchmark_asset_id="": None),
            )
        os.environ["CQUANT_RUST_ENGINE"] = "1"
        try:
            rec = _CtxRecorder("rec", factor_weights=_WEIGHTS, top_n=2)
            spec, _ = _engine_spec(rec)
            results[label] = VectorBacktestEngine().run(spec)
            recorders[label] = rec
            assert last_dispatch_status() == "rust", (
                "rust 路径未启用（decline 泄漏）")
        finally:
            os.environ.pop("CQUANT_RUST_ENGINE", None)
            if disable:
                monkeypatch.undo()

    a, b = results["cache"], results["nocache"]
    assert a.portfolio_returns.equals(b.portfolio_returns), "rust NAV diverged"
    assert a.fills.select(
        [c for c in a.fills.columns if c != "fill_id"]
    ).equals(b.fills.select([c for c in b.fills.columns if c != "fill_id"]))
    assert a.positions.equals(b.positions)
    ra, rb = recorders["cache"], recorders["nocache"]
    assert all(d is not None for d in ra.ctx_dicts), "rust 路径未消费预分区"
    assert all(d is None for d in rb.ctx_dicts)


# ── R3-P2H 契约守卫：dtype fail-safe + benchmark 错配 fail-loud ─────────────

def _datetime_features_frame(n_days: int = 8, n_assets: int = 4) -> pl.DataFrame:
    """trade_date 为 Datetime（午夜时刻）的特征帧——dtype 契约破坏场景。

    无守卫时 partition_by 产出 datetime 键，date 键查找永久 miss →
    静默零信号；legacy filter 路径靠 polars 超类型比较可正常匹配。
    """
    rng = np.random.default_rng(7)
    rows = []
    for di in range(n_days):
        for ai in range(n_assets):
            rows.append({
                "asset_id": f"SSE:{600000 + ai:06d}",
                "trade_date": datetime(2025, 1, 2) + timedelta(days=di),
                "f_alpha": float(rng.integers(0, 3)) - 1.0,
                "f_beta": rng.normal(0.0, 1.0),
                "f_gamma": rng.normal(0.0, 1.0),
            })
    df = pl.DataFrame(rows, schema_overrides={
        "f_alpha": pl.Float64, "f_beta": pl.Float64, "f_gamma": pl.Float64})
    return df.sample(fraction=1.0, shuffle=True, seed=3)


def test_datetime_trade_date_falls_back_to_legacy_path() -> None:
    """R3-P2H 守卫 1：非 pl.Date 的 trade_date → 预计算 return None，
    消费走 legacy filter 路径（fail-safe，不 raise 不吞）。"""
    dt_features = _datetime_features_frame()
    assert dt_features.schema["trade_date"] != pl.Date  # 前置：场景成立
    # 守卫生效：不产出 datetime 键的分区（无/有 benchmark 的构建均回退）
    assert VectorBacktestEngine._precompute_features_ctx(dt_features) is None
    assert VectorBacktestEngine._precompute_features_ctx(
        dt_features, benchmark_asset_id="SSE:600000") is None
    # 缺 trade_date 列：同样 fail-safe 回 legacy
    assert VectorBacktestEngine._precompute_features_ctx(
        dt_features.drop("trade_date")) is None

    # 双路径一致（经由 fallback 自然成立）：with_ctx=True 的构建也得
    # None → 两条 _generate_day_signals 路径全部走 legacy filter。
    rec_a, sigs_a = _run_generate("", with_ctx=False, features=dt_features)
    rec_b, sigs_b = _run_generate("", with_ctx=True, features=dt_features)
    assert all(d is None for d in rec_a.ctx_dicts)
    assert all(d is None for d in rec_b.ctx_dicts), (
        "Datetime 帧竟拿到分区 dict（dtype 守卫失效）")
    assert len(rec_b.ctx_features) == len(rec_a.ctx_features) > 0
    for i, (fa, fb) in enumerate(zip(rec_a.ctx_features, rec_b.ctx_features)):
        assert fa.equals(fb), f"ctx.features mismatch at call {i}"
    for i, (sa, sb) in enumerate(zip(sigs_a, sigs_b)):
        assert sa.equals(sb), f"signals mismatch at call {i}"
    # 非平凡性：legacy 路径在此场景确实产出信号（Datetime 列 == date
    # 字面量的超类型匹配行为锁定），不是「双空」的平凡一致。
    assert any(not s.is_empty() for s in sigs_a)


@pytest.mark.parametrize("cache_bench,spec_bench", [("", "SSE:600000"),
                                                    ("SSE:600000", "")])
def test_benchmark_mismatch_at_consumption_raises(
    cache_bench: str, spec_bench: str,
) -> None:
    """R3-P2H 守卫 2：cache 构建与消费的 benchmark 不一致（任一方向）→
    raise（接线 bug 信号，fail-loud）；策略上下文构建先于 raise 完成，
    generate_signals 永不执行 → 基准行不可能泄漏。"""
    features = _features_frame(n_days=6, n_assets=4)
    prices = _prices_frame(n_days=6, n_assets=4)
    cache = VectorBacktestEngine._precompute_features_ctx(
        features, cache_bench)
    assert cache is not None
    # 接线探针：若守卫缺席，泄漏的 benchmark 行会流经 generate_signals
    leak_recorder = _CtxRecorder("leak", factor_weights=_WEIGHTS, top_n=2)
    spec = BacktestSpec(
        strategy=leak_recorder, prices=prices,
        start_date=features["trade_date"].min(),
        end_date=features["trade_date"].max(),
        benchmark_asset_id=spec_bench,
        features=features,
    )
    engine = VectorBacktestEngine()
    prices_sorted = VectorBacktestEngine._with_prev_close(
        prices.sort(["trade_date", "asset_id"])
    ).rechunk()
    trade_dates = sorted(prices_sorted["trade_date"].unique().to_list())
    ctx_dates = prices_sorted.get_column("trade_date")
    td = trade_dates[len(trade_dates) // 2]
    with pytest.raises(ValueError, match="benchmark mismatch"):
        engine._generate_day_signals(
            spec, prices_sorted, td, ctx_dates, features_ctx=cache)
    # fail-loud 证据：信号生成从未发生（无泄漏面）
    assert leak_recorder.ctx_features == []
    # 同 spec 构建+消费不受守卫影响（正路仍然畅通）
    ok_cache = VectorBacktestEngine._precompute_features_ctx(
        features, spec_bench)
    assert ok_cache is not None
    _ctx, signals = engine._generate_day_signals(
        spec, prices_sorted, td, ctx_dates, features_ctx=ok_cache)
    assert signals is not None
