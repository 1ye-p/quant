"""S1-T5: 零信号诚实化测试（G5）。

覆盖：
1. 零信号回测 → run 行 status='failed' 且 error_message 含「未产生信号」
   （此前：engine 吞异常 → 零指标结果照常落库，error_message 恒空）。
2. 全折失败 WF → 父 run 行 failed + error_message 落库后上抛
   （此前：父记录以 completed 全零指标掩盖折失败）。
3. 单折失败 → failed_folds_json 落库 + aggregated degraded 标记。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from cquant.backtest_vector.engine import StrategyProducedNoSignalsError
from cquant.backtest_vector.run import BacktestRunSpec, BacktestRunner
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

_ASSETS = ["SSE:600000", "SSE:600036"]


def _seed_prices(cat: Catalog, n_days: int, start: date) -> None:
    rows = []
    for a in _ASSETS:
        for i in range(n_days):
            d = start + timedelta(days=i)
            # 缓慢单边上行（+0.1%/日）：无 6% 大阳（entry 恒 False）、
            # close > MA20（ma_stop/take_profit 恒 False）→ 无买/卖信号
            close = 10.0 * (1.001 ** i)
            rows.append({
                "asset_id": a, "trade_date": d,
                "open": close * 0.99, "high": close * 1.02, "low": close * 0.98,
                "close": close, "volume": 1e6, "amount": close * 1e6,
                "adj_factor": 1.0, "adj_close": close, "is_suspended": False,
                "source": "test",
            })
    df = pl.DataFrame(rows)
    conn = cat._get_conn()
    conn.register("_s", df.to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, adj_factor, adj_close, is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, adj_factor, adj_close, is_suspended, source FROM _s"
    )
    conn.unregister("_s")


@pytest.fixture()
def zero_signal_catalog(tmp_path):
    """真实 Catalog + 文件型 DuckDB；价格模式无 6% 大阳（big_yang_gain 恒不满足）
    → 无论历史多长都是确定性零信号；同时提供足量天数供 WF 切分。"""
    cat = Catalog(db_path=tmp_path / "zero_signal.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    # 2023-01-02 起 800 天（~570 个交易日，满足 3 折 × min_fold_days=20 切分与 warmup）
    _seed_prices(cat, 800, date(2023, 1, 2))
    return cat


def _spec(start: date, end: date, walk_forward=None) -> BacktestRunSpec:
    return BacktestRunSpec(
        dataset_version="zero_signal_test",
        strategy_id="breakout_zs",
        strategy_type="BreakoutPullback",
        start_date=start,
        end_date=end,
        top_n=5,
        initial_cash=Decimal("1000000"),
        walk_forward=walk_forward,
    )


class TestZeroSignalExplicit:
    def test_zero_signal_run_fails_with_message(self, zero_signal_catalog) -> None:
        runner = BacktestRunner(zero_signal_catalog)
        with pytest.raises(StrategyProducedNoSignalsError) as excinfo:
            runner.run(_spec(date(2024, 2, 1), date(2024, 2, 20)))
        msg = str(excinfo.value)
        assert "未产生信号" in msg
        assert "2024-02-01" in msg and "2024-02-20" in msg

        df = zero_signal_catalog.query(
            "SELECT status, error_message FROM gold_backtest_runs"
        )
        assert df.height == 1
        assert df["status"][0] == "failed"
        assert "未产生信号" in df["error_message"][0]


class TestWalkForwardHonesty:
    def _wf_config(self, n_splits: int = 3):
        return SimpleNamespace(
            n_splits=n_splits, train_ratio=0.7, gap_days=0,
            window_type="sliding", step_days=None, purge_window=0,
        )

    def test_all_folds_failed_parent_failed(self, zero_signal_catalog) -> None:
        runner = BacktestRunner(zero_signal_catalog)
        with pytest.raises(RuntimeError, match="All walk-forward folds failed"):
            runner.run(_spec(
                date(2024, 1, 2), date(2025, 1, 31), walk_forward=self._wf_config(),
            ))
        # 父 run 行必须显式 failed + error_message（此前无 run 行、job 只有
        # 200 字符截断错误串）
        df = zero_signal_catalog.query(
            "SELECT status, error_message, is_walk_forward FROM gold_backtest_runs "
            "WHERE is_walk_forward = TRUE"
        )
        assert df.height == 1
        assert df["status"][0] == "failed"
        assert "folds failed" in df["error_message"][0]

    def test_partial_fold_failure_degraded_aggregation(
        self, zero_signal_catalog,
    ) -> None:
        runner = BacktestRunner(zero_signal_catalog)
        run_id = runner._persist_walk_forward_result(
            _spec(date(2024, 1, 2), date(2024, 2, 28)),
            fold_results=[{
                "fold_id": 0, "train_start": "2024-01-02", "train_end": "2024-01-31",
                "test_start": "2024-02-01", "test_end": "2024-02-15",
                "run_id": "fold-run-0", "oos_sharpe": 1.0,
            }],
            aggregated={"oos_sharpe_ratio_mean": 1.0, "degraded": True,
                        "successful_folds": 1, "failed_folds": 2},
            failed_folds=[
                {"fold_id": 1, "error": "Strategy produced no signals"},
                {"fold_id": 2, "error": "Strategy produced no signals"},
            ],
        )
        df = zero_signal_catalog.query(
            "SELECT aggregated_metrics_json, failed_folds_json, status "
            "FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
        agg = json.loads(df["aggregated_metrics_json"][0])
        assert agg["degraded"] is True
        assert agg["failed_folds"] == 2
        failed = json.loads(df["failed_folds_json"][0])
        assert {f["fold_id"] for f in failed} == {1, 2}
        assert "no signals" in failed[0]["error"]
