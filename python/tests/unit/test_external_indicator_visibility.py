"""S2-T2 外部指标可见性 + IC 评估适配的端到端测试。

验收对应任务卡 docs/plans/2026-12-07-s2-t2-visibility-eval.md：
1. /factors/available 个股级外部指标 status='external' + category='外部指标'
   （市场级 __MARKET__-only key 不进因子面，D1-A）
2. /factors/definitions 含 source='external'（IC 评估选因子面可见）
3. 缓存失效：外部指标数据写操作后 /available 即时反映
4. IC 评估：identity factor 物化 → _compute_ic 同一管道出数（外部指标与
   内置因子无分叉路径）
5. 数据总览端点：GET /external-indicators（聚合）/ {key}/preview / DELETE
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from cquant.api_server.routes import factors as factors_routes
from cquant.api_server.routes import datasets as datasets_routes
from cquant.datahub.catalog import Catalog
from cquant.datahub.pipelines.indicator_catalog import (
    CatalogEntryInput,
    upsert_catalog_entry,
)
from cquant.factorlab.factor import FactorRegistry
from cquant.factorlab.materialize import FactorMaterializer, FactorMaterializationSpec

# worktree-safe 仓库根定位（S0 教训：不断言仓库目录名）
_REPO_ROOT = Path(__file__).resolve().parents[3]

_ASSETS = [f"SSE:60000{i}" for i in range(6)]
_N_DAYS = 12
_START = date(2025, 1, 2)
_TRADE_DATES = [
    _START + timedelta(days=d) for d in range(_N_DAYS)  # 周末不影响测试语义
]
_END = _TRADE_DATES[-1]

_PER_STOCK_KEY = "compass_active_cap"
_MARKET_KEY = "market_sentiment"


def _seed_prices(cat: Catalog) -> None:
    """6 股 × 12 日：个股 i 的日收益 = 0.4%×i（截面与外部指标值完全正相关，
    IC 期望 = 1.0，见 test_ic_compute_external_factor）。"""
    rows = []
    for i, asset in enumerate(_ASSETS):
        daily = 1 + 0.004 * i
        close = 10.0
        for d in _TRADE_DATES:
            rows.append((
                asset, d.isoformat(), close * 0.99, close * 1.01,
                close * 0.98, close, 1_000_000.0, close * 1_000_000.0,
                1.0, close, False, "test",
            ))
            close *= daily
    values = ", ".join(
        f"(?, ?::DATE, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)" for _ in rows
    )
    cat._get_conn().execute(
        f"""
        INSERT INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        VALUES {values}
        """,
        [v for row in rows for v in row],
    )


def _seed_external(cat: Catalog) -> None:
    """compass_active_cap（个股级，值=资产秩×1e6，时间恒定）+
    market_sentiment（市场级 __MARKET__-only，不得进因子面）。"""
    rows: list[tuple[str, str, str, str, float, str]] = []
    for i, asset in enumerate(_ASSETS):
        for d in _TRADE_DATES:
            rows.append((
                "compass", _PER_STOCK_KEY, asset, d.isoformat(),
                float(i) * 1_000_000.0, d.isoformat(),
            ))
    for j, d in enumerate(_TRADE_DATES):
        rows.append((
            "manual", _MARKET_KEY, "__MARKET__", d.isoformat(),
            50.0 + j, d.isoformat(),
        ))
    cat._get_conn().executemany(
        """
        INSERT INTO silver_external_indicators
            (source, indicator_key, asset_id, trade_date, value, available_date)
        VALUES (?, ?, ?, ?::DATE, ?, ?::DATE)
        """,
        rows,
    )
    upsert_catalog_entry(
        cat,
        CatalogEntryInput(
            indicator_key=_PER_STOCK_KEY,
            display_name="指南针活跃市值",
            source_type="csv",
            source_name="compass",
        ),
    )
    upsert_catalog_entry(
        cat,
        CatalogEntryInput(
            indicator_key=_MARKET_KEY,
            display_name="市场情绪",
            source_type="csv",
            source_name="manual",
        ),
    )


@pytest.fixture()
def catalog(tmp_path) -> Catalog:
    db_file = tmp_path / "test_ext_visibility.duckdb"
    cat = Catalog(db_path=db_file, repo_root=_REPO_ROOT)
    cat.initialize()
    _seed_prices(cat)
    _seed_external(cat)
    yield cat
    factors_routes._invalidate_factors_cache()
    factors_routes._custom_factor_table_ensured = False
    factors_routes._ic_summary_table_ensured = False


def _available(cat: Catalog) -> dict:
    return asyncio.run(factors_routes.list_available_factors(cat))


def _factor_items(resp: dict) -> dict[str, dict]:
    return {f["name"]: f for f in resp["factors"]}


# ── 1. /factors/available 外部徽标 ───────────────────────────────────────────


def test_available_marks_external_badge(catalog: Catalog) -> None:
    items = _factor_items(_available(catalog))
    ext = items.get(_PER_STOCK_KEY)
    assert ext is not None, "个股级外部指标必须出现在 /factors/available"
    assert ext["status"] == "external"
    assert ext["is_external"] is True
    assert ext["category"] == "外部指标"
    assert ext["source_type"] == "csv"
    assert ext["source_name"] == "compass"
    assert ext["materialized"] is False  # 尚未物化

    # 市场级 __MARKET__-only key 不进因子面（D1-A：走 regime）
    assert _MARKET_KEY not in items
    # 「外部指标」分组只含个股级 key
    ext_category = [f for f in items.values() if f["category"] == "外部指标"]
    assert [f["name"] for f in ext_category] == [_PER_STOCK_KEY]


def test_available_builtin_untouched(catalog: Catalog) -> None:
    items = _factor_items(_available(catalog))
    # 内置因子语义不受外部标注影响（status 仍为 ready/materialized）
    builtin_names = {
        f.name for f in __import__(
            "cquant.factorlab.factors", fromlist=["BUILTIN_FACTORS"]
        ).BUILTIN_FACTORS
    }
    overlapped = [n for n in items if n in builtin_names]
    assert overlapped, "内置因子应仍在名单"
    for name in overlapped:
        assert items[name]["status"] in ("ready", "materialized")
        assert items[name].get("is_external") is None


def test_definitions_include_external(catalog: Catalog) -> None:
    resp = asyncio.run(factors_routes.factor_definitions(catalog))
    by_name = {i["name"]: i for i in resp["items"]}
    ext = by_name.get(_PER_STOCK_KEY)
    assert ext is not None, "/definitions 必须含外部指标（IC 评估选因子面）"
    assert ext["source"] == "external"
    assert _MARKET_KEY not in by_name


def test_available_external_after_materialize(catalog: Catalog) -> None:
    reg = FactorRegistry()
    mat = FactorMaterializer(catalog, reg)
    fsv = mat.run(
        FactorMaterializationSpec(
            dataset_version="v1",
            factor_names=[_PER_STOCK_KEY],
            start_date=_START,
            end_date=_END,
        )
    )
    factors_routes._invalidate_factors_cache()
    items = _factor_items(_available(catalog))
    ext = items[_PER_STOCK_KEY]
    # S2-T2 语义：外部标注不因物化退回 materialized；materialized 字段另报
    assert ext["status"] == "external"
    assert ext["materialized"] is True

    # 物化后进入 IC 管道的数据面（Task 4 前置）
    cnt = catalog.query(
        "SELECT count(*) AS cnt FROM gold_factor_values "
        "WHERE feature_set_version = ? AND factor_name = ?",
        [fsv, _PER_STOCK_KEY],
    )
    assert cnt.item(0, "cnt") == len(_ASSETS) * _N_DAYS


def test_available_cache_invalidated_on_external_write(catalog: Catalog) -> None:
    """缓存即时失效：数据行删除后 /available 的外部徽标同步消失。"""
    items = _factor_items(_available(catalog))
    assert _PER_STOCK_KEY in items

    datasets_routes.delete_external_indicator_data(catalog, _PER_STOCK_KEY)

    items = _factor_items(_available(catalog))
    assert _PER_STOCK_KEY not in items, "删除数据行后外部徽标应即时消失"


# ── 2. IC 评估适配（Task 4：identity factor 走同一评估管道）────────────────


def test_ic_compute_external_factor(catalog: Catalog) -> None:
    """外部指标（identity factor）IC 端到端：物化 → _compute_ic（后台任务
    本体，与 POST /factors/analytics/compute 同一函数）→ done + mean_ic=1。

    因子值 = 资产秩（截面恒定），次日收益 = 0.4%×秩（_seed_prices 构造），
    故 rank IC 每日 = 1.0。"""
    fsv = FactorMaterializer(catalog, FactorRegistry()).run(
        FactorMaterializationSpec(
            dataset_version="v1",
            factor_names=[_PER_STOCK_KEY],
            start_date=_START,
            end_date=_END,
        )
    )
    catalog.execute(
        "INSERT INTO meta_factor_analytics "
        "(job_id, factor_name, feature_set_version, horizon_days, status, submitted_at) "
        "VALUES ('job_s2t2', ?, ?, 1, 'pending', '2026-12-07')",
        [_PER_STOCK_KEY, fsv],
    )
    body = factors_routes.ICComputeBody(
        factor_name=_PER_STOCK_KEY, feature_set_version=fsv, horizon_days=1
    )
    factors_routes._compute_ic("job_s2t2", body, catalog)

    row = catalog.query(
        "SELECT status, series_json, summary_json, error_text "
        "FROM meta_factor_analytics WHERE job_id = 'job_s2t2'"
    ).to_dicts()[0]
    assert row["status"] == "done", row["error_text"]

    summary = json.loads(row["summary_json"])
    # 12 日面板：末日的 1 日前瞻收益缺失 → 11 个观测日
    assert summary["observations"] == _N_DAYS - 1
    assert abs(summary["mean_ic"] - 1.0) < 1e-9
    assert summary["ir"] > 0

    # IC 汇总表落盘（ic-leaderboard / ic-status / ic-trend 数据源）
    lb = catalog.query(
        "SELECT factor_name FROM gold_factor_ic_summary WHERE factor_name = ?",
        [_PER_STOCK_KEY],
    )
    assert not lb.is_empty(), "外部指标 IC 应落 gold_factor_ic_summary"


def test_ic_evaluator_accepts_decimal_typed_columns() -> None:
    """Regression (CI-T1/B2)：FactorEvaluator 必须接受 Decimal 类型列。

    silver OHLCV 全列 DECIMAL(18,6)（精确货币存储），duckdb→polars 保 Decimal
    精度，to_numpy() 产出 object 数组（Python Decimal 元素）——scipy<=1.15 的
    spearmanr 先 rankdata 转 float 侥幸可用；scipy>=1.18（CI fresh resolve
    `scipy>=1.11`）直接 np.corrcoef，object 数组在 numpy average 内报
    `'float' object has no attribute 'shape'`（run 300 实录）。修复：评估器
    numpy 边界显式 cast Float64。本用例在 scipy>=1.18 + 修复前必红。
    """
    from decimal import Decimal as D

    from cquant.factorlab.evaluation import FactorEvaluator

    n = 6
    factors = pl.DataFrame({
        "trade_date": ["2025-01-02"] * n,
        "asset_id": [f"SSE:60000{i}" for i in range(n)],
        "value": pl.Series(
            [D(i) * D(1_000_000) for i in range(n)], dtype=pl.Decimal(18, 6)
        ),
    })
    returns = pl.DataFrame({
        "trade_date": ["2025-01-02"] * n,
        "asset_id": [f"SSE:60000{i}" for i in range(n)],
        "ret_1d": pl.Series(
            [D(i) * D("0.004") for i in range(n)], dtype=pl.Decimal(18, 6)
        ),
    })
    ev = FactorEvaluator(factor_col="value", return_col="ret_1d", method="rank")
    ic_df = ev.ic_series(factors, returns)
    assert ic_df.height == 1
    assert ic_df["ic"][0] == pytest.approx(1.0)


# ── 3. 数据总览端点（Task 3）────────────────────────────────────────────────


def test_list_external_indicator_data(catalog: Catalog) -> None:
    resp = datasets_routes.list_external_indicator_data(catalog)
    by_key = {i["indicator_key"]: i for i in resp["items"]}

    per_stock = by_key[_PER_STOCK_KEY]
    assert per_stock["level"] == "per_stock"
    assert per_stock["row_count"] == len(_ASSETS) * _N_DAYS
    assert per_stock["per_stock_assets"] == len(_ASSETS)
    assert per_stock["first_date"] == _START.isoformat()
    assert per_stock["last_date"] == _END.isoformat()
    assert per_stock["latest_trade_date"] == _END.isoformat()
    assert per_stock["latest_value"] == float(len(_ASSETS) - 1) * 1_000_000.0
    assert per_stock["source_type"] == "csv"  # 目录行 join
    assert per_stock["enabled"] is True

    market = by_key[_MARKET_KEY]
    assert market["level"] == "market"
    assert market["per_stock_assets"] == 0
    assert market["asset_count"] == 1  # 仅 __MARKET__


def test_preview_external_indicator_data(catalog: Catalog) -> None:
    resp = datasets_routes.preview_external_indicator_data(
        catalog, _PER_STOCK_KEY, limit=5
    )
    assert resp["total"] == 5
    dates = [r["trade_date"] for r in resp["items"]]
    assert dates == sorted(dates, reverse=True), "预览须按 trade_date 倒序"
    # PIT 口径列齐全
    first = resp["items"][0]
    assert set(first) >= {"source", "asset_id", "trade_date", "value",
                          "available_date", "updated_at"}

    with pytest.raises(Exception):
        datasets_routes.preview_external_indicator_data(catalog, "no_such_key")


def test_delete_external_indicator_data(catalog: Catalog) -> None:
    resp = datasets_routes.delete_external_indicator_data(catalog, _MARKET_KEY)
    assert resp["rows_deleted"] == _N_DAYS
    assert resp["catalog_preserved"] is True

    # 数据行已清、目录行保留
    cnt = catalog.query(
        "SELECT count(*) AS cnt FROM silver_external_indicators "
        f"WHERE indicator_key = ?", [_MARKET_KEY]
    )
    assert cnt.item(0, "cnt") == 0
    from cquant.datahub.pipelines.indicator_catalog import get_catalog_entry

    assert get_catalog_entry(catalog, _MARKET_KEY) is not None

    with pytest.raises(Exception):
        datasets_routes.delete_external_indicator_data(catalog, _MARKET_KEY)
