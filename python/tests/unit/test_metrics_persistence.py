"""Tests for IR/TE/Alpha persistence in backtest run artifacts.

R0-G2 fixture repair: the original fixture provisioned prices only, so the
StaticTopN strategy received no features and emitted no signals — which
S1-T5 zero-signal honesty now rejects (StrategyProducedNoSignalsError)
instead of silently producing an empty run. gold_factor_values rows are
provisioned so the production assembly path completes and the artifact
assertions test what they were written to test (IR/TE/alpha persistence).
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.run import BacktestRunSpec, BacktestRunner
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

_FS_VERSION = "fs_metrics_persist_v1"


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    rng = np.random.default_rng(42)
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(5)]
    assets = ["SSE:600036", "SSE:000001", "BM:CSI300"]
    rows = []
    p = {a: 50.0 for a in assets}
    for d in dates:
        for a in assets:
            p[a] *= 1 + rng.normal(0.001, 0.01)
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": p[a], "high": p[a]*1.01, "low": p[a]*0.99,
                "close": p[a], "volume": 1e6, "amount": p[a]*1e6,
                "adj_factor": 1.0, "adj_close": p[a], "is_suspended": False,
                "limit_up": p[a]*1.1, "limit_down": p[a]*0.9,
                "source": "test", "ingestion_id": "test_ingest_001",
            })
    df = pl.DataFrame(rows)
    conn = cat._get_conn()
    conn.register("_price_stage", df.to_arrow())
    conn.execute("INSERT INTO silver_prices_1d SELECT * FROM _price_stage")
    conn.unregister("_price_stage")

    # StaticTopN sort factor — differentiated values so top_n=2 is stable.
    feature_rows = []
    for row in rows:
        if row["asset_id"] in ("SSE:600036", "SSE:000001"):
            feature_rows.append((
                _FS_VERSION, "ret_20d", row["trade_date"],
                row["asset_id"],
                0.02 if row["asset_id"] == "SSE:600036" else 0.01,
            ))
    cat.upsert(
        "gold_factor_values",
        ["feature_set_version", "factor_name", "trade_date", "asset_id", "value"],
        feature_rows,
        ["feature_set_version", "factor_name", "trade_date", "asset_id"],
    )
    return cat


def _run_with_artifact(catalog: Catalog, tmp_path: Path) -> dict:
    """Run the standard spec and return the persisted metrics JSON."""
    runner = BacktestRunner(catalog)
    spec = BacktestRunSpec(
        dataset_version="test_v1",
        strategy_id="top2",
        start_date=date(2025, 1, 2),
        end_date=date(2025, 1, 6),
        top_n=2,
        feature_set_version=_FS_VERSION,
        initial_cash=Decimal("100000"),
        benchmark_asset_id="BM:CSI300",
    )
    run_id = runner.run(spec)
    artifact = Path("data/backtest_artifacts") / f"{run_id}.json"
    assert artifact.exists(), f"metrics artifact missing: {artifact}"
    return json.loads(artifact.read_text())


class TestMetricsPersistence:
    def test_metrics_json_contains_ir_fields(
        self, catalog, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)  # artifacts land in tmp, not the repo
        data = _run_with_artifact(catalog, tmp_path)

        assert "information_ratio" in data
        assert "tracking_error" in data
        assert "alpha" in data

    def test_ir_value_is_number_or_none(
        self, catalog, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        data = _run_with_artifact(catalog, tmp_path)

        ir = data["information_ratio"]
        assert ir is None or isinstance(ir, (int, float))
