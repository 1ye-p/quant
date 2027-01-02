"""L2-T2 指标引擎测试 — 黄金值 / PIT / 行数对账 / __MARKET__ 边界 / S2 桥 e2e.

对应任务卡 docs/plans/2026-12-12-l2-t2-indicator-engine.md 验收：
1. 指标值快照：合成湖（手工帧，可手算）上每指标至少 1 个黄金值断言
2. PIT：available_at 是闸门（造未来行验证截断）；回补 = 回补时刻非数据 ts
3. 行数对账 + G5：恒等式失衡显式报错；结构性 skip 显式计数
4. __MARKET__ 市场级行不进个股特征面（S2-T1 同款断言）
5. S2 桥 e2e：mock 合成湖 → D4 日聚合 → /factors/available 出现
   l2_main_net_inflow_1d（status='external'）→ StaticTopN sort_factor 非零信号
6. scheduler job l2_indicator_refresh（湖空 skipped 留痕 / 有湖产出）

合成湖设计（3 股 × 3 日 × 4 bar，D0 为 warmup 日）——全部黄金值手工可验算：
- prices：D0 收盘 A=10.0 B=20.0 C=30.0（D1 的昨收基准）；A 在 D1 bar2 触板
  （high=11.0=涨停价）后回落（开板），B 在 D1 bar3-4 收在涨停价上方（封住）
- fundflow：timeline 线性递增 A:100k B:200k C:300k（k=bar 序号）；
  主动买/卖量 300/100（C 的 bar4 卖量=0 → M5 零分母 skip 用例）
"""

from __future__ import annotations

import statistics
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.datahub.lake.writer import (
    FUNDFLOW_BAR_COLUMNS,
    MINUTE_BAR_COLUMNS,
    LakeWriter,
)

# resolve repo root (worktree-safe)
_REPO_ROOT = Path(__file__).resolve().parents[3]

_ASSETS = ["SSE:600000", "SSE:600036", "SZSE:000002"]
_SHORT = ["A", "B", "C"]
_D0, _D1, _D2 = date(2024, 3, 4), date(2024, 3, 5), date(2024, 3, 6)
_TODS = [(9, 31), (9, 32), (9, 33), (9, 34)]
_AVAIL_T1 = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
_AVAIL_T2 = datetime(2026, 12, 12, 2, 0, tzinfo=UTC)


def _ts(d: date, i: int) -> datetime:
    h, m = _TODS[i]
    return datetime(d.year, d.month, d.day, h, m)


# ── 合成湖构建 ───────────────────────────────────────────────────────────────


def _prices_frame() -> pl.DataFrame:
    design: dict[date, dict[str, list[float]]] = {
        _D0: {"A": [10.0] * 4, "B": [20.0] * 4, "C": [30.0] * 4},
        _D1: {
            "A": [10.5, 10.5, 10.6, 10.6],
            "B": [19.5, 19.6, 21.2, 21.3],
            "C": [30.0, 30.5, 30.0, 30.5],
        },
        _D2: {"A": [10.4] * 4, "B": [20.5] * 4, "C": [30.5] * 4},
    }
    limits = {"A": (11.0, 9.0), "B": (21.0, 19.0), "C": (31.0, 29.0)}
    amounts = {"A": 300.0, "B": 100.0, "C": 500.0}
    rows: dict[str, list[Any]] = {k: [] for k in MINUTE_BAR_COLUMNS}
    for d in (_D0, _D1, _D2):
        for ai, a in enumerate(_ASSETS):
            s = _SHORT[ai]
            for bi in range(4):
                c = design[d][s][bi]
                hi = 11.0 if (s == "A" and d == _D1 and bi == 1) else c + 0.01
                rows["asset_id"].append(a)
                rows["ts"].append(_ts(d, bi))
                rows["open"].append(c - 0.01)
                rows["high"].append(hi)
                rows["low"].append(c - 0.02)
                rows["close"].append(c)
                rows["volume"].append(1000.0 * (bi + 1))
                rows["amount"].append(amounts[s] * (bi + 1))
                rows["limit_up"].append(limits[s][0])
                rows["limit_down"].append(limits[s][1])
    return pl.DataFrame(rows)


def _fundflow_frame() -> pl.DataFrame:
    rows: dict[str, list[Any]] = {k: [] for k in FUNDFLOW_BAR_COLUMNS}
    for d in (_D0, _D1, _D2):
        for ai, a in enumerate(_ASSETS):
            s = _SHORT[ai]
            tl = 0.0
            for bi in range(4):
                tl += 100.0 * (bi + 1) * (ai + 1)
                rows["asset_id"].append(a)
                rows["ts"].append(_ts(d, bi))
                for c in FUNDFLOW_BAR_COLUMNS[2:]:
                    rows[c].append(0.0)
                i = len(rows["asset_id"]) - 1
                rows["large_amt_timeline"][i] = round(tl, 2)
                rows["active_buy_large_volume"][i] = 300.0
                rows["active_sell_large_volume"][i] = 100.0 if not (s == "C" and bi == 3) else 0.0
                rows["active_buy_large_amount"][i] = 100.0 * (bi + 1)
                rows["active_buy_main_amount"][i] = 50.0 * (bi + 1)
    return pl.DataFrame(rows)


@pytest.fixture()
def lake(tmp_path):
    """手工合成湖 + 已跑一次刷新的 catalog（默认窗口 D1~D2，m4_window=3）。"""
    from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

    cat = Catalog(db_path=tmp_path / "l2_ind.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    writer = LakeWriter(cat, lake_root=tmp_path / "lake")
    writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
    writer.merge_write_month_partition(_fundflow_frame(), "1m", 2024, 3, dataset="fundflow")
    report = run_l2_indicator_refresh(
        cat,
        start=_D1,
        end=_D2,
        lake_root=str(tmp_path / "lake"),
        lookback_days=7,
        m4_window=3,
        available_at=_AVAIL_T1,
    )
    yield cat, tmp_path / "lake", report
    cat.close()


def _gold(cat: Catalog, key: str, asset: str | None = None) -> pl.DataFrame:
    q = "SELECT ts, value FROM gold_l2_indicators WHERE indicator_key = ?"
    params: list[Any] = [key]
    if asset is not None:
        q += " AND asset_id = ?"
        params.append(asset)
    return cat.query(q + " ORDER BY ts", params)


def _vals(cat: Catalog, key: str, asset: str | None = None) -> list[float]:
    return [round(float(v), 6) for v in _gold(cat, key, asset)["value"].to_list()]


# ── 1. 情绪族黄金值（市场级 __MARKET__）────────────────────────────────────


class TestSentimentGolden:
    def test_ad_ratio_golden(self, lake):
        """D1（昨收 A10/B20/C30）：bar1 1涨1跌=1.0；bar2 +C涨=2/1；bar3 B转涨
        2涨0跌 → 分母地板 1 → 2.0；bar4 3涨1跌=3.0。D2（昨收 10.6/21.3/30.5）：
        A 跌 B 跌 C 平 → 0/2=0.0。"""
        cat, _, report = lake
        assert report["indicators"]["ad_ratio"]["written"] == 8
        assert _vals(cat, "ad_ratio", "__MARKET__") == [1.0, 2.0, 2.0, 3.0, 0.0, 0.0, 0.0, 0.0]

    def test_limit_bust_rate_golden(self, lake):
        """D1 bar1 无触板（skip）；bar2 A 触板即开（close 10.5<11）→ 1/1=1.0；
        bar3 A 开板 + B 触板封住（close 21.2≥21）→ 1/2=0.5；bar4 同 0.5。
        D2 全日无触板（4 分钟 skip）→ 共 5 structural skips。"""
        cat, _, report = lake
        r = report["indicators"]["limit_bust_rate"]
        assert (r["written"], r["skipped_structural"], r["expected"]) == (3, 5, 8)
        assert _vals(cat, "limit_bust_rate", "__MARKET__") == [1.0, 0.5, 0.5]
        assert _gold(cat, "limit_bust_rate").filter(pl.col("ts") == _ts(_D1, 0)).is_empty()

    def test_amt_hhi_golden(self, lake):
        """每分钟金额 (300,100,500)×k 等比 → HHI 恒 =
        (300²+100²+500²)/900² = 350000/810000。"""
        cat, _, _ = lake
        expected = 350000.0 / 810000.0
        assert _vals(cat, "amt_hhi", "__MARKET__") == [round(expected, 6)] * 8

    def test_vol_percentile_golden_tie(self, lake):
        """三日分钟总额完全同构 → 累计值与全部前史 tie → 平均秩
        (0 + 0.5·n)/n = 0.5。"""
        cat, _, _ = lake
        assert _vals(cat, "vol_percentile", "__MARKET__") == [0.5] * 8

    def test_vol_percentile_average_rank_semantics(self):
        """平均秩语义的独立手算用例（区分 < 与 =）。

        1 股 × 3 日 × 2 bar：日内累计 D0=[100,300] D1=[50,100] D2=[100,200]。
        D1 bar1: 50 vs {100} → 0.0；bar2: 100 vs {300} → 0.0。
        D2 bar1: 100 vs {100,50} → (1+0.5)/2=0.75；bar2: 200 vs {300,100} → 0.5。
        D0 两 bar 无前史 → skip。
        """
        from cquant.datahub.pipelines.l2_indicators import _compute_vol_percentile

        rows = {"asset_id": [], "ts": [], "amount": []}
        amounts = {
            _D0: [100.0, 200.0],
            _D1: [50.0, 50.0],
            _D2: [100.0, 100.0],
        }
        for d in (_D0, _D1, _D2):
            for bi in range(2):
                rows["asset_id"].append("SSE:600000")
                rows["ts"].append(_ts(d, bi))
                rows["amount"].append(amounts[d][bi])
        out, skipped = _compute_vol_percentile(pl.DataFrame(rows), window=5)
        got = [
            round(float(v), 6)
            for v in out.filter(pl.col("asset_id") == "__MARKET__")["value"].to_list()
        ]
        assert got == [0.0, 0.0, 0.75, 0.5]
        assert skipped.height == 2


# ── 1b. V1 向量化位级等价（vs 旧 join 参照实现）──────────────────────────────


def _vol_percentile_join_reference(
    px: pl.DataFrame, window: int
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """旧 (v1) (日, 时刻) 自 join 实现——逐字保留作位级等价参照锚。

    V1 向量化（宽矩阵 shift 比较）的等价性论证依赖与本实现共用：
    相同的 ``<`` / ``==`` Polars 内核（NaN==NaN → true）、相同的长表构造、
    相同的 day_rank（unique sorted trade_date）。生产不得调用本函数
    （O(分钟数×历史日数) 二次膨胀，仅测试用）。
    """
    from cquant.datahub.pipelines.l2_indicators import _market_out

    mkt = (
        px.group_by("ts")
        .agg(pl.col("amount").sum().alias("_amt"))
        .sort("ts")
        .with_columns(
            pl.col("_amt").cum_sum().over(pl.col("ts").dt.date()).alias("_cum"),
            pl.col("ts").dt.date().alias("trade_date"),
            pl.col("ts").dt.time().alias("tod"),
        )
    )
    long = mkt.select(["trade_date", "tod", "ts", "_cum"])
    day_rank = long.select("trade_date").unique().sort("trade_date").with_row_index("_idx")
    hist = (
        long.join(long.rename({"trade_date": "trade_date_h", "_cum": "_cum_h"}), on="tod")
        .filter(pl.col("trade_date_h") < pl.col("trade_date"))
        .join(day_rank, on="trade_date")
        .join(
            day_rank.rename({"trade_date": "trade_date_h", "_idx": "_idx_h"}),
            on="trade_date_h",
        )
        .filter((pl.col("_idx") - pl.col("_idx_h")) <= window)
    )
    ranked = (
        hist.group_by(["trade_date", "tod"])
        .agg(
            (
                (pl.col("_cum_h") < pl.col("_cum")).sum().cast(pl.Float64)
                + 0.5 * (pl.col("_cum_h") == pl.col("_cum")).sum().cast(pl.Float64)
            ).alias("_num"),
            pl.len().alias("_n"),
        )
        .with_columns((pl.col("_num") / pl.col("_n")).alias("value"))
    )
    out = ranked.join(
        long.select(["trade_date", "tod", "ts"]), on=["trade_date", "tod"], how="inner"
    ).select(["ts", "value"])
    skipped = long.join(
        ranked.select(["trade_date", "tod"]), on=["trade_date", "tod"], how="anti"
    ).select("ts")
    return _market_out("vol_percentile", out), skipped


def _random_px(seed: int, n_days: int, n_tods: int, drop_frac: float = 0.15) -> pl.DataFrame:
    """随机合成 px：离散金额（高频精确 tie）+ 连续金额 + NaN + 缺 (日, 时刻) 格。

    NaN 走 amount → 组内 sum → 日内 cum_sum 的传播链（NaN 之后全天累计
    变 NaN），是位级等价最凶险的路径（Polars NaN==NaN → true 的 eq 计数）。
    """
    import random

    rng = random.Random(seed)
    base = date(2024, 1, 1)
    rows: dict[str, list[Any]] = {"asset_id": [], "ts": [], "amount": []}
    discrete = [100.0, 200.0, 300.0, 500.0]  # 离散档 → 跨日 tie 常态化
    for di in range(n_days):
        d = base + timedelta(days=di)
        for ti in range(n_tods):
            if rng.random() < drop_frac:
                continue  # 缺格：该 (日, 时刻) 不在湖内 → 不进 n、不产出
            r = rng.random()
            if r < 0.05:
                amt = float("nan")
            elif r < 0.55:
                amt = rng.choice(discrete)
            else:
                amt = rng.uniform(50.0, 1000.0)
            rows["asset_id"].append("SSE:600000")
            rows["ts"].append(datetime(d.year, d.month, d.day, 9, 31 + ti // 60, ti % 60))
            rows["amount"].append(amt)
    return pl.DataFrame(rows)


class TestVolPercentileVectorizedEquivalence:
    """V1 任务卡位级闸门：向量化前后 ``.equals()`` 逐位对齐（NaN 视等）。"""

    @staticmethod
    def _assert_equal(px: pl.DataFrame, window: int) -> None:
        from cquant.datahub.pipelines.l2_indicators import _compute_vol_percentile

        out_new, skip_new = _compute_vol_percentile(px, window)
        out_ref, skip_ref = _vol_percentile_join_reference(px, window)
        assert out_new.sort("ts").equals(out_ref.sort("ts")), (
            f"vol_percentile 输出位级不等价（window={window}, rows={px.height}）"
        )
        assert skip_new.sort("ts").equals(skip_ref.sort("ts")), (
            f"vol_percentile skip 位级不等价（window={window}, rows={px.height}）"
        )

    def test_bitwise_random_frames(self):
        """20 随机帧 × 多窗口：tie/NaN/缺格全覆盖，输出与 skip 双向位级对齐。"""
        for seed in range(20):
            n_days = 2 + seed % 9  # 2..10 日：覆盖 n < window 与 n > window
            n_tods = 1 + seed % 5
            px = _random_px(seed, n_days, n_tods)
            for window in (1, 3, 5, 8):
                self._assert_equal(px, window)

    def test_bitwise_large_frame(self):
        """大帧对照（120 日 × 240 bar，生产形状的 1/2 时间轴）：参照实现
        join 中间物 ~1.7M 行仍可在测试内跑完——位级闸门在规模化下成立。"""
        px = _random_px(seed=99, n_days=120, n_tods=240, drop_frac=0.02)
        self._assert_equal(px, 5)

    def test_bitwise_all_ties_and_nan_tail(self):
        """两处极端：全 tie（离散同构日 → 0.5 档位）与 NaN 尾部传播。"""
        rows: dict[str, list[Any]] = {"asset_id": [], "ts": [], "amount": []}
        for di in range(6):
            d = date(2024, 2, di + 1)
            for ti in range(4):
                rows["asset_id"].append("SSE:600000")
                rows["ts"].append(datetime(d.year, d.month, d.day, 9, 31 + ti))
                rows["amount"].append(float("nan") if (di == 3 and ti >= 1) else 100.0 * (ti + 1))
        px = pl.DataFrame(rows)
        for window in (1, 2, 5):
            self._assert_equal(px, window)

    def test_window_zero_all_skipped(self):
        """window=0：无前史 → 全部 skip（两实现一致的退化端点）。"""
        from cquant.datahub.pipelines.l2_indicators import _compute_vol_percentile

        px = _random_px(seed=7, n_days=3, n_tods=3)
        out_new, skip_new = _compute_vol_percentile(px, 0)
        out_ref, skip_ref = _vol_percentile_join_reference(px, 0)
        assert out_new.height == 0 and out_ref.height == 0
        assert skip_new.sort("ts").equals(skip_ref.sort("ts"))


# ── 2. 天眼族 + D1 黄金值（个股级，ifind_vendor）────────────────────────────


class TestFundflowGolden:
    def test_m1_passthrough_golden(self, lake):
        """M1 = vendor large_amt_timeline 1:1 透传（A: 100k → 1000k）。"""
        cat, _, _ = lake
        assert _vals(cat, "main_net_inflow_1m", "SSE:600000") == [
            100.0,
            300.0,
            600.0,
            1000.0,
            100.0,
            300.0,
            600.0,
            1000.0,
        ]

    def test_m2_net_ratio_golden(self, lake):
        """bar 净流入/成交额：净额 = 100k(ai+1)、额 = amount_s×k →
        A=1/3、B=2.0、C=0.6（逐 bar 恒定，线性设计）。"""
        cat, _, _ = lake
        assert _vals(cat, "main_net_ratio_1m", "SSE:600000") == [0.333333] * 8
        assert _vals(cat, "main_net_ratio_1m", "SSE:600036") == [2.0] * 8
        assert _vals(cat, "main_net_ratio_1m", "SZSE:000002") == [0.6] * 8

    def test_m3_zscore_golden(self, lake):
        """截面强度 [1/3, 2.0, 0.6] 的样本 z（statistics 独立复算）。"""
        cat, _, _ = lake
        x = [1 / 3, 2.0, 0.6]
        m, s = statistics.mean(x), statistics.stdev(x)
        expected_by_asset = {a: round((v - m) / s, 6) for a, v in zip(_ASSETS, x)}
        for a, exp in expected_by_asset.items():
            assert _vals(cat, "flow_zscore_1m", a) == [exp] * 8

    def test_m4_divergence_pure_function(self):
        """背离标志黄金用例：timeline 升 + close 线性 → corr=−1；
        |tl| > 1×σ(总体) → 1；close 同向升 → corr=+1 → 0。"""
        from cquant.datahub.pipelines.l2_indicators import _compute_m4_divergence

        def _frame(closes: list[float]) -> pl.DataFrame:
            return pl.DataFrame(
                {
                    "asset_id": ["SSE:600000"] * 4,
                    "ts": [_ts(_D1, i) for i in range(4)],
                    "trade_date": [_D1] * 4,
                    "large_amt_timeline": [0.0, 100.0, 200.0, 300.0],
                    "close": closes,
                }
            )

        down, sk1 = _compute_m4_divergence(_frame([40.0, 30.0, 20.0, 10.0]), 3, 1.0)
        assert down["value"].to_list() == [1.0, 1.0]
        assert sk1.height == 2  # bar_idx 1-2 warmup

        up, sk2 = _compute_m4_divergence(_frame([10.0, 20.0, 30.0, 40.0]), 3, 1.0)
        assert up["value"].to_list() == [0.0, 0.0]

    def test_m4_window_warmup_reconciled(self, lake):
        """m4_window=3：每股每日 bar3-4 产出 → 3 股 × 2 日 × 2 = 12 行；
        12 行 warmup 全部显式计入 structural skips。"""
        cat, _, report = lake
        r = report["indicators"]["main_price_divergence_1m"]
        assert (r["expected"], r["written"], r["skipped_structural"]) == (24, 12, 12)
        assert set(_gold(cat, "main_price_divergence_1m")["value"].to_list()) <= {0.0, 1.0}

    def test_m5_ratio_and_zero_denominator_skip(self, lake):
        """买 300/卖 100 → 3.0；C 两日的 bar4 卖量=0 → 2 行显式 skip。"""
        cat, _, report = lake
        r = report["indicators"]["active_buy_sell_ratio_1m"]
        assert (r["expected"], r["written"], r["skipped_structural"]) == (24, 22, 2)
        assert set(_vals(cat, "active_buy_sell_ratio_1m", "SSE:600000")) == {3.0}
        assert (
            _gold(cat, "active_buy_sell_ratio_1m")
            .filter((pl.col("ts") == _ts(_D1, 3)) & (pl.col("value") != 3.0))
            .is_empty()
        )

    def test_d1_buy_share_golden(self, lake):
        """(主动买特大额+主动买大额)/额 = 150k/amount_s：A=0.5 B=1.5 C=0.3。"""
        cat, _, _ = lake
        assert _vals(cat, "main_buy_amt_share_1m", "SSE:600000") == [0.5] * 8
        assert _vals(cat, "main_buy_amt_share_1m", "SSE:600036") == [1.5] * 8
        assert _vals(cat, "main_buy_amt_share_1m", "SZSE:000002") == [0.3] * 8


# ── 3. D3 复合温度计黄金值 ──────────────────────────────────────────────────


def _expanding_z(xs: list[float]) -> list[float]:
    """测试侧独立复算：截至当前的样本 z（n<2 或零方差置 0）。"""
    out = [0.0]
    for i in range(1, len(xs)):
        prefix = xs[: i + 1]
        s = statistics.stdev(prefix)
        out.append(0.0 if s == 0 else (xs[i] - statistics.mean(prefix)) / s)
    return out


class TestD3CompositeGolden:
    def test_d3_golden(self, lake):
        """三分量（D1 与 D2 同构）：a=ad_ratio [1,2,2,3]/[0,0,0,0]、
        b=vol_pct 恒 0.5（z 全 0）、c=市场 bar 净流入 [600,1200,1800,2400]。
        composite = mean(z_a, z_b, z_c)。"""
        cat, _, _ = lake
        for day, a in ((_D1, [1.0, 2.0, 2.0, 3.0]), (_D2, [0.0] * 4)):
            c = [600.0, 1200.0, 1800.0, 2400.0]
            expected = [
                round((za + zb + zc) / 3.0, 6)
                for za, zb, zc in zip(_expanding_z(a), _expanding_z([0.5] * 4), _expanding_z(c))
            ]
            got = [
                round(float(v), 6)
                for v in _gold(cat, "sentiment_flow_composite_1m", "__MARKET__")
                .filter(pl.col("ts").dt.date() == day)["value"]
                .to_list()
            ]
            assert got == expected, f"{day}: {got} != {expected}"


# ── 4. PIT：available_at 闸门 ────────────────────────────────────────────────


class TestPIT:
    def test_available_at_is_batch_time_not_data_ts(self, lake):
        """整批 available_at = 刷新时刻（2026-12-12），不是数据 ts（2024-03）。"""
        cat, _, _ = lake
        distinct = cat.query("SELECT DISTINCT available_at FROM gold_l2_indicators")
        assert distinct.height == 1
        assert distinct["available_at"][0] == _AVAIL_T1

    def test_future_available_row_truncated(self, lake):
        """造一行 available_at 在未来的行（ts 取 09:35 避开既有 PK）：
        as_of=T1 的消费面必须排除它，as_of 提到未来后才可见。"""
        from cquant.datahub.pipelines.l2_indicators import load_l2_indicator_series

        cat, _, _ = lake
        before = load_l2_indicator_series(cat, "ad_ratio", as_of=_AVAIL_T1, asset_id="__MARKET__")
        t_future = _AVAIL_T1 + timedelta(hours=1)
        future_ts = _ts(_D2, 3) + timedelta(minutes=1)
        cat.execute(
            "INSERT INTO gold_l2_indicators VALUES (?, ?, ?, ?, ?)",
            ["ad_ratio", "__MARKET__", future_ts, 999.0, t_future],
        )
        after = load_l2_indicator_series(cat, "ad_ratio", as_of=_AVAIL_T1, asset_id="__MARKET__")
        assert after.height == before.height, "未来 available_at 行泄漏进消费面"
        visible = load_l2_indicator_series(cat, "ad_ratio", as_of=t_future, asset_id="__MARKET__")
        assert visible.height == before.height + 1

    def test_backfill_available_at_overwritten(self, lake):
        """同窗重刷（回补语义）：available_at 更新为新刷新时刻（后写胜出），
        历史行的可见时刻跟着回补时刻走——侦察 §7.4 纪律。"""
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat, lake_root, _ = lake
        run_l2_indicator_refresh(
            cat,
            start=_D1,
            end=_D2,
            lake_root=str(lake_root),
            lookback_days=7,
            m4_window=3,
            available_at=_AVAIL_T2,
        )
        distinct = cat.query("SELECT DISTINCT available_at FROM gold_l2_indicators")
        assert distinct.height == 1
        assert distinct["available_at"][0] == _AVAIL_T2

    def test_idempotent_rerun_no_duplicate_rows(self, lake):
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat, lake_root, r1 = lake
        r2 = run_l2_indicator_refresh(
            cat,
            start=_D1,
            end=_D2,
            lake_root=str(lake_root),
            lookback_days=7,
            m4_window=3,
            available_at=_AVAIL_T1,
        )
        assert r2["rows_written"] == r1["rows_written"]
        n = cat.query("SELECT COUNT(*) AS n FROM gold_l2_indicators").item(0, "n")
        assert n == r1["rows_written"], "重跑产生重复行（UPSERT 幂等被破坏）"


# ── 5. 行数对账 + G5 ─────────────────────────────────────────────────────────


class TestReconciliation:
    def test_all_identities_balance(self, lake):
        _, _, report = lake
        assert report["status"] == "completed"
        for key, r in report["indicators"].items():
            assert r["expected"] == r["written"] + r["skipped_structural"] + r["skipped_null"], (
                f"{key} 对账失衡: {r}"
            )

    def test_warmup_day_as_window_start_reports_skips(self, tmp_path):
        """start=湖首日（无 warmup）：S1/S4 的 D0 分钟必须显式进 structural
        skip（不是消失）；D3 只在三分量齐备的 8 分钟产出。"""
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "warm.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        writer = LakeWriter(cat, lake_root=tmp_path / "lake")
        writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
        writer.merge_write_month_partition(_fundflow_frame(), "1m", 2024, 3, dataset="fundflow")
        report = run_l2_indicator_refresh(
            cat,
            start=_D0,
            end=_D2,
            lake_root=str(tmp_path / "lake"),
            lookback_days=7,
            m4_window=3,
            available_at=_AVAIL_T1,
        )
        assert report["indicators"]["ad_ratio"]["skipped_structural"] == 4
        assert report["indicators"]["vol_percentile"]["skipped_structural"] == 4
        assert report["indicators"]["limit_bust_rate"]["skipped_structural"] == 9
        assert report["indicators"]["sentiment_flow_composite_1m"]["written"] == 8
        cat.close()

    def test_silent_row_loss_raises(self, lake, monkeypatch):
        """G5 执法：模拟计算层静默丢一行 → 恒等式失衡 → 显式报错。"""
        import cquant.datahub.pipelines.l2_indicators as mod
        from cquant.datahub.pipelines.l2_indicators import (
            L2IndicatorReconciliationError,
            run_l2_indicator_refresh,
        )

        cat, lake_root, _ = lake
        orig = mod._compute_amt_hhi

        def _drop_one(px):
            out, skipped = orig(px)
            return out.head(out.height - 1), skipped

        monkeypatch.setattr(mod, "_compute_amt_hhi", _drop_one)
        with pytest.raises(L2IndicatorReconciliationError, match="amt_hhi"):
            run_l2_indicator_refresh(
                cat,
                start=_D1,
                end=_D2,
                lake_root=str(lake_root),
                lookback_days=7,
                m4_window=3,
                available_at=_AVAIL_T1,
            )

    def test_orphan_fundflow_rows_counted(self, tmp_path):
        """fundflow 有、prices 无的 (asset, ts)：joined 族覆盖面按内连接计，
        孤儿行显式计数进 warnings（不是静默过滤）。"""
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "orphan.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        writer = LakeWriter(cat, lake_root=tmp_path / "lake")
        writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
        ff = _fundflow_frame()
        # 只加 688111 一行孤儿（全新分区不做帧内去重——写入帧自身不能带重复键）
        extra = ff.filter(
            (pl.col("ts") == _ts(_D1, 0)) & (pl.col("asset_id") == "SSE:600036")
        ).with_columns(pl.col("asset_id").str.replace("SSE:600036", "SSE:688111"))
        writer.merge_write_month_partition(
            pl.concat([ff, extra]), "1m", 2024, 3, dataset="fundflow"
        )
        report = run_l2_indicator_refresh(
            cat,
            start=_D1,
            end=_D2,
            lake_root=str(tmp_path / "lake"),
            lookback_days=7,
            m4_window=3,
            available_at=_AVAIL_T1,
        )
        assert report["status"] == "partial"
        assert any("孤儿行" in w for w in report["warnings"])
        # M1/M5（纯 fundflow 族）覆盖新资产；joined 族按内连接恒等式平衡
        assert report["indicators"]["main_net_inflow_1m"]["expected"] == 25
        assert report["indicators"]["main_net_ratio_1m"]["expected"] == 24
        cat.close()


# ── 6. __MARKET__ 边界（S2-T1 同款断言）─────────────────────────────────────


class TestMarketSentinelBoundary:
    def test_market_indicators_use_sentinel(self, lake):
        cat, _, _ = lake
        for key in (
            "ad_ratio",
            "limit_bust_rate",
            "amt_hhi",
            "vol_percentile",
            "sentiment_flow_composite_1m",
        ):
            assets = set(
                cat.query(
                    "SELECT DISTINCT asset_id FROM gold_l2_indicators WHERE indicator_key = ?",
                    [key],
                )["asset_id"].to_list()
            )
            assert assets == {"__MARKET__"}, f"{key} 必须是市场级（__MARKET__）"

    def test_stock_indicators_never_market(self, lake):
        cat, _, _ = lake
        n = cat.query(
            "SELECT COUNT(*) AS n FROM gold_l2_indicators "
            "WHERE asset_id = '__MARKET__' AND indicator_key IN "
            "('main_net_inflow_1m','main_net_ratio_1m','flow_zscore_1m',"
            "'main_price_divergence_1m','active_buy_sell_ratio_1m','main_buy_amt_share_1m')"
        ).item(0, "n")
        assert n == 0

    def test_market_daily_key_not_in_factor_plane(self, lake):
        """l2_ad_ratio_1d 是 __MARKET__ 行：identity factor 桥必须排除它
        （D1-A：市场级走 regime，不进个股特征面）。"""
        from cquant.factorlab.external_factor_loader import (
            load_external_indicator_factors,
        )

        cat, _, _ = lake
        names = {f.name for f in load_external_indicator_factors(cat)}
        assert {"l2_main_net_inflow_1d", "l2_main_buy_share_1d"} <= names
        assert "l2_ad_ratio_1d" not in names
        market_rows = cat.query(
            "SELECT COUNT(*) AS n FROM silver_external_indicators "
            "WHERE indicator_key = 'l2_ad_ratio_1d' AND asset_id = '__MARKET__'"
        ).item(0, "n")
        assert market_rows == 2  # 数据在（regime 消费面），只是不进因子面


# ── 7. D4 日聚合黄金值 + 元数据 ──────────────────────────────────────────────


class TestDailyBridge:
    def test_daily_golden_values(self, lake):
        cat, _, _ = lake
        inflow = cat.query(
            "SELECT asset_id, trade_date, value FROM silver_external_indicators "
            "WHERE indicator_key = 'l2_main_net_inflow_1d' ORDER BY asset_id, trade_date"
        )
        assert inflow.height == 6
        by_asset = {
            a: [v for v in inflow.filter(pl.col("asset_id") == a)["value"].to_list()]
            for a in _ASSETS
        }
        assert by_asset["SSE:600000"] == [1000.0, 1000.0]
        assert by_asset["SSE:600036"] == [2000.0, 2000.0]
        assert by_asset["SZSE:000002"] == [3000.0, 3000.0]

    def test_available_date_rule_b(self, lake):
        """规则 B：available_date = 次交易日（03-05→03-06、03-06→03-07）。"""
        cat, _, _ = lake
        rows = cat.query(
            "SELECT DISTINCT trade_date, available_date FROM silver_external_indicators "
            "WHERE source = 'l2_derived' ORDER BY trade_date"
        )
        assert rows.to_dicts() == [
            {"trade_date": _D1, "available_date": date(2024, 3, 6)},
            {"trade_date": _D2, "available_date": date(2024, 3, 7)},
        ]

    def test_catalog_registered_with_l2_source(self, lake):
        cat, _, _ = lake
        rows = cat.query(
            "SELECT indicator_key, source_type, available_date_rule, frequency "
            "FROM silver_external_indicator_catalog WHERE indicator_key LIKE 'l2_%' "
            "ORDER BY indicator_key"
        ).to_dicts()
        assert [r["indicator_key"] for r in rows] == [
            "l2_ad_ratio_1d",
            "l2_main_buy_share_1d",
            "l2_main_net_inflow_1d",
        ]
        assert all(r["source_type"] == "l2_derived" for r in rows)
        assert all(r["available_date_rule"] == "B" for r in rows)

    def test_vendor_source_metadata(self, lake):
        """vendor 口径纪律：M 族 + D1 标 ifind_vendor；S 族 derived。"""
        cat, _, _ = lake
        rows = cat.query("SELECT indicator_key, source FROM gold_l2_indicator_catalog").to_dicts()
        src = {r["indicator_key"]: r["source"] for r in rows}
        for key in (
            "main_net_inflow_1m",
            "main_net_ratio_1m",
            "flow_zscore_1m",
            "main_price_divergence_1m",
            "active_buy_sell_ratio_1m",
            "main_buy_amt_share_1m",
        ):
            assert src[key] == "ifind_vendor", f"{key} 未标 vendor 口径"
        for key in ("ad_ratio", "limit_bust_rate", "amt_hhi", "vol_percentile"):
            assert src[key] == "derived"
        assert src["sentiment_flow_composite_1m"] == "derived+ifind_vendor"


# ── 8. 参数与前置态 ──────────────────────────────────────────────────────────


class TestGuards:
    def test_empty_lake_skips_explicitly(self, tmp_path):
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "empty.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        report = run_l2_indicator_refresh(cat, start=_D1, end=_D2, lake_root=str(tmp_path / "lake"))
        assert report["status"] == "skipped_lake_empty"
        assert report["rows_written"] == 0
        cat.close()

    def test_prices_only_computes_s_family_loudly(self, tmp_path):
        """只有 prices 湖：S 族算、M 族显式 skip（partial + warning，非静默）。"""
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "pxonly.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        writer = LakeWriter(cat, lake_root=tmp_path / "lake")
        writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
        report = run_l2_indicator_refresh(cat, start=_D1, end=_D2, lake_root=str(tmp_path / "lake"))
        assert report["status"] == "partial"
        assert report["families"]["S"] == "computed"
        assert report["families"]["M"] == "skipped_no_fundflow"
        assert "ad_ratio" in report["indicators"]
        assert "main_net_inflow_1m" not in report["indicators"]
        cat.close()

    def test_bad_freq_rejected(self, tmp_path):
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "f.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        with pytest.raises(ValueError, match="仅支持 freq='1m'"):
            run_l2_indicator_refresh(cat, start=_D1, end=_D2, freq="5m")
        cat.close()

    def test_bad_window_rejected(self, tmp_path):
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "w.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        with pytest.raises(ValueError, match="窗口非法"):
            run_l2_indicator_refresh(cat, start=_D2, end=_D1)
        cat.close()

    def test_non_canonical_asset_id_rejected(self, tmp_path):
        """湖里出现无交易所前缀的 asset_id → 拒绝（写入会静默错过因子面
        资产对齐，G5 前置拦截）。"""
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

        cat = Catalog(db_path=tmp_path / "bad.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        writer = LakeWriter(cat, lake_root=tmp_path / "lake")
        ff = _fundflow_frame().with_columns(pl.col("asset_id").str.replace("SSE:600036", "600036"))
        writer.merge_write_month_partition(ff, "1m", 2024, 3, dataset="fundflow")
        with pytest.raises(ValueError, match="非规范 asset_id"):
            run_l2_indicator_refresh(cat, start=_D1, end=_D2, lake_root=str(tmp_path / "lake"))
        cat.close()

    def test_ensure_tables_on_legacy_catalog(self, tmp_path):
        """存量库（DDL 之前初始化）：写路径防御性补建（S2-T3 tags 教训）。"""
        from cquant.datahub.pipelines.l2_indicators import ensure_l2_tables

        cat = Catalog(db_path=tmp_path / "legacy.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        cat.execute("DROP TABLE gold_l2_indicators")
        cat.execute("DROP TABLE gold_l2_indicator_catalog")
        ensure_l2_tables(cat)
        ensure_l2_tables(cat)  # 幂等
        n = cat.query("SELECT COUNT(*) AS n FROM gold_l2_indicator_catalog").item(0, "n")
        assert n == 0
        cat.close()


# ── 9. S2 桥 e2e：mock 合成湖 → 物化 → /factors/available → StaticTopN ──────


class TestS2BridgeEndToEnd:
    """L2-T1 mock 摄取（run_minute_ingest + run_fundflow_ingest）合成湖 →
    指标刷新 → D4 日聚合 → identity factor 自动注册 → 回测消费全链。"""

    @pytest.fixture()
    def bridge_cat(self, tmp_path):
        from cquant.datahub.pipelines.fundflow_ingest import run_fundflow_ingest
        from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh
        from cquant.datahub.pipelines.minute_ingest import run_minute_ingest

        cat = Catalog(db_path=tmp_path / "bridge.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        kw = dict(
            start=date(2024, 3, 4),
            end=date(2024, 3, 8),
            freq="1m",
            symbols=list(_ASSETS),
            mock=True,
            lake_root=str(tmp_path / "lake"),
        )
        run_minute_ingest(cat, **kw)
        run_fundflow_ingest(cat, **kw)
        run_l2_indicator_refresh(
            cat,
            start=date(2024, 3, 4),
            end=date(2024, 3, 8),
            lake_root=str(tmp_path / "lake"),
            lookback_days=7,
        )
        # 因子物化器读 silver_prices_1d（日线面板）——独立于分钟湖种子
        values = ",\n".join(
            f"('{a}', '{d.isoformat()}')"
            for a in _ASSETS
            for d in [
                date(2024, 3, 4),
                date(2024, 3, 5),
                date(2024, 3, 6),
                date(2024, 3, 7),
                date(2024, 3, 8),
            ]
        )
        cat._get_conn().execute(f"""
            INSERT INTO silver_prices_1d
                (asset_id, trade_date, open, high, low, close, volume, amount,
                 adj_factor, adj_close, is_suspended, source)
            SELECT asset_id, trade_date::DATE, 10.0, 11.0, 9.0, 10.5, 1000000, 10500000,
                   1.0, 10.5, FALSE, 'test'
            FROM (VALUES {values}) t(asset_id, trade_date)
        """)
        yield cat
        from cquant.api_server.routes import factors as factors_routes

        factors_routes._invalidate_factors_cache()
        factors_routes._custom_factor_table_ensured = False
        cat.close()

    def _materialize(self, cat: Catalog) -> str:
        from cquant.factorlab.factor import FactorRegistry
        from cquant.factorlab.materialize import (
            FactorMaterializationSpec,
            FactorMaterializer,
        )

        mat = FactorMaterializer(cat, FactorRegistry())
        return mat.run(
            FactorMaterializationSpec(
                dataset_version="l2t2_e2e",
                factor_names=["l2_main_net_inflow_1d"],
                start_date=date(2024, 3, 4),
                end_date=date(2024, 3, 8),
            )
        )

    def test_gold_factor_values_match_lake(self, bridge_cat):
        """物化值 == 湖内日终 timeline；03-08 的行 available_date=03-11 >
        end_date=03-08 → PIT 排除（3 股 × 4 日 = 12 行）。"""
        cat = bridge_cat
        fsv = self._materialize(cat)
        got = cat.query(
            "SELECT asset_id, trade_date, value FROM gold_factor_values "
            "WHERE feature_set_version = ? AND factor_name = 'l2_main_net_inflow_1d'",
            [fsv],
        )
        assert got.height == 12
        expected = cat.query(
            """
            SELECT asset_id, trade_date, arg_max(large_amt_timeline, ts) AS value
            FROM (
                SELECT asset_id, CAST(ts AS DATE) AS trade_date, large_amt_timeline, ts
                FROM silver_fundflow_1min
                WHERE CAST(ts AS DATE) <= DATE '2024-03-07'
            ) GROUP BY asset_id, trade_date
            """
        )
        exp = {(r["asset_id"], r["trade_date"]): float(r["value"]) for r in expected.to_dicts()}
        for r in got.to_dicts():
            assert r["value"] == pytest.approx(exp[(r["asset_id"], r["trade_date"])])
        # PIT：03-08 行绝不能进（available_date=03-11 > 03-08）
        assert got.filter(pl.col("trade_date") == date(2024, 3, 8)).is_empty()

    def test_factors_available_lists_l2_factor(self, bridge_cat):
        """验收项：/factors/available 出现 l2_main_net_inflow_1d，
        status='external'（S2-T2 徽标语义）+ materialized=True；
        l2_ad_ratio_1d（__MARKET__）不得出现。"""
        import asyncio

        from cquant.api_server.routes import factors as factors_routes

        cat = bridge_cat
        self._materialize(cat)
        result = asyncio.run(factors_routes.list_available_factors(catalog=cat))
        names = {f["name"] for f in result["factors"]}
        assert "l2_main_net_inflow_1d" in names
        assert "l2_ad_ratio_1d" not in names, "__MARKET__ 市场级 key 泄进因子名单"
        item = next(f for f in result["factors"] if f["name"] == "l2_main_net_inflow_1d")
        assert item["status"] == "external"
        assert item["is_external"] is True
        assert item["materialized"] is True
        assert item["source_type"] == "l2_derived"

    def test_static_top_n_nonzero_signals(self, bridge_cat):
        """验收项：StaticTopN sort_factor='l2_main_net_inflow_1d' → 非零信号，
        Top2 与湖内日终 timeline 排名一致（PIT 内 03-07 的排名）。"""
        from cquant.backtest_vector.run import StaticTopNStrategy
        from cquant.backtest_vector.strategy import StrategyContext

        cat = bridge_cat
        fsv = self._materialize(cat)
        wide = cat.query(
            "SELECT asset_id, trade_date, factor_name, value "
            "FROM gold_factor_values WHERE feature_set_version = ?",
            [fsv],
        ).pivot(index=["asset_id", "trade_date"], on="factor_name", values="value")
        assert "l2_main_net_inflow_1d" in wide.columns

        as_of = date(2024, 3, 7)
        day_vals = wide.filter(pl.col("trade_date") == as_of).sort(
            "l2_main_net_inflow_1d", descending=True
        )
        expected_top2 = set(day_vals.head(2)["asset_id"].to_list())

        strat = StaticTopNStrategy(
            strategy_id="l2t2_e2e", top_n=2, sort_factor="l2_main_net_inflow_1d"
        )
        signals = strat.generate_signals(
            StrategyContext(as_of_date=as_of, universe_id="cn_all", features=wide)
        )
        assert len(signals) == 2, "sort_factor=L2 因子 应产生非零信号"
        assert set(signals["asset_id"].to_list()) == expected_top2
        assert signals["direction"].to_list() == ["long", "long"]
        assert all(s > 0 for s in signals["strength"].to_list())


# ── 10. scheduler job ────────────────────────────────────────────────────────


class TestSchedulerJob:
    def test_job_id_registered(self):
        from cquant.scheduler.data_scheduler import _HOST_JOB_IDS

        assert "l2_indicator_refresh" in _HOST_JOB_IDS

    def test_empty_lake_records_skip(self, tmp_path):
        from cquant.scheduler.data_scheduler import DataScheduler

        cat = Catalog(db_path=tmp_path / "sched.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        sched = DataScheduler(cat)
        sched.run_task("l2-indicator-refresh")  # 不抛（湖空是合法前置态）
        runs = cat.query(
            "SELECT status FROM _scheduler_runs WHERE job_id = 'l2_indicator_refresh'"
        )["status"].to_list()
        assert "skipped_lake_empty" in runs
        cat.close()

    def test_with_lake_writes_gold(self, tmp_path):
        """job 窗口锚 today()——合成湖在 2024-03，spy 重定向窗口到湖范围
        验证 job→管道→gold 全链与 success 留痕。"""
        import unittest.mock as mock

        from cquant.datahub.pipelines import l2_indicators as l2_mod
        from cquant.scheduler.data_scheduler import DataScheduler

        cat = Catalog(db_path=tmp_path / "sched2.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        writer = LakeWriter(cat, lake_root=tmp_path / "lake")
        writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
        writer.merge_write_month_partition(_fundflow_frame(), "1m", 2024, 3, dataset="fundflow")

        called: dict[str, Any] = {}
        real = l2_mod.run_l2_indicator_refresh

        def _spy(catalog, start, end, **kw):
            report = real(
                catalog,
                start=_D1,
                end=_D2,
                lake_root=str(tmp_path / "lake"),
                lookback_days=7,
                m4_window=3,
            )
            called["report"] = report
            return report

        # job 内部 from ... import run_l2_indicator_refresh 在调用时解析模块属性，
        # patch 模块属性即生效
        with mock.patch.object(l2_mod, "run_l2_indicator_refresh", _spy):
            sched = DataScheduler(cat)
            sched.run_task("l2-indicator-refresh")
        assert called["report"]["status"] == "completed"
        assert called["report"]["rows_written"] > 0
        n = cat.query("SELECT COUNT(*) AS n FROM gold_l2_indicators").item(0, "n")
        assert n > 0
        runs = cat.query(
            "SELECT status FROM _scheduler_runs WHERE job_id = 'l2_indicator_refresh'"
        )["status"].to_list()
        assert "success" in runs
        cat.close()
