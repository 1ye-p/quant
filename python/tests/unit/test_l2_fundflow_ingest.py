"""Tests for L2-T1 fundflow_ingest 管道 — mock 端到端（G3）/ dry-run /
监视池范围 / 增量锚独立 / 配额闸门 / API 端点.

G3 端到端（mock）：ingest → lake 分区落盘 → 视图可查 → (asset_id, ts)
与 prices 可 join——全链在独立 tmp catalog + tmp lake 上验证，不触生产。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi.testclient import TestClient

from cquant.core.enums import Exchange
from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors.ifind_http_connector import (
    IFindMockClient,
    IFindQuotaExhaustedError,
)
from cquant.datahub.lake.writer import LakeWriter
from cquant.datahub.pipelines.fundflow_ingest import run_fundflow_ingest
from cquant.datahub.pipelines.minute_ingest import run_minute_ingest
from cquant.datahub.pipelines.watchlist import (
    WatchlistStore,
    ensure_default_watchlist,
)
from cquant.market_calendar.service import MarketCalendarService

_REPO_ROOT = Path(__file__).resolve().parents[3]

_SVC = MarketCalendarService()
# 2024-03-04(一) ~ 03-08(五)：连续 5 个交易日，无法定假日
_WINDOW = (date(2024, 3, 4), date(2024, 3, 8))
_TRADING_DAYS = _SVC.trading_days(_WINDOW[0], _WINDOW[1], Exchange.SSE)
_SYMBOLS = ["SSE:600000", "SZSE:300001"]


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "ff_ingest_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


def _ingest_ff(catalog, tmp_path, **kw) -> dict:
    defaults = dict(
        start=_WINDOW[0],
        end=_WINDOW[1],
        freq="1m",
        symbols=list(_SYMBOLS),
        mock=True,
        lake_root=str(tmp_path / "lake"),
    )
    defaults.update(kw)
    return run_fundflow_ingest(catalog, **defaults)


def _ingest_prices(catalog, tmp_path, **kw) -> dict:
    defaults = dict(
        start=_WINDOW[0],
        end=_WINDOW[1],
        freq="1m",
        symbols=list(_SYMBOLS),
        mock=True,
        lake_root=str(tmp_path / "lake"),
    )
    defaults.update(kw)
    return run_minute_ingest(catalog, **defaults)


# ---------------------------------------------------------------------------
# G3 端到端（mock）：ingest → 湖 → 视图 → 与 prices join
# ---------------------------------------------------------------------------

class TestG3EndToEnd:
    def test_full_chain_report_partition_view_join(self, catalog, tmp_path):
        """G3 验收主断言：一条链打穿 ingest → 分区 → 视图 → join。"""
        report = _ingest_ff(catalog, tmp_path)

        assert report["status"] == "completed"
        assert report["mode"] == "mock"
        assert report["dataset"] == "fundflow"
        expected_rows = len(_SYMBOLS) * len(_TRADING_DAYS) * 240
        assert report["rows_written"] == expected_rows
        assert report["months"] == [{
            "year": 2024, "month": 3,
            "assets": 2,
            "rows_written": expected_rows,
            "partition": "fundflow/freq=1m/year=2024/month=03",
        }]
        assert report["views"] == {"1m": True}

        # 1) 湖分区落盘（hive 布局）
        part = (
            tmp_path / "lake" / "silver" / "fundflow" / "freq=1m"
            / "year=2024" / "month=03" / "data.parquet"
        )
        assert part.exists()
        stored = pl.read_parquet(part)
        assert stored.height == expected_rows

        # 2) manifest 血缘（dataset 列正确）
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        rows = writer.manifest_rows("1m", dataset="fundflow")
        assert rows[0]["row_count"] == expected_rows
        assert rows[0]["trade_dates"] == len(_TRADING_DAYS)

        # 3) 视图可查（统一查询接口）
        n = catalog.query(
            "SELECT COUNT(*) AS n FROM silver_fundflow_1min"
        ).item(0, "n")
        assert n == expected_rows

        # 4) 与 prices 可 join（(asset_id, ts) 键对齐）
        _ingest_prices(catalog, tmp_path)
        joined = catalog.query(
            "SELECT COUNT(*) AS n FROM silver_prices_1min p "
            "JOIN silver_fundflow_1min f USING (asset_id, ts)"
        ).item(0, "n")
        assert joined == expected_rows  # 两数据集键完全一致

        # join 后的指标面抽查（M1/M2 消费形态）
        sample = catalog.query(
            "SELECT p.close, f.large_amt_timeline, f.active_buy_large_amount "
            "FROM silver_prices_1min p "
            "JOIN silver_fundflow_1min f USING (asset_id, ts) LIMIT 1"
        )
        row = sample.to_dicts()[0]
        assert row["close"] is not None
        assert row["large_amt_timeline"] is not None

    def test_idempotent_rerun_and_independent_anchor(self, catalog, tmp_path):
        """fundflow 锚独立 + 同窗口重跑 up_to_date 零重复。"""
        _ingest_ff(catalog, tmp_path)
        # prices 推进到 4 月（fundflow 锚不受 prices 影响）
        _ingest_prices(
            catalog, tmp_path,
            start=date(2024, 4, 1), end=date(2024, 4, 30),
        )
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        assert writer.max_trade_date("1m") == date(2024, 4, 30)
        assert writer.max_trade_date("1m", dataset="fundflow") == _WINDOW[1]

        report2 = _ingest_ff(catalog, tmp_path)
        assert report2["status"] == "up_to_date"
        assert report2["anchor"] == str(_WINDOW[1])
        n = catalog.query(
            "SELECT COUNT(*) AS n FROM silver_fundflow_1min"
        ).item(0, "n")
        assert n == len(_SYMBOLS) * len(_TRADING_DAYS) * 240  # 无重复

    def test_incremental_append_next_month(self, catalog, tmp_path):
        _ingest_ff(catalog, tmp_path)
        report2 = _ingest_ff(
            catalog, tmp_path,
            start=date(2024, 4, 1), end=date(2024, 4, 30),
        )
        assert report2["status"] == "completed"
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        partitions = writer.manifest_rows("1m", dataset="fundflow")
        assert [(r["year"], r["month"]) for r in partitions] == [
            (2024, 3), (2024, 4),
        ]
        assert writer.max_trade_date("1m", dataset="fundflow") == date(2024, 4, 30)


# ---------------------------------------------------------------------------
# dry-run（双口径配额当量 = V1 裁决输入）
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_report_without_writing(self, catalog, tmp_path):
        report = _ingest_ff(catalog, tmp_path, dry_run=True)

        assert report["status"] == "dry_run"
        assert report["rows_written"] == 0
        expected = len(_SYMBOLS) * len(_TRADING_DAYS) * 240
        assert report["estimated_rows_total"] == expected
        assert report["estimated_quota_weeks_by_rows"] == round(
            expected / 150_000_000, 2
        )
        # 指标×行口径（×25）：全市场 vs 池化的升级决策输入
        assert report["estimated_quota_weeks_by_indicators_times_rows"] == round(
            expected * 25 / 150_000_000, 2
        )
        assert "dataVol 口径未知" in report["datavol_basis_note"]

        assert not (tmp_path / "lake").exists()  # 零写盘
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        assert writer.manifest_rows("1m", dataset="fundflow") == []


# ---------------------------------------------------------------------------
# 监视池范围（scope 两档）
# ---------------------------------------------------------------------------

class TestWatchlistScope:
    def test_scope_watchlist_resolves_members(self, catalog, tmp_path):
        store = WatchlistStore(catalog)
        store.create("core")
        store.add_members("core", ["SSE:600519"])

        report = _ingest_ff(
            catalog, tmp_path, scope="watchlist", watchlist_name="core",
            symbols=None,
        )
        assert report["status"] == "completed"
        assert report["scope_resolved_via"] == "watchlist:core"
        assert report["symbols"] == 1
        assets = catalog.query(
            "SELECT COUNT(DISTINCT asset_id) AS n FROM silver_fundflow_1min"
        ).item(0, "n")
        assert assets == 1

    def test_missing_watchlist_explicit_error(self, catalog, tmp_path):
        with pytest.raises(ValueError, match="监视池 'nope' 不存在"):
            _ingest_ff(catalog, tmp_path, watchlist_name="nope", symbols=None)

    def test_empty_watchlist_explicit_error(self, catalog, tmp_path):
        ensure_default_watchlist(catalog)  # 池存在但为空
        with pytest.raises(ValueError, match="监视池 'default' 为空"):
            _ingest_ff(catalog, tmp_path, symbols=None)

    def test_symbols_override_scope(self, catalog, tmp_path):
        ensure_default_watchlist(catalog)
        report = _ingest_ff(catalog, tmp_path, symbols=["SSE:600000"])
        assert report["scope_resolved_via"] == "explicit symbols"
        assert report["symbols"] == 1


# ---------------------------------------------------------------------------
# G5：显式失败
# ---------------------------------------------------------------------------

class TestExplicitFailures:
    def test_quota_gate_blocks_before_fetch(self, catalog, tmp_path):
        client = IFindMockClient(
            quota_budget=100,  # 远小于 2 股 × 5 日 × 240 = 2400 行
            trading_days=_TRADING_DAYS,
        )
        with pytest.raises(IFindQuotaExhaustedError, match="配额预算闸门"):
            _ingest_ff(catalog, tmp_path, client=client)
        assert not (tmp_path / "lake").exists()

    def test_no_trading_days_explicit_error(self, catalog, tmp_path):
        with pytest.raises(ValueError, match="无交易日"):
            _ingest_ff(
                catalog, tmp_path,
                start=date(2024, 3, 9), end=date(2024, 3, 10),  # 周末
            )

    def test_invalid_params(self, catalog, tmp_path):
        with pytest.raises(ValueError, match="start=.* > end"):
            _ingest_ff(catalog, tmp_path, start=date(2024, 4, 1), end=date(2024, 3, 1))
        with pytest.raises(ValueError, match="不支持"):
            _ingest_ff(catalog, tmp_path, freq="2m")
        with pytest.raises(ValueError, match="scope 'market' 非法"):
            _ingest_ff(catalog, tmp_path, scope="market")


# ---------------------------------------------------------------------------
# API 端点（POST /datasets/fundflow-ingest）
# ---------------------------------------------------------------------------

class TestFundFlowIngestEndpoint:
    @pytest.fixture()
    def client(self, monkeypatch):
        import cquant.api_server.deps as deps
        from cquant.api_server.app import app

        cat = MagicMock()
        cat.query.return_value = pl.DataFrame()
        cat.execute.return_value = None
        app.dependency_overrides[deps.get_catalog] = lambda: cat
        monkeypatch.setattr(deps, "_get_catalog", lambda: cat)
        monkeypatch.setattr(deps, "close_catalog", lambda: False)
        with TestClient(app) as c:
            yield c
        app.dependency_overrides = {}

    def test_invalid_date_422(self, client):
        resp = client.post("/api/v1/datasets/fundflow-ingest", json={
            "start": "not-a-date", "end": "2024-03-08",
        })
        assert resp.status_code == 422
        assert "日期格式非法" in resp.json()["detail"]

    def test_invalid_freq_422(self, client):
        resp = client.post("/api/v1/datasets/fundflow-ingest", json={
            "start": "2024-03-04", "end": "2024-03-08", "freq": "2m",
        })
        assert resp.status_code == 422
        assert "freq 非法" in resp.json()["detail"]

    def test_invalid_scope_422(self, client):
        resp = client.post("/api/v1/datasets/fundflow-ingest", json={
            "start": "2024-03-04", "end": "2024-03-08", "scope": "market",
        })
        assert resp.status_code == 422
        assert "scope 非法" in resp.json()["detail"]

    def test_valid_dispatches_job(self, client, monkeypatch):
        captured: dict = {}

        def _fake_run(catalog, **kw):
            captured.update(kw)
            return {"status": "completed", "rows_written": 42}

        monkeypatch.setattr(
            "cquant.datahub.pipelines.fundflow_ingest.run_fundflow_ingest",
            _fake_run,
        )
        resp = client.post("/api/v1/datasets/fundflow-ingest", json={
            "start": "2024-03-04", "end": "2024-03-08",
            "scope": "watchlist", "watchlist": "core", "mock": True,
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "running"
        assert body["scope"] == "watchlist"
        assert body["job_id"]
        assert captured["scope"] == "watchlist"
        assert captured["watchlist_name"] == "core"
        assert captured["mock"] is True
