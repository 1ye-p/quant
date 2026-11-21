"""S1-T3 G3/G5：回测产出可信端到端冒烟（fixture 数据，真实装配路径）。

「新 run 完成 → 四类产出端到端非空」的最小定义 —— 防止某一类产物
（fills / round-trips / TCA / 压力测试）静默断裂而 UI 只剩笼统空态：

1. ``GET /backtests/{id}/fills`` 200 且 total > 0；
2. ``GET /backtests/{id}/round-trips`` 200 且 total_round_trips > 0；
3. ``GET /backtests/{id}/tca`` 200（自动分析产物，num_trades > 0）；
4. ``GET /backtests/{id}/stress-test`` 200；
5. run tags 中 ``fills_persisted`` 不为 false（成功路径无失败戳 = true）。

数据设计同 test_risk_policy_states_smoke.py：恒定排名 + 崩盘日击穿止损线
→ 既有建仓买入也有止损卖出 → FIFO round-trips 非零。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
from cquant.api_server.app import app
from cquant.api_server.routes.backtests import _assemble_risk_policies
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

N_ASSETS = 6
TOP_N = 3
CRASH_DAY_IDX = 8  # 0-based; day 9
N_DAYS = 15
FEATURE_SET = "fsv_artifacts_smoke"

# UI StrategyBuilder 写出的策略 config 形状（契约，勿改）
_UI_STRATEGY_CONFIG = {
    "strategy_type": "StaticTopN",
    "top_n": TOP_N,
    "risk_policies": ["stop_loss", "global_stop"],
    "risk_policy_params": {
        "stop_loss": {"stop_loss_pct": 0.05},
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
            p = level + j * 0.01
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p, "high": p * 1.005, "low": p * 0.995,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "is_suspended": False,
            })
        d += timedelta(days=1)
    return pl.DataFrame(rows).sort("trade_date", "asset_id")


def _constant_features(prices: pl.DataFrame) -> pl.DataFrame:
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
    cat = Catalog(db_path=tmp_path / "artifacts_smoke.duckdb", repo_root=_REPO_ROOT)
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
    yield cat
    cat.close()


@pytest.fixture()
def completed_run(catalog):
    """跑一条完整 run：生产装配路径（UI config → policies → BacktestRunner.run）。

    随后走 analyze 端点同款生产路径（load_result + AnalysisRunner.run）
    生成 TCA 等分析产物。
    """
    prices = _deterministic_prices()
    policies, _ = _assemble_risk_policies(
        None, _UI_STRATEGY_CONFIG, _UI_STRATEGY_CONFIG["strategy_type"]
    )
    runner = BacktestRunner(catalog)
    run_id = runner.run(BacktestRunSpec(
        dataset_version="v1",
        strategy_id="artifacts_smoke_strategy",
        strategy_type="StaticTopN",
        top_n=TOP_N,
        sort_factor="momentum_60d",
        feature_set_version=FEATURE_SET,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=Decimal("1_000_000"),
        risk_policies=policies,
    ))

    # 与 POST /analyze 后台任务相同的装配（route handler 剥壳后的生产路径）
    from cquant.bt_analyzer.run import AnalysisRunner, AnalysisRunSpec, load_result
    result = load_result(run_id, catalog)
    report = AnalysisRunner(catalog).run(result, AnalysisRunSpec(
        backtest_run_id=run_id,
    ))
    assert report.tca_summary is not None, "分析套件必须产出 TCA 摘要"
    return catalog, run_id


@pytest.fixture()
def client(completed_run):
    cat, _ = completed_run
    app.dependency_overrides[deps.get_catalog] = lambda: cat
    with TestClient(app) as c:
        yield c
    app.dependency_overrides = {}


class TestBacktestArtifactsSmoke:
    def test_all_four_artifact_endpoints_populated(self, client, completed_run):
        _, run_id = completed_run

        # 1. fills > 0
        resp = client.get(f"/api/v1/backtests/{run_id}/fills")
        assert resp.status_code == 200, resp.text
        assert resp.json()["total"] > 0, "回测完成但 fills 为空 —— 产出链路断裂"

        # 2. round-trips total > 0（需买入+卖出配对；止损出场保证存在）
        resp = client.get(f"/api/v1/backtests/{run_id}/round-trips")
        assert resp.status_code == 200, resp.text
        assert resp.json()["total_round_trips"] > 0, (
            "fills 非空但 round-trips 为 0 —— FIFO 配对链路断裂"
        )

        # 3. TCA 200（自动分析产物；404 = 分析未生成，是 UI 引导态而非此处预期）
        resp = client.get(f"/api/v1/backtests/{run_id}/tca")
        assert resp.status_code == 200, resp.text
        tca = resp.json()
        assert tca["num_trades"] > 0

        # 4. stress-test 200（依赖 gold_portfolio_snapshots）
        resp = client.get(f"/api/v1/backtests/{run_id}/stress-test")
        assert resp.status_code == 200, resp.text
        assert len(resp.json().get("scenarios", [])) > 0

    def test_fills_persisted_tag_true(self, completed_run):
        cat, run_id = completed_run
        tags_raw = cat.query(
            "SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id]
        )["tags"][0]
        tags = json.loads(tags_raw) if isinstance(tags_raw, str) else (tags_raw or {})
        # 成功路径无失败戳（fills_persisted 默认 true；仅失败时显式盖 false）
        assert tags.get("fills_persisted", True) is not False, (
            f"fills_persisted=false：{tags.get('fills_error', 'no error recorded')}"
        )

    def test_tca_404_before_analysis(self, catalog, client):
        """对照断言：未跑分析的 run，/tca 必须是 404（分析未生成语义保留）。"""
        prices = _deterministic_prices()
        runner = BacktestRunner(catalog)
        run_id = runner.run(BacktestRunSpec(
            dataset_version="v1",
            strategy_id="artifacts_smoke_no_analysis",
            strategy_type="StaticTopN",
            top_n=TOP_N,
            sort_factor="momentum_60d",
            feature_set_version=FEATURE_SET,
            start_date=prices["trade_date"].min(),
            end_date=prices["trade_date"].max(),
            initial_cash=Decimal("1_000_000"),
        ))
        resp = client.get(f"/api/v1/backtests/{run_id}/tca")
        assert resp.status_code == 404
