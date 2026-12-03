"""D1: 宽基指数行情回填 + 成分股导入（akshare）— 网络全 mock，tmp catalog。

覆盖：导入写入/asset_id 规范/缺口回填/覆盖式 upsert、幂等重跑零重复、
成分股全量替换、dry-run 零写入、网络失败显式报错（G5）、end 日期锚定
（防指数尾巴推高全局 universe 锚）、读侧 resolve_universe idx_* 打通。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import polars as pl
import pytest

from cquant.core.errors import IngestError
from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors import akshare_connector as akc
from cquant.datahub.pipelines import index_importer as imp

_REPO_ROOT = Path(__file__).resolve().parents[3]

# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

_DAILY_DATES = [
    date(2024, 1, 2), date(2024, 1, 3),
    date(2025, 1, 2),  # ← 生产实际缺口日（tdx 缺 2025-01 段）
    date(2025, 2, 5), date(2025, 12, 31),
]


def _fake_daily(index_code: str, start: date, end: date) -> pl.DataFrame:
    rows = [
        {
            "trade_date": d,
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.5 + i,
            "volume": 1_000_000.0 + i,
        }
        for i, d in enumerate(_DAILY_DATES)
        if start <= d <= end
    ]
    return pl.DataFrame(
        rows,
        schema={
            "trade_date": pl.Date, "open": pl.Float64, "high": pl.Float64,
            "low": pl.Float64, "close": pl.Float64, "volume": pl.Float64,
        },
    )


def _fake_constituents(index_code: str) -> pl.DataFrame:
    # 000300 混两市；其余指数给两只（含 SZSE 系指数的深市代码）
    if index_code == "000300":
        data = [
            ("SZSE:000001", date(2026, 6, 15), "平安银行"),
            ("SSE:600036", date(2026, 6, 15), "招商银行"),
            ("SSE:601318", date(2025, 12, 8), "中国平安"),
        ]
    else:
        data = [
            ("SSE:600000", date(2026, 6, 15), "浦发银行"),
            ("SZSE:000002", date(2025, 12, 8), "万科A"),
        ]
    return pl.DataFrame(
        {"asset_id": [a for a, _, _ in data],
         "entry_date": [d for _, d, _ in data],
         "name": [n for _, _, n in data]},
        schema={"asset_id": pl.Utf8, "entry_date": pl.Date, "name": pl.Utf8},
    )


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "idx_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    # 一只股票行：既给 end 锚提供"既有非指数数据"（2025-12-31），
    # 也验证导入不误伤股票行。
    cat.execute(
        "INSERT INTO silver_prices_1d (asset_id, trade_date, open, high, low, "
        "close, volume, amount, adj_factor, is_suspended, source) "
        "VALUES ('SSE:600000', '2025-12-31', 10, 11, 9, 10.5, 1000, 10500, 1.0, FALSE, 'tdx')"
    )
    # 既有 tdx 指数行（close 旧值 1234.5）——验证覆盖式 upsert 以新数据为准
    cat.execute(
        "INSERT INTO silver_prices_1d (asset_id, trade_date, open, high, low, "
        "close, volume, amount, adj_factor, is_suspended, source) "
        "VALUES ('SSE:000300', '2025-02-05', 1, 2, 0.5, 1234.5, 1, 0, 1.0, FALSE, 'tdx')"
    )
    yield cat
    cat.close()


@pytest.fixture(autouse=True)
def _mock_fetchers(monkeypatch):
    monkeypatch.setattr(imp, "fetch_index_daily", _fake_daily)
    monkeypatch.setattr(imp, "fetch_index_constituents", _fake_constituents)


# ---------------------------------------------------------------------------
# run_index_import — 写入语义
# ---------------------------------------------------------------------------

def test_import_writes_prices_and_constituents(catalog):
    report = imp.run_index_import(catalog, fetch_sleep=0.0)

    # end 锚定既有非指数数据（2025-12-31），不被指数/今天推高
    assert report["end_resolution"] == "data-anchor"
    assert report["end"] == "2025-12-31"

    for code, asset_id in imp.INDEX_DAILY_TARGETS:
        entry = report["prices"][code]
        assert entry["asset_id"] == asset_id
        assert entry["rows_written"] == entry["rows_fetched"] == len(_DAILY_DATES)
        assert entry["date_min"] == "2024-01-02"
        assert entry["date_max"] == "2025-12-31"

    # 逐 asset_id 验行数 / 规范形态 / 列语义
    for _, asset_id in imp.INDEX_DAILY_TARGETS:
        df = catalog.query(
            "SELECT COUNT(*) n, MIN(trade_date) mn, MAX(trade_date) mx, "
            "MIN(adj_factor) af, MAX(is_suspended) susp, MAX(amount) amt, "
            "MAX(CASE WHEN source='akshare_index' THEN 1 ELSE 0 END) src "
            "FROM silver_prices_1d WHERE asset_id = ?",
            [asset_id],
        )
        row = df.row(0, named=True)
        assert row["n"] == len(_DAILY_DATES)
        assert str(row["mn"]) == "2024-01-02" and str(row["mx"]) == "2025-12-31"
        assert row["af"] == 1.0 and row["susp"] is False and row["amt"] == 0
        assert row["src"] == 1

    # 覆盖式 upsert：旧 tdx 行以 akshare 新值为准
    df = catalog.query(
        "SELECT close, source FROM silver_prices_1d "
        "WHERE asset_id='SSE:000300' AND trade_date='2025-02-05'"
    )
    assert df["close"][0] != 1234.5
    assert df["source"][0] == "akshare_index"

    # 成分股：表已建 + 全量写入 + is_current
    cons = catalog.query(
        "SELECT index_code, asset_id, entry_date, is_current "
        "FROM meta_index_constituents ORDER BY index_code, asset_id"
    )
    assert cons.height == 3 + 2 * (len(imp.INDEX_DAILY_TARGETS) - 1)
    hs300 = cons.filter(pl.col("index_code") == "000300")
    assert set(hs300["asset_id"]) == {"SZSE:000001", "SSE:600036", "SSE:601318"}
    assert hs300["is_current"].all()

    # 股票行未被触碰
    df = catalog.query(
        "SELECT close, source FROM silver_prices_1d WHERE asset_id='SSE:600000'"
    )
    assert df["close"][0] == 10.5 and df["source"][0] == "tdx"


def test_idempotent_rerun_zero_duplicates(catalog):
    imp.run_index_import(catalog, fetch_sleep=0.0)
    before = catalog.query(
        "SELECT COUNT(*) n FROM silver_prices_1d"
    )["n"][0]
    imp.run_index_import(catalog, fetch_sleep=0.0)
    after = catalog.query("SELECT COUNT(*) n FROM silver_prices_1d")["n"][0]
    assert before == after
    # 成分股全量替换不累积
    cons_n = catalog.query(
        "SELECT COUNT(*) n FROM meta_index_constituents"
    )["n"][0]
    assert cons_n == 3 + 2 * (len(imp.INDEX_DAILY_TARGETS) - 1)


def test_constituents_full_replace_drops_stale(catalog):
    imp.run_index_import(catalog, fetch_sleep=0.0)
    # 人为塞入一条陈旧成分（模拟上一批次残留）
    catalog.execute(
        "INSERT INTO meta_index_constituents (index_code, asset_id, entry_date, "
        "is_current) VALUES ('000300', 'SSE:999999', '2020-01-01', TRUE)"
    )
    imp.run_index_import(catalog, fetch_sleep=0.0)
    stale = catalog.query(
        "SELECT COUNT(*) n FROM meta_index_constituents "
        "WHERE asset_id = 'SSE:999999'"
    )["n"][0]
    assert stale == 0


def test_dry_run_no_writes(catalog):
    seeded = catalog.query("SELECT COUNT(*) n FROM silver_prices_1d")["n"][0]
    report = imp.run_index_import(catalog, dry_run=True, fetch_sleep=0.0)

    assert report["dry_run"] is True
    assert all(e["rows_written"] is None for e in report["prices"].values())
    assert all(e["written"] is None for e in report["constituents"].values())
    # 报告仍带数据量（dry-run 的交付物就是报告）
    assert report["prices"]["000300"]["rows_fetched"] == len(_DAILY_DATES)
    assert report["constituents"]["000300"]["count"] == 3

    # 零写入：行数不变；成分股表不建
    assert catalog.query("SELECT COUNT(*) n FROM silver_prices_1d")["n"][0] == seeded
    with pytest.raises(Exception):
        catalog.query("SELECT * FROM meta_index_constituents")


def test_network_failure_explicit_g5(catalog, monkeypatch):
    def _boom(index_code, start, end):
        raise IngestError(
            f"ak.stock_zh_index_daily(symbol='sh{index_code}'): 3 次尝试均失败"
        )

    monkeypatch.setattr(imp, "fetch_index_daily", _boom)
    with pytest.raises(IngestError, match="3 次尝试均失败"):
        imp.run_index_import(catalog, fetch_sleep=0.0)
    # G5：失败显式；零写入（第一个指数即失败）
    df = catalog.query(
        "SELECT COUNT(*) n FROM silver_prices_1d WHERE source='akshare_index'"
    )
    assert df["n"][0] == 0


def test_end_anchor_caps_at_stock_data(catalog, monkeypatch):
    # 股票数据止于 2025-12-31；抓取端若返回更晚的行，importer 应以锚定的
    # end 截断（fetch 端过滤 + 端到端复核）
    seen_ends: dict[str, date] = {}

    def _spy(index_code: str, start: date, end: date) -> pl.DataFrame:
        seen_ends[index_code] = end
        return _fake_daily(index_code, start, end)

    monkeypatch.setattr(imp, "fetch_index_daily", _spy)
    report = imp.run_index_import(catalog, fetch_sleep=0.0)

    assert report["end"] == "2025-12-31"
    assert seen_ends["000300"] == date(2025, 12, 31)
    mx = catalog.query(
        "SELECT MAX(trade_date) mx FROM silver_prices_1d"
    )["mx"][0]
    assert str(mx) == "2025-12-31"  # 全局锚未被指数尾巴推高


def test_explicit_end_overrides_anchor(catalog):
    report = imp.run_index_import(
        catalog, end=date(2024, 6, 30), fetch_sleep=0.0
    )
    assert report["end_resolution"] == "explicit"
    assert report["end"] == "2024-06-30"
    assert report["prices"]["000300"]["date_max"] == "2024-01-03"


def test_resolve_universe_idx_after_import(catalog):
    """读侧打通：导入后 idx_* universe 从 422 拒绝变为可解析。"""
    from cquant.backtest_vector.universe import resolve_universe

    with pytest.raises(ValueError, match="成分股数据未导入"):
        resolve_universe(catalog, "idx_hs300")

    imp.run_index_import(catalog, fetch_sleep=0.0)
    assets = resolve_universe(catalog, "idx_hs300")
    assert set(assets) == {"SZSE:000001", "SSE:600036", "SSE:601318"}


# ---------------------------------------------------------------------------
# connector 层（真接口解析逻辑，akshare 调用点 monkeypatch）
# ---------------------------------------------------------------------------

def test_sina_symbol_prefix():
    assert akc._sina_symbol("000300") == "sh000300"
    assert akc._sina_symbol("399001") == "sz399001"
    assert akc._sina_symbol("000688") == "sh000688"


def test_fetch_constituents_csindex_exchange_mapping(monkeypatch):
    import akshare as ak

    fake = pd.DataFrame(
        [
            {"日期": "2026-12-03", "指数代码": "000300", "指数名称": "沪深300",
             "成分券代码": "600036", "成分券名称": "招商银行",
             "交易所": "上海证券交易所"},
            {"日期": "2026-12-03", "指数代码": "000300", "指数名称": "沪深300",
             "成分券代码": "000001", "成分券名称": "平安银行",
             "交易所": "深圳证券交易所"},
        ]
    )
    monkeypatch.setattr(ak, "index_stock_cons_csindex", lambda symbol: fake)
    out = akc.fetch_index_constituents("000300")
    assert out["asset_id"].to_list() == ["SSE:600036", "SZSE:000001"]
    assert out["entry_date"].to_list() == [date(2026, 12, 3)] * 2


def test_fetch_constituents_sina_leading_digit(monkeypatch):
    import akshare as ak

    fake = pd.DataFrame(
        [
            {"品种代码": "300750", "品种名称": "宁德时代", "纳入日期": "2026-06-15"},
            {"品种代码": "688981", "品种名称": "中芯国际", "纳入日期": ""},
        ]
    )
    monkeypatch.setattr(ak, "index_stock_cons", lambda symbol: fake)
    out = akc.fetch_index_constituents("399006")
    assert out["asset_id"].to_list() == ["SZSE:300750", "SSE:688981"]
    assert out["entry_date"].to_list() == [date(2026, 6, 15), None]


def test_retry_wrapper_raises_after_exhaustion(monkeypatch):
    monkeypatch.setattr(akc.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def _always_fail():
        calls["n"] += 1
        raise ConnectionError("Remote end closed")

    with pytest.raises(IngestError, match="3 次尝试均失败"):
        akc._akshare_with_retry("probe", _always_fail)
    assert calls["n"] == 3


def test_retry_wrapper_succeeds_after_transient(monkeypatch):
    monkeypatch.setattr(akc.time, "sleep", lambda *_: None)
    state = {"n": 0}

    def _flaky():
        state["n"] += 1
        if state["n"] < 3:
            raise ConnectionError("transient")
        return pl.DataFrame({"a": [1]})

    out = akc._akshare_with_retry("probe", _flaky)
    assert out["a"].to_list() == [1]
