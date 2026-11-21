"""S0-T4: 自定义股票池闭环测试（双路径：临时池主路径 + 保存池孤岛激活）。

覆盖（任务卡任务项 3）：
- a) G3 生产装配冒烟：``custom_asset_ids=[3 只]`` 经真实装配路径
  （``BacktestRunner.run`` → ``_load_prices`` → 引擎 → DuckDB 持久化）
  跑通，断言信号/持仓/成交只含这 3 只——防「接了线还是跑全市场」；
- b) 互斥与空值：custom_asset_ids 与 universe_id 同传 → 422；空列表 → 422；
  与 dsl_spec.universe 同传 → 422；全部无行情代码 → 422（提交时 fail-fast）；
- c) 保存池：POST /datasets/universes 存 → GET 列表含它 → universe_id=
  custom_* 经生产装配解析到同列表；不存在的 custom_* → 404；
- d) 指数剔除仍生效：880xxx 不进池（B2 遗产不回退）。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
import cquant.api_server.routes.backtests as bt_routes
from cquant.api_server.app import app
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.backtest_vector.universe import (
    resolve_explicit_assets,
    resolve_universe,
)
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

N_DAYS = 160  # 足够短的窗口：非 WF 回测，无 min_fold_days 约束
BASE_DATE = date(2025, 1, 1)
DATES = [BASE_DATE + timedelta(days=i) for i in range(N_DAYS)]

TARGETS = ["SSE:600036", "SSE:600519", "SZSE:000001"]  # 用户选择的 3 只
DECOYS = ["SSE:601318", "SZSE:000002"]  # 不该出现的对照股
INDEX_DECOY = "SSE:880001"  # 板块指数（880 前缀），必须被剔除
ALL_SEED_ASSETS = TARGETS + DECOYS + [INDEX_DECOY]


def _seed_market(cat: Catalog) -> None:
    """Seed silver_prices_1d + gold_factor_values（复用 WF 冒烟的 fixture 模式）。"""
    rng = np.random.default_rng(42)
    price_rows = []
    factor_rows = []
    for j, asset in enumerate(ALL_SEED_ASSETS):
        p = 50.0 * (1 + j)
        for d in DATES:
            p *= 1 + rng.normal(0.0005, 0.01)
            price_rows.append({
                "asset_id": asset, "trade_date": d,
                "open": p, "high": p * 1.01, "low": p * 0.99,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "adj_factor": 1.0, "adj_close": p, "is_suspended": False,
                "source": "test",
            })
            factor_rows.append({
                "feature_set_version": "cust_v1",
                "asset_id": asset, "trade_date": d,
                "factor_name": "ret_20d",
                "value": float(rng.normal(0.0, 0.02)),
            })

    conn = cat._get_conn()
    conn.register("_prices", pl.DataFrame(price_rows).to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _prices
    """)
    conn.unregister("_prices")

    conn.register("_factors", pl.DataFrame(factor_rows).to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO gold_factor_values
            (feature_set_version, asset_id, trade_date, factor_name, value)
        SELECT feature_set_version, asset_id, trade_date, factor_name, value
        FROM _factors
    """)
    conn.unregister("_factors")


@pytest.fixture()
def catalog(tmp_path, monkeypatch):
    # cwd 必须落在 tmp（catalog 相关路径按 cwd 相对解析——TEAM_DESIGN §3.7）
    monkeypatch.chdir(tmp_path)
    cat = Catalog(db_path=tmp_path / "cust_uni.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    _seed_market(cat)
    cat.execute(
        "INSERT INTO meta_strategy_configs "
        "(strategy_id, config_format, config_text, parsed_config, created_at, updated_at) "
        "VALUES ('cust_strat', 'json', '{}', "
        f"'{json.dumps({'strategy_type': 'MultiFactor', 'sort_factor': 'ret_20d', 'top_n': 2})}', "
        "now(), now())"
    )
    return cat


@pytest.fixture()
def client(catalog, monkeypatch):
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    app.dependency_overrides[deps.get_catalog] = lambda: catalog
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, catalog
    app.dependency_overrides = {}


def _spec(**overrides) -> BacktestRunSpec:
    defaults = dict(
        dataset_version="cust_ds",
        strategy_id="cust_strat",
        start_date=DATES[20],
        end_date=DATES[-1],
        feature_set_version="cust_v1",
        # MultiFactor：有 last_score_detail → gold_bt_signal_details 落盘
        # （StaticTopN 不产信号明细，G3 冒烟需要信号面证据）
        strategy_type="MultiFactor",
        top_n=2,
        sort_factor="ret_20d",
    )
    defaults.update(overrides)
    return BacktestRunSpec(**defaults)


def _run_assets(catalog, run_id: str, table: str) -> set[str]:
    df = catalog.query(
        f"SELECT DISTINCT asset_id FROM {table} WHERE run_id = ?", [run_id]
    )
    return set(df["asset_id"].to_list()) if not df.is_empty() else set()


# ── a) G3 生产装配冒烟：临时池主路径 ─────────────────────────────────────


class TestCustomAssetsProductionPath:
    def test_signals_and_positions_only_contain_the_3_assets(self, catalog) -> None:
        """a) custom_asset_ids=[3 只] 真实装配跑通，信号/持仓/成交只含这 3 只。"""
        runner = BacktestRunner(catalog)
        run_id = runner.run(_spec(custom_asset_ids=list(TARGETS)))

        run = catalog.query(
            "SELECT status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
        )
        assert not run.is_empty(), "回测 run 未持久化"
        assert run["status"][0] == "completed"

        signal_assets = _run_assets(catalog, run_id, "gold_bt_signal_details")
        position_assets = _run_assets(catalog, run_id, "gold_positions")
        fill_assets = _run_assets(catalog, run_id, "gold_fills")

        # 灵魂断言：只允许目标 3 只出现，对照股与指数绝不出现
        assert signal_assets, "信号明细为空——自定义池跑出了空回测"
        assert signal_assets <= set(TARGETS)
        assert set(DECOYS).isdisjoint(signal_assets)
        assert INDEX_DECOY not in signal_assets
        if position_assets:
            assert position_assets <= set(TARGETS)
        if fill_assets:
            assert fill_assets <= set(TARGETS)

    def test_explicit_empty_after_cleaning_raises_not_silent(self, catalog) -> None:
        """G5：清洗后为空必须显式抛错，不静默跑空回测。"""
        runner = BacktestRunner(catalog)
        with pytest.raises(ValueError, match="无近期行情数据"):
            runner.run(_spec(custom_asset_ids=["SSE:999999"]))


# ── b) 互斥与空值（路由层 422） ──────────────────────────────────────────


class TestCustomAssetsRouteValidation:
    def _post(self, client, monkeypatch, **overrides):
        c, _ = client
        body = {
            "strategy_id": "cust_strat",
            "dataset_version": "cust_ds",
            "start_date": DATES[20].isoformat(),
            "end_date": DATES[-1].isoformat(),
            "feature_set_version": "cust_v1",
            "strategy_type": "StaticTopN",
            **overrides,
        }
        # 校验类请求不打真回测
        monkeypatch.setattr(
            bt_routes, "_run_backtest", lambda catalog, spec: "run-captured"
        )
        return c.post("/api/v1/backtests", json=body)

    def test_custom_asset_ids_conflict_with_universe_id_422(
        self, client, monkeypatch
    ) -> None:
        resp = self._post(
            client, monkeypatch,
            custom_asset_ids=list(TARGETS), universe_id="sse",
        )
        assert resp.status_code == 422
        assert "互斥" in resp.json()["detail"]

    def test_custom_asset_ids_conflict_with_dsl_universe_422(
        self, client, monkeypatch
    ) -> None:
        resp = self._post(
            client, monkeypatch,
            custom_asset_ids=list(TARGETS),
            dsl_spec={"universe": "sse", "score": []},
        )
        assert resp.status_code == 422
        assert "dsl_spec.universe" in resp.json()["detail"]

    def test_empty_custom_asset_ids_422(self, client, monkeypatch) -> None:
        resp = self._post(client, monkeypatch, custom_asset_ids=[])
        assert resp.status_code == 422
        assert "不能为空列表" in resp.json()["detail"]

    def test_unknown_assets_rejected_at_submit_time(
        self, client, monkeypatch
    ) -> None:
        """全部代码无行情 → 提交时 422（fail-fast），不进异步 job 才失败。"""
        resp = self._post(client, monkeypatch, custom_asset_ids=["SSE:999999"])
        assert resp.status_code == 422
        assert "无近期行情数据" in resp.json()["detail"]

    def test_config_level_custom_asset_ids_inherited(self, client, monkeypatch) -> None:
        """StrategyBuilder 保存的 custom_asset_ids：body 未显式时继承（config-priority）。"""
        c, cat = client
        cat.execute(
            "INSERT INTO meta_strategy_configs "
            "(strategy_id, config_format, config_text, parsed_config, created_at, updated_at) "
            "VALUES ('cust_cfg', 'json', '{}', "
            f"'{json.dumps({'strategy_type': 'MultiFactor', 'universe_id': 'all', 'custom_asset_ids': TARGETS})}', "
            "now(), now())"
        )
        captured: dict = {}
        real_run = bt_routes._run_backtest

        def fake_run(catalog, spec):
            captured["ids"] = spec.custom_asset_ids
            return "run-captured"

        monkeypatch.setattr(bt_routes, "_run_backtest", fake_run)
        try:
            resp = c.post("/api/v1/backtests", json={
                "strategy_id": "cust_cfg",
                "dataset_version": "cust_ds",
                "start_date": DATES[20].isoformat(),
                "end_date": DATES[-1].isoformat(),
                "feature_set_version": "cust_v1",
                "strategy_type": "MultiFactor",
            })
            assert resp.status_code == 201, resp.text
        finally:
            monkeypatch.setattr(bt_routes, "_run_backtest", real_run)
        assert captured["ids"] == TARGETS

    def test_config_level_conflict_with_config_universe_422(
        self, client, monkeypatch
    ) -> None:
        """策略配置同时写 universe_id 与 custom_asset_ids → 422（不静默择一）。"""
        c, cat = client
        cat.execute(
            "INSERT INTO meta_strategy_configs "
            "(strategy_id, config_format, config_text, parsed_config, created_at, updated_at) "
            "VALUES ('cust_conflict', 'json', '{}', "
            f"'{json.dumps({'strategy_type': 'MultiFactor', 'universe_id': 'sse', 'custom_asset_ids': TARGETS})}', "
            "now(), now())"
        )
        monkeypatch.setattr(
            bt_routes, "_run_backtest", lambda catalog, spec: "unreachable"
        )
        resp = c.post("/api/v1/backtests", json={
            "strategy_id": "cust_conflict",
            "dataset_version": "cust_ds",
            "start_date": DATES[20].isoformat(),
            "end_date": DATES[-1].isoformat(),
            "feature_set_version": "cust_v1",
            "strategy_type": "MultiFactor",
        })
        assert resp.status_code == 422
        assert "互斥" in resp.json()["detail"]

    def test_custom_asset_ids_wired_to_spec(self, client, monkeypatch) -> None:
        """G4 接线：body.custom_asset_ids → spec.custom_asset_ids（引擎消费点）。"""
        c, _ = client
        captured: dict = {}
        real_run = bt_routes._run_backtest

        def fake_run(catalog, spec):
            captured["custom_asset_ids"] = spec.custom_asset_ids
            captured["universe_id"] = spec.universe_id
            return "run-captured"

        monkeypatch.setattr(bt_routes, "_run_backtest", fake_run)
        try:
            resp = c.post("/api/v1/backtests", json={
                "strategy_id": "cust_strat",
                "dataset_version": "cust_ds",
                "start_date": DATES[20].isoformat(),
                "end_date": DATES[-1].isoformat(),
                "feature_set_version": "cust_v1",
                "strategy_type": "StaticTopN",
                "custom_asset_ids": list(TARGETS),
            })
            assert resp.status_code == 201, resp.text
        finally:
            monkeypatch.setattr(bt_routes, "_run_backtest", real_run)
        assert captured["custom_asset_ids"] == TARGETS
        assert captured["universe_id"] == "all"


# ── c) 保存池孤岛激活 ────────────────────────────────────────────────────


class TestSavedPoolActivation:
    def test_post_get_backtest_roundtrip(self, client) -> None:
        """POST 存 → GET 列表含它 → universe_id=custom_* 生产装配解析到同列表。"""
        c, cat = client

        created = c.post("/api/v1/datasets/universes", json={
            "name": "我的池", "asset_ids": TARGETS,
        })
        assert created.status_code == 200, created.text
        pool_id = created.json()["universe_id"]
        assert pool_id.startswith("custom_")

        listed = c.get("/api/v1/datasets/universes")
        assert listed.status_code == 200
        custom_entries = listed.json().get("custom", [])
        match = [e for e in custom_entries if e["id"] == pool_id]
        assert match, f"GET /universes 未返回保存池 {pool_id}: {custom_entries}"
        assert match[0]["asset_count"] == 3

        # 引擎解析：resolve + 生产装配回测均只含目标 3 只
        assert resolve_universe(cat, pool_id) == TARGETS
        runner = BacktestRunner(cat)
        run_id = runner.run(_spec(universe_id=pool_id))
        signal_assets = _run_assets(cat, run_id, "gold_bt_signal_details")
        assert signal_assets and signal_assets <= set(TARGETS)

    def test_missing_saved_pool_404_at_submit(self, client, monkeypatch) -> None:
        """不存在的 custom_* → 提交时 404（fail-fast，不静默回退全市场）。"""
        c, _ = client
        monkeypatch.setattr(
            bt_routes, "_run_backtest", lambda catalog, spec: "unreachable"
        )
        resp = c.post("/api/v1/backtests", json={
            "strategy_id": "cust_strat",
            "dataset_version": "cust_ds",
            "start_date": DATES[20].isoformat(),
            "end_date": DATES[-1].isoformat(),
            "feature_set_version": "cust_v1",
            "strategy_type": "StaticTopN",
            "universe_id": "custom_deadbeef",
        })
        assert resp.status_code == 404
        assert "custom_deadbeef" in resp.json()["detail"]

    def test_empty_pool_creation_rejected_422(self, client) -> None:
        c, _ = client
        resp = c.post("/api/v1/datasets/universes", json={
            "name": "空池", "asset_ids": [],
        })
        assert resp.status_code == 422


# ── d) 指数剔除仍生效（B2 遗产不回退） ──────────────────────────────────


class TestIndexExclusion:
    def test_880_index_never_enters_pool(self, catalog) -> None:
        resolved = resolve_explicit_assets(catalog, TARGETS + [INDEX_DECOY])
        assert INDEX_DECOY not in resolved
        assert set(resolved) == set(TARGETS)
