"""R1 Rust fill 内核 parity — Python oracle vs Rust kernel 逐位对照。

等价契约（任务卡 docs/plans/2026-12-05-r1-fill-kernel.md）：
``AShareFillSimulator.simulate`` 在 ``CQUANT_RUST_FILL=1`` 时路由到 Rust 内核
（rust/crates/cquant-event-engine/src/fill_kernel.rs）。Python 实现保留为规范
oracle。本文件逐场景断言两条路径输出**逐位一致**（含行序——S08 卖先买后 /
S27 dict 序），并锁定 feature-flag 契约本身：

- 默认 off（env 未设 → Python 路径）；
- flag on 但 wheel 缺席/过旧 → **fail loud**（RuntimeError，G5——不允许静默
  回退成环境依赖行为，S15 教训）；
- flag on + cancel_event → 回退 Python 路径（协作取消检查点在 Python 日循环；
  Rust 内核纯函数无回调）。

场景覆盖 R0 清单 §1.B 语义点：S08 卖先买后/行序、S09 触发带、S10 pre-sell
NAV、S11 现金缓冲、S12 T+1、S13 手数、S14 参与率 clip + sqrt 滑点、S16 涨跌停
（含一字板、300/688 板别、ST 无分支）、S17 价格带、S18 prev_close 缺口、S20
退市 NAV 归零、S21 volume=0 豁免、S22 raw_close、S23 费用 Decimal、S26 现金
记账、S31 权重行去重后值覆盖。

Run: conda run -n cQuanty python -m pytest \
     python/tests/unit/test_rust_fill_parity.py --no-cov -q
(wheel 缺席时除 flag 契约测试外整体 SKIP)
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest
from polars.testing import assert_frame_equal

_REPO_ROOT = Path(__file__).resolve().parents[3]  # .../quant
assert (_REPO_ROOT / "pyproject.toml").is_file(), f"repo root not found above {__file__}"
sys.path.insert(0, str(_REPO_ROOT / "python"))

from cquant.backtest_vector.fill_simulator import (  # noqa: E402
    AShareFillSimulator,
    rust_fill_requested,
)

_GEN_PATH = _REPO_ROOT / "python/tests/fixtures/perf_equiv/generate_fixtures.py"
_spec = importlib.util.spec_from_file_location("perf_equiv_gen_parity", _GEN_PATH)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)

# Rust wheel 探测：缺席时仅跳过双路径 parity 场景；flag 契约测试（默认 off /
# 缺席 fail-loud / cancel 回退）不依赖 wheel，必须无条件运行。
try:
    import cquant_py  # noqa: F401

    _HAS_WHEEL = hasattr(cquant_py, "fill_simulate")
except ImportError:
    _HAS_WHEEL = False

requires_wheel = pytest.mark.skipif(
    not _HAS_WHEEL,
    reason="Rust cquant_py wheel not built (cd rust && maturin develop --release)")


# ---------------------------------------------------------------------------
# 场景构造 helpers
# ---------------------------------------------------------------------------

def _days(n: int, start: date = date(2025, 9, 1)) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


_PRICE_SCHEMA = {
    "asset_id": pl.Utf8, "trade_date": pl.Date,
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
    "close": pl.Float64, "volume": pl.Float64,
    "adj_factor": pl.Float64, "is_suspended": pl.Boolean,
}


def _prices(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows, schema=_PRICE_SCHEMA)


def _flat(asset_id: str, days: list[date], close: float = 10.0,
          volume: float = 100_000_000.0, adj: float = 1.0) -> list[dict]:
    return [{
        "asset_id": asset_id, "trade_date": d,
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "adj_factor": adj, "is_suspended": False,
    } for d in days]


def _weights(rows: list[tuple[date, str, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        [{"trade_date": td, "asset_id": aid, "target_weight": w} for td, aid, w in rows],
        schema={"trade_date": pl.Date, "asset_id": pl.Utf8, "target_weight": pl.Float64},
    )


def _run_both(sim: AShareFillSimulator, weights: pl.DataFrame, prices: pl.DataFrame,
              cash: Decimal = Decimal("1_000_000")) -> tuple:
    """同一 sim 实例跑两条路径：先 Python（flag off），再 Rust（flag on）。"""
    import os

    saved = os.environ.pop("CQUANT_RUST_FILL", None)
    try:
        assert not rust_fill_requested(), "测试环境泄漏了 CQUANT_RUST_FILL"
        py = sim.simulate(target_weights=weights, prices=prices, initial_cash=cash)
        os.environ["CQUANT_RUST_FILL"] = "1"
        assert rust_fill_requested()
        ru = sim.simulate(target_weights=weights, prices=prices, initial_cash=cash)
    finally:
        if saved is None:
            os.environ.pop("CQUANT_RUST_FILL", None)
        else:
            os.environ["CQUANT_RUST_FILL"] = saved
    return py, ru


def _assert_parity(py: tuple, ru: tuple, label: str) -> None:
    f_py, s_py = py
    f_ru, s_ru = ru
    # 逐位 + 同行列序（不 sort——行序本身是 S08/S27 契约）
    assert_frame_equal(f_py, f_ru, check_exact=True)
    assert_frame_equal(s_py, s_ru, check_exact=True)
    assert f_py.columns == f_ru.columns and s_py.columns == s_ru.columns, label


# ---------------------------------------------------------------------------
# feature-flag 契约
# ---------------------------------------------------------------------------

def test_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CQUANT_RUST_FILL", raising=False)
    assert rust_fill_requested() is False


@pytest.mark.parametrize("truthy", ["1", "true", "YES", " on "])
def test_flag_truthy_values(monkeypatch: pytest.MonkeyPatch, truthy: str) -> None:
    monkeypatch.setenv("CQUANT_RUST_FILL", truthy)
    assert rust_fill_requested() is True


def test_flag_on_missing_wheel_fails_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    """wheel 缺席时 flag on 必须显式失败——静默回退 = 环境依赖行为（S15 教训）。"""
    monkeypatch.setenv("CQUANT_RUST_FILL", "1")
    monkeypatch.setitem(sys.modules, "cquant_py", None)  # import -> ImportError
    with pytest.raises(RuntimeError, match="maturin develop"):
        rust_fill_requested()


def test_flag_on_cancel_event_falls_back_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """cancel_event 传入时 Rust 路径让位 Python（协作取消检查点在 Python 日循环）。"""
    import threading

    monkeypatch.setenv("CQUANT_RUST_FILL", "1")
    d1, d2 = _days(2)
    prices = _prices(_flat("SSE:600100", [d1, d2]))
    weights = _weights([(d1, "SSE:600100", 0.5)])
    sim = AShareFillSimulator()
    with caplog.at_level("WARNING", logger="cquant.backtest_vector.fill_simulator"):
        fills, snaps = sim.simulate(
            target_weights=weights, prices=prices,
            initial_cash=Decimal("1_000_000"),
            cancel_event=threading.Event(),
        )
    assert fills.height == 1, "回退路径必须正常成交"
    assert any("ignored for cancellable run" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 语义场景 parity（S08-S31）
# ---------------------------------------------------------------------------

@requires_wheel
def test_basic_buy_then_sell_roundtrip() -> None:
    """基础建仓→清仓：S13 手数、S23 费用、S26 现金记账、S22 raw_close。"""
    d1, d2, d3 = _days(3)
    prices = _prices(_flat("SSE:600100", [d1, d2, d3], adj=2.0))
    weights = _weights([(d1, "SSE:600100", 0.5), (d2, "SSE:600100", 0.0)])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "roundtrip")
    f_py, s_py = py
    buy, sell = f_py.row(0, named=True), f_py.row(1, named=True)
    assert buy["side"] == "buy" and buy["qty"] == 50_000
    assert buy["raw_close"] == 5.0  # price / adj_factor = 10/2 (S22)
    assert sell["stamp_duty"] > 0.0 and buy["stamp_duty"] == 0.0  # S23 卖侧印花税
    assert s_py.row(1, named=True)["positions_count"] == 0


@requires_wheel
def test_t_plus_one_and_rebuy_order_effect() -> None:
    """S12 T+1 记录 + 全平后重建仓（positions dict 删除再插入 → NAV 求和序变化）。"""
    days = _days(5)
    prices = _prices(_flat("SSE:600100", days) + _flat("SSE:600200", days, close=20.0))
    weights = _weights([
        (days[0], "SSE:600100", 0.4), (days[0], "SSE:600200", 0.4),
        (days[1], "SSE:600100", 0.0),                       # 全平 A
        (days[2], "SSE:600100", 0.5), (days[2], "SSE:600200", 0.0),  # 重建 A、平 B
        (days[3], "SSE:600100", 0.0), (days[3], "SSE:600200", 0.6),  # 重建 B
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "rebuy-order")


@requires_wheel
def test_sell_frees_cash_for_buy_same_day_s08() -> None:
    """S08 卖先买后：同日卖出资金可供买入（现金约束下买得更多）。"""
    days = _days(3)
    prices = _prices(_flat("SSE:600100", days) + _flat("SSE:600200", days, close=50.0))
    weights = _weights([
        (days[0], "SSE:600100", 0.9),
        (days[1], "SSE:600100", 0.1), (days[1], "SSE:600200", 0.8),  # 卖 A 换 B
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "sell-frees-cash")
    f_py, _ = py
    day1 = f_py.filter(pl.col("trade_date") == days[1])
    assert set(day1["side"].to_list()) == {"sell", "buy"}, "同日应有卖有买"


@pytest.mark.parametrize("volume,expect_clipped", [
    (10_000.0, True),     # max_qty=1000
    (900.0, False),       # round_lot(90)=0 → 拒单
    (0.0, True),          # S21 豁免 → 足额
    (100_000_000.0, True),  # 对照：不受限
])
@requires_wheel
def test_participation_clip_and_sqrt_slippage_s14(volume: float,
                                                  expect_clipped: bool) -> None:
    """S14 clip + sqrt 滑点 / S21 volume=0 豁免 / 整手归零拒单。"""
    d1, d2 = _days(2)
    prices = _prices(_flat("SSE:700100", [d1, d2], volume=volume))
    weights = _weights([(d1, "SSE:700100", 0.5)])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, f"s14 vol={volume}")
    f_py, _ = py
    if expect_clipped:
        assert f_py.height == 1
        qty = f_py.row(0, named=True)["qty"]
        if volume == 10_000.0:
            assert qty == 1_000, "必须 clip 到 round_lot(volume*0.1)=1000"
        elif volume == 0.0:
            assert qty == 50_000, "volume=0 豁免（S21）→ 足额"
    else:
        assert f_py.is_empty(), "max_qty 整手归零必须拒单"


@requires_wheel
def test_participation_threshold_boundary_s14() -> None:
    """participation 恰好 0.01 不触发 / 略高触发（严格大于语义）。"""
    d1, d2 = _days(2)
    for volume in (9_800_000.0, 9_000_000.0):
        prices = _prices(_flat("SSE:700900", [d1, d2], volume=volume))
        weights = _weights([(d1, "SSE:700900", 0.98)])
        py, ru = _run_both(AShareFillSimulator(), weights, prices)
        _assert_parity(py, ru, f"s14-threshold vol={volume}")
        row = py[0].row(0, named=True)
        base = float(AShareFillSimulator()._cost_model.slippage(
            Decimal(str(row["notional"]))))
        if volume == 9_000_000.0:
            assert row["slippage"] > base, "part>0.01 应触发 sqrt 量能滑点"
        else:
            assert row["slippage"] == base, "part==0.01 不应触发（严格大于）"


def _limit_rows(asset_id: str, days: list[date], prev_close: float,
                close: float, yizi: bool) -> list[dict]:
    rows = []
    for i, d in enumerate(days):
        c = prev_close if i == 0 else close
        o = c if (i > 0 and yizi) else (prev_close if i == 0 else close * 0.995)
        rows.append({
            "asset_id": asset_id, "trade_date": d,
            "open": o, "high": max(o, c), "low": min(o, c), "close": c,
            "volume": 100_000_000.0, "adj_factor": 1.0, "is_suspended": False,
        })
    return rows


@pytest.mark.parametrize("asset_id,prev,close,yizi,blocked", [
    ("SSE:600100", 10.0, 11.05, False, True),   # 主板 +10.5% 非一字 → UP 拒买
    ("SSE:600100", 10.0, 11.00, True, True),    # 一字涨停 → 拒
    ("SSE:600100", 10.0, 8.95, True, True),     # 一字跌停 → 拒卖（买卖同拒）
    ("SSE:600100", 10.0, 10.20, False, False),  # 带内 → 可交易
    ("SZSE:300100", 10.0, 11.90, False, False), # 创业板 ±20% → +19% 带内
    ("SSE:688100", 10.0, 12.10, False, True),   # 科创板 ±20% → +21% 越界
    ("SSE:900100", 10.0, 10.55, False, False),  # ST 名无分支：±5% 变动按主板 ±10%
])
@requires_wheel
def test_limit_band_boards_s16(asset_id: str, prev: float, close: float,
                               yizi: bool, blocked: bool) -> None:
    days = _days(3)
    prices = _prices(_limit_rows(asset_id, days, prev, close, yizi))
    weights = _weights([(days[1], asset_id, 0.5)])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, f"limit {asset_id}")
    assert (py[0].height == 0) == blocked, (
        f"{asset_id} blocked={blocked} 期望与成交数不符: {py[0].height}")


@requires_wheel
def test_price_validity_band_s17() -> None:
    """close/prev_close 越出 [0.5, 2.0] → 拒单（数据质量带，独立于涨跌停）。"""
    days = _days(3)
    rows = _limit_rows("SSE:600170", days, 10.0, 25.0, False)  # +150%
    prices = _prices(rows)
    weights = _weights([(days[1], "SSE:600170", 0.5)])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "price-band")
    assert py[0].is_empty(), "价格带越界必须拒单"


@requires_wheel
def test_delisting_absent_rows_nav_zero_s20() -> None:
    """中途退市：行缺失 → price 0 → NAV 贡献归零、卖出不可达。"""
    days = _days(6)
    live = _flat("SSE:600100", days)
    dead = _flat("SSE:600900", days[:3], close=8.0)  # 第 3 日后退市（无行）
    prices = _prices(live + dead)
    weights = _weights([
        (days[0], "SSE:600100", 0.5), (days[0], "SSE:600900", 0.4),
        (days[3], "SSE:600100", 0.4), (days[3], "SSE:600900", 0.0),  # 清仓退市股
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "delist")
    f_py, s_py = py
    # 退市股卖出不可达（price<=0 拒绝）——不产生 sell fill
    assert f_py.filter((pl.col("asset_id") == "SSE:600900")
                       & (pl.col("side") == "sell")).is_empty()
    # NAV 含退市股残留归零贡献：快照只在权重日生成（此处 2 天）
    assert s_py.height == 2


@requires_wheel
def test_prev_close_gap_semantics_s18() -> None:
    """缺口日 prev_close = 上一有行日 close（非日历前一日）。"""
    days = [date(2025, 1, d) for d in (1, 2, 3, 6, 7, 8)]  # 4-5 周末缺口
    rows = []
    for i, d in enumerate(days):
        c = 10.0 + i
        rows.append({
            "asset_id": "SSE:600180", "trade_date": d,
            "open": c, "high": c, "low": c, "close": c,
            "volume": 100_000_000.0, "adj_factor": 1.0, "is_suspended": False,
        })
    prices = _prices(rows)
    weights = _weights([(days[0], "SSE:600180", 0.5), (days[3], "SSE:600180", 0.2)])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "gap-prev-close")


@requires_wheel
def test_weights_row_duplicate_last_wins_s31() -> None:
    d1, d2 = _days(2)
    prices = _prices(_flat("SSE:600100", [d1, d2]))
    weights = _weights([
        (d1, "SSE:600100", 0.9),
        (d1, "SSE:600100", 0.3),  # 后行覆盖
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "s31-dup")
    assert py[0].row(0, named=True)["qty"] == 30_000  # 0.3 × 1M / 10


@requires_wheel
def test_cash_buffer_and_competition_s11_s27() -> None:
    """现金约束下目标超额 → 0.98 缓冲 + dict 序先到先得。"""
    days = _days(3)
    prices = _prices(
        _flat("SSE:600100", days) + _flat("SSE:600200", days, close=30.0)
        + _flat("SSE:600300", days, close=5.0))
    weights = _weights([
        (days[0], "SSE:600100", 0.4), (days[0], "SSE:600200", 0.4),
        (days[0], "SSE:600300", 0.5),  # 合计 1.3 > 1 → 现金约束竞争
        (days[1], "SSE:600100", 0.0), (days[1], "SSE:600300", 0.8),
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices)
    _assert_parity(py, ru, "cash-competition")


@requires_wheel
def test_trigger_band_boundary_s09() -> None:
    """偏离恰在 0.001 容差内不交易；略越容差交易。"""
    d1, d2 = _days(2)
    # 建仓 0.4；次日目标 0.3995（|Δ|<0.001 不动）vs 0.3985（越带 → 卖）
    prices = _prices(_flat("SSE:600100", [d1, d2]))
    for target, expect_fill in ((0.3995, False), (0.3985, True)):
        weights = _weights([(d1, "SSE:600100", 0.4), (d2, "SSE:600100", target)])
        py, ru = _run_both(AShareFillSimulator(), weights, prices)
        _assert_parity(py, ru, f"s09 {target}")
        day2 = py[0].filter(pl.col("trade_date") == d2)
        assert (day2.height == 1) == expect_fill


@requires_wheel
def test_synthetic_boundary_fixture_scenario_unit() -> None:
    """合成边界全集（涨跌停/停牌/新股/ST/退市）直驱 simulate 的双路径对照。"""
    prices = gen.build_synthetic_prices()
    trade_dates = sorted(prices["trade_date"].unique().to_list())
    top6 = [gen.ST_ASSET, gen.LIMIT_UP_ASSET, gen.LIMIT_DOWN_ASSET,
            gen.SUSPENDED_ASSET, gen.NEW_LISTING_ASSET, gen.NORMAL_TOP_ASSET]
    weights = pl.DataFrame([
        {"trade_date": td, "asset_id": aid, "target_weight": 1.0 / 6}
        for td in trade_dates[15:] for aid in top6
    ])
    py, ru = _run_both(AShareFillSimulator(), weights, prices, gen.INITIAL_CASH)
    _assert_parity(py, ru, "synthetic-full")
    assert py[0].height > 100, "场景必须产生足量成交（闸门有效性）"


def test_empty_weights_early_return_with_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CQUANT_RUST_FILL", "1")
    sim = AShareFillSimulator()
    fills, snaps = sim.simulate(
        target_weights=_weights([]), prices=_prices(_flat("SSE:600100", _days(2))),
        initial_cash=Decimal("1_000_000"))
    assert fills.is_empty() and snaps.is_empty()


@requires_wheel
def test_seeded_random_differential_fuzz() -> None:
    """固定种子随机差分：多资产/缺口/涨跌停/低量混合场景，双路径逐位对照。

    单场景测试依赖手工构造，容易漏掉 dict 序交互与 1-ulp 边界（S14 sqrt
    滑点 pow/sqrt 分歧即由 bench 随机场景抓到）；本测试以确定性种子批量
    压测两条路径的全输出等价。
    """
    import os

    import numpy as np

    sim = AShareFillSimulator()
    for seed in range(12):
        rng = np.random.default_rng(seed)
        n_days = 12
        days = _days(n_days, start=date(2025, 1, 1) + timedelta(days=31 * seed))
        asset_pool = ["SSE:600100", "SSE:600200", "SZSE:300100", "SSE:688100",
                      "SSE:900100", "SZSE:301100", "SSE:600300", "SSE:600400"]
        n_assets = int(rng.integers(2, len(asset_pool) + 1))
        assets = asset_pool[:n_assets]
        rows = []
        for aid in assets:
            price = 5.0 + rng.random() * 20.0
            for i, d in enumerate(days):
                if rng.random() < 0.1 and i > 0:
                    continue  # 缺口行（S18/S21 路径）
                ret = float(rng.normal(0.0, 0.03))
                prev = price
                price = max(price * (1.0 + ret), 0.8)
                o = price * (1.0 + float(rng.normal(0.0, 0.002))) if ret > 0.2 else price
                yizi = abs(ret) > 0.099  # 偶发一字（o=h=l=c）
                c = price
                rows.append({
                    "asset_id": aid, "trade_date": d,
                    "open": c if yizi else o,
                    "high": c if yizi else max(o, c) * 1.002,
                    "low": c if yizi else min(o, c) * 0.998,
                    "close": c,
                    "volume": float(rng.choice([0.0, 9.0e2, 5.0e4, 1.0e6, 1.0e8])),
                    "adj_factor": float(rng.choice([1.0, 1.0, 2.5])),
                    "is_suspended": bool(rng.random() < 0.08),
                })
        prices = _prices(rows)
        w_rows = []
        for d in days[::2]:
            picked = list(rng.choice(len(assets), size=max(1, n_assets // 2),
                                     replace=False))
            for j in picked:
                w_rows.append((d, assets[int(j)], float(rng.random() * 0.6)))
        weights = _weights(w_rows)
        if weights.is_empty():
            continue

        saved = os.environ.pop("CQUANT_RUST_FILL", None)
        try:
            py = sim.simulate(target_weights=weights, prices=prices,
                              initial_cash=Decimal("1_000_000"))
            os.environ["CQUANT_RUST_FILL"] = "1"
            ru = sim.simulate(target_weights=weights, prices=prices,
                              initial_cash=Decimal("1_000_000"))
        finally:
            if saved is not None:
                os.environ["CQUANT_RUST_FILL"] = saved
        _assert_parity(py, ru, f"fuzz seed={seed}")
