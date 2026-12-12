"""Tests for L2-T1 湖 dataset 泛化 — fundflow 分区 / 视图 / 封版 tripwire.

覆盖：fundflow 分区布局与 manifest dataset 列 / 列契约执法（G5）/
``silver_fundflow_1min`` 视图精度 / 与 prices 的 (asset_id, ts) join
（G3 契约）/**prices 分区零重写 tripwire（封版纪律）**/ dataset 隔离。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.datahub.lake.writer import (
    FUNDFLOW_BAR_COLUMNS,
    MINUTE_BAR_COLUMNS,
    LakeWriter,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DAY = date(2024, 3, 15)


def _bars(asset_ids: list[str], day: date, n: int = 4) -> pl.DataFrame:
    rows = {k: [] for k in MINUTE_BAR_COLUMNS}
    t = datetime(day.year, day.month, day.day, 9, 30)
    from datetime import timedelta

    for a in asset_ids:
        for i in range(n):
            rows["asset_id"].append(a)
            rows["ts"].append(t + timedelta(minutes=i))
            rows["open"].append(10.0 + i)
            rows["high"].append(10.5 + i)
            rows["low"].append(9.5 + i)
            rows["close"].append(10.2 + i)
            rows["volume"].append(1_000.0 * (i + 1))
            rows["amount"].append(10_200.0 * (i + 1))
            rows["limit_up"].append(11.22)
            rows["limit_down"].append(9.18)
    return pl.DataFrame(rows)


def _flows(asset_ids: list[str], day: date, n: int = 4) -> pl.DataFrame:
    rows: dict[str, list[Any]] = {k: [] for k in FUNDFLOW_BAR_COLUMNS}
    t = datetime(day.year, day.month, day.day, 9, 30)
    from datetime import timedelta

    for a in asset_ids:
        for i in range(n):
            rows["asset_id"].append(a)
            rows["ts"].append(t + timedelta(minutes=i))
            for c in FUNDFLOW_BAR_COLUMNS[2:]:
                rows[c].append(float(100 * (i + 1)))
    return pl.DataFrame(rows)


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "ff_lake_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


@pytest.fixture()
def writer(catalog, tmp_path):
    return LakeWriter(catalog, lake_root=tmp_path / "lake")


# ---------------------------------------------------------------------------
# fundflow 分区与 manifest
# ---------------------------------------------------------------------------

class TestFundflowPartitions:
    def test_layout_and_manifest_dataset_column(self, writer, tmp_path):
        info = writer.write_month_partition(
            _flows(["SSE:600000"], _DAY), "1m", 2024, 3, dataset="fundflow"
        )
        expected = (
            tmp_path / "lake" / "silver" / "fundflow" / "freq=1m"
            / "year=2024" / "month=03" / "data.parquet"
        )
        assert Path(info.file_path) == Path(
            "silver/fundflow/freq=1m/year=2024/month=03/data.parquet"
        )
        assert expected.exists()
        assert not (expected.parent / "data.parquet.tmp").exists()

        rows = writer.manifest_rows("1m", dataset="fundflow")
        assert len(rows) == 1
        assert rows[0]["dataset"] == "fundflow"
        assert rows[0]["partition_key"] == "fundflow/freq=1m/year=2024/month=03"
        assert rows[0]["row_count"] == 4

    def test_missing_column_rejected(self, writer):
        df = _flows(["SSE:600000"], _DAY).drop("large_amt_timeline")
        with pytest.raises(ValueError, match="fundflow 分区缺必需列"):
            writer.write_month_partition(df, "1m", 2024, 3, dataset="fundflow")

    def test_unknown_dataset_rejected(self, writer):
        with pytest.raises(ValueError, match="dataset 'snapshots' 未注册"):
            writer.partition_dir("1m", 2024, 3, dataset="snapshots")

    def test_merge_write_idempotent(self, writer):
        writer.merge_write_month_partition(
            _flows(["SSE:600000"], _DAY, n=240), "1m", 2024, 3, dataset="fundflow"
        )
        writer.merge_write_month_partition(
            _flows(["SSE:600000"], _DAY, n=240), "1m", 2024, 3, dataset="fundflow"
        )
        rows = writer.manifest_rows("1m", dataset="fundflow")
        assert rows[0]["row_count"] == 240
        back = writer.read_partition("1m", 2024, 3, dataset="fundflow")
        assert back.height == 240

    def test_max_trade_date_per_dataset(self, writer):
        """fundflow 与 prices 锚独立（接入进度允许分叉）。"""
        writer.write_month_partition(
            _bars(["SSE:600000"], date(2024, 3, 29)), "1m", 2024, 3
        )
        assert writer.max_trade_date("1m", dataset="fundflow") is None
        writer.write_month_partition(
            _flows(["SSE:600000"], date(2024, 3, 20)), "1m", 2024, 3, dataset="fundflow"
        )
        assert writer.max_trade_date("1m") == date(2024, 3, 29)
        assert writer.max_trade_date("1m", dataset="fundflow") == date(2024, 3, 20)

    def test_manifest_rows_freq_only_defaults_to_prices(self, writer):
        """向后兼容：freq 单参 = prices（T1-A 语义不变）。"""
        writer.write_month_partition(
            _bars(["SSE:600000"], _DAY), "1m", 2024, 3
        )
        writer.write_month_partition(
            _flows(["SSE:600000"], _DAY), "1m", 2024, 3, dataset="fundflow"
        )
        assert len(writer.manifest_rows("1m")) == 1  # 只 prices
        assert len(writer.manifest_rows("1m", dataset="fundflow")) == 1
        assert len(writer.manifest_rows()) == 2  # 全表


# ---------------------------------------------------------------------------
# 视图与 join（G3 契约）
# ---------------------------------------------------------------------------

class TestFundflowView:
    def test_view_precision(self, catalog, writer):
        writer.write_month_partition(
            _flows(["SSE:600000"], _DAY), "1m", 2024, 3, dataset="fundflow"
        )
        created = writer.ensure_lake_views(freqs=("1m",), dataset="fundflow")
        assert created == {"1m": True}

        types = {
            r["column_name"]: r["data_type"]
            for r in catalog.query(
                "SELECT column_name, data_type FROM duckdb_columns() "
                "WHERE table_name = 'silver_fundflow_1min'"
            ).to_dicts()
        }
        assert types["large_amt_timeline"] == "DECIMAL(24,2)"
        assert types["active_buy_large_volume"] == "BIGINT"
        assert types["possitive_sell_middle_amount"] == "DECIMAL(24,2)"
        assert types["year"] == "INTEGER"
        n = catalog.query("SELECT COUNT(*) AS n FROM silver_fundflow_1min").item(0, "n")
        assert n == 4

    def test_join_with_prices_on_asset_ts(self, catalog, writer):
        """G3 契约：fundflow 与 prices 分区键对齐，(asset_id, ts) 可 join。"""
        writer.write_month_partition(
            _bars(["SSE:600000", "SZSE:000001"], _DAY), "1m", 2024, 3
        )
        writer.write_month_partition(
            _flows(["SSE:600000", "SZSE:000001"], _DAY), "1m", 2024, 3,
            dataset="fundflow",
        )
        writer.ensure_lake_views(freqs=("1m",))
        writer.ensure_lake_views(freqs=("1m",), dataset="fundflow")

        df = catalog.query(
            "SELECT p.close, f.large_amt_timeline, f.active_buy_large_volume "
            "FROM silver_prices_1min p "
            "JOIN silver_fundflow_1min f USING (asset_id, ts) "
            "ORDER BY p.asset_id, p.ts"
        )
        assert df.height == 8  # 2 股 × 4 bar：键完全对齐
        assert df["close"].null_count() == 0
        assert df["large_amt_timeline"].null_count() == 0


# ---------------------------------------------------------------------------
# 封版 tripwire：prices 分区零重写
# ---------------------------------------------------------------------------

class TestPricesSealTripwire:
    def test_fundflow_write_never_touches_prices_partitions(self, catalog, writer, tmp_path):
        """封版纪律：fundflow 写入后，prices 分区字节与 manifest 行零变化。"""
        writer.write_month_partition(
            _bars(["SSE:600000"], _DAY), "1m", 2024, 3
        )
        prices_file = (
            tmp_path / "lake" / "silver" / "prices" / "freq=1m"
            / "year=2024" / "month=03" / "data.parquet"
        )
        prices_hash_before = hashlib.sha256(prices_file.read_bytes()).hexdigest()
        prices_mtime_before = prices_file.stat().st_mtime_ns
        manifest_before = writer.manifest_rows("1m")
        assert len(manifest_before) == 1

        # 同月同股写 fundflow（同键数据，最大诱惑场景）
        writer.merge_write_month_partition(
            _flows(["SSE:600000"], _DAY), "1m", 2024, 3, dataset="fundflow"
        )
        # prices 侧再触发一次 fundflow 视图创建（确认视图 SQL 不碰 prices 文件）
        writer.ensure_lake_views(freqs=("1m",), dataset="fundflow")

        assert (
            hashlib.sha256(prices_file.read_bytes()).hexdigest() == prices_hash_before
        ), "prices parquet 字节被改动（封版破坏）"
        assert prices_file.stat().st_mtime_ns == prices_mtime_before
        manifest_after = writer.manifest_rows("1m")
        assert manifest_after == manifest_before  # 含 content_hash / written_at

        # fundflow 分区独立存在
        ff_file = (
            tmp_path / "lake" / "silver" / "fundflow" / "freq=1m"
            / "year=2024" / "month=03" / "data.parquet"
        )
        assert ff_file.exists()

    def test_physical_isolation_no_shared_files(self, writer, tmp_path):
        """dataset 子树物理隔离：两 dataset 的分区文件互不在对方目录。"""
        writer.write_month_partition(
            _bars(["SSE:600000"], _DAY), "1m", 2024, 3
        )
        writer.write_month_partition(
            _flows(["SSE:600000"], _DAY), "1m", 2024, 3, dataset="fundflow"
        )
        prices_tree = sorted(
            str(p.relative_to(tmp_path / "lake"))
            for p in (tmp_path / "lake" / "silver" / "prices").rglob("*.parquet")
        )
        ff_tree = sorted(
            str(p.relative_to(tmp_path / "lake"))
            for p in (tmp_path / "lake" / "silver" / "fundflow").rglob("*.parquet")
        )
        assert not set(prices_tree) & set(ff_tree)
        assert len(prices_tree) == 1 and len(ff_tree) == 1
