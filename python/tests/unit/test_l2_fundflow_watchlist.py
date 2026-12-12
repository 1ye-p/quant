"""Tests for L2-T1 监视池配置面 — WatchlistStore CRUD + API 端点.

覆盖：建/查/列/删 / 成员幂等添加 / 容量上限整批拒绝（G5）/ 非法
asset_id 与池名显式报错 / ensure_default_watchlist / REST 端点往返
（真实 tmp catalog，dependency override）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cquant.datahub.catalog import Catalog
from cquant.datahub.pipelines.watchlist import (
    DEFAULT_WATCHLIST,
    WatchlistStore,
    ensure_default_watchlist,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "wl_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


@pytest.fixture()
def store(catalog):
    return WatchlistStore(catalog)


# ---------------------------------------------------------------------------
# Store CRUD
# ---------------------------------------------------------------------------

class TestWatchlistStore:
    def test_create_get_list_drop(self, store):
        store.create("core", description="冰山核心池", max_members=100)
        store.create("wide")

        info = store.get("core")
        assert info is not None
        assert info["description"] == "冰山核心池"
        assert info["max_members"] == 100
        assert info["member_count"] == 0

        names = [w["name"] for w in store.list_all()]
        assert names == ["core", "wide"]

        store.drop("core")
        assert store.get("core") is None
        assert [w["name"] for w in store.list_all()] == ["wide"]

    def test_duplicate_create_rejected_exist_ok_idempotent(self, store):
        store.create("core")
        with pytest.raises(ValueError, match="已存在"):
            store.create("core")
        info = store.create("core", exist_ok=True)
        assert info["name"] == "core"

    def test_drop_missing_rejected(self, store):
        with pytest.raises(ValueError, match="不存在"):
            store.drop("ghost")

    def test_invalid_names_rejected(self, store):
        for bad in ("", "has space", "半 角+", "a;b"):
            with pytest.raises(ValueError, match="非法"):
                store.create(bad)

    def test_add_members_idempotent(self, store):
        store.create("core")
        r1 = store.add_members("core", ["SSE:600519", "SZSE:000001"])
        assert r1 == {"added": 2, "skipped_already_present": 0}
        r2 = store.add_members("core", ["SSE:600519", "SZSE:300750"])
        assert r2 == {"added": 1, "skipped_already_present": 1}
        assert store.members("core") == [
            "SSE:600519", "SZSE:000001", "SZSE:300750",
        ]

    def test_capacity_enforced_batch_rejected(self, store):
        """超容量整批拒绝（不留半批，G5）。"""
        store.create("tiny", max_members=2)
        store.add_members("tiny", ["SSE:600519"])
        with pytest.raises(ValueError, match="容量超限.*整批拒绝"):
            store.add_members("tiny", ["SZSE:000001", "SZSE:300750"])
        assert store.members("tiny") == ["SSE:600519"]  # 半批未写入

    def test_invalid_asset_id_rejected(self, store):
        store.create("core")
        for bad in ("600519", "sse:600519", "SSE:", "SSE:600519 x", ""):
            with pytest.raises(ValueError, match="asset_id.*非法"):
                store.add_members("core", [bad])

    def test_add_to_missing_watchlist_rejected(self, store):
        with pytest.raises(ValueError, match="不存在"):
            store.add_members("ghost", ["SSE:600519"])

    def test_remove_members_idempotent(self, store):
        store.create("core")
        store.add_members("core", ["SSE:600519", "SZSE:000001"])
        assert store.remove_members("core", ["SSE:600519", "SZSE:999999"]) == 1
        assert store.remove_members("core", ["SSE:600519"]) == 0
        assert store.members("core") == ["SZSE:000001"]

    def test_ensure_default_watchlist(self, catalog):
        info = ensure_default_watchlist(catalog)
        assert info["name"] == DEFAULT_WATCHLIST
        assert info["max_members"] == 300  # 侦察量级锚点
        again = ensure_default_watchlist(catalog)  # 幂等
        assert again["name"] == DEFAULT_WATCHLIST
        assert len(WatchlistStore(catalog).list_all()) == 1


# ---------------------------------------------------------------------------
# API 端点（真实 catalog + dependency override）
# ---------------------------------------------------------------------------

class TestWatchlistEndpoints:
    @pytest.fixture()
    def client(self, catalog, monkeypatch):
        import cquant.api_server.deps as deps
        from cquant.api_server.app import app

        app.dependency_overrides[deps.get_catalog] = lambda: catalog
        monkeypatch.setattr(deps, "_get_catalog", lambda: catalog)
        monkeypatch.setattr(deps, "close_catalog", lambda: False)
        with TestClient(app) as c:
            yield c
        app.dependency_overrides = {}

    def test_crud_round_trip(self, client):
        # 建池
        resp = client.post("/api/v1/datasets/watchlists", json={
            "name": "core", "description": "监视池", "max_members": 50,
        })
        assert resp.status_code == 200
        assert resp.json()["status"] == "created"

        # 重名 409
        resp = client.post("/api/v1/datasets/watchlists", json={"name": "core"})
        assert resp.status_code == 409

        # 加成员（幂等）
        resp = client.post(
            "/api/v1/datasets/watchlists/core/members",
            json={"asset_ids": ["SSE:600519", "SZSE:000001"]},
        )
        assert resp.status_code == 200
        assert resp.json()["added"] == 2
        resp = client.post(
            "/api/v1/datasets/watchlists/core/members",
            json={"asset_ids": ["SSE:600519"]},
        )
        assert resp.json()["skipped_already_present"] == 1

        # 池详情含成员数；成员列表
        assert client.get("/api/v1/datasets/watchlists/core").json()[
            "watchlist"
        ]["member_count"] == 2
        assert client.get("/api/v1/datasets/watchlists/core/members").json()[
            "asset_ids"
        ] == ["SSE:600519", "SZSE:000001"]

        # 列表
        listing = client.get("/api/v1/datasets/watchlists").json()["watchlists"]
        assert [w["name"] for w in listing] == ["core"]

        # 移除 + 删池
        resp = client.request(
            "DELETE", "/api/v1/datasets/watchlists/core/members",
            json={"asset_ids": ["SSE:600519"]},
        )
        assert resp.json()["removed"] == 1
        assert client.delete("/api/v1/datasets/watchlists/core").json()[
            "status"
        ] == "dropped"
        assert client.get("/api/v1/datasets/watchlists/core").status_code == 404

    def test_missing_pool_404(self, client):
        assert client.get("/api/v1/datasets/watchlists/ghost").status_code == 404
        assert client.get(
            "/api/v1/datasets/watchlists/ghost/members"
        ).status_code == 404

    def test_invalid_asset_id_422(self, client):
        client.post("/api/v1/datasets/watchlists", json={"name": "core"})
        resp = client.post(
            "/api/v1/datasets/watchlists/core/members",
            json={"asset_ids": ["600519"]},
        )
        assert resp.status_code == 422
        assert "asset_id" in resp.json()["detail"]

    def test_capacity_422(self, client):
        client.post(
            "/api/v1/datasets/watchlists", json={"name": "tiny", "max_members": 1}
        )
        resp = client.post(
            "/api/v1/datasets/watchlists/tiny/members",
            json={"asset_ids": ["SSE:600519", "SZSE:000001"]},
        )
        assert resp.status_code == 422
        assert "容量超限" in resp.json()["detail"]
