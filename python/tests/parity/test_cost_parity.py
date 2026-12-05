"""Cross-engine cost parity tests.

Two layers (S1-T4):

1. **Python↔Python engine cost matrix**（无 rust 依赖，恒运行）：给定相同
   (qty, price, side)，纯 Python 事件引擎 ``EventDrivenEngine._execute_fill``
   与向量化引擎 ``AShareFillSimulator._execute_buy/_execute_sell`` 的费用
   成分必须**逐位一致**（exactly equal，容差 0）——两条路径最终调用同一
   ``CostModel`` 的 Decimal 方法（commission 含最低 5 元边界 / stamp_duty
   仅卖出 / slippage），输入相同则浮点结果逐位相同。parametrize 覆盖：
   最低佣金边界（notional < 5/0.0003 ≈ 16,667 元）、边界上下、常规、大额。

2. **Python CostModel ↔ Rust cquant_py CostModel**：rust wheel 未构建时
   整组 SKIP（维持既有语义）。

Each rust test case corresponds to a test in python/tests/unit/test_costs.py.
Both models must produce identical results (within Decimal rounding).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel


# ════════════════════════════════════════════════════════════════════════════
# Layer 1: 纯 Python 事件引擎 ↔ 向量化引擎（AShareFillSimulator）费用矩阵
# ════════════════════════════════════════════════════════════════════════════

_COST_ASSET = "SSE:600036"


def _one_price_row() -> tuple[pl.DataFrame, date]:
    """单资产两日价格表（volume=1e8：参与率 ≤1%，成交量滑点不触发）。"""
    td = date(2026, 1, 5)
    nxt = td + timedelta(days=1)
    rows = []
    price = 50.0
    for d in (td, nxt):
        close = round(price * 1.01, 2)
        rows.append({
            "asset_id": _COST_ASSET, "trade_date": d,
            "open": round(close * 0.999, 2), "high": round(close * 1.005, 2),
            "low": round(close * 0.995, 2), "close": close,
            "volume": 100_000_000.0, "amount": 100_000_000.0 * close,
            "is_suspended": False, "adj_factor": 1.0,
        })
        price = close
    return pl.DataFrame(rows), nxt


class TestEngineCostMatrix:
    """S1-T4 场景 1：两引擎成交费用路径逐位一致（exact，容差 0）。

    容差理由：两条费用路径（event ``_execute_fill`` / simulator
    ``_execute_buy|sell``）对同一 notional 调用同一 ``CostModel`` 的同一
    Decimal 方法后做相同的 float() 转换——确定性浮点运算，输入一致则输出
    必然逐位一致；任何偏差即真 bug，不允许容差。
    """

    @pytest.mark.parametrize("qty,price", [
        # (qty, price)：覆盖最低佣金边界（notional 与 5/0.0003≈16,667 元的
        # 上下两侧）、常规、大额、以及卖出的印花税路径
        (100, 50.51),     # notional 5,051 → commission 触底 5.00（边界下侧）
        (300, 51.52),     # notional 15,456 → 仍触底 5.00（边界贴线）
        (400, 51.52),     # notional 20,608 → 6.18 > 5.00（边界上侧）
        (19200, 52.04),   # notional ~999,168 → 常规比例佣金
        (1000000, 5.00),  # notional 5,000,000 → 大额
    ])
    @pytest.mark.parametrize("side", ["buy", "sell"])
    def test_fill_cost_components_exact(self, qty: int, price: float, side: str) -> None:
        from cquant.backtest_event.event_engine import EventDrivenEngine
        from cquant.backtest_event.events import OrderIntentEvent
        from cquant.backtest_vector.fill_simulator import AShareFillSimulator

        prices, td = _one_price_row()
        cost_model = CostModel.for_cn()
        sim = AShareFillSimulator(cost_model=cost_model, max_volume_pct=0.1)
        lookup = sim._build_price_lookup(prices, "is_suspended")

        # 价格对齐：两条路径都必须用同一成交价（取 lookup 的真实 close，
        # 避免"simulator 自取 close、event 用入参"的假不一致）
        sim_price = sim._get_price(td, _COST_ASSET, lookup, "close")
        intent = OrderIntentEvent(
            asset_id=_COST_ASSET, trade_date=td, side=side,
            requested_qty=qty, strategy_id="cost-parity",
        )
        ev_fill = EventDrivenEngine()._execute_fill(intent, sim_price, cost_model)
        assert ev_fill is not None
        sim_fill = (sim._execute_sell(td, _COST_ASSET, qty, lookup) if side == "sell"
                    else sim._execute_buy(td, _COST_ASSET, qty, lookup))
        assert sim_fill is not None

        notional = qty * sim_price
        label = f"qty={qty} side={side} notional={notional}"
        assert ev_fill.qty == sim_fill["qty"], label
        assert ev_fill.price == sim_fill["price"], label
        # 逐位一致（==，无 any tolerance）
        assert ev_fill.commission == sim_fill["commission"], (
            f"commission mismatch ({label}): {ev_fill.commission} != {sim_fill['commission']}"
        )
        assert ev_fill.stamp_duty == sim_fill["stamp_duty"], (
            f"stamp_duty mismatch ({label}): {ev_fill.stamp_duty} != {sim_fill['stamp_duty']}"
        )
        assert ev_fill.slippage == sim_fill["slippage"], (
            f"slippage mismatch ({label}): {ev_fill.slippage} != {sim_fill['slippage']}"
        )
        assert ev_fill.total_cost == sim_fill["total_cost"], (
            f"total_cost mismatch ({label}): {ev_fill.total_cost} != {sim_fill['total_cost']}"
        )

        # 语义锚点：买入无印花税、卖出有；最低佣金 5 元边界
        if side == "buy":
            assert ev_fill.stamp_duty == 0.0
        else:
            assert ev_fill.stamp_duty > 0.0
        if notional < 5 / cost_model.commission_rate:
            assert ev_fill.commission == 5.0, (
                f"notional {notional} 应触发最低佣金 5 元（边界下侧）"
            )


# ════════════════════════════════════════════════════════════════════════════
# Layer 2: Python CostModel ↔ Rust cquant_py CostModel（wheel 缺则 skip）
# ════════════════════════════════════════════════════════════════════════════

def _rust() -> Any:
    """Lazy rust-wheel import — 缺 wheel 时仅跳过 Layer-2（rust）测试，
    不再连坐跳过 Layer-1（纯 Python 引擎费用矩阵）。"""
    return pytest.importorskip(
        "cquant_py", reason="Rust cquant_py wheel is not built; skipping parity tests")


def _money(value: Any) -> Decimal:
    """Round any numeric value to 2 dp for comparison."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _assert_parity(
    py_model: CostModel,
    rust_model: Any,
    method: str,
    notional: Decimal,
    expected: Decimal,
    *,
    is_sell: bool | None = None,
) -> None:
    py_fn = getattr(py_model, method)
    rust_fn = getattr(rust_model, method)
    notional_float = float(notional)

    py_result = py_fn(notional) if is_sell is None else py_fn(notional, is_sell)
    rust_result = rust_fn(notional_float) if is_sell is None else rust_fn(notional_float, is_sell)

    assert _money(py_result) == expected, f"Python {method}: expected {expected}, got {_money(py_result)}"
    assert _money(rust_result) == expected, f"Rust {method}: expected {expected}, got {_money(rust_result)}"
    assert _money(py_result) == _money(rust_result), (
        f"{method} parity failed: Python={_money(py_result)}, Rust={_money(rust_result)}"
    )


def test_cn_commission_standard() -> None:
    cquant_py = _rust()
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "commission", Decimal("100000"), Decimal("30.00"))


def test_cn_commission_minimum() -> None:
    cquant_py = _rust()
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "commission", Decimal("10000"), Decimal("5.00"))


def test_cn_stamp_duty_sell() -> None:
    cquant_py = _rust()
    # 0.0005 rate (Python authority, 2023-08-28 halving) — R1 corrected the
    # stale 0.001 expectation that predated the Python-side rate change.
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "stamp_duty", Decimal("100000"), Decimal("50.00"), is_sell=True)


def test_cn_no_stamp_duty_buy() -> None:
    cquant_py = _rust()
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "stamp_duty", Decimal("100000"), Decimal("0.00"), is_sell=False)


def test_cn_total_cost_sell() -> None:
    cquant_py = _rust()
    # commission 30 + stamp 50 + slippage 10 (0.0005 stamp rate)
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "total_cost", Decimal("100000"), Decimal("90.00"), is_sell=True)


def test_cn_total_cost_buy() -> None:
    cquant_py = _rust()
    _assert_parity(CostModel.for_cn(), cquant_py.cost_model_cn(),
                   "total_cost", Decimal("100000"), Decimal("40.00"), is_sell=False)


def test_us_no_stamp_duty() -> None:
    cquant_py = _rust()
    _assert_parity(CostModel.for_us(), cquant_py.cost_model_us(),
                   "stamp_duty", Decimal("100000"), Decimal("0.00"), is_sell=True)


def test_hk_stamp_duty_both_sides() -> None:
    cquant_py = _rust()
    py_model = CostModel.for_hk()
    rust_factory = getattr(cquant_py, "cost_model_hk", None)
    if not callable(rust_factory):
        pytest.skip("cost_model_hk not exposed by cquant_py")
    rust_model = rust_factory()

    for is_sell in (True, False):
        py_val = _money(py_model.stamp_duty(Decimal("100000"), is_sell))
        rust_val = _money(rust_model.stamp_duty(100000.0, is_sell))
        assert py_val > Decimal("0.00"), f"HK stamp duty should be > 0 for is_sell={is_sell}"
        assert py_val == rust_val, f"HK stamp duty parity failed is_sell={is_sell}: {py_val} != {rust_val}"
