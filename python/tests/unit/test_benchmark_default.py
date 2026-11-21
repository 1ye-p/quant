"""S1-T2: 基准默认挂载与数据链修复。

四个验收断言（任务卡 2026-11-11-s1-t2-benchmark-default.md）：
  a) custom 池 + benchmark → metrics beta/IR/TE/alpha 非 null（真实装配路径）
  b) 基准行缺失 → tags ``benchmark_data=missing`` + metrics null + 无异常
  c) ``all`` universe + 默认基准 → 基准不出现在选股候选/信号（universe 分离）
  d) 显式传空串 → tags ``benchmark=none``，不回落（尊重显式空）

一切验证走 fixture catalog（tmp_path），不碰生产库。
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

from cquant.backtest_vector.run import (
    DEFAULT_BENCHMARK_ASSET_ID,
    BacktestRunner,
    BacktestRunSpec,
)
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

BENCH = "SSE:000300"
STOCKS = ["SSE:600000", "SSE:600036"]
N_DAYS = 40
FS_VERSION = "bench_fs_s1t2"


def _make_prices_rows(with_benchmark: bool) -> list[dict]:
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(N_DAYS)]
    rows: list[dict] = []
    # 两只股票：确定性差异化收益序列（保证 tracking_error > 0）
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
        if with_benchmark:
            # 波动率非零的确定性基准（恒定收益会使方差为 0 → beta 恒 None）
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


def _insert_features(cat: Catalog, with_benchmark: bool) -> None:
    """ret_5d 因子行——故意给基准最高分（universe 分离的强断言前提：
    若基准混入选股面，它必然被 top_n 选中）。"""
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(N_DAYS)]
    rows = []
    for d in dates:
        for j, aid in enumerate(STOCKS):
            rows.append((FS_VERSION, "ret_5d", d, aid, 0.01 * (j + 1)))
        if with_benchmark:
            rows.append((FS_VERSION, "ret_5d", d, BENCH, 99.0))
    cat.upsert(
        "gold_factor_values",
        ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"],
        rows,
        ["feature_set_version", "factor_name", "trade_date", "asset_id"],
    )


@pytest.fixture()
def catalog_with_benchmark(tmp_path):
    cat = Catalog(db_path=tmp_path / "test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    _insert_prices(cat, _make_prices_rows(with_benchmark=True))
    _insert_features(cat, with_benchmark=True)
    return cat


@pytest.fixture()
def catalog_without_benchmark(tmp_path):
    cat = Catalog(db_path=tmp_path / "test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    _insert_prices(cat, _make_prices_rows(with_benchmark=False))
    _insert_features(cat, with_benchmark=False)
    return cat


def _make_spec(**overrides) -> BacktestRunSpec:
    defaults = dict(
        dataset_version="test_s1t2",
        strategy_id="top_bench",
        strategy_type="StaticTopN",
        start_date=date(2025, 1, 2),
        end_date=date(2025, 1, 2) + timedelta(days=N_DAYS - 1),
        feature_set_version=FS_VERSION,
        top_n=5,
        sort_factor="ret_5d",
        initial_cash=Decimal("1000000"),
        benchmark_asset_id=BENCH,
    )
    defaults.update(overrides)
    return BacktestRunSpec(**defaults)


def _run_tags(catalog: Catalog, run_id: str) -> dict:
    df = catalog.query("SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id])
    import json
    return json.loads(df["tags"][0])


def _run_metrics(run_id: str) -> dict:
    metrics_path = Path("data/backtest_artifacts") / f"{run_id}.json"
    import json
    return json.loads(metrics_path.read_text())


class TestBenchmarkDefault:
    def test_a_custom_pool_benchmark_metrics_not_null(
        self, catalog_with_benchmark, tmp_path, monkeypatch
    ) -> None:
        """a) custom 池 + 显式基准 → beta/IR/TE/alpha 非 null（G3 真实装配路径）。"""
        monkeypatch.chdir(tmp_path)  # metrics artifact 落 tmp，不污染仓库
        runner = BacktestRunner(catalog_with_benchmark)
        run_id = runner.run(_make_spec(custom_asset_ids=list(STOCKS)))
        m = _run_metrics(run_id)
        assert m["beta"] is not None, m
        assert m["information_ratio"] is not None, m
        assert m["tracking_error"] is not None, m
        assert m["alpha"] is not None, m
        # tags 无 missing 留痕（基准数据在库）
        tags = _run_tags(catalog_with_benchmark, run_id)
        assert tags.get("benchmark_data") != "missing"

    def test_b_missing_benchmark_tagged_not_silent(
        self, catalog_without_benchmark, tmp_path, monkeypatch
    ) -> None:
        """b) 基准行缺失 → tags benchmark_data=missing + metrics null + 无异常。"""
        monkeypatch.chdir(tmp_path)
        runner = BacktestRunner(catalog_without_benchmark)
        run_id = runner.run(_make_spec(custom_asset_ids=list(STOCKS)))
        tags = _run_tags(catalog_without_benchmark, run_id)
        assert tags.get("benchmark_data") == "missing"
        m = _run_metrics(run_id)
        assert m["beta"] is None
        assert m["information_ratio"] is None
        assert m["tracking_error"] is None
        assert m["alpha"] is None

    def test_c_benchmark_never_enters_selection(
        self, catalog_with_benchmark, tmp_path, monkeypatch
    ) -> None:
        """c) all universe + 默认基准 → 基准不进选股候选/成交（universe 分离）。

        特征面故意给基准最高分——若分离失效，基准必然被 top_n=5 选中。
        """
        monkeypatch.chdir(tmp_path)
        runner = BacktestRunner(catalog_with_benchmark)
        run_id = runner.run(_make_spec(
            custom_asset_ids=None,
            universe_id="all",
            benchmark_asset_id=DEFAULT_BENCHMARK_ASSET_ID,
        ))
        fills = catalog_with_benchmark.query(
            "SELECT DISTINCT asset_id FROM gold_fills WHERE run_id = ?", [run_id]
        )
        filled = set(fills["asset_id"].to_list()) if not fills.is_empty() else set()
        assert BENCH not in filled
        positions = catalog_with_benchmark.query(
            "SELECT DISTINCT asset_id FROM gold_positions WHERE run_id = ?", [run_id]
        )
        held = set(positions["asset_id"].to_list()) if not positions.is_empty() else set()
        assert BENCH not in held
        # 对照：股票确实有成交（非空跑）
        assert filled, "expected stock fills — empty run invalidates the assertion"

    def test_d_explicit_empty_benchmark_respected(
        self, catalog_with_benchmark, tmp_path, monkeypatch
    ) -> None:
        """d) 显式空串 → 无基准（不回落），无 missing 留痕。"""
        monkeypatch.chdir(tmp_path)
        runner = BacktestRunner(catalog_with_benchmark)
        run_id = runner.run(_make_spec(custom_asset_ids=list(STOCKS), benchmark_asset_id=""))
        m = _run_metrics(run_id)
        assert m["beta"] is None
        assert m["alpha"] is None
        tags = _run_tags(catalog_with_benchmark, run_id)
        assert "benchmark_data" not in tags


class TestBenchmarkSourceTag:
    """API Body 默认值 + _benchmark_source_tag 三态（测试 d 的 API 侧）。"""

    def test_body_defaults_to_hs300(self) -> None:
        from cquant.api_server.routes.backtests import BacktestCreateBody
        body = BacktestCreateBody(
            strategy_id="s", dataset_version="d",
            start_date="2025-01-01", end_date="2025-06-30",
        )
        assert body.benchmark_asset_id == "SSE:000300"
        assert "benchmark_asset_id" not in body.model_fields_set

    def test_tag_default(self) -> None:
        from cquant.api_server.routes.backtests import (
            BacktestCreateBody,
            _benchmark_source_tag,
        )
        body = BacktestCreateBody(
            strategy_id="s", dataset_version="d",
            start_date="2025-01-01", end_date="2025-06-30",
        )
        assert _benchmark_source_tag(body) == "default"

    def test_tag_explicit(self) -> None:
        from cquant.api_server.routes.backtests import (
            BacktestCreateBody,
            _benchmark_source_tag,
        )
        body = BacktestCreateBody(
            strategy_id="s", dataset_version="d",
            start_date="2025-01-01", end_date="2025-06-30",
            benchmark_asset_id="SSE:000905",
        )
        assert _benchmark_source_tag(body) == "explicit"

    def test_tag_none_explicit_empty_not_fallen_back(self) -> None:
        from cquant.api_server.routes.backtests import (
            BacktestCreateBody,
            _benchmark_source_tag,
        )
        body = BacktestCreateBody(
            strategy_id="s", dataset_version="d",
            start_date="2025-01-01", end_date="2025-06-30",
            benchmark_asset_id="",
        )
        # 显式空串尊重：Body 默认值不覆盖显式传入的字段
        assert body.benchmark_asset_id == ""
        assert _benchmark_source_tag(body) == "none"
