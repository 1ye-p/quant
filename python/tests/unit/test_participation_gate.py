"""GAP1 / S14 参与率闸门 — 成交量参与率 clip + sqrt 量能滑点位级断言。

R0 语义清单 §2.GAP1（P0）：参与率约束（max_qty=round_lot(volume×
max_volume_pct) clip 订单）与成交量滑点（0.001×sqrt(part/pct)，仅
part>0.01 触发、cap 1%）从未被任何 fixture 触发——合成数据订单量远低于
volume×10%。本文件补齐：

① 单元级位级断言（直接驱动 ``AShareFillSimulator.simulate``）：
   - clip 后 qty == round_lot(volume×pct)（买/卖两侧）
   - slippage == base + notional×vol_pct（浮点运算逐位复刻同序表达式）
   - volume=0 缺口行豁免（S21）：不 clip、无量能滑点
   - participation 恰好 0.01 → 不触发；略高 → 触发（阈值边界）
   - max_qty 整手归零 → 拒单（无 fill）
   - 对照资产（巨量）→ 纯基准滑点
② 生产装配位级闸门（G3）：重跑 ``run_production_capture``（BacktestRunner.run
   真实装配），fills/nav/tradability 与 ``participation/`` 冻结参照逐位一致，
   且边界命名断言（clip 恒 1000/2500、tiny 零成交、zero-vol 不 clip）。

附带发现（记录，不改）：sqrt 滑点的 1% cap 不可达——clip 后
participation ≤ max_volume_pct ⇒ ratio ≤ 1 ⇒ slippage_pct ≤ 0.001 < 0.01，
``min(volume_slippage_pct, 0.01)`` 恒为无损操作（S14 死上界）。

Run: conda run -n cQuanty python -m pytest \
     python/tests/unit/test_participation_gate.py --no-cov -q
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

from cquant.backtest_vector.fill_simulator import AShareFillSimulator  # noqa: E402

_GEN_PATH = _REPO_ROOT / "python/tests/fixtures/perf_equiv/generate_fixtures.py"
_FIXTURE_DIR = _GEN_PATH.parent

_spec = importlib.util.spec_from_file_location("perf_equiv_gen", _GEN_PATH)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def _days(n: int) -> list[date]:
    out, d = [], date(2025, 9, 1)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _mk_prices(rows: list[dict]) -> pl.DataFrame:
    schema = {
        "asset_id": pl.Utf8, "trade_date": pl.Date,
        "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
        "close": pl.Float64, "volume": pl.Float64,
        "adj_factor": pl.Float64, "is_suspended": pl.Boolean,
    }
    return pl.DataFrame(rows, schema=schema)


def _flat_rows(asset_id: str, volume: float, days: list[date],
               close: float = 10.0) -> list[dict]:
    return [{
        "asset_id": asset_id, "trade_date": d,
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "adj_factor": 1.0, "is_suspended": False,
    } for d in days]


def _expected_slippage(sim: AShareFillSimulator, notional: float,
                       clipped_qty: int, volume: float) -> float:
    """Replicate _execute_buy/_execute_sell slippage arithmetic op-for-op
    (same float expression order ⇒ bit-identical result)."""
    from decimal import Decimal as _D

    base = float(sim._cost_model.slippage(_D(str(notional))))
    participation_rate = clipped_qty / volume
    volume_slippage_pct = 0.001 * (participation_rate / sim._max_volume_pct) ** 0.5
    volume_slippage_pct = min(volume_slippage_pct, 0.01)
    volume_slippage = notional * volume_slippage_pct
    return base + volume_slippage


# ---------------------------------------------------------------------------
# ① 单元级位级断言
# ---------------------------------------------------------------------------

def test_buy_clip_and_sqrt_slippage_bit_level() -> None:
    """volume=10_000 → max_qty=round_lot(1_000)=1_000；slippage 逐位复刻。

    participation=0.1=pct ⇒ sqrt 项=1 ⇒ vol_pct=0.001；
    slippage == base(10_000×0.0001=1) + 10_000×0.001=10 ⇒ 11.0。
    """
    d1, d2 = _days(2)
    prices = _mk_prices(_flat_rows("SSE:700100", 10_000.0, [d1, d2]))
    weights = pl.DataFrame([
        {"trade_date": d1, "asset_id": "SSE:700100", "target_weight": 0.50},
    ])
    sim = AShareFillSimulator()
    fills, _ = sim.simulate(target_weights=weights, prices=prices,
                            initial_cash=Decimal("1_000_000"))
    buy = fills.filter(pl.col("side") == "buy")
    assert buy.height == 1, "买入应产生一笔成交"
    row = buy.row(0, named=True)
    assert row["qty"] == 1000, f"量能约束必须 clip 至 1000 股，got {row['qty']}"
    notional = 1000 * 10.0
    assert row["notional"] == notional
    expected = _expected_slippage(sim, notional, 1000, 10_000.0)
    assert row["slippage"] == expected, (
        f"sqrt 量能滑点必须逐位一致: {row['slippage']!r} vs {expected!r}")
    assert row["slippage"] == 11.0  # 1.0 base + 10.0 volume


def test_sell_side_clip_bit_level() -> None:
    """卖出侧同受参与率 clip：d1 建仓（巨量不受限）→ d2 清仓被 clip 至 1000。"""
    d1, d2, d3 = _days(3)
    # 同一资产两段 volume 不可能（lookup 按行）；用两个资产分别验证建仓/清仓
    # ——建仓用巨量资产，清仓场景单独构造：先以巨量买入，再切到低量资产上
    # 不可能。改为：低量资产 d1 买入被 clip 至 1000，d2 目标 0 → 卖出同样 clip。
    prices = _mk_prices(_flat_rows("SSE:700100", 10_000.0, [d1, d2, d3]))
    weights = pl.DataFrame([
        {"trade_date": d1, "asset_id": "SSE:700100", "target_weight": 0.50},
        {"trade_date": d2, "asset_id": "SSE:700100", "target_weight": 0.0},
    ])
    sim = AShareFillSimulator()
    fills, _ = sim.simulate(target_weights=weights, prices=prices,
                            initial_cash=Decimal("1_000_000"))
    sell = fills.filter((pl.col("side") == "sell"))
    assert sell.height == 1, "d2 应产生一笔卖出（持仓 1000 股）"
    row = sell.row(0, named=True)
    # 持仓仅 1000 股 → 卖 1000；即便持仓巨大也会被 clip 至 max_qty=1000
    assert row["qty"] == 1000
    notional = 1000 * 10.0
    expected = _expected_slippage(sim, notional, 1000, 10_000.0)
    assert row["slippage"] == expected


def test_tiny_volume_zero_lot_rejects_order() -> None:
    """volume=900 → max_qty=round_lot(90)=0 → 整手归零 → 无成交。"""
    d1, d2 = _days(2)
    prices = _mk_prices(_flat_rows("SSE:700300", 900.0, [d1, d2]))
    weights = pl.DataFrame([
        {"trade_date": d1, "asset_id": "SSE:700300", "target_weight": 0.50},
    ])
    sim = AShareFillSimulator()
    fills, _ = sim.simulate(target_weights=weights, prices=prices,
                            initial_cash=Decimal("1_000_000"))
    assert fills.is_empty(), "max_qty 整手归零必须拒单（零 fill）"


def test_volume_zero_gap_row_exempt_s21() -> None:
    """S21：volume=0（ffill 缺口行语义）→ 参与率约束豁免——不 clip、无量能滑点。

    缺口行 is_suspended=NULL→False 可交易；volume<=0 直接返回原 qty。
    """
    d1, d2 = _days(2)
    prices = _mk_prices(_flat_rows("SSE:700400", 0.0, [d1, d2]))
    weights = pl.DataFrame([
        {"trade_date": d1, "asset_id": "SSE:700400", "target_weight": 0.50},
    ])
    sim = AShareFillSimulator()
    fills, _ = sim.simulate(target_weights=weights, prices=prices,
                            initial_cash=Decimal("1_000_000"))
    buy = fills.filter(pl.col("side") == "buy")
    assert buy.height == 1
    row = buy.row(0, named=True)
    assert row["qty"] == 50_000, (
        f"volume=0 必须豁免 clip（足额 50_000 股），got {row['qty']}")
    # 量能滑点为 0：slippage == 纯基准（notional×0.0001）
    from decimal import Decimal as _D
    base = float(sim._cost_model.slippage(_D(str(row["notional"]))))
    assert row["slippage"] == base, (
        f"volume=0 豁免不应计量能滑点: {row['slippage']!r} vs base {base!r}")


def test_control_large_volume_no_volume_slippage() -> None:
    """对照：巨量资产 participation≈0.0005<0.01 → 纯基准滑点。"""
    d1, d2 = _days(2)
    prices = _mk_prices(_flat_rows("SSE:700500", 100_000_000.0, [d1, d2]))
    weights = pl.DataFrame([
        {"trade_date": d1, "asset_id": "SSE:700500", "target_weight": 0.50},
    ])
    sim = AShareFillSimulator()
    fills, _ = sim.simulate(target_weights=weights, prices=prices,
                            initial_cash=Decimal("1_000_000"))
    buy = fills.filter(pl.col("side") == "buy")
    assert buy.height == 1
    row = buy.row(0, named=True)
    assert row["qty"] == 50_000
    from decimal import Decimal as _D
    base = float(sim._cost_model.slippage(_D(str(row["notional"]))))
    assert row["slippage"] == base, "participation<0.01 不应计量能滑点"


def test_participation_threshold_exactly_1pct() -> None:
    """阈值边界：participation 恰好 0.01 → 不触发（严格大于）；略高 → 触发。

    qty=98_000（weight 0.98 × 1M / 10.0）：
      volume=9_800_000 → rate=0.0100…→ 恰 1%，不触发
      volume=9_000_000 → rate≈0.010888…> 1%，触发
    """
    d1, d2 = _days(2)
    sim = AShareFillSimulator()
    for volume, should_trigger in ((9_800_000.0, False), (9_000_000.0, True)):
        prices = _mk_prices(_flat_rows("SSE:700900", volume, [d1, d2]))
        weights = pl.DataFrame([
            {"trade_date": d1, "asset_id": "SSE:700900", "target_weight": 0.98},
        ])
        fills, _ = sim.simulate(target_weights=weights, prices=prices,
                                initial_cash=Decimal("1_000_000"))
        buy = fills.filter(pl.col("side") == "buy")
        assert buy.height == 1
        row = buy.row(0, named=True)
        assert row["qty"] == 98_000, "两场景均不 clip（98_000 << max_qty）"
        from decimal import Decimal as _D
        base = float(sim._cost_model.slippage(_D(str(row["notional"]))))
        if should_trigger:
            assert row["slippage"] > base, (
                f"rate={98_000 / volume:.6f}>0.01 应触发 sqrt 滑点")
        else:
            assert row["slippage"] == base, (
                f"rate={98_000 / volume:.6f}==0.01 不应触发（严格大于语义）")


# ---------------------------------------------------------------------------
# ② 生产装配位级闸门（G3）：冻结参照重跑逐位一致 + 边界命名断言
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def _production_recapture() -> dict:
    prices = gen.build_participation_gate_prices()
    factors = gen.build_participation_gate_factors(prices)
    return gen.run_production_capture(prices, factors, top_n=gen.PG_TOP_N)


@pytest.fixture(scope="module")
def _frozen(_production_recapture) -> dict:
    out = {}
    for name in ("fills", "nav", "tradability_all"):
        path = _FIXTURE_DIR / "participation" / f"{name}.parquet"
        if not path.exists():
            pytest.skip(f"participation fixture not recorded: {path}")
        out[name] = pl.read_parquet(path)
    return out


def test_production_fills_nav_bit_identical(_production_recapture, _frozen) -> None:
    """生产装配重跑 vs 冻结参照：fills/nav 逐位一致（S14 语义冻结）。"""
    rec = _production_recapture
    assert_frame_equal(
        rec["fills"].sort(["trade_date", "asset_id", "side"]),
        _frozen["fills"].sort(["trade_date", "asset_id", "side"]),
        check_exact=True)
    assert_frame_equal(
        rec["nav"].sort("trade_date"),
        _frozen["nav"].sort("trade_date"),
        check_exact=True)
    assert_frame_equal(
        rec["tradability_all"].sort(["trade_date", "asset_id"]),
        _frozen["tradability_all"].sort(["trade_date", "asset_id"]),
        check_exact=True)


def test_production_boundaries_named(_production_recapture) -> None:
    """冻结参照边界命名断言（防 regenerate 时场景退化为未触发）。"""
    fills = _production_recapture["fills"]
    assert not fills.is_empty()

    clip = fills.filter(pl.col("asset_id") == gen.PG_CLIP_ASSET)
    assert clip.height > 0
    assert clip["qty"].unique().to_list() == [1000], (
        "clip 资产所有成交必须恒为 max_qty=1000（买卖两侧）")
    # sqrt 量能滑点计入：slippage ≥ notional×0.001（rate=pct ⇒ sqrt 项=1）
    ratio = clip["slippage"] / clip["notional"]
    assert (ratio >= 0.001 - 1e-15).all(), "clip 成交必须含 sqrt 量能滑点"

    partial = fills.filter(pl.col("asset_id") == gen.PG_PARTIAL_ASSET)
    assert partial.height > 0
    assert partial["qty"].unique().to_list() == [2500]

    tiny = fills.filter(pl.col("asset_id") == gen.PG_TINY_ASSET)
    assert tiny.is_empty(), "volume=900 → max_qty 整手归零 → 全程零成交"

    zero_vol = fills.filter(pl.col("asset_id") == gen.PG_ZERO_VOL_ASSET)
    assert zero_vol.height > 0, "volume=0 豁免路径必须有成交"
    # S21 豁免：成交股数不受 volume×pct 限制（此处 volume=0，任何 clip 都是回归）
    assert (zero_vol["qty"] > 0).all()
    # 足额建仓证据：存在 ≥30_000 股的大单（1/3 权重 ≈ 33k 股未被 clip）
    assert zero_vol["qty"].max() >= 30_000, (
        "zero-volume 资产应出现足额大单（豁免语义），got max="
        f"{zero_vol['qty'].max()}")

    control = fills.filter(pl.col("asset_id") == gen.PG_CONTROL_ASSET)
    assert control.height > 0
    # 对照资产：participation<0.01 → slippage ≈ notional×0.0001（纯基准）
    ratio = control["slippage"] / control["notional"]
    assert (ratio < 0.0001 + 1e-12).all(), "对照资产不应含量能滑点"


def test_fixture_meta_documents_boundaries() -> None:
    meta = __import__("json").loads(
        (_FIXTURE_DIR / "participation" / "meta.json").read_text())
    b = meta["boundary_assets"]
    assert b["clip"]["max_qty"] == 1000
    assert b["partial"]["max_qty"] == 2500
    assert b["tiny_zero_lot"]["max_qty"] == 0
    assert b["zero_volume_exempt"]["semantics"] == "S21 exemption"
    assert meta["recorded"]["fills_rows"] > 0


# ---------------------------------------------------------------------------
# ③ R1 Rust 内核路径（GAP1-rust）：CQUANT_RUST_FILL=1 下生产装配重跑，
# S14 参与率语义（clip/sqrt 滑点/豁免）在 Rust 路径下与冻结参照逐位一致。
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def monkeypatch_module(request):  # noqa: ANN001
    from pytest import MonkeyPatch
    mp = MonkeyPatch()
    request.addfinalizer(mp.undo)
    return mp


@pytest.fixture(scope="module")
def _production_recapture_rust(monkeypatch_module):  # noqa: ANN001
    pytest.importorskip(
        "cquant_py", reason="Rust cquant_py wheel not built (maturin develop)")
    monkeypatch_module.setenv("CQUANT_RUST_FILL", "1")
    monkeypatch_module.setenv("CQUANT_CHECKPOINT_INTERVAL_SEC", "0")  # thread-budget: see GA-rust note
    prices = gen.build_participation_gate_prices()
    factors = gen.build_participation_gate_factors(prices)
    return gen.run_production_capture(prices, factors, top_n=gen.PG_TOP_N)


def test_rust_engine_fills_nav_bit_identical(_production_recapture_rust, _frozen) -> None:
    """Rust 内核重跑 vs 冻结参照：fills/nav 逐位一致（S14 语义跨引擎冻结）。"""
    rec = _production_recapture_rust
    assert_frame_equal(
        rec["fills"].sort(["trade_date", "asset_id", "side"]),
        _frozen["fills"].sort(["trade_date", "asset_id", "side"]),
        check_exact=True)
    assert_frame_equal(
        rec["nav"].sort("trade_date"),
        _frozen["nav"].sort("trade_date"),
        check_exact=True)


def test_rust_engine_boundaries_named(_production_recapture_rust) -> None:
    """Rust 路径边界命名断言（与 Python 路径同标尺）。"""
    fills = _production_recapture_rust["fills"]
    assert not fills.is_empty()

    clip = fills.filter(pl.col("asset_id") == gen.PG_CLIP_ASSET)
    assert clip.height > 0
    assert clip["qty"].unique().to_list() == [1000]

    zero_vol = fills.filter(pl.col("asset_id") == gen.PG_ZERO_VOL_ASSET)
    assert zero_vol.height > 0
    assert zero_vol["qty"].max() >= 30_000, "S21 豁免语义必须在 Rust 路径保持"

    tiny = fills.filter(pl.col("asset_id") == gen.PG_TINY_ASSET)
    assert tiny.is_empty(), "整手归零拒单语义必须在 Rust 路径保持"
