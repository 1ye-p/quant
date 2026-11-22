"""S1-T5: idx_* 指数池修复测试（G5）。

覆盖：
1. resolve_universe index 分支不再静默回退全市场——表缺失/空 → 显式
   ValueError 带导入指引（此前 ``except: return None`` = 静默全市场）。
2. API 提交期 422（缺成分股数据时 fail-fast，不进异步 job 才失败）。
3. GET /datasets/universes idx_* 条目带 data_available。
4. GET /factors/coverage 覆盖诊断 + /factors 预览尊重日期参数。
"""
from __future__ import annotations

import datetime as dt
import json
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from cquant.backtest_vector.universe import resolve_universe
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_catalog(tmp_path, with_constituents: str = "missing") -> Catalog:
    """真实 Catalog + 文件型 DuckDB（MagicMock 复现不了真实 query 链路）。

    with_constituents: 'missing' 表不建 | 'empty' 建表 0 行 | 'populated' 建表插数
    """
    cat = Catalog(db_path=tmp_path / "idx_universe.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    # 行情：BreakoutPullback 需 min_list_days+60=180 行历史才会评估
    rows = []
    for a in ["SSE:600000", "SSE:600036"]:
        for i in range(200):
            d = date(2023, 6, 1) + timedelta(days=i)
            close = 10.0 + (i % 5) * 0.1
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": close * 0.99, "high": close * 1.02, "low": close * 0.98,
                "close": close, "volume": 1e6, "amount": close * 1e6,
                "adj_factor": 1.0, "adj_close": close, "is_suspended": False,
                "source": "test",
            })
    df = pl.DataFrame(rows)
    conn = cat._get_conn()
    conn.register("_s", df.to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, adj_factor, adj_close, is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, adj_factor, adj_close, is_suspended, source FROM _s"
    )
    conn.unregister("_s")

    if with_constituents in ("empty", "populated"):
        cat.execute(
            "CREATE TABLE meta_index_constituents "
            "(index_code VARCHAR, asset_id VARCHAR, entry_date DATE, is_current BOOLEAN)"
        )
    if with_constituents == "populated":
        cat.executemany(
            "INSERT INTO meta_index_constituents VALUES (?,?,?,?)",
            [("000300", "SSE:600000", dt.date(2020, 1, 1), True),
             ("000300", "SSE:600036", dt.date(2020, 1, 1), True)],
        )
    return cat


class TestResolveUniverseIndex:
    def test_missing_table_raises_with_guidance(self, tmp_path) -> None:
        cat = _make_catalog(tmp_path, "missing")
        with pytest.raises(ValueError, match="成分股数据未导入"):
            resolve_universe(cat, "idx_hs300")

    def test_empty_table_raises_with_guidance(self, tmp_path) -> None:
        cat = _make_catalog(tmp_path, "empty")
        with pytest.raises(ValueError, match="成分股数据未导入"):
            resolve_universe(cat, "idx_hs300")

    def test_populated_returns_assets(self, tmp_path) -> None:
        cat = _make_catalog(tmp_path, "populated")
        resolved = resolve_universe(cat, "idx_hs300")
        assert set(resolved) == {"SSE:600000", "SSE:600036"}

    def test_no_silent_fallback_left_in_index_branch(self) -> None:
        """验收门禁：index 分支不得再有 ``except ...: return None``。"""
        import inspect
        from cquant.backtest_vector import universe as uni

        src = inspect.getsource(uni.resolve_universe)
        idx_block = src.split('if preset["type"] == "index":')[1].split("\n    return None")[0]
        assert "return None" not in idx_block
        assert "成分股数据未导入" in idx_block


class TestApiIdxUniverse:
    @pytest.fixture()
    def client_factory(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CQUANT_API_KEY", "")
        monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")

        def _make(with_constituents: str = "missing"):
            cat = _make_catalog(tmp_path / with_constituents, with_constituents)
            cfg = json.dumps({"strategy_type": "BreakoutPullback", "max_positions": 5})
            cat.execute(
                "INSERT INTO meta_strategy_configs "
                "(strategy_id, config_text, parsed_config, created_at, updated_at) "
                "VALUES ('breakout_idx', ?, ?::JSON, now(), now())",
                [cfg, cfg],
            )
            import cquant.api_server.deps as deps
            from cquant.api_server.app import app
            from fastapi.testclient import TestClient

            app.dependency_overrides[deps.get_catalog] = lambda: cat
            return cat, TestClient(app)

        yield _make
        import cquant.api_server.deps as deps
        from cquant.api_server.app import app
        app.dependency_overrides.pop(deps.get_catalog, None)

    def test_missing_constituents_422(self, client_factory) -> None:
        _, client = client_factory("missing")
        resp = client.post("/api/v1/backtests", json={
            "strategy_id": "breakout_idx", "strategy_type": "BreakoutPullback",
            "start_date": "2023-10-01", "end_date": "2023-12-01",
            "universe_id": "idx_hs300", "dataset_version": "t",
        })
        assert resp.status_code == 422
        assert "成分股数据未导入" in resp.json()["detail"]
        assert "all/sse/szse" in resp.json()["detail"]

    def test_empty_constituents_422(self, client_factory) -> None:
        _, client = client_factory("empty")
        resp = client.post("/api/v1/backtests", json={
            "strategy_id": "breakout_idx", "strategy_type": "BreakoutPullback",
            "start_date": "2023-10-01", "end_date": "2023-12-01",
            "universe_id": "idx_hs300", "dataset_version": "t",
        })
        assert resp.status_code == 422

    def test_populated_accepted(self, client_factory) -> None:
        _, client = client_factory("populated")
        resp = client.post("/api/v1/backtests", json={
            "strategy_id": "breakout_idx", "strategy_type": "BreakoutPullback",
            "start_date": "2023-10-01", "end_date": "2023-12-01",
            "universe_id": "idx_hs300", "dataset_version": "t",
        })
        assert resp.status_code == 201

    def test_universes_endpoint_data_available(self, client_factory) -> None:
        _, client = client_factory("populated")
        body = client.get("/api/v1/datasets/universes").json()
        by_id = {e["id"]: e for e in body["predefined"]}
        assert by_id["idx_hs300"]["data_available"] is True
        assert by_id["idx_hs300"]["asset_count"] == 2
        assert by_id["idx_zz500"]["data_available"] is False
        assert by_id["all"].get("data_available") is None  # 非 idx 条目不带该键


class TestFactorCoverage:
    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CQUANT_API_KEY", "")
        monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
        cat = _make_catalog(tmp_path, "missing")
        rows = [
            ("fs_t", "SSE:600000", date(2024, 1, 1) + timedelta(days=i), "ret_20d", 0.01)
            for i in range(10)
        ]
        conn = cat._get_conn()
        df = pl.DataFrame(
            {"fsv": [r[0] for r in rows], "a": [r[1] for r in rows],
             "d": [r[2] for r in rows], "f": [r[3] for r in rows],
             "v": [r[4] for r in rows]},
            schema={"fsv": pl.Utf8, "a": pl.Utf8, "d": pl.Date, "f": pl.Utf8, "v": pl.Float64},
        )
        conn.register("_f", df.to_arrow())
        conn.execute(
            "INSERT INTO gold_factor_values "
            "(feature_set_version, asset_id, trade_date, factor_name, value) "
            "SELECT fsv, a, d, f, v FROM _f"
        )
        conn.unregister("_f")

        import cquant.api_server.deps as deps
        from cquant.api_server.app import app
        from fastapi.testclient import TestClient

        app.dependency_overrides[deps.get_catalog] = lambda: cat
        with TestClient(app) as c:
            yield c
        app.dependency_overrides.pop(deps.get_catalog, None)

    def test_coverage_returns_stats(self, client) -> None:
        body = client.get(
            "/api/v1/factors/coverage",
            params={"factor_name": "ret_20d", "feature_set_version": "fs_t"},
        ).json()
        assert body["rows"] == 10
        assert body["distinct_dates"] == 10
        assert body["assets"] == 1
        assert body["min_date"] is not None and body["max_date"] is not None

    def test_coverage_unknown_factor_404(self, client) -> None:
        resp = client.get(
            "/api/v1/factors/coverage", params={"factor_name": "nope"})
        assert resp.status_code == 404

    def test_preview_respects_date_params(self, client) -> None:
        all_items = client.get("/api/v1/factors", params={"factor_name": "ret_20d"}).json()["items"]
        assert len(all_items) == 10
        window = client.get(
            "/api/v1/factors",
            params={"factor_name": "ret_20d", "start_date": "2024-01-01",
                    "end_date": "2024-01-05"},
        ).json()["items"]
        assert len(window) == 5
