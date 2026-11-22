"""S0-T3 G3 生产装配冒烟：策略风控接线端到端生效验证。

防「接了线没生效」：带止损的非 DSL 策略经 **真实装配路径**
（``backtests._assemble_risk_policies`` 生产函数 + ``BacktestRunner.run``
完整引擎/持久化链路，非绕过装配的纯函数测试）回测后断言：

1. ``gold_risk_policy_states`` 落库非空（_persist_risk_policy_states）；
2. fills 中出现止损出场记录（崩盘日后的 forced-exit 卖出）；
3. 同一策略 有止损 vs 无风控 的回测结果可观测不同（成交/收益）。

数据设计（必触发场景）：
- 6 资产、评分因子恒定 → 排名不变 → 无风控基线在建仓后无再卖出；
- 第 9 交易日全资产 -8% 崩盘（跌破 -5% 止损线）后横盘 →
  global_stop 必然触发 forced exit。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

from cquant.api_server.routes.backtests import _assemble_risk_policies
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.datahub.catalog import Catalog
from cquant.riskguard.policies import GlobalStopPolicy

_REPO_ROOT = Path(__file__).resolve().parents[3]

N_ASSETS = 6
TOP_N = 3
CRASH_DAY_IDX = 8  # 0-based; day 9
N_DAYS = 15
FEATURE_SET = "fsv_risk_smoke"

# UI StrategyBuilder 写出的策略 config 形状（契约，勿改）
_UI_STRATEGY_CONFIG = {
    "strategy_type": "StaticTopN",
    "top_n": TOP_N,
    "risk_policies": ["stop_loss", "trailing_stop_loss", "global_stop"],
    "risk_policy_params": {
        "stop_loss": {"stop_loss_pct": 0.05},
        "trailing_stop_loss": {"trail_pct": 0.06},
        "global_stop": {"stop_loss_pct": -0.05},
    },
    "risk_limits": {"max_position_pct": 0.5, "max_gross_leverage": 1.0},
}


def _deterministic_prices() -> pl.DataFrame:
    assets = [f"SSE:{600000 + i}" for i in range(N_ASSETS)]
    rows = []
    d = date(2025, 1, 2)
    for i in range(N_DAYS):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        level = 92.0 if i >= CRASH_DAY_IDX else 100.0  # -8% 一步崩盘后横盘
        for j, a in enumerate(assets):
            p = level + j * 0.01  # 微小价差避免同价
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p, "high": p * 1.005, "low": p * 0.995,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "is_suspended": False,
            })
        d += timedelta(days=1)
    return pl.DataFrame(rows).sort("trade_date", "asset_id")


def _constant_features(prices: pl.DataFrame) -> pl.DataFrame:
    """恒定因子 → 排名恒定 → 无风控基线建仓后无调仓卖出。"""
    assets = prices["asset_id"].unique().to_list()
    days = prices["trade_date"].unique().to_list()
    rows = []
    for dt in days:
        for k, a in enumerate(assets):
            rows.append({
                "asset_id": a, "trade_date": dt,
                "momentum_60d": 0.10 - k * 0.01,  # 严格降序 → 恒定 top_n
            })
    return pl.DataFrame(rows)


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "risk_smoke.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _deterministic_prices()
    features = _constant_features(prices)
    conn = cat._get_conn()
    conn.register("_p", prices.with_columns(pl.lit("test").alias("source")).to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source FROM _p"
    )
    conn.unregister("_p")

    long_feats = features.unpivot(
        index=["asset_id", "trade_date"], on=["momentum_60d"],
        variable_name="factor_name", value_name="value",
    ).with_columns(pl.lit(FEATURE_SET).alias("feature_set_version"))
    conn.register("_f", long_feats.to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO gold_factor_values "
        "(feature_set_version, factor_name, trade_date, asset_id, value) "
        "SELECT feature_set_version, factor_name, trade_date, asset_id, value FROM _f"
    )
    conn.unregister("_f")
    return cat, prices


def _run(catalog: Catalog, prices: pl.DataFrame, risk_policies: list) -> str:
    runner = BacktestRunner(catalog)
    return runner.run(BacktestRunSpec(
        dataset_version="v1",
        strategy_id="risk_smoke_strategy",
        strategy_type="StaticTopN",
        top_n=TOP_N,
        sort_factor="momentum_60d",
        feature_set_version=FEATURE_SET,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=Decimal("1_000_000"),
        risk_policies=risk_policies,
    ))


def _fills(catalog: Catalog, run_id: str) -> pl.DataFrame:
    return catalog.query("SELECT * FROM gold_fills WHERE run_id = ?", [run_id])


class TestRiskPolicySmoke:
    def test_assembled_stop_loss_end_to_end(self, catalog) -> None:
        cat, prices = catalog

        # ── 生产装配路径：UI config 形状 → 归一化 → 工厂 → policy 实例 ──
        policies, risk_source = _assemble_risk_policies(
            None, _UI_STRATEGY_CONFIG, _UI_STRATEGY_CONFIG["strategy_type"]
        )
        assert risk_source == "config"
        # stop_loss 别名 + global_stop 透传 + risk_limits 合成
        # （leverage_limit 默认 1.0 为 no-op 不合成，见 _assemble_risk_policies）
        names = {type(p).__name__ for p in policies}
        assert "FixedStopLossPolicy" in names
        assert "GlobalStopPolicy" in names
        assert "PositionLimitPolicy" in names

        run_a = _run(cat, prices, policies)
        run_b = _run(cat, prices, [])  # 无风控基线（修复前的实际行为）

        # 1. risk_policy_states 落库非空
        states = cat.query(
            "SELECT * FROM gold_risk_policy_states WHERE run_id = ?", [run_a]
        )
        assert not states.is_empty(), "risk_policy_states 必须落库非空"
        assert "TrailingStopLossPolicy" in states["policy_name"].to_list()

        # 2. 止损出场记录：崩盘日之后出现卖出（无风控基线恒定排名无卖出）
        crash_date = prices["trade_date"].unique().sort()[CRASH_DAY_IDX]
        fills_a = _fills(cat, run_a)
        sells_a = fills_a.filter(
            (pl.col("side") == "sell") & (pl.col("trade_date") >= crash_date)
        )
        assert not sells_a.is_empty(), (
            f"崩盘日 {crash_date} 后必须出现止损出场卖出（got 0 sell fills）"
        )
        # 出场价确为止损价：卖出发生在 -8% 崩盘价位（< 入仓价 100 系）
        assert (sells_a["price"] < 96.0).any()

        # 3. 有止损 vs 无风控：可观测不同
        fills_b = _fills(cat, run_b)
        sells_b = fills_b.filter(
            (pl.col("side") == "sell") & (pl.col("trade_date") >= crash_date)
        )
        assert sells_b.is_empty(), (
            "基线（恒定排名、无风控）不应有崩盘后卖出 —— 否则差异断言失效"
        )
        metrics_a = BacktestRunner(cat).get_run_metrics(run_a)
        metrics_b = BacktestRunner(cat).get_run_metrics(run_b)
        assert metrics_a is not None and metrics_b is not None
        assert metrics_a["total_return"] != metrics_b["total_return"], (
            "有/无止损的回测结果必须可观测不同"
        )
        # 方向不做断言：止损离场后次日再入场 vs 硬扛横盘，孰优取决于路径；
        # 本断言只要求「接线生效后被观测到」（fills/收益均已分叉）。

    def test_global_stop_forced_exit_observed(self, catalog) -> None:
        """单独验证 global_stop（ForcedExitPolicy）真实触发 forced exit：
        装配产物包含 GlobalStopPolicy 且崩盘后出现卖出。"""
        cat, prices = catalog
        policies, _ = _assemble_risk_policies(
            None,
            {
                "risk_policies": ["global_stop"],
                "risk_policy_params": {"global_stop": {"stop_loss_pct": -0.05}},
                "risk_limits": {"max_position_pct": 0.5, "max_gross_leverage": 1.0},
            },
            "StaticTopN",
        )
        assert any(isinstance(p, GlobalStopPolicy) for p in policies)
        run_id = _run(cat, prices, policies)
        fills = _fills(cat, run_id)
        assert not fills.filter(pl.col("side") == "sell").is_empty(), (
            "global_stop -5% 止损线被 -8% 崩盘击穿，必须产生 forced-exit 卖出"
        )


    def test_fixed_stop_only_forced_exit_observed(self, catalog) -> None:
        """S1-T1: 仅挂 fixed stop（无 global_stop）也必须真实触发 forced exit。

        修复前 FixedStopLossPolicy 不是 ForcedExitPolicy 子类，check_exits
        是死代码 —— 勾了止损仓位一路扛。激活后：崩盘日出现止损卖出 +
        有/无止损结果分叉。"""
        cat, prices = catalog
        policies, _ = _assemble_risk_policies(
            None,
            {
                "risk_policies": ["stop_loss"],
                "risk_policy_params": {"stop_loss": {"stop_loss_pct": 0.05}},
                "risk_limits": {"max_position_pct": 0.5, "max_gross_leverage": 1.0},
            },
            "StaticTopN",
        )
        assert any(type(p).__name__ == "FixedStopLossPolicy" for p in policies)

        run_fix = _run(cat, prices, policies)
        crash_date = prices["trade_date"].unique().sort()[CRASH_DAY_IDX]
        sells = _fills(cat, run_fix).filter(
            (pl.col("side") == "sell") & (pl.col("trade_date") >= crash_date)
        )
        assert not sells.is_empty(), (
            "仅挂 fixed_stop 时崩盘日后也必须出现 forced-exit 卖出（修复前为死代码）"
        )
        assert (sells["price"] < 96.0).any()

        # 有/无止损结果分叉（修复前两者完全一致：止损不触发任何交易）
        run_no_risk = _run(cat, prices, [])
        m_fix = BacktestRunner(cat).get_run_metrics(run_fix)
        m_none = BacktestRunner(cat).get_run_metrics(run_no_risk)
        assert m_fix["total_return"] != m_none["total_return"]
