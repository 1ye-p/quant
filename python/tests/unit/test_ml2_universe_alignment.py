"""ML-2：universe 对齐硬约束（Lead 裁决② / 任务卡现实约束 #1）。

ML-1 真数据实测根因：silver/gold 表含 880xxx 板块指数（有因子值、有
成交额），纯量价特征选择会把它们吸进训练面；回测 ``resolve_universe``
同源清洗后不可交易 → top 预测集中在指数 → fill 层全部拒单。
本套件验证 ``MLDataset.from_catalog`` 把「特征装载经 universe 同源过滤」
做成硬约束（同一 ``INDEX_EXCLUSION_SQL`` 常量，零语义漂移），
``run_online_prediction`` 的预测面同源过滤，以及空结果的 G5 显式失败。
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.ml_lab.datasets import MLDataset
from cquant.ml_lab.labels import cross_sectional_excess_rank_labels

_REPO_ROOT = Path(__file__).resolve().parents[3]

FSV = "ml2_univ_v1"
N_DAYS = 40
BASE = date(2025, 3, 3)
DATES = [BASE + timedelta(days=i) for i in range(N_DAYS)]
STOCKS = ["SSE:600036", "SSE:600519", "SZSE:000001"]
INDICES = ["SSE:880001", "SSE:880092"]  # 板块指数：有因子、有行情、不可交易


def _prices() -> pl.DataFrame:
    rows = []
    for i, aid in enumerate(STOCKS + INDICES):
        px = 50.0 + i * 7.0
        for j, d in enumerate(DATES):
            px *= 1.0 + (((i * 31 + j * 17) % 11) - 5.0) / 500.0
            rows.append({
                "asset_id": aid, "trade_date": d, "open": px, "high": px * 1.01,
                "low": px * 0.99, "close": px, "volume": 1e6, "amount": px * 1e6,
                "adj_factor": 1.0, "adj_close": px, "is_suspended": False,
                "source": "test",
            })
    return pl.DataFrame(rows).sort("asset_id", "trade_date")


def _factors(prices: pl.DataFrame) -> pl.DataFrame:
    """两个量价因子（r1 / r5）——指数与股票同样有值（复刻污染面）。"""
    frame = prices.sort("asset_id", "trade_date").with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("asset_id") - 1.0).alias("r1"),
        (pl.col("close") / pl.col("close").shift(5).over("asset_id") - 1.0).alias("r5"),
    ).drop_nulls(["r1", "r5"])
    return frame.melt(
        id_vars=["asset_id", "trade_date"], value_vars=["r1", "r5"],
        variable_name="factor_name", value_name="value",
    ).with_columns(pl.lit(FSV).alias("feature_set_version")).select(
        "feature_set_version", "factor_name", "trade_date", "asset_id", "value",
    )


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "ml2_univ.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _prices()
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
    conn.register("_f", _factors(prices).to_arrow())
    conn.execute("""
        INSERT OR REPLACE INTO gold_factor_values
            (feature_set_version, factor_name, trade_date, asset_id, value)
        SELECT feature_set_version, factor_name, trade_date, asset_id, value
        FROM _f
    """)
    conn.unregister("_f")
    return cat


def _labels(catalog: Catalog) -> pl.DataFrame:
    prices = catalog.query(
        "SELECT asset_id, trade_date, close FROM silver_prices_1d"
    )
    return cross_sectional_excess_rank_labels(prices, periods=5, output_col="lbl")


class TestFromCatalogUniverseFilter:
    def test_indices_excluded_by_default(self, catalog: Catalog) -> None:
        ds = MLDataset.from_catalog(
            catalog=catalog, feature_set_version=FSV,
            feature_names=["r1", "r5"], target_name="lbl", labels=_labels(catalog),
        )
        assets = set(ds.data["asset_id"].unique().to_list())
        assert assets == set(STOCKS), f"板块指数必须被同源剔除，实际：{assets}"

    def test_explicit_asset_ids_intersect(self, catalog: Catalog) -> None:
        ds = MLDataset.from_catalog(
            catalog=catalog, feature_set_version=FSV,
            feature_names=["r1", "r5"], target_name="lbl", labels=_labels(catalog),
            asset_ids=["SSE:600036", "SZSE:000001", "SSE:880001"],
        )
        assets = set(ds.data["asset_id"].unique().to_list())
        assert assets == {"SSE:600036", "SZSE:000001"}

    def test_index_only_universe_fails_loudly(self, catalog: Catalog) -> None:
        """显式池全是指数 → 过滤后为空 → G5 显式报错（不是空数据集）。"""
        with pytest.raises(ValueError, match="G5|为空"):
            MLDataset.from_catalog(
                catalog=catalog, feature_set_version=FSV,
                feature_names=["r1", "r5"], target_name="lbl",
                labels=_labels(catalog), asset_ids=INDICES,
            )

    def test_labels_join_covers_target(self, catalog: Catalog) -> None:
        ds = MLDataset.from_catalog(
            catalog=catalog, feature_set_version=FSV,
            feature_names=["r1", "r5"], target_name="lbl", labels=_labels(catalog),
        )
        assert ds.data["lbl"].null_count() == 0  # drop_null_target 默认开启
        assert ds.feature_names == ["r1", "r5"]

    def test_escalation_off_is_documented_escape(self, catalog: Catalog) -> None:
        """研究用逃生口仍存在（显式传 False）；生产入口不暴露该途径。"""
        ds = MLDataset.from_catalog(
            catalog=catalog, feature_set_version=FSV,
            feature_names=["r1", "r5"], target_name="lbl",
            labels=_labels(catalog), enforce_tradable=False,
        )
        assert set(INDICES) <= set(ds.data["asset_id"].unique().to_list())

    def test_missing_features_version_raises(self, catalog: Catalog) -> None:
        with pytest.raises(ValueError):
            MLDataset.from_catalog(
                catalog=catalog, feature_set_version="nope",
                feature_names=["r1"], target_name="lbl", labels=_labels(catalog),
            )


class TestOnlinePredictionUniverseFilter:
    """run_online_prediction 预测面同源过滤（真模型装配，非 stub）。"""

    @pytest.fixture()
    def trained_env(self, catalog: Catalog, tmp_path: Path) -> dict:
        from cquant.ml_lab.trainers.lgbm import LGBMTrainer

        ds = MLDataset.from_catalog(
            catalog=catalog, feature_set_version=FSV,
            feature_names=["r1", "r5"], target_name="lbl", labels=_labels(catalog),
        )
        trainer = LGBMTrainer()
        artifact = trainer.fit(
            ds.data.head(60), ds.data.tail(20),
            {
                "target_name": "lbl", "model_id": "ml2_online_t1",
                "params": {"n_estimators": 20, "verbosity": -1},
                "model_dir": str(tmp_path / "models"),
            },
        )
        catalog.execute(
            "INSERT OR REPLACE INTO meta_ml_jobs "
            "(job_id, trainer_name, feature_set_version, target_name, params_json, "
            " status, mlflow_run_id, artifact_path, submitted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NOW())",
            [
                "job_ml2_t1", artifact.trainer_name, FSV, "lbl", "{}",
                "completed", "run_ml2_t1", artifact.model_path,
            ],
        )
        return {"artifact": artifact, "trainer": trainer}

    def test_predictions_exclude_indices_and_persist(
        self, catalog: Catalog, trained_env: dict,
    ) -> None:
        from cquant.ml_lab.predict_service import run_online_prediction

        result = run_online_prediction(
            catalog, model_version="run_ml2_t1", target_date=str(DATES[-1]), top_n=10,
        )
        pred_assets = {p["asset_id"] for p in result["predictions"]}
        assert pred_assets <= set(STOCKS), "在线预测不得包含板块指数"

        persisted = catalog.query(
            "SELECT DISTINCT asset_id FROM gold_predictions WHERE model_version = 'run_ml2_t1'"
        )
        assert set(persisted["asset_id"].to_list()) <= set(STOCKS)
        assert persisted.height > 0

    def test_persistence_failure_raises_g5(
        self, catalog: Catalog, trained_env: dict,
    ) -> None:
        """持久化失败必须显式抛出（Lead 裁决①）——不再吞 warning 返回 top 列表。"""
        from cquant.ml_lab.predict_service import run_online_prediction

        class _FailingUpsert:
            """真 Catalog 的透传代理，仅 upsert 注入失败（失败路径注入）。"""

            def __init__(self, inner: Catalog) -> None:
                self._inner = inner

            def __getattr__(self, name: str):  # noqa: ANN204
                return getattr(self._inner, name)

            def upsert(self, *args: object, **kwargs: object) -> None:
                raise RuntimeError("injected upsert failure")

        with pytest.raises(RuntimeError, match="gold_predictions was NOT written"):
            run_online_prediction(
                _FailingUpsert(catalog), model_version="run_ml2_t1",
                target_date=str(DATES[-1]), top_n=5,
            )
