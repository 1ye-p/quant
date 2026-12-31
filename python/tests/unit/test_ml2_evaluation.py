"""ML-2：评估面板 + gold_prediction_accuracy 接线 + 标签对比语义。

覆盖：
- ``evaluate_model_predictions``：WF 部署 OOS 的 IC/衰减/分层/换手/净IC
  面板（FactorEvaluator 复用）+ ``gold_prediction_accuracy`` 落库
  （逐日 ic/rank_ic/hit_rate + panel_* 汇总）——ML-1 确认该表零生产
  写入方，ML-2 裁决=经本评估器接线；
- 集中标签构造器语义：excess-return 标签截面均值 ≈ 0；向量化
  triple-barrier 与循环参考实现 parity（逐行相等，含窗口不足 → null）。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.ml_lab.evaluation import evaluate_model_predictions
from cquant.ml_lab.labels import (
    cross_sectional_excess_rank_labels,
    cross_sectional_excess_return_labels,
    triple_barrier_labels,
    triple_barrier_labels_fast,
)
from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

_REPO_ROOT = Path(__file__).resolve().parents[3]

N_DAYS = 130
BASE = date(2025, 1, 1)
DATES = [BASE + timedelta(days=i) for i in range(N_DAYS)]
ASSETS = [f"SSE:60000{j}" for j in range(8)]


def _market(seed: int = 11) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    n = len(ASSETS)
    close = np.full(n, 50.0)
    m5 = np.zeros(n)
    rows: list[dict] = []
    for d in DATES:
        z = (m5 - m5.mean()) / (m5.std() + 1e-9)
        r = 0.004 * z + rng.normal(0.0, 0.02, n)
        close = close * (1.0 + r)
        m5 = 0.7 * m5 + 0.3 * r
        for j in range(n):
            rows.append({
                "asset_id": ASSETS[j], "trade_date": d,
                "open": close[j] / (1 + r[j] * 0.3), "high": close[j] * 1.008,
                "low": close[j] * 0.992, "close": close[j], "volume": 1e6,
                "amount": close[j] * 1e6, "adj_factor": 1.0, "adj_close": close[j],
                "is_suspended": False, "source": "test",
            })
    return pl.DataFrame(rows).sort("asset_id", "trade_date")


def _features(prices: pl.DataFrame) -> pl.DataFrame:
    frame = prices.sort("asset_id", "trade_date").with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("asset_id") - 1.0).alias("r1"),
        (pl.col("close") / pl.col("close").shift(5).over("asset_id") - 1.0).alias("r5"),
    )
    frame = frame.with_columns(
        pl.col("r1").rolling_std(10).over("asset_id").alias("vol10"),
    ).drop_nulls(["r1", "r5", "vol10"])
    labels = cross_sectional_excess_rank_labels(
        prices, periods=5, output_col="lbl",
    )
    return frame.join(labels, on=["asset_id", "trade_date"], how="inner").drop_nulls("lbl")


@pytest.fixture(scope="module")
def deployed(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """一次 WF 部署（真装配），多个评估测试消费。"""
    work = tmp_path_factory.mktemp("ml2_eval")
    cat = Catalog(db_path=work / "eval.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _market()
    conn = cat._get_conn()
    conn.register("_p", prices.to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _p
    """)
    conn.unregister("_p")
    frame = _features(prices)
    composite_id = run_ml_prediction_pipeline(
        catalog=cat, features=frame, target_col="lbl",
        model_id_prefix="ml2t", n_splits=3, gap_days=10,
        horizon="5d", model_type="lgbm",
        model_params={"n_estimators": 40, "verbosity": -1},
        label_horizon_trading_days=5,
        feature_names=["r1", "r5", "vol10"],
    )
    return {"catalog": cat, "composite_id": composite_id, "prices": prices}


class TestEvaluateModelPredictions:
    def test_panel_computes_and_persists(self, deployed: dict) -> None:
        cat: Catalog = deployed["catalog"]
        panel = evaluate_model_predictions(
            cat, deployed["composite_id"], match="prefix", horizon_days=5,
        )
        assert panel.n_eval_dates >= 10
        for key in ("mean_rank_ic", "mean_ic", "ic_positive_pct", "turnover", "net_ic"):
            assert np.isfinite(getattr(panel, key)), f"{key} 必须有限"
        assert panel.decay.height >= 1
        assert panel.quantiles.height >= 2
        assert panel.daily_ic.height == panel.n_eval_dates

        rows = cat.query(
            "SELECT metric_name, COUNT(*) n FROM gold_prediction_accuracy "
            "WHERE model_version = ? GROUP BY 1 ORDER BY 1",
            [deployed["composite_id"]],
        )
        metrics = dict(zip(rows["metric_name"].to_list(), rows["n"].to_list()))
        assert metrics.get("rank_ic", 0) >= 10, "逐日 rank_ic 必须落库"
        assert metrics.get("ic", 0) >= 10
        assert metrics.get("hit_rate", 0) >= 10
        assert metrics.get("panel_mean_rank_ic", 0) == 1, "面板级汇总行"
        assert metrics.get("panel_net_ic", 0) == 1
        assert metrics.get("panel_label_horizon_days", 0) == 1

    def test_prefix_match_requires_exact_prefix(self, deployed: dict) -> None:
        with pytest.raises(ValueError, match="G5"):
            evaluate_model_predictions(
                deployed["catalog"], "ml2t_nonexistent", horizon_days=5,
            )

    def test_window_filter(self, deployed: dict) -> None:
        cat: Catalog = deployed["catalog"]
        dmax = cat.query(
            "SELECT MAX(trade_date) d FROM gold_predictions "
            "WHERE model_version LIKE ?", [f"{deployed['composite_id']}%"],
        )["d"][0]
        with pytest.raises(ValueError, match="G5"):
            evaluate_model_predictions(
                cat, deployed["composite_id"], match="prefix",
                horizon_days=5, start_date=str(dmax + timedelta(days=30)),
            )


class TestLabelSemantics:
    def test_excess_return_label_zero_cross_sectional_mean(self) -> None:
        prices = _market(seed=3)
        labels = cross_sectional_excess_return_labels(prices, periods=5)
        per_date = labels.group_by("trade_date").agg(
            pl.col("xsec_excess_ret_5d").mean().alias("m")
        ).drop_nulls("m")
        assert (per_date["m"].abs() < 1e-9).all(), "截面超额标签的当日均值应为 0"
        # 尾部未成熟标签为 null
        last_day = labels["trade_date"].max()
        tail = labels.filter(pl.col("trade_date") == last_day)
        assert tail["xsec_excess_ret_5d"].null_count() == len(ASSETS)

    def test_rank_label_monotone_in_excess(self) -> None:
        prices = _market(seed=5)
        rank = cross_sectional_excess_rank_labels(prices, periods=5, output_col="rk")
        excess = cross_sectional_excess_return_labels(prices, periods=5)
        joined = rank.join(excess, on=["asset_id", "trade_date"]).drop_nulls()
        # rank 标签是超额标签的当日单调变换 ⇒ Spearman（秩序相关）=1；
        # Pearson 不为 1（rank 是非线性变换）——用秩序相关才检语义。
        corr = joined.group_by("trade_date").agg(
            pl.corr("rk", "xsec_excess_ret_5d", method="spearman").alias("rho")
        ).drop_nulls("rho")
        assert (corr["rho"] > 0.999).all(), "rank 标签 = 超额标签的当日单调变换"

    @pytest.mark.parametrize("seed", [1, 2, 3])
    def test_triple_barrier_fast_parity(self, seed: int) -> None:
        rng = np.random.default_rng(seed)
        rows = []
        for j in range(4):
            px = 100.0
            for i in range(60):
                px *= 1.0 + rng.normal(0.0, 0.03)
                rows.append({
                    "asset_id": f"A{j}", "trade_date": date(2025, 1, 1) + timedelta(days=i),
                    "close": px,
                })
        prices = pl.DataFrame(rows)

        reference = triple_barrier_labels(prices, upper_pct=0.05, lower_pct=-0.05, max_periods=10)
        fast = triple_barrier_labels_fast(prices, upper_pct=0.05, lower_pct=-0.05, max_periods=10)
        joined = reference.join(
            fast, on=["asset_id", "trade_date"], suffix="_fast"
        )
        assert joined.height == reference.height
        same = (
            (pl.col("tb_label") == pl.col("tb_label_fast"))
            | (pl.col("tb_label").is_null() & pl.col("tb_label_fast").is_null())
        )
        mismatches = joined.filter(~same).height
        assert mismatches == 0, f"fast/loop triple-barrier 语义分歧 {mismatches} 行"
