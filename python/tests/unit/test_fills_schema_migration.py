"""S1-T8: gold_fills schema 自动迁移 + benchmark 部分覆盖留痕。

生产证据（run da85dfb8）：存量库 gold_fills 建表早于 raw_close 列引入，
_persist_fills 的 INSERT 带 raw_close → Binder Error → 556 笔成交全部丢失
持久化；benchmark SSE:000300 在库但仅覆盖 2025-02-05 起（窗口 1 月起）→
对齐失败指标 null 但无留痕。

验收（任务卡 2026-12-02-s1-t8-fills-schema-migration.md）：
  a) 旧 schema fixture（建表后 DROP 新列）→ run → 自动迁移生效 + fills
     持久化成功 + API fills total>0
  b) 多列漂移 → diff 全量补齐（不只 raw_close）
  c) 基准部分覆盖 → tags benchmark_data=partial（含覆盖起点）+ 指标 null
     不炸
  d) 全覆盖 → 无 partial 标签、指标正常（不回归）

一切验证走 fixture catalog（tmp_path），不碰生产库。
"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

from cquant.api_server.routes.backtests import get_backtest_fills
from cquant.backtest_vector.run import (
    _GOLD_FILLS_COLUMNS,
    _ensure_fills_schema,
    BacktestRunner,
    BacktestRunSpec,
)
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

BENCH = "SSE:000300"
STOCKS = ["SSE:600000", "SSE:600036"]
N_DAYS = 40
FS_VERSION = "fills_mig_fs_s1t8"
# 部分覆盖：基准从第 21 个交易日起才有行（生产案例：窗口 1 月起、基准
# 2025-02-05 起才覆盖）。
BENCH_FROM_INDEX = 20
BENCH_FROM_DATE = date(2025, 1, 2) + timedelta(days=BENCH_FROM_INDEX)


def _make_prices_rows(bench_mode: str) -> list[dict]:
    """合成价格。bench_mode: 'full' | 'partial' | 'none'。

    partial 只在 i >= BENCH_FROM_INDEX 时写基准行——模拟「在库但覆盖起点
    晚于窗口起点」的生产漂移。
    """
    assert bench_mode in {"full", "partial", "none"}
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(N_DAYS)]
    rows: list[dict] = []
    prices = {a: 50.0 for a in STOCKS}
    for i, d in enumerate(dates):
        for j, aid in enumerate(STOCKS):
            ret = 0.002 * math.sin((i + 1) * (0.3 + 0.1 * j)) + 0.001 * (j + 1)
            prices[aid] *= 1 + ret
            p = prices[aid]
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": p, "high": p * 1.01, "low": p * 0.99,
                "close": p, "volume": 1e6, "amount": p * 1e6,
                "adj_factor": 1.0, "adj_close": p,
                "is_suspended": False, "source": "test",
            })
        if bench_mode == "none" or (
            bench_mode == "partial" and i < BENCH_FROM_INDEX
        ):
            continue
        bret = 0.0008 + 0.0006 * math.sin(i * 0.5)
        bp = 4000.0 * (1 + bret) ** i
        rows.append({
            "asset_id": BENCH, "trade_date": d,
            "open": bp, "high": bp * 1.005, "low": bp * 0.995,
            "close": bp, "volume": 0.0, "amount": 0.0,
            "adj_factor": 1.0, "adj_close": bp,
            "is_suspended": False, "source": "test",
        })
    return rows


def _insert_prices(cat: Catalog, rows: list[dict]) -> None:
    df = pl.DataFrame(rows)
    conn = cat._get_conn()
    conn.register("_s", df.to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _s
    """)
    conn.unregister("_s")


def _insert_features(cat: Catalog) -> None:
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(N_DAYS)]
    rows = []
    for d in dates:
        for j, aid in enumerate(STOCKS):
            rows.append((FS_VERSION, "ret_5d", d, aid, 0.01 * (j + 1)))
    cat.upsert(
        "gold_factor_values",
        ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"],
        rows,
        ["feature_set_version", "factor_name", "trade_date", "asset_id"],
    )


@pytest.fixture()
def catalog(tmp_path):
    """标准 fixture catalog（全列 gold_fills + 全覆盖基准数据）。"""
    cat = Catalog(db_path=tmp_path / "test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    _insert_prices(cat, _make_prices_rows(bench_mode="full"))
    _insert_features(cat)
    return cat


def _drift_fills_schema(cat: Catalog, columns: list[str]) -> None:
    """模拟存量生产库：DROP 掉代码演进后新增的列（schema 漂移）。

    DuckDB 1.5 表上有索引时 DROP COLUMN 被 DependencyException 挡（ADD
    COLUMN 不受影响——已验证，生产迁移路径无此限制），故先摘索引再漂移。
    """
    for idx in ("idx_gold_fills_run_date", "idx_gold_fills_asset_date"):
        cat.execute(f"DROP INDEX IF EXISTS {idx}")
    for col in columns:
        cat.execute(f"ALTER TABLE gold_fills DROP COLUMN {col}")


def _make_spec(**overrides) -> BacktestRunSpec:
    defaults = dict(
        dataset_version="test_s1t8",
        strategy_id="fills_mig",
        strategy_type="StaticTopN",
        start_date=date(2025, 1, 2),
        end_date=date(2025, 1, 2) + timedelta(days=N_DAYS - 1),
        feature_set_version=FS_VERSION,
        top_n=1,
        sort_factor="ret_5d",
        initial_cash=Decimal("1000000"),
        benchmark_asset_id="",
    )
    defaults.update(overrides)
    return BacktestRunSpec(**defaults)


def _run_tags(catalog: Catalog, run_id: str) -> dict:
    df = catalog.query("SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id])
    return json.loads(df["tags"][0])


def _run_metrics(run_id: str) -> dict:
    metrics_path = Path("data/backtest_artifacts") / f"{run_id}.json"
    return json.loads(metrics_path.read_text())


def _table_columns(cat: Catalog, table: str = "gold_fills") -> set[str]:
    df = cat.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
        [table],
    )
    return set(df["column_name"].to_list())


# ── a/b: gold_fills schema 自迁移（端到端走真实装配路径 G3） ─────────────────

class TestFillsSchemaMigration:
    def test_old_schema_auto_migrates_and_persists(
        self, catalog, tmp_path, monkeypatch
    ) -> None:
        """a) 旧 schema（缺 raw_close）→ run → 迁移生效 + fills 落库 + API total>0。"""
        _drift_fills_schema(catalog, ["raw_close"])
        assert "raw_close" not in _table_columns(catalog)

        monkeypatch.chdir(tmp_path)  # metrics artifact 落 tmp，不污染仓库
        run_id = BacktestRunner(catalog).run(_make_spec())

        # 自动迁移生效（无需手工 ALTER）
        assert "raw_close" in _table_columns(catalog)
        # fills 持久化成功：行数 > 0 且 raw_close 有值（adj_factor=1 → =price）
        fills = catalog.query(
            "SELECT price, raw_close FROM gold_fills WHERE run_id = ?", [run_id]
        )
        assert not fills.is_empty()
        assert fills["raw_close"].null_count() == 0
        # 成功路径无失败戳
        tags = _run_tags(catalog, run_id)
        assert tags.get("fills_persisted") is not False
        # API 侧（同款生产场景）：fills 端点 total > 0
        result = asyncio.run(get_backtest_fills(run_id, catalog))
        assert result["total"] > 0
        assert result["items"]

    def test_multi_column_drift_all_healed(
        self, catalog, tmp_path, monkeypatch
    ) -> None:
        """b) 多列漂移（raw_close + total_cost + slippage）→ diff 全量补齐。

        漂移不止 raw_close 一列时（任意 vintage 的存量库），按清单全量
        diff 补列——这是任务卡的核心要求（不许只修 raw_close 了事）。
        """
        drifted = ["raw_close", "total_cost", "slippage"]
        _drift_fills_schema(catalog, drifted)
        for col in drifted:
            assert col not in _table_columns(catalog)

        monkeypatch.chdir(tmp_path)
        run_id = BacktestRunner(catalog).run(_make_spec())

        cols = _table_columns(catalog)
        for col, _ddl in _GOLD_FILLS_COLUMNS:
            assert col in cols, f"manifest column {col} must exist after migration"
        fills = catalog.query(
            "SELECT COUNT(*) AS cnt FROM gold_fills WHERE run_id = ?", [run_id]
        )
        assert fills["cnt"][0] > 0
        result = asyncio.run(get_backtest_fills(run_id, catalog))
        assert result["total"] > 0

    def test_ensure_fills_schema_returns_added_columns(self, catalog) -> None:
        """清单 diff 的直接单元断言：返回值 = 补齐的漂移列（全量、有序）。"""
        _drift_fills_schema(catalog, ["raw_close", "total_cost"])
        added = _ensure_fills_schema(catalog)
        assert set(added) == {"raw_close", "total_cost"}
        # 二次调用（已同步）返回空
        assert _ensure_fills_schema(catalog) == []

    def test_fresh_schema_no_migration_needed(
        self, catalog, tmp_path, monkeypatch
    ) -> None:
        """新装库（DDL 全列）不触发 ALTER、正常路径不回归。"""
        before = _table_columns(catalog)
        monkeypatch.chdir(tmp_path)
        run_id = BacktestRunner(catalog).run(_make_spec())
        assert _table_columns(catalog) == before
        fills = catalog.query(
            "SELECT COUNT(*) AS cnt FROM gold_fills WHERE run_id = ?", [run_id]
        )
        assert fills["cnt"][0] > 0


# ── c/d: benchmark 部分覆盖留痕 ───────────────────────────────────────────────

class TestBenchmarkPartialCoverage:
    @pytest.fixture()
    def partial_catalog(self, tmp_path):
        cat = Catalog(db_path=tmp_path / "partial.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        _insert_prices(cat, _make_prices_rows(bench_mode="partial"))
        _insert_features(cat)
        return cat

    def test_partial_coverage_tagged_metrics_null_no_crash(
        self, partial_catalog, tmp_path, monkeypatch, caplog
    ) -> None:
        """c) 基准仅覆盖窗口后半段 → tags partial（含覆盖起点）+ 指标 null 不炸。"""
        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING", logger="cquant.backtest_vector.run"):
            run_id = BacktestRunner(partial_catalog).run(
                _make_spec(benchmark_asset_id=BENCH)
            )
        tags = _run_tags(partial_catalog, run_id)
        assert tags.get("benchmark_data") == "partial"
        assert tags.get("benchmark_coverage_from") == BENCH_FROM_DATE.isoformat()
        assert "benchmark_coverage_to" in tags
        # G5：partial 原因可见（warning 带覆盖区间）
        assert any("benchmark_data=partial" in r.message for r in caplog.records)
        # 指标 null 不炸：metrics artifact 可读、beta/IR/TE/alpha null（严格
        # 等长对齐失败）——null 的原因从「无痕」变「有痕」。
        m = _run_metrics(run_id)
        assert m["beta"] is None
        assert m["information_ratio"] is None
        assert m["tracking_error"] is None
        assert m["alpha"] is None

    def test_full_coverage_no_partial_tag_metrics_ok(
        self, catalog, tmp_path, monkeypatch
    ) -> None:
        """d) 全覆盖 → 无 partial/missing 标签、指标正常（不回归）。"""
        monkeypatch.chdir(tmp_path)
        run_id = BacktestRunner(catalog).run(_make_spec(benchmark_asset_id=BENCH))
        tags = _run_tags(catalog, run_id)
        assert tags.get("benchmark_data") not in {"partial", "missing"}
        assert "benchmark_coverage_from" not in tags
        m = _run_metrics(run_id)
        assert m["beta"] is not None
        assert m["tracking_error"] is not None

    def test_missing_benchmark_still_tagged(
        self, tmp_path, monkeypatch
    ) -> None:
        """对照：完全缺基准 → missing（S1-T2 行为保持，不被 partial 吞并）。"""
        cat = Catalog(db_path=tmp_path / "nobench.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        _insert_prices(cat, _make_prices_rows(bench_mode="none"))
        _insert_features(cat)
        monkeypatch.chdir(tmp_path)
        run_id = BacktestRunner(cat).run(_make_spec(benchmark_asset_id=BENCH))
        tags = _run_tags(cat, run_id)
        assert tags.get("benchmark_data") == "missing"
