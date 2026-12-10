"""S2-T3 回测审计段供数 — 外部指标覆盖显示的端到端测试。

验收对应任务卡 docs/plans/2026-12-10-s2-t3-audit-segment.md：
1. run 落盘 ``tags.external_indicators`` = {key: {source, rule, imported_at,
   coverage_from, coverage_to, level, n_assets?}}（截面引用走注册表求交）
2. 无引用 → tags 不写该 key（固定语义），API 不回传字段
3. 有引用缺元数据（key 无行 / catalog 表缺失 / 数据表缺失）→ 字段 null
   的诚实 unknown，不吞错、不造数据（G5）
4. API detail 端点结构化回传 + tags 原样保留
5. G3 生产装配冒烟：全部走 ``BacktestRunner.run(spec)`` 真实装配
   （策略构建 → 引擎 → 落盘），单段 / WF 两条路径；API 端点真实调用
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.api_server.routes.backtests import get_backtest
from cquant.api_server.schemas.common import WalkForwardConfig
from cquant.backtest_vector.run import (
    BacktestRunner,
    BacktestRunSpec,
    _collect_external_indicator_references,
)
from cquant.datahub.catalog import Catalog

# Resolve repo root relative to this test file (worktree-safe, S0 教训)：
# python/tests/unit/test_external_indicator_audit.py -> parents[3] = repo root
_REPO_ROOT = Path(__file__).resolve().parents[3]

ASSETS = ["SSE:600036", "SSE:000001", "SZSE:000002"]
FSV = "audit_v1"

STOCK_KEY = "compass_active_cap"   # 个股级（3 资产）
MARKET_KEY = "cn_active_cap"       # 市场级（__MARKET__）


def _seed(cat: Catalog, n_days: int, assets: list[str]) -> list[date]:
    """价格 + 外部指标（数据面 + 目录面）+ gold 因子值的可回测 fixture。

    连续自然日双作交易日（S0 先例，test_wf_production_path 同手法）。
    """
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(n_days)]
    rng = np.random.default_rng(42)

    price_rows, factor_rows = [], []
    for j, asset in enumerate(assets):
        p = 50.0 * (1 + j)
        for k, d in enumerate(dates):
            p *= 1 + rng.normal(0.0005, 0.01)
            price_rows.append({
                "asset_id": asset, "trade_date": d,
                "open": p, "high": p * 1.01, "low": p * 0.99,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "adj_factor": 1.0, "adj_close": p, "is_suspended": False,
                "source": "test",
            })
            factor_rows.append({
                "feature_set_version": FSV,
                "asset_id": asset, "trade_date": d,
                "factor_name": STOCK_KEY,
                "value": float(1_000_000_000 * (j + 1) + k * 1_000_000),
            })
            factor_rows.append({
                "feature_set_version": FSV,
                "asset_id": asset, "trade_date": d,
                "factor_name": "ret_20d",
                "value": float(rng.normal(0.0, 0.02)),
            })

    conn = cat._get_conn()
    conn.register("_prices", pl.DataFrame(price_rows).to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, "
        " adj_factor, adj_close, is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, "
        "       adj_factor, adj_close, is_suspended, source FROM _prices"
    )
    conn.unregister("_prices")

    conn.register("_factors", pl.DataFrame(factor_rows).to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO gold_factor_values "
        "(feature_set_version, asset_id, trade_date, factor_name, value) "
        "SELECT feature_set_version, asset_id, trade_date, factor_name, value "
        "FROM _factors"
    )
    conn.unregister("_factors")

    # 外部指标数据面：个股级 + 市场级，available_date=trade_date（rule A/B
    # 语义在目录面声明，数据面只承载 PIT 事实）
    ext_rows: list[tuple[str, str, str, str, float, str]] = []
    for j, asset in enumerate(assets):
        for k, d in enumerate(dates):
            ext_rows.append((
                "compass", STOCK_KEY, asset, d.isoformat(),
                float(1_000_000_000 * (j + 1) + k * 1_000_000), d.isoformat(),
            ))
    for k, d in enumerate(dates):
        ext_rows.append((
            "wind_csv", MARKET_KEY, "__MARKET__", d.isoformat(),
            float(k), d.isoformat(),
        ))
    conn.executemany(
        "INSERT INTO silver_external_indicators "
        "(source, indicator_key, asset_id, trade_date, value, available_date) "
        "VALUES (?, ?, ?, ?::DATE, ?, ?::DATE)",
        ext_rows,
    )

    # 目录面：对齐规则（B=T+1 / A=T+0）+ source_type
    conn.execute(
        "INSERT INTO silver_external_indicator_catalog "
        "(indicator_key, display_name, source_type, source_name, "
        " available_date_rule, enabled) VALUES "
        f"('{STOCK_KEY}', '{STOCK_KEY}', 'csv', 'compass', 'B', TRUE), "
        f"('{MARKET_KEY}', '{MARKET_KEY}', 'csv', 'wind_csv', 'A', TRUE)"
    )
    return dates


@pytest.fixture()
def catalog(tmp_path) -> tuple[Catalog, list[date]]:
    cat = Catalog(db_path=tmp_path / "audit.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    dates = _seed(cat, n_days=40, assets=ASSETS)
    yield cat, dates
    cat._get_conn().close()


def _static_spec(dates: list[date], sort_factor: str = STOCK_KEY) -> BacktestRunSpec:
    return BacktestRunSpec(
        dataset_version="audit",
        strategy_id="audit_strat",
        start_date=dates[0],
        end_date=dates[-1],
        feature_set_version=FSV,
        strategy_type="StaticTopN",
        top_n=2,
        sort_factor=sort_factor,
    )


def _dsl_spec(indicator_key: str = MARKET_KEY) -> dict:
    """DSL 策略：score 引用个股级外部指标 + regime 引用市场级外部指标。"""
    return {
        "name": "audit_dsl",
        "score": [{"factor": STOCK_KEY, "weight": 1.0}],
        "regime": {
            "mode": "threshold",
            "indicators": {"cap": indicator_key},
            "rules": [
                {"when": "cap > -1000000.0", "position_scale": 0.5},
                {"position_scale": 1.0},
            ],
        },
    }


def _dsl_run_spec(dates: list[date], indicator_key: str = MARKET_KEY) -> BacktestRunSpec:
    return BacktestRunSpec(
        dataset_version="audit",
        strategy_id="audit_dsl",
        start_date=dates[0],
        end_date=dates[-1],
        feature_set_version=FSV,
        strategy_type="DSL",
        top_n=2,
        dsl_spec=_dsl_spec(indicator_key),
    )


def _run_row(cat: Catalog, run_id: str) -> tuple[str, dict]:
    df = cat.query(
        "SELECT status, tags FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    assert not df.is_empty(), "run 行应已落盘"
    row = df.to_dicts()[0]
    tags = json.loads(row["tags"]) if row["tags"] else {}
    return row["status"], tags


# ── 1. 引用收集纯函数 ──────────────────────────────────────────────────────


class TestCollectReferences:
    def test_dsl_regime_and_score_collected(self) -> None:
        spec = BacktestRunSpec(
            dataset_version="d", strategy_id="s",
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 31),
            strategy_type="DSL", dsl_spec=_dsl_spec(),
        )
        regime, cross = _collect_external_indicator_references(spec)
        assert regime == [MARKET_KEY]
        assert cross == [STOCK_KEY]

    def test_sort_factor_factor_weights_and_combo(self) -> None:
        spec = BacktestRunSpec(
            dataset_version="d", strategy_id="s",
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 31),
            sort_factor="ret_20d",
            factor_weights={"a": 0.6, "b": 0.4},
            sub_strategy_configs=[{"sort_factor": "c"}, {"sort_factor": "a"}],
        )
        regime, cross = _collect_external_indicator_references(spec)
        assert regime == []
        assert cross == ["ret_20d", "a", "b", "c"]  # 去重保序

    def test_custom_prefix_stripped(self) -> None:
        spec = BacktestRunSpec(
            dataset_version="d", strategy_id="s",
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 31),
            dsl_spec={"name": "n", "score": [
                {"factor": f"custom:{STOCK_KEY}", "weight": 1.0}
            ]},
        )
        _, cross = _collect_external_indicator_references(spec)
        assert cross == [STOCK_KEY]

    def test_scoring_mode_skips_sort_factor(self) -> None:
        spec = BacktestRunSpec(
            dataset_version="d", strategy_id="s",
            start_date=date(2025, 1, 1), end_date=date(2025, 1, 31),
            sort_factor=STOCK_KEY, scoring_run_id="sr-1",
        )
        _, cross = _collect_external_indicator_references(spec)
        assert cross == []

    def test_strategy_object_path(self) -> None:
        """run_engine 路径：DSL 策略对象的 .spec（pydantic）同样提取。"""

        class _StubStrategy:
            class spec:  # noqa: N801 — 模拟 DSLStrategy.spec
                class regime:  # noqa: N801
                    indicators = {"cap": MARKET_KEY}
                score = [type("S", (), {"factor": STOCK_KEY})()]

        regime, cross = _collect_external_indicator_references(
            BacktestRunSpec(
                dataset_version="d", strategy_id="s",
                start_date=date(2025, 1, 1), end_date=date(2025, 1, 31),
            ),
            strategy=_StubStrategy(),  # type: ignore[arg-type]
        )
        assert regime == [MARKET_KEY]
        assert cross == [STOCK_KEY]


# ── 2. G3 单段路径：sort_factor 引用（截面求交） ───────────────────────────


class TestSingleRunAudit:
    def test_sort_factor_external_ref_stampedin_tags(self, catalog) -> None:
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(_static_spec(dates))

        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        ext = tags.get("external_indicators")
        assert isinstance(ext, dict) and STOCK_KEY in ext
        entry = ext[STOCK_KEY]
        assert entry["source"] == "compass"
        assert entry["source_type"] == "csv"
        assert entry["rule"] == "B"
        assert entry["imported_at"]
        assert entry["coverage_from"] == dates[0].isoformat()
        assert entry["coverage_to"] == dates[-1].isoformat()
        assert entry["level"] == "stock"
        assert entry["n_assets"] == len(ASSETS)
        # 全部值 JSON 安全（落盘通道即 json.dumps）
        json.dumps(ext)

    def test_builtin_sort_factor_writes_no_tag(self, catalog) -> None:
        """无外部引用 → 整个 key 不写（固定语义：与旧 run 同貌）。"""
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(_static_spec(dates, sort_factor="ret_20d"))

        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        assert "external_indicators" not in tags


# ── 3. G3 DSL 路径：regime（市场级）+ score（个股级）双引用 ────────────────


class TestDslRunAudit:
    def test_regime_and_score_both_stamped(self, catalog) -> None:
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(_dsl_run_spec(dates))

        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        ext = tags["external_indicators"]
        assert set(ext) == {STOCK_KEY, MARKET_KEY}
        # 市场级：无 n_assets、level=market、rule A（T+0）
        mkt = ext[MARKET_KEY]
        assert mkt["level"] == "market"
        assert "n_assets" not in mkt
        assert mkt["rule"] == "A"
        assert mkt["source"] == "wind_csv"
        assert mkt["coverage_from"] == dates[0].isoformat()
        # 个股级参照单段路径
        assert ext[STOCK_KEY]["n_assets"] == len(ASSETS)


# ── 4. G5 退化路径：有引用缺元数据 → 诚实 unknown ──────────────────────────


class TestMetadataMissing:
    def test_regime_key_without_rows_yields_nulls(self, catalog) -> None:
        """声明式引用（regime indicators）但 key 无任何数据行 → 全字段 null。"""
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(
            _dsl_run_spec(dates, indicator_key="ghost_mkt")
        )
        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        ext = tags["external_indicators"]
        assert set(ext) == {STOCK_KEY, "ghost_mkt"}
        ghost = ext["ghost_mkt"]
        for field in ("source", "source_type", "rule", "imported_at",
                      "coverage_from", "coverage_to", "level"):
            assert ghost[field] is None, f"{field} 应为 unknown(null)"
        assert "n_assets" not in ghost

    def test_catalog_table_missing_rule_unknown(self, catalog, tmp_path) -> None:
        """目录表缺失 → 仅 rule/source_type 退化，数据面字段仍在。"""
        cat, dates = catalog
        cat._get_conn().execute("DROP TABLE silver_external_indicator_catalog")
        run_id = BacktestRunner(cat).run(_static_spec(dates))

        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        entry = tags["external_indicators"][STOCK_KEY]
        assert entry["rule"] is None
        assert entry["source_type"] is None
        assert entry["source"] == "compass"  # 数据面不受影响
        assert entry["coverage_from"] == dates[0].isoformat()

    def test_data_table_missing_degrades_to_no_cross_refs(self, tmp_path) -> None:
        """数据表缺失 → 注册表不可读：截面引用不可判（不误报内置因子），
        回测照常 completed，审计 fail-soft 不拖垮主流程。"""
        cat = Catalog(db_path=tmp_path / "no_ext.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        dates = _seed(cat, n_days=40, assets=ASSETS)
        cat._get_conn().execute("DROP TABLE silver_external_indicators")

        run_id = BacktestRunner(cat).run(_static_spec(dates))
        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        # 注册表不可读 → sort_factor 无法判定为外部 → 不写审计 key
        assert "external_indicators" not in tags
        cat._get_conn().close()


# ── 5. API detail 回传 ─────────────────────────────────────────────────────


class TestApiDetail:
    def test_structured_field_returned_with_raw_tags(self, catalog) -> None:
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(_dsl_run_spec(dates))

        detail = asyncio.run(get_backtest(run_id, cat))
        assert detail["status"] == "completed"
        # tags 原样保留（JSON 字符串）
        assert isinstance(detail["tags"], str)
        assert STOCK_KEY in detail["tags"]
        # 结构化字段：按 key 排序的列表
        ext = detail["external_indicators"]
        assert [e["key"] for e in ext] == sorted([STOCK_KEY, MARKET_KEY])
        stock = next(e for e in ext if e["key"] == STOCK_KEY)
        assert stock["source"] == "compass"
        assert stock["rule"] == "B"
        assert stock["n_assets"] == len(ASSETS)

    def test_no_refs_run_has_no_field(self, catalog) -> None:
        cat, dates = catalog
        run_id = BacktestRunner(cat).run(_static_spec(dates, sort_factor="ret_20d"))
        detail = asyncio.run(get_backtest(run_id, cat))
        assert "external_indicators" not in detail

    def test_non_dict_tags_skipped(self, catalog) -> None:
        """tags 为合法 JSON 但非对象（历史行形态）→ 字段缺席、不 500。"""
        cat, _ = catalog
        cat.execute(
            "INSERT INTO gold_backtest_runs "
            "(run_id, engine, strategy_id, dataset_version, started_at, status, tags) "
            "VALUES ('legacy_run', 'vector', 's', 'd', '2025-01-02T00:00:00', "
            "'completed', ?)",
            ["[1, 2]"],
        )
        detail = asyncio.run(get_backtest("legacy_run", cat))
        assert "external_indicators" not in detail


# ── 6. G3 walk-forward 路径 ────────────────────────────────────────────────


class TestWalkForwardAudit:
    def test_wf_parent_and_fold_rows_carry_audit(self, tmp_path) -> None:
        cat = Catalog(db_path=tmp_path / "wf_audit.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        # min_required_trading_days(n=2, ratio=0.7, min_fold=20, gap=5) ≈ 138
        dates = _seed(cat, n_days=170, assets=ASSETS[:2])

        spec = BacktestRunSpec(
            dataset_version="audit",
            strategy_id="wf_audit",
            start_date=dates[0],
            end_date=dates[-1],
            feature_set_version=FSV,
            strategy_type="StaticTopN",
            top_n=1,
            sort_factor=STOCK_KEY,
            walk_forward=WalkForwardConfig(n_splits=2, gap_days=5),
        )
        run_id = BacktestRunner(cat).run(spec)

        status, tags = _run_row(cat, run_id)
        assert status == "completed"
        entry = tags["external_indicators"][STOCK_KEY]
        assert entry["source"] == "compass"
        assert entry["rule"] == "B"
        assert entry["coverage_from"] == dates[0].isoformat()

        # 折内 run（_run_single 通道）同样带审计
        folds = cat.query(
            "SELECT fold_run_id FROM gold_wf_folds WHERE run_id = ?", [run_id]
        )
        assert not folds.is_empty()
        for fr in folds["fold_run_id"].to_list():
            _, fold_tags = _run_row(cat, fr)
            assert fold_tags.get("external_indicators", {}).get(STOCK_KEY, {}).get(
                "rule"
            ) == "B"
        cat._get_conn().close()
