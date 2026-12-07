"""Tests for LakeWriter — Parquet 分区湖（T1-A：路线 B 地基）.

覆盖：月分区布局 / 原子写入 / 幂等重跑零重复 / manifest 血缘 /
DuckDB 视图 + 精度对齐 / 空数据与缺列显式拒绝（G5）。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.datahub.lake.writer import (
    MINUTE_BAR_COLUMNS,
    LakeWriter,
    month_iter,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _bars(
    asset_ids: list[str],
    day: date,
    n: int = 4,
    freq_min: int = 1,
) -> pl.DataFrame:
    rows = {k: [] for k in MINUTE_BAR_COLUMNS}
    t = datetime(day.year, day.month, day.day, 9, 30)
    from datetime import timedelta

    for a in asset_ids:
        for i in range(n):
            rows["asset_id"].append(a)
            rows["ts"].append(t + timedelta(minutes=i * freq_min))
            rows["open"].append(10.0 + i)
            rows["high"].append(10.5 + i)
            rows["low"].append(9.5 + i)
            rows["close"].append(10.2 + i)
            rows["volume"].append(1_000.0 * (i + 1))
            rows["amount"].append(10_200.0 * (i + 1))
            rows["limit_up"].append(11.22)
            rows["limit_down"].append(9.18)
    return pl.DataFrame(rows)


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "lake_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


@pytest.fixture()
def writer(catalog, tmp_path):
    return LakeWriter(catalog, lake_root=tmp_path / "lake")


# ---------------------------------------------------------------------------
# 布局与月份工具
# ---------------------------------------------------------------------------

def test_month_iter_spans_year_boundary():
    assert month_iter(date(2024, 11, 5), date(2025, 2, 1)) == [
        (2024, 11), (2024, 12), (2025, 1), (2025, 2),
    ]


def test_partition_layout_hive_dirs(writer, tmp_path):
    df = _bars(["SSE:600000"], date(2024, 3, 15))
    info = writer.write_month_partition(df, "1m", 2024, 3)
    expected = (
        tmp_path / "lake" / "silver" / "prices" / "freq=1m"
        / "year=2024" / "month=03" / "data.parquet"
    )
    assert Path(info.file_path) == Path("silver/prices/freq=1m/year=2024/month=03/data.parquet")
    assert expected.exists(), f"分区文件不在 hive 布局路径：{expected}"
    # tmp 文件不得残留（原子 rename 纪律）
    assert not (expected.parent / "data.parquet.tmp").exists()


def test_unsupported_freq_rejected(writer):
    df = _bars(["SSE:600000"], date(2024, 3, 15))
    with pytest.raises(ValueError, match="freq '2m' 不在支持列表"):
        writer.write_month_partition(df, "2m", 2024, 3)


# ---------------------------------------------------------------------------
# 幂等与 manifest
# ---------------------------------------------------------------------------

def test_write_month_partition_manifest(catalog, writer):
    df = _bars(["SSE:600000", "SZSE:000001"], date(2024, 3, 15))
    info = writer.write_month_partition(df, "1m", 2024, 3)

    assert info.row_count == 8
    assert info.asset_count == 2
    assert info.trade_dates == 1
    assert len(info.content_hash) == 64  # sha256 hex

    rows = writer.manifest_rows("1m")
    assert len(rows) == 1
    assert rows[0]["partition_key"] == "prices/freq=1m/year=2024/month=03"
    assert rows[0]["row_count"] == 8
    assert rows[0]["dataset"] == "prices"


def test_merge_write_idempotent_zero_duplicates(catalog, writer):
    """同月重跑零重复（验收项）：同数据写两次 → 行数不变、manifest 单行。"""
    df = _bars(["SSE:600000"], date(2024, 3, 15), n=240)
    writer.merge_write_month_partition(df, "1m", 2024, 3)
    writer.merge_write_month_partition(df, "1m", 2024, 3)  # 重跑

    rows = writer.manifest_rows("1m")
    assert len(rows) == 1, "manifest 出现重复分区行"
    assert rows[0]["row_count"] == 240, "重跑后行数翻倍（去重失效）"

    back = writer.read_partition("1m", 2024, 3)
    assert back.height == 240
    # (asset_id, ts) 唯一性
    assert back.unique(subset=["asset_id", "ts"]).height == 240


def test_merge_write_incremental_append(catalog, writer):
    """增量追加：同月新数据并入，旧数据保留。"""
    d1 = _bars(["SSE:600000"], date(2024, 3, 15))
    writer.merge_write_month_partition(d1, "1m", 2024, 3)
    d2 = _bars(["SSE:600000"], date(2024, 3, 18))  # 同月另一日
    info = writer.merge_write_month_partition(d2, "1m", 2024, 3)

    assert info.row_count == 8  # 4 + 4
    assert info.trade_dates == 2
    back = writer.read_partition("1m", 2024, 3)
    assert back.height == 8


def test_max_trade_date_anchor(catalog, writer):
    """增量锚 = 数据自身 MAX(trade_date)（不是 CURRENT_DATE）。"""
    assert writer.max_trade_date("1m") is None  # 空湖
    writer.write_month_partition(_bars(["SSE:600000"], date(2024, 3, 29)), "1m", 2024, 3)
    assert writer.max_trade_date("1m") == date(2024, 3, 29)


def test_empty_dataframe_rejected(writer):
    """空分区显式拒绝（G5：空数据上游留痕，不落空文件）。"""
    empty = _bars(["SSE:600000"], date(2024, 3, 15)).clear()
    with pytest.raises(ValueError, match="拒写空分区"):
        writer.write_month_partition(empty, "1m", 2024, 3)


def test_missing_columns_rejected(writer):
    df = _bars(["SSE:600000"], date(2024, 3, 15)).drop("limit_up")
    with pytest.raises(ValueError, match="缺必需列"):
        writer.write_month_partition(df, "1m", 2024, 3)


# ---------------------------------------------------------------------------
# DuckDB 视图（统一查询接口）
# ---------------------------------------------------------------------------

def test_ensure_lake_views_query_and_precision(catalog, writer):
    """视图建好后可查，且列类型对齐 silver_prices_1d 精度纪律。"""
    writer.write_month_partition(
        _bars(["SSE:600000", "SZSE:000001"], date(2024, 3, 15)), "1m", 2024, 3
    )
    writer.write_month_partition(
        _bars(["SSE:600000"], date(2024, 4, 10)), "5m", 2024, 4
    )
    created = writer.ensure_lake_views(freqs=("1m", "5m"))
    assert created == {"1m": True, "5m": True}

    df = catalog.query("SELECT * FROM silver_prices_1min ORDER BY asset_id, ts")
    assert df.height == 8
    types = {
        r["column_name"]: r["data_type"]
        for r in catalog.query(
            "SELECT column_name, data_type FROM duckdb_columns() "
            "WHERE table_name = 'silver_prices_1min'"
        ).to_dicts()
    }
    assert types["open"] == "DECIMAL(18,6)"
    assert types["volume"] == "BIGINT"
    assert types["amount"] == "DECIMAL(24,2)"
    assert types["limit_up"] == "DECIMAL(18,6)"
    # hive 分区列透出（分区裁剪谓词可用）
    assert types["year"] == "INTEGER"
    assert types["month"] == "INTEGER"

    # 5m 视图独立
    df5 = catalog.query("SELECT COUNT(*) AS n FROM silver_prices_5min")
    assert df5["n"][0] == 4


def test_ensure_lake_views_skips_empty_freq(catalog, writer):
    """湖为空的频率跳过（合法状态），不建视图不报错。"""
    writer.write_month_partition(_bars(["SSE:600000"], date(2024, 3, 15)), "1m", 2024, 3)
    created = writer.ensure_lake_views(freqs=("1m", "5m"))
    assert created == {"1m": True, "5m": False}


def test_view_partition_pruning_probe(catalog, writer):
    """谓词下推抽查：单资产时间窗 = 该资产全量（1 股场景）。"""
    writer.write_month_partition(
        _bars(["SSE:600000"], date(2024, 3, 15), n=240), "1m", 2024, 3
    )
    writer.ensure_lake_views(freqs=("1m",))
    n = catalog.query(
        "SELECT COUNT(*) FROM silver_prices_1min WHERE asset_id = 'SSE:600000' "
        "AND ts BETWEEN '2024-03-15 09:30:00' AND '2024-03-15 15:00:00'"
    ).item(0, 0)
    assert n == 240
