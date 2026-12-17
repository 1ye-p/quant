"""Tests for minute_ingest 管道 — mock 端到端 / dry-run / 增量锚 / 配额闸门（T1-A）.

mock 模式覆盖全部代码路径（connector → lake writer → DuckDB 视图 → 查询）；
真实模式无凭证时显式 RuntimeError（G5）。测试用独立 tmp catalog，
不触碰生产 data/catalog.duckdb。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi.testclient import TestClient

from cquant.core.enums import AssetClass, AssetStatus, Currency, Exchange
from cquant.core.types import Asset
from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors.ifind_http_connector import (
    IFindMockClient,
    IFindQuotaExhaustedError,
)
from cquant.datahub.lake.writer import LakeWriter
from cquant.datahub.pipelines.minute_ingest import (
    _derive_limit_columns,
    round_limit_price,
    run_minute_ingest,
)
from cquant.market_calendar.service import MarketCalendarService

_REPO_ROOT = Path(__file__).resolve().parents[3]

_SVC = MarketCalendarService()
# 2024-03-04(一) ~ 03-08(五)：连续 5 个交易日，无法定假日
_WINDOW = (date(2024, 3, 4), date(2024, 3, 8))
_TRADING_DAYS = _SVC.trading_days(_WINDOW[0], _WINDOW[1], Exchange.SSE)
_SYMBOLS = ["SSE:600000", "SZSE:300001"]  # 主板 ±10% / 创业板 ±20%


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "minute_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


def _ingest(catalog, tmp_path, **kw) -> dict:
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


def _limit_asset(asset_id: str) -> Asset:
    """与管道 ``_derive_limit_columns`` 内部同构的 Asset 构造（查 rules 层乘数用）。"""
    exchange, _, symbol = asset_id.partition(":")
    return Asset(
        asset_id=asset_id,
        symbol=symbol,
        exchange=Exchange(exchange),
        asset_class=AssetClass.EQUITY,
        currency=Currency.CNY,
        status=AssetStatus.ACTIVE,
    )


# ---------------------------------------------------------------------------
# mock 端到端：connector → lake → 视图 → 查询
# ---------------------------------------------------------------------------

class TestMockEndToEnd:
    def test_full_pipeline_report_and_rows(self, catalog, tmp_path):
        report = _ingest(catalog, tmp_path)

        assert report["status"] == "completed"
        assert report["mode"] == "mock"
        expected_rows = len(_SYMBOLS) * len(_TRADING_DAYS) * 240
        assert report["rows_written"] == expected_rows
        assert len(report["months"]) == 1
        assert report["months"][0]["year"] == 2024
        assert report["months"][0]["month"] == 3
        assert report["views"] == {"1m": True}

        # 视图查询：行数 + 资产数（统一查询接口）
        n = catalog.query("SELECT COUNT(*) AS n FROM silver_prices_1min").item(0, "n")
        assert n == expected_rows
        assets = catalog.query(
            "SELECT COUNT(DISTINCT asset_id) AS n FROM silver_prices_1min"
        ).item(0, "n")
        assert assets == 2

        # manifest 血缘
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        rows = writer.manifest_rows("1m")
        assert len(rows) == 1
        assert rows[0]["row_count"] == expected_rows
        assert rows[0]["trade_dates"] == len(_TRADING_DAYS)

    def test_limit_columns_precomputed_from_rules(self, catalog, tmp_path):
        """limit_up/limit_down 由 rules 层派生：主板 ±10%、创业板 ±20%。

        非首日 limit 可从已落盘的前一日收盘**精确**推导（rules 层语义源，
        撮合只比较——R0-G1）；日内恒定；lookback 保证首日也有值。
        """
        _ingest(catalog, tmp_path)
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        writer.ensure_lake_views(freqs=("1m",))

        df = catalog.query(
            "SELECT asset_id, CAST(ts AS DATE) AS d, close, limit_up, limit_down "
            "FROM silver_prices_1min ORDER BY asset_id, ts"
        ).to_pandas()
        for asset_id in _SYMBOLS:
            sub = df[df["asset_id"] == asset_id]
            assert sub["limit_up"].notna().all()
            assert sub["limit_down"].notna().all()
            # 日内恒定（当日成立的 limit 价；跨日值可能碰撞，不要求互异）
            assert sub.groupby("d")["limit_up"].nunique().eq(1).all()
            assert sub.groupby("d")["limit_down"].nunique().eq(1).all()
            daily_close = sub.groupby("d")["close"].last()
            days = sorted(daily_close.index)
            for prev_d, d in zip(days[:-1], days[1:]):
                pc = float(daily_close[prev_d])  # DECIMAL(18,6) → Decimal → float
                day_rows = sub[sub["d"] == d]
                up_vals = [float(x) for x in day_rows["limit_up"].unique()]
                down_vals = [float(x) for x in day_rows["limit_down"].unique()]
                # 期望值与管道同源（D1 根因收口）：乘数取 rules 层精确 Decimal
                # （R0-G1 唯一语义源），舍入共用 round_limit_price（HALF_UP）。
                # 禁止 float 字面量构造乘数——2-1.10=0.8999999999999999 会在
                # .xx5 边界（prev_close 末位 5 美分）与管道差 0.01。
                lower, upper = _SVC.price_limit(_limit_asset(asset_id), d)
                exp_up = float(round_limit_price(Decimal(str(pc)) * upper))
                exp_down = float(round_limit_price(Decimal(str(pc)) * lower))
                assert up_vals == pytest.approx([exp_up], abs=0.006)
                assert down_vals == pytest.approx([exp_down], abs=0.006)

    def test_limit_rounding_half_up_at_cent_boundary(self):
        """.xx5 精确边界专测：A 股限价=四舍五入（ROUND_HALF_UP）。

        prev_close 末位 5 美分 → ×(1±10%) 恰落半分边界（14.35×1.10=15.785）。
        D1 flake 根因锚点，三种实现必须区分：
        - 交易所语义（本测断言）：15.785 → 15.79；19.305 → 19.31
        - HALF_EVEN（quantize 默认，修复前管道）：→ 15.78 / 19.30
        - float 毒化乘数（修复前测试 2-1.10）：down 侧 15.7949999… → 15.79↓
        确定性构造（不经 mock hash），首日 limit 显式 NULL（G5）。
        """
        bars = pl.DataFrame(
            {
                "asset_id": ["SSE:600000"] * 4 + ["SSE:600519"] * 4,
                "ts": [
                    datetime(2024, 3, 4, 9, 31),
                    datetime(2024, 3, 4, 14, 59),
                    datetime(2024, 3, 5, 9, 31),
                    datetime(2024, 3, 5, 14, 59),
                ]
                * 2,
                "close": [14.34, 14.35, 14.40, 14.40, 17.54, 17.55, 17.60, 17.60],
            },
            schema={"asset_id": pl.Utf8, "ts": pl.Datetime("us"), "close": pl.Float64},
        )
        out = _derive_limit_columns(bars, _SVC)

        day1 = out.filter(pl.col("ts").dt.date() == date(2024, 3, 4))
        assert day1["limit_up"].is_null().all()  # 首日无 prev_close → 显式 NULL
        assert day1["limit_down"].is_null().all()

        day2 = out.filter(pl.col("ts").dt.date() == date(2024, 3, 5))
        # 14.35 → up 15.785 / down 12.915（HALF_UP → 15.79 / 12.92；
        # HALF_EVEN 会给 15.78——up 侧钉死舍入模式）
        a = day2.filter(pl.col("asset_id") == "SSE:600000")
        assert a["limit_up"].unique().to_list() == pytest.approx([15.79], abs=1e-9)
        assert a["limit_down"].unique().to_list() == pytest.approx([12.92], abs=1e-9)
        # 17.55 → up 19.305 / down 15.795（HALF_UP → 19.31 / 15.80；
        # HALF_EVEN 会给 19.30）
        b = day2.filter(pl.col("asset_id") == "SSE:600519")
        assert b["limit_up"].unique().to_list() == pytest.approx([19.31], abs=1e-9)
        assert b["limit_down"].unique().to_list() == pytest.approx([15.80], abs=1e-9)

    def test_idempotent_rerun_up_to_date(self, catalog, tmp_path):
        """增量锚：重跑同窗口 → up_to_date，零重复写入。"""
        _ingest(catalog, tmp_path)
        report2 = _ingest(catalog, tmp_path)
        assert report2["status"] == "up_to_date"
        assert report2["anchor"] == str(_WINDOW[1])

        n = catalog.query("SELECT COUNT(*) AS n FROM silver_prices_1min").item(0, "n")
        expected_rows = len(_SYMBOLS) * len(_TRADING_DAYS) * 240
        assert n == expected_rows  # 无重复

    def test_incremental_append_next_window(self, catalog, tmp_path):
        """跨月追加：3 月 + 4 月 → 两个月分区，锚推进。"""
        _ingest(catalog, tmp_path)
        report2 = _ingest(
            catalog, tmp_path,
            start=date(2024, 4, 1), end=date(2024, 4, 30),
        )
        assert report2["status"] == "completed"
        assert report2["anchor"] == str(_WINDOW[1])

        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        partitions = writer.manifest_rows("1m")
        assert [(r["year"], r["month"]) for r in partitions] == [(2024, 3), (2024, 4)]
        assert writer.max_trade_date("1m") == date(2024, 4, 30)


# ---------------------------------------------------------------------------
# dry-run
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_reports_without_writing(self, catalog, tmp_path):
        report = _ingest(catalog, tmp_path, dry_run=True)

        assert report["status"] == "dry_run"
        assert report["mode"] == "mock"
        assert report["rows_written"] == 0
        expected = len(_SYMBOLS) * len(_TRADING_DAYS) * 240
        assert report["estimated_rows_total"] == expected
        assert report["months"] == [{
            "year": 2024, "month": 3,
            "trading_days": len(_TRADING_DAYS),
            "assets": 2,
            "estimated_rows": expected,
            "commands": 1,
        }]
        assert report["estimated_quota_weeks"] == round(expected / 150_000_000, 2)

        # 零写盘：湖目录不存在
        assert not (tmp_path / "lake").exists()
        # 零 manifest
        writer = LakeWriter(catalog, lake_root=tmp_path / "lake")
        assert writer.manifest_rows("1m") == []


# ---------------------------------------------------------------------------
# G5：无凭证显式报错 + 配额闸门
# ---------------------------------------------------------------------------

class TestExplicitFailures:
    def test_no_credentials_runtime_error(self, catalog, tmp_path, monkeypatch):
        monkeypatch.delenv("CQUANT_IFIND_REFRESH_TOKEN", raising=False)
        monkeypatch.delenv("IFIND_REFRESH_TOKEN", raising=False)
        monkeypatch.delenv("CQUANT_IFIND_MOCK", raising=False)
        with pytest.raises(RuntimeError, match="CQUANT_IFIND_REFRESH_TOKEN"):
            _ingest(catalog, tmp_path, mock=False)

    def test_quota_gate_blocks_before_fetch(self, catalog, tmp_path):
        """配额闸门：预算 < 单命令预估 → IFindQuotaExhaustedError，零写入。"""
        client = IFindMockClient(
            quota_budget=100,  # 远小于 2 股 × 5 日 × 240 = 2400 行
            trading_days=_TRADING_DAYS,
        )
        with pytest.raises(IFindQuotaExhaustedError, match="配额预算闸门"):
            _ingest(catalog, tmp_path, client=client)
        assert not (tmp_path / "lake").exists()  # 零写入

    def test_no_trading_days_explicit_error(self, catalog, tmp_path):
        """无交易日窗口显式报错（G5：不静默产出空报告）。"""
        with pytest.raises(ValueError, match="无交易日"):
            _ingest(
                catalog, tmp_path,
                start=date(2024, 3, 9), end=date(2024, 3, 10),  # 周末
            )

    def test_invalid_window(self, catalog, tmp_path):
        with pytest.raises(ValueError, match="start=.* > end"):
            _ingest(catalog, tmp_path, start=date(2024, 4, 1), end=date(2024, 3, 1))

    def test_invalid_freq(self, catalog, tmp_path):
        with pytest.raises(ValueError, match="不支持"):
            _ingest(catalog, tmp_path, freq="2m")


# ---------------------------------------------------------------------------
# API 端点（POST /datasets/minute-ingest）
# ---------------------------------------------------------------------------

class TestMinuteIngestEndpoint:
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
        resp = client.post("/api/v1/datasets/minute-ingest", json={
            "start": "not-a-date", "end": "2024-03-08",
        })
        assert resp.status_code == 422
        assert "日期格式非法" in resp.json()["detail"]

    def test_invalid_freq_422(self, client):
        resp = client.post("/api/v1/datasets/minute-ingest", json={
            "start": "2024-03-04", "end": "2024-03-08", "freq": "2m",
        })
        assert resp.status_code == 422
        assert "freq 非法" in resp.json()["detail"]

    def test_valid_dispatches_job(self, client, monkeypatch):
        captured: dict = {}

        def _fake_run(catalog, **kw):
            captured.update(kw)
            return {"status": "completed", "rows_written": 42}

        monkeypatch.setattr(
            "cquant.datahub.pipelines.minute_ingest.run_minute_ingest", _fake_run
        )
        # 路由内 from-import 在函数体执行时解析 → patch 源模块即可
        resp = client.post("/api/v1/datasets/minute-ingest", json={
            "start": "2024-03-04", "end": "2024-03-08",
            "symbols": ["SSE:600000"], "mock": True,
        })
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "running"
        assert body["job_id"]
        assert captured["start"] == date(2024, 3, 4)
        assert captured["mock"] is True
        assert captured["symbols"] == ["SSE:600000"]
