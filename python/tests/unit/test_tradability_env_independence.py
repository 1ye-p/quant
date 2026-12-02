"""GAP2-4 / S15 环境一致性闸门 — 同输入必同 fills，不依赖 import 环境。

R0 决议①A（2026-12-02）：``cquant.market_calendar`` rules 层是
``AShareFillSimulator`` 的**唯一** tradability 路径。收敛前存在双路径——
rules 可导入时优先，否则**静默**回退 legacy ``limit_rules``
（fill_simulator.py:233-240 旧码）——同一输入在不同环境产生不同 fills
（实证：synthetic 场景两路径 fills 行集/数量/费用均不同，停牌资产仅
legacy 路径阻断、涨停日卖出仅 legacy 路径放行）。

本文件锁定收敛后契约：

① 构造不变式——simulator 构造即持有 rules 层（``_rules`` 永不为 None），
   且源码中不存在静默回退分支（``self._rules = None`` / legacy fallback
   日志字符串）——防回退 tripwire；
② fail-loud（G5）——market_calendar import 失败 / 市场配置缺失 /
   未注册市场 → ``RuntimeError``（带修复指引），绝不降级；
③ 环境一致性——健康环境下 fills 是 (weights, prices, initial_cash,
   cost_model, max_volume_pct) 的纯函数：重复构造 simulator 重跑，
   fills/snapshots 逐位一致。

Run: conda run -n cQuanty python -m pytest \
     python/tests/unit/test_tradability_env_independence.py --no-cov -q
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

import cquant.backtest_vector.fill_simulator as fs_mod  # noqa: E402
from cquant.backtest_vector.fill_simulator import AShareFillSimulator  # noqa: E402

_GEN_PATH = _REPO_ROOT / "python/tests/fixtures/perf_equiv/generate_fixtures.py"
_spec = importlib.util.spec_from_file_location("perf_equiv_gen", _GEN_PATH)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


# ---------------------------------------------------------------------------
# ① 构造不变式 + 源码 tripwire（防静默回退复活）
# ---------------------------------------------------------------------------

def test_rules_layer_is_construction_invariant() -> None:
    """构造即持有 rules 层——不存在「无 rules 也能跑」的 simulator 实例。"""
    from cquant.market_calendar.rules.cn_rules import CNTradingRules

    sim = AShareFillSimulator()
    assert sim._rules is not None
    assert isinstance(sim._rules, CNTradingRules)
    assert sim._status_tracker is not None


def test_source_has_no_silent_fallback() -> None:
    """源码级 tripwire：静默回退标记必须绝迹（R0-G1 验收项）。

    收敛前的回退分支特征：``self._rules = None`` 赋值 + 吞错的
    ``logger.debug("... legacy limit_rules")``。任何一个复活都意味着
    S15（环境依赖 fills）回归。
    """
    src = Path(fs_mod.__file__).read_text(encoding="utf-8")
    assert "self._rules = None" not in src, (
        "fill_simulator 复活了 _rules=None 静默回退路径（S15 回归）")
    assert "using legacy" not in src, (
        "fill_simulator 复活了 legacy fallback 静默降级日志（S15 回归）")
    # legacy 涨跌停判定函数不得再进入生产模块的 import 面
    assert "from cquant.backtest_vector.limit_rules import" not in src, (
        "fill_simulator 不应再 import limit_rules（仅 engine 侧 S53 oracle 使用）")


# ---------------------------------------------------------------------------
# ② fail-loud：三类环境故障都必须 RuntimeError（G5）
# ---------------------------------------------------------------------------

def test_broken_market_calendar_import_fails_loud(monkeypatch) -> None:
    """market_calendar import 失败 → RuntimeError（非静默降级）。"""
    # None in sys.modules → `from cquant.market_calendar import ...` raises
    # ImportError immediately (import halted) — 模拟破损的安装/环境。
    monkeypatch.setitem(sys.modules, "cquant.market_calendar", None)
    with pytest.raises(RuntimeError, match="market_calendar"):
        AShareFillSimulator()


def test_missing_market_config_fails_loud(monkeypatch) -> None:
    """configs/markets/cn.yml 缺失（load_market_config 失败）→ RuntimeError。"""
    import cquant.market_calendar as mc

    def _boom(market: str) -> dict:
        raise FileNotFoundError(f"Market config not found: {market}.yml")

    monkeypatch.setattr(mc, "load_market_config", _boom)
    with pytest.raises(RuntimeError, match="configs/markets"):
        AShareFillSimulator()


def test_unregistered_market_fails_loud() -> None:
    """无 rules 注册的市场（如 US）→ RuntimeError。

    收敛前的行为：静默回退 legacy limit_rules，用 A 股涨跌停带撮合
    美股——错误但「能跑」。收敛后必须显式失败（诚实化行为变更，R0-G1）。
    """
    with pytest.raises(RuntimeError, match="US"):
        AShareFillSimulator(market="US")


# ---------------------------------------------------------------------------
# ③ 环境一致性：健康环境下同输入 → 同 fills（逐位）
# ---------------------------------------------------------------------------

def _pg_weights_prices() -> tuple[pl.DataFrame, pl.DataFrame]:
    """小型确定性场景（低成交量 + 正常资产混合，复用 GAP1 生成器语义）。"""
    days: list[date] = []
    d = date(2025, 6, 2)
    while len(days) < 6:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for aid, vol in (("SSE:700100", 10_000.0), ("SSE:700500", 100_000_000.0)):
        for td in days:
            rows.append({
                "asset_id": aid, "trade_date": td,
                "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0,
                "volume": vol, "adj_factor": 1.0, "is_suspended": False,
            })
    prices = pl.DataFrame(rows, schema={
        "asset_id": pl.Utf8, "trade_date": pl.Date,
        "open": pl.Float64, "high": pl.Float64, "low": pl.Float64,
        "close": pl.Float64, "volume": pl.Float64,
        "adj_factor": pl.Float64, "is_suspended": pl.Boolean,
    })
    weights = pl.DataFrame([
        {"trade_date": td, "asset_id": aid, "target_weight": 0.5}
        for td in days[1:3] for aid in ("SSE:700100", "SSE:700500")
    ])
    return weights, prices


def test_same_input_same_fills_bit_identical() -> None:
    """两次独立构造的 simulator（同参数）重跑 → fills/snapshots 逐位一致。"""
    weights, prices = _pg_weights_prices()
    out = []
    for _ in range(2):
        sim = AShareFillSimulator()  # 全新实例 = 全新 rules/tracker 对象
        fills, snaps = sim.simulate(
            target_weights=weights, prices=prices,
            initial_cash=Decimal("1_000_000"))
        out.append((fills, snaps))
    assert not out[0][0].is_empty(), "场景未产生 fills——一致性断言失效"
    key = ["trade_date", "asset_id", "side"]
    assert_frame_equal(out[0][0].sort(key), out[1][0].sort(key), check_exact=True)
    assert_frame_equal(out[0][1].sort("trade_date"), out[1][1].sort("trade_date"),
                       check_exact=True)


def test_synthetic_scenario_deterministic_across_instances() -> None:
    """synthetic 边界场景（含涨跌停/停牌/新股）跨实例逐位一致。"""
    prices = gen.build_synthetic_prices()
    trade_dates = sorted(prices["trade_date"].unique().to_list())
    top6 = [gen.ST_ASSET, gen.LIMIT_UP_ASSET, gen.LIMIT_DOWN_ASSET,
            gen.SUSPENDED_ASSET, gen.NEW_LISTING_ASSET, gen.NORMAL_TOP_ASSET]
    weights = pl.DataFrame([
        {"trade_date": td, "asset_id": aid, "target_weight": 1.0 / 6}
        for td in trade_dates[15:60] for aid in top6
    ])
    runs = []
    for _ in range(2):
        sim = AShareFillSimulator()
        fills, _ = sim.simulate(
            target_weights=weights, prices=prices,
            initial_cash=gen.INITIAL_CASH)
        runs.append(fills)
    assert not runs[0].is_empty()
    key = ["trade_date", "asset_id", "side"]
    assert_frame_equal(runs[0].sort(key), runs[1].sort(key), check_exact=True)
