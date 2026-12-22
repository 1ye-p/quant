"""Route-level regression tests for POST /factors/analytics/factor-correlation.

Q1 (2026-12-10): mypy attr-defined caught a real bug — the endpoint called
``polars.Series.corr()`` which does not exist; any request with two distinct
factors and >= 10 joint observations raised AttributeError (HTTP 500).
Fixed by switching to the ``pl.corr`` expression. These tests pin the fix.

Uses a tmp catalog (never the production one) per test discipline.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
from cquant.api_server.app import app
from cquant.datahub.catalog import Catalog


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(tmp_path / "catalog.duckdb")
    cat.initialize()
    return cat


@pytest.fixture()
def client(catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    monkeypatch.setattr(deps, "_get_catalog", lambda: catalog)
    monkeypatch.setattr(deps, "close_catalog", lambda: False)
    app.dependency_overrides[deps.get_catalog] = lambda: catalog
    with TestClient(app) as c:
        yield c
    app.dependency_overrides = {}


def _seed_factor_values(catalog: Catalog, version: str = "v1") -> None:
    """Seed two perfectly correlated factors over 12 (asset, date) rows.

    Schema (sql/duckdb/gold.sql): 6 列，asof_ts 有默认值 —— 显式列名插入。
    """
    dates = [f"2024-01-{d:02d}" for d in range(1, 7)]  # 6 days x 2 assets = 12 rows
    for d in dates:
        for i, asset in enumerate(("SSE:600000", "SSE:600036")):
            x = float(i + 1) + (int(d[-2:]) % 7)  # varied values, same for both factors
            catalog.execute(
                "INSERT INTO gold_factor_values "
                "(feature_set_version, factor_name, trade_date, asset_id, value) "
                "VALUES (?, ?, ?, ?, ?)",
                (version, "f1", d, asset, x),
            )
            catalog.execute(
                "INSERT INTO gold_factor_values "
                "(feature_set_version, factor_name, trade_date, asset_id, value) "
                "VALUES (?, ?, ?, ?, ?)",
                (version, "f2", d, asset, 2.0 * x + 1.0),  # perfectly correlated
            )


class TestFactorCorrelation:
    def test_two_factors_correlation_200(self, client: TestClient, catalog: Catalog):
        """Regression (Q1 real bug): f1≠f2 with ≥10 obs previously 500'd."""
        _seed_factor_values(catalog)
        resp = client.post(
            "/api/v1/factors/analytics/factor-correlation",
            json={
                "factor_names": ["f1", "f2"],
                "feature_set_version": "v1",
                "start_date": "2024-01-01",
                "end_date": "2024-01-31",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["factors"] == ["f1", "f2"]
        by_pair = {(m["factor_a"], m["factor_b"]): m["correlation"] for m in body["matrix"]}
        assert by_pair[("f1", "f1")] == 1.0
        assert by_pair[("f2", "f2")] == 1.0
        # f2 = 2*f1+1 → perfectly correlated
        assert abs(by_pair[("f1", "f2")] - 1.0) < 1e-9

    def test_single_factor_returns_error_payload(self, client: TestClient, catalog: Catalog):
        """Error path: <2 factors is a 200 with an explicit error payload (existing contract)."""
        _seed_factor_values(catalog)
        resp = client.post(
            "/api/v1/factors/analytics/factor-correlation",
            json={"factor_names": ["f1"], "feature_set_version": "v1"},
        )
        assert resp.status_code == 200
        assert "error" in resp.json()
        assert resp.json()["matrix"] == []


class TestQuickCorrelation:
    """Q2-1 (2026-12-18): 注解棘轮翻出 /factors/correlation 的同型漏网 bug。

    ``_compute_correlation_sync`` 调 ``polars.Series.corr()``（不存在）——
    Q1 只修了 /analytics/factor-correlation，本端点漏网：两个已物化因子 +
    ≥10 联合观测即 AttributeError → 500。修复同型（``pl.corr`` 表达式）。
    """

    def test_two_factors_quick_correlation_200(self, client: TestClient, catalog: Catalog):
        _seed_factor_values(catalog)
        resp = client.post(
            "/api/v1/factors/correlation",
            json={"factors": ["f1", "f2"], "feature_set_version": "v1"},
        )
        assert resp.status_code == 200
        body = resp.json()
        matrix = body["correlation_matrix"]
        assert set(matrix) == {"f1", "f2"}
        assert matrix["f1"]["f1"] == 1.0
        # f2 = 2*f1+1 → perfectly correlated（修复前此处 500）
        assert abs(matrix["f1"]["f2"] - 1.0) < 1e-9
        # |r|>0.7 → 高相关 warning（每对一条）
        assert any("f1" in w and "f2" in w for w in body["warnings"])

    def test_quick_correlation_version_autodetect(self, client: TestClient, catalog: Catalog):
        """feature_set_version 留空 → 自动取最新版本（现有契约）。"""
        _seed_factor_values(catalog, version="v1")
        _seed_factor_values(catalog, version="v2")
        resp = client.post(
            "/api/v1/factors/correlation",
            json={"factors": ["f1", "f2"], "feature_set_version": ""},
        )
        assert resp.status_code == 200
        assert resp.json()["correlation_matrix"] != {}
