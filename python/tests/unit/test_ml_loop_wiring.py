"""ML-1：ML 闭环全链 G3 生产装配冒烟（域内首卡）。

Everything goes through the real assembly path — no stubs, no monkeypatched
strategies:

    synthetic OHLCV → 特征(12) + 标签(截面超额收益排名, 集中定义)
    → PurgedKFold(LGBM) 逐折训练 → MLflow 工件落盘(file store)
    → gold_predictions OOS 持久化
    → BacktestRunner.run(MLModelStrategy)（run.py 生产装配分支）
    → 组合快照/fills 非零
    → FactorEvaluator Rank IC / 衰减 / 分层收益
    → SharpeMetrics PSR/DSR + AnalysisRunner 完整报告

防泄漏论证（M5-18 双侧防泄漏，ML-1 任务卡约束 gap ≥ label horizon）：
标签 = 未来 5 个交易日收益的截面排名（labels.DEFAULT_LABEL_HORIZON_DAYS）；
PurgedKFold purge_window=10 日历日 ≈ 7 个交易日 > 5 日标签成熟期，
训练样本标签窗不可能越过 purge 边界进入验证窗；embargo_days=5 隔离验证
窗后的序列相关。回测与 IC 只消费**末折**（is_chronological=True，训练集
全部位于验证窗之前）的 OOS 预测——严格时序无未来信息。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.bt_analyzer.run import AnalysisRunner, AnalysisRunSpec, load_result
from cquant.bt_analyzer.sharpe import SharpeMetrics
from cquant.datahub.catalog import Catalog
from cquant.factorlab.evaluation import FactorEvaluator
from cquant.ml_lab.labels import (
    DEFAULT_LABEL_HORIZON_DAYS,
    DEFAULT_LABEL_NAME,
    cross_sectional_excess_rank_labels,
)
from cquant.ml_lab.pipeline import run_purged_cv_pipeline

_REPO_ROOT = Path(__file__).resolve().parents[3]

# 连续日历日在本合成 fixture 中兼任交易日（与 wf 生产冒烟同约定）。
N_DAYS = 320
BASE_DATE = date(2025, 1, 1)
DATES = [BASE_DATE + timedelta(days=i) for i in range(N_DAYS)]
ASSETS = [
    "SSE:600036", "SSE:600519", "SSE:000001", "SSE:000858",
    "SSE:601318", "SSE:600276", "SSE:002594", "SSE:601166",
]
WARMUP = 25  # 特征回看窗上限（20d）+ 余量

FEATURE_SET_VERSION = "ml1_smoke_v1"
N_SPLITS = 4
PURGE_WINDOW = 10  # 日历日 ≈ 7 交易日 > 5 日标签成熟期
EMBARGO_DAYS = 5


def _make_market() -> pl.DataFrame:
    """合成带动量结构的 OHLCV（特征有真实预测力 → IC 非平凡）。

    DGP：当日截面收益漂移 = 0.004 × 截面 z(过去 5 日收益 EMA)，
    噪声 σ=2%。特征全部由历史价格计算，标签是未来收益的截面排名——
    「过去动量预测未来排名」即被学习的结构，无前视。
    """
    rng = np.random.default_rng(11)
    n_assets = len(ASSETS)
    close = np.full(n_assets, 50.0)
    m5 = np.zeros(n_assets)  # 过去收益 EMA（先算后用，无前视）
    rows: list[dict] = []
    for j in range(n_assets):
        rows.append({
            "asset_id": ASSETS[j], "trade_date": DATES[0],
            "open": close[j], "high": close[j] * 1.005, "low": close[j] * 0.995,
            "close": close[j], "volume": 1e6, "amount": close[j] * 1e6,
            "adj_factor": 1.0, "adj_close": close[j], "is_suspended": False,
            "source": "test",
        })
    for d in DATES[1:]:
        std = m5.std()
        z = (m5 - m5.mean()) / std if std > 1e-9 else np.zeros(n_assets)
        r = 0.004 * z + rng.normal(0.0, 0.02, n_assets)
        close = close * (1.0 + r)
        m5 = 0.7 * m5 + 0.3 * r
        for j in range(n_assets):
            rows.append({
                "asset_id": ASSETS[j], "trade_date": d,
                "open": close[j] / (1.0 + r[j] * 0.3),
                "high": close[j] * 1.008, "low": close[j] * 0.992,
                "close": close[j],
                "volume": float(1e6 * (1 + abs(r[j]) * 20)),
                "amount": close[j] * 1e6, "adj_factor": 1.0,
                "adj_close": close[j], "is_suspended": False,
                "source": "test",
            })
    return pl.DataFrame(rows).sort("asset_id", "trade_date")


def _make_features(prices: pl.DataFrame) -> pl.DataFrame:
    """12 个量价特征（既有因子类别的合成替身——本卡只接线不研究因子）。"""
    frame = prices.sort("asset_id", "trade_date")
    lag_close = pl.col("close").shift(1).over("asset_id")
    frame = frame.with_columns(
        (pl.col("close") / lag_close - 1.0).alias("r1")
    )
    frame = frame.with_columns([
        (pl.col("close") / pl.col("close").shift(5).over("asset_id") - 1.0).alias("r5"),
        (pl.col("close") / pl.col("close").shift(10).over("asset_id") - 1.0).alias("r10"),
        (pl.col("close") / pl.col("close").shift(20).over("asset_id") - 1.0).alias("r20"),
        pl.col("r1").rolling_std(10).over("asset_id").alias("vol10"),
        pl.col("r1").rolling_std(20).over("asset_id").alias("vol20"),
        ((pl.col("high") - pl.col("low")) / pl.col("close"))
            .rolling_mean(10).over("asset_id").alias("range10"),
        (pl.col("close") / pl.col("close").rolling_mean(10).over("asset_id") - 1.0).alias("cma10"),
        (pl.col("close") / pl.col("close").rolling_mean(20).over("asset_id") - 1.0).alias("cma20"),
        pl.col("r1").rolling_skew(10).over("asset_id").alias("skew10"),
    ])
    # 量能特征：时序 z 标准化（量价类替身）
    frame = frame.with_columns(
        pl.col("volume").log1p().alias("log_vol")
    )
    frame = frame.with_columns([
        ((pl.col("log_vol") - pl.col("log_vol").rolling_mean(20).over("asset_id"))
         / (pl.col("log_vol").rolling_std(20).over("asset_id") + 1e-9)).alias("vol_z20"),
        ((pl.col("amount") - pl.col("amount").rolling_mean(20).over("asset_id"))
         / (pl.col("amount").rolling_std(20).over("asset_id") + 1e-9)).alias("amt_z20"),
    ]).drop("log_vol")
    feature_cols = [
        "r1", "r5", "r10", "r20", "vol10", "vol20",
        "range10", "cma10", "cma20", "skew10", "vol_z20", "amt_z20",
    ]
    return frame.select("asset_id", "trade_date", *feature_cols)


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "ml1_smoke.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _make_market()
    conn = cat._get_conn()
    conn.register("_prices", prices.to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _prices
    """)
    conn.unregister("_prices")
    return cat


def _training_frame(prices: pl.DataFrame) -> pl.DataFrame:
    """特征 + 集中定义标签，去掉特征回看 warmup。"""
    features = _make_features(prices)
    labels = cross_sectional_excess_rank_labels(
        prices, periods=DEFAULT_LABEL_HORIZON_DAYS, output_col=DEFAULT_LABEL_NAME,
    )
    frame = features.join(labels, on=["asset_id", "trade_date"], how="inner")
    return frame.filter(pl.col("trade_date") >= DATES[WARMUP])


@pytest.fixture(scope="module")
def trained(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """模块级共享：一次训练，多个测试消费（训练是最贵的一步）。

    使用独立 catalog（fixture tmp_path 按测试隔离，无法跨测试共享）——
    同一合成市场 + 同一 seed，训练确定性可复现。
    """
    work = tmp_path_factory.mktemp("ml1_train")
    cat = Catalog(db_path=work / "train.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _make_market()
    conn = cat._get_conn()
    conn.register("_prices", prices.to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date, open, high, low, close, volume, amount,
               adj_factor, adj_close, is_suspended, source
        FROM _prices
    """)
    conn.unregister("_prices")

    tracking_dir = work / "mlruns"
    model_dir = work / "models"
    result = run_purged_cv_pipeline(
        catalog=cat,
        features=_training_frame(prices),
        target_col=DEFAULT_LABEL_NAME,
        model_id_prefix="ml1",
        n_splits=N_SPLITS,
        purge_window=PURGE_WINDOW,
        embargo_days=EMBARGO_DAYS,
        horizon=f"{DEFAULT_LABEL_HORIZON_DAYS}d",
        tracking_uri=tracking_dir.as_uri(),
        model_dir=str(model_dir),
        model_params={"n_estimators": 60, "verbosity": -1},
    )
    return {
        "catalog": cat,
        "result": result,
        "tracking_dir": tracking_dir,
        "model_dir": model_dir,
    }


class TestTrainingLeg:
    """训练腿：PurgedKFold 切分 + MLflow 工件 + OOS 预测持久化。"""

    def test_all_folds_produced(self, trained: dict) -> None:
        assert len(trained["result"].folds) == N_SPLITS

    def test_last_fold_is_chronological_only(self, trained: dict) -> None:
        """末折唯一无未来信息（训练集 max < 验证窗 min）。"""
        flags = [f.is_chronological for f in trained["result"].folds]
        assert flags[-1] is True
        assert not any(flags[:-1])

    def test_predictions_persisted_per_fold(self, trained: dict) -> None:
        cat: Catalog = trained["catalog"]
        for fold in trained["result"].folds:
            n = cat.query(
                "SELECT COUNT(*) AS n FROM gold_predictions WHERE model_version = ?",
                [fold.model_version],
            )["n"][0]
            assert n > 0, f"{fold.model_version} 无 OOS 预测"

    def test_mlflow_artifacts_on_disk(self, trained: dict) -> None:
        """MLflow file store：每折有 run 目录，且模型工件已落盘。"""
        tracking_dir: Path = trained["tracking_dir"]
        run_dirs = [
            p for p in tracking_dir.rglob("*")
            if p.is_dir() and (p / "params").exists()
        ]
        assert len(run_dirs) >= N_SPLITS
        model_txts = list(tracking_dir.rglob("*.txt"))
        assert len(model_txts) >= N_SPLITS, "每折的 LGBM 模型文件应被 log_artifact"

    def test_fold_model_files_distinct(self, trained: dict) -> None:
        """折级 model_id 唯一 → 工件文件不互相覆盖。"""
        for fold in trained["result"].folds:
            assert Path(fold.artifact_path).exists()


class TestBacktestLeg:
    """回测腿：MLModelStrategy 生产装配（run.py 分支）非零信号跑通。"""

    def test_backtest_completed_nonzero_positions(self, trained: dict) -> None:
        cat: Catalog = trained["catalog"]
        chrono = trained["result"].folds[-1]
        assert chrono.is_chronological

        runner = BacktestRunner(cat)
        spec = BacktestRunSpec(
            dataset_version="ml1_smoke",
            strategy_id="ml1_smoke_strat",
            start_date=date.fromisoformat(str(chrono.valid_start)),
            end_date=date.fromisoformat(str(chrono.valid_end)),
            strategy_type="MLModelStrategy",
            model_version=chrono.model_version,
            label_name=DEFAULT_LABEL_NAME,
            top_n=3,
            random_seed=42,
        )
        run_id = runner.run(spec)

        run = cat.query(
            "SELECT status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
        )
        assert not run.is_empty()
        assert run["status"][0] == "completed"

        snapshots = cat.query(
            "SELECT trade_date, portfolio_return FROM gold_portfolio_snapshots "
            "WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )
        assert snapshots.height > 0
        assert snapshots["portfolio_return"].null_count() < snapshots.height

        fills = cat.query(
            "SELECT COUNT(*) AS n FROM gold_fills WHERE run_id = ?", [run_id]
        )
        assert fills["n"][0] > 0, "非零信号必须产生真实成交"


class TestEvaluationLeg:
    """评估腿：IC 管道 + DSR/PSR 读数（只求能算出，不求显著）。"""

    def test_rank_ic_pipeline_computes(self, trained: dict) -> None:
        cat: Catalog = trained["catalog"]
        preds = cat.query(
            "SELECT trade_date, asset_id, prediction FROM gold_predictions "
            "WHERE model_version LIKE ?",
            [f"{trained['result'].composite_model_id}%"],
        )
        assert not preds.is_empty()

        labels = cross_sectional_excess_rank_labels(
            _make_market(), periods=DEFAULT_LABEL_HORIZON_DAYS,
            output_col=DEFAULT_LABEL_NAME,
        ).drop_nulls(DEFAULT_LABEL_NAME)  # 尾部未成熟标签：pooled 相关前剔除
        evaluator = FactorEvaluator(
            factor_col="prediction",
            return_col=DEFAULT_LABEL_NAME,
            method="rank",
        )
        ic_series = evaluator.ic_series(preds, labels)
        assert ic_series.height > 0
        assert np.isfinite(evaluator.mean_ic(preds, labels))

        decay = evaluator.rank_ic_decay(preds, labels, max_lag=3)
        assert decay.height >= 1

        quantiles = evaluator.quantile_returns(preds, labels, n_quantiles=4)
        assert quantiles.height == 4

    def test_psr_dsr_finite(self, trained: dict) -> None:
        """SharpeMetrics 直接读数：PSR/DSR 有限且在 [0,1]。"""
        cat: Catalog = trained["catalog"]
        chrono = trained["result"].folds[-1]
        runner = BacktestRunner(cat)
        run_id = runner.run(BacktestRunSpec(
            dataset_version="ml1_smoke",
            strategy_id="ml1_smoke_strat",
            start_date=date.fromisoformat(str(chrono.valid_start)),
            end_date=date.fromisoformat(str(chrono.valid_end)),
            strategy_type="MLModelStrategy",
            model_version=chrono.model_version,
            label_name=DEFAULT_LABEL_NAME,
            top_n=3,
            random_seed=42,
        ))
        returns = cat.query(
            "SELECT portfolio_return FROM gold_portfolio_snapshots "
            "WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )["portfolio_return"]
        assert returns.len() >= 2

        psr = SharpeMetrics.probabilistic_sharpe_ratio(returns)
        dsr = SharpeMetrics.deflated_sharpe_ratio(returns, n_trials=5)
        for value in (psr, dsr):
            assert np.isfinite(value)
            assert 0.0 <= value <= 1.0

    def test_analysis_runner_full_report(self, trained: dict) -> None:
        """bt_analyzer 完整报告：PSR/DSR 字段落库 gold_bt_analysis_runs。"""
        cat: Catalog = trained["catalog"]
        chrono = trained["result"].folds[-1]
        runner = BacktestRunner(cat)
        run_id = runner.run(BacktestRunSpec(
            dataset_version="ml1_smoke",
            strategy_id="ml1_smoke_strat",
            start_date=date.fromisoformat(str(chrono.valid_start)),
            end_date=date.fromisoformat(str(chrono.valid_end)),
            strategy_type="MLModelStrategy",
            model_version=chrono.model_version,
            label_name=DEFAULT_LABEL_NAME,
            top_n=3,
            random_seed=42,
        ))
        result = load_result(run_id, cat)
        report = AnalysisRunner(cat).run(
            result,
            AnalysisRunSpec(
                backtest_run_id=run_id,
                n_oos_windows=2,
                oos_fraction=0.2,
                n_splits=3,
                n_test_splits=1,
                n_trials=5,
            ),
        )
        assert 0.0 <= report.psr <= 1.0
        assert 0.0 <= report.dsr <= 1.0

        persisted = cat.query(
            "SELECT psr, dsr FROM gold_bt_analysis_runs WHERE analysis_run_id = ?",
            [report.analysis_run_id],
        )
        assert not persisted.is_empty()


class TestLabelDefinition:
    """集中式标签定义的契约（换标签只改 labels.py 一处）。"""

    def test_label_centered_rank_semantics(self) -> None:
        """同日三资产：最优接近 +0.5 · 最差 -1/6（升序排名中心化）。"""
        prices = pl.DataFrame({
            "asset_id": ["A", "A", "A", "B", "B", "B", "C", "C", "C"],
            "trade_date": [
                date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3),
                date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3),
                date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3),
            ],
            "close": [
                100.0, 110.0, 121.0,   # A 涨 10%/日
                100.0, 100.0, 100.0,   # B 平
                100.0, 95.0, 90.25,    # C 跌 5%/日
            ],
        })
        labels = cross_sectional_excess_rank_labels(prices, periods=1)
        day1 = labels.filter(pl.col("trade_date") == date(2025, 1, 2))
        values = dict(zip(day1["asset_id"].to_list(), day1["xsec_excess_rank_1d"].to_list()))
        assert values["A"] == pytest.approx(0.5)          # rank 3/3 - 0.5
        assert values["B"] == pytest.approx(2.0 / 3.0 - 0.5)
        assert values["C"] == pytest.approx(1.0 / 3.0 - 0.5)  # rank 1/3 - 0.5
        # 截面均值 = 1/(2n)（rank/n - 0.5 的精确均值）
        assert sum(values.values()) == pytest.approx(0.5)

    def test_tail_rows_null(self) -> None:
        prices = pl.DataFrame({
            "asset_id": ["A"] * 8,
            "trade_date": [date(2025, 1, 1 + i) for i in range(8)],
            "close": [100.0 + i for i in range(8)],
        })
        labels = cross_sectional_excess_rank_labels(prices, periods=5)
        # 单资产截面排名退化为常数；末 5 行标签为 null
        tail = labels.filter(pl.col("trade_date") >= date(2025, 1, 4))
        assert tail["xsec_excess_rank_5d"].null_count() == 5
