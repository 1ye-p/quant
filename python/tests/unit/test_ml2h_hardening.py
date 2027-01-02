"""ML-2H：ML 管道安全硬化（安全审查 ml 域 7 项）。

覆盖（对应任务卡 docs/plans/2026-12-31-ml2h-hardening.md 七项处置）：

- #1 标签列特征面排除：注册表 + ``from_catalog``/selection/pipeline 入口断言；
- #2 run 唯一 model_version：复合 id 每次 run 唯一（无跨 run 行混合）；
- #3 LIKE 通配符：prefix 匹配改精确枚举（无 ``_``/``%`` 解析面）；
- #4 原子持久化：评估行先全量校验有限性再单批 upsert + 窗口替换；
- #5 post-gap 执法：验证窗后训练段间隔 ≥ 标签成熟期（或显式 EmbargoPolicy）；
- #6 per-asset 成熟度校验：实际标签成熟日（行轴 shift）不越入验证窗；
- #7 客户端安全错误：RuntimeError 文案不含内部异常细节（保留 __cause__）。

标注 ``red-first`` 的用例在硬化前失败（旧实现行为锚定），修复后转绿。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import polars as pl
import pytest

from cquant.datahub.catalog import Catalog
from cquant.ml_lab.labels import (
    LABEL_COLS,
    ensure_no_label_leakage,
    is_label_column,
    label_horizon_of,
    label_maturity_dates,
    register_label,
    require_label_horizon,
    strip_label_columns,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
BASE = date(2025, 1, 1)


def _dates(n: int) -> list[date]:
    return [BASE + timedelta(days=i) for i in range(n)]


def _panel_frame(n_days: int = 80, n_assets: int = 5, seed: int = 3) -> pl.DataFrame:
    """含一个回看特征 + 一个前向标签的合成 panel（无泄漏结构）。"""
    import numpy as np

    rng = np.random.default_rng(seed)
    ds = _dates(n_days)
    f = rng.normal(0.0, 1.0, (n_days, n_assets))
    tgt = np.zeros_like(f)
    tgt[1:] = 0.3 * f[:-1] + rng.normal(0.0, 1.0, (n_days - 1, n_assets))
    rows = []
    for i, d in enumerate(ds):
        for j in range(n_assets):
            rows.append(
                {
                    "asset_id": f"SSE:60000{j}",
                    "trade_date": d,
                    "f1": float(f[i, j]),
                    "tgt": float(tgt[i, j]),
                }
            )
    return pl.DataFrame(rows)


# ---------------------------------------------------------------------------
# #1 标签注册表 + 特征面排除
# ---------------------------------------------------------------------------


class TestLabelRegistry:
    def test_registered_labels_known_with_horizon(self) -> None:
        assert label_horizon_of("xsec_excess_rank_5d") == 5
        assert label_horizon_of("xsec_excess_ret_5d") == 5
        assert label_horizon_of("tb_label") == 10

    def test_parametric_family_parsed(self) -> None:
        assert label_horizon_of("xsec_excess_rank_10d") == 10
        assert label_horizon_of("xsec_excess_ret_3d") == 3

    def test_momentum_factor_naming_exempt(self) -> None:
        """ret_{n}d 与动量因子命名同形（20 因子面含 ret_5d）——不得按标签吸收。"""
        assert not is_label_column("ret_5d")
        assert not is_label_column("ret_1d")
        assert label_horizon_of("ret_5d") is None

    def test_unknown_label_fails_closed(self) -> None:
        with pytest.raises(ValueError, match="fail-closed|未注册"):
            require_label_horizon("my_custom_label")
        assert require_label_horizon("tb_label") == 10

    def test_register_label_extends_registry(self) -> None:
        register_label("my_custom_label", 7)
        try:
            assert is_label_column("my_custom_label")
            assert label_horizon_of("my_custom_label") == 7
        finally:  # 不污染其他用例
            from cquant.ml_lab import labels as labels_mod

            labels_mod._LABEL_REGISTRY.pop("my_custom_label", None)

    def test_strip_label_columns_preserves_order_and_factors(self) -> None:
        names = ["ret_5d", "vol_20d", "xsec_excess_rank_5d", "tb_label", "rsi_14d"]
        assert strip_label_columns(names) == ["ret_5d", "vol_20d", "rsi_14d"]

    def test_ensure_no_label_leakage(self) -> None:
        ensure_no_label_leakage(["f1", "f2"], "tgt", context="test")  # 干净面通过
        with pytest.raises(ValueError, match="目标列不得入特征面"):
            ensure_no_label_leakage(["f1", "tgt"], "tgt", context="test")
        with pytest.raises(ValueError, match="已注册标签列"):
            ensure_no_label_leakage(["f1", "tb_label"], "tgt", context="test")
        ensure_no_label_leakage(None, "tgt", context="test")  # None 语义=省缺推断


class TestFromCatalogLabelExclusion:
    """#1：``MLDataset.from_catalog`` labels 装配时特征面含目标列即 raise（red-first）。"""

    @pytest.fixture()
    def catalog(self, tmp_path: Path) -> Catalog:
        cat = Catalog(db_path=tmp_path / "h.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        conn = cat._get_conn()
        rows = [
            (f"SSE:60000{j}", d, "f1", float(i + j))
            for i, d in enumerate(_dates(30))
            for j in range(4)
        ]
        conn.register(
            "_g",
            pl.DataFrame(
                rows,
                schema=["asset_id", "trade_date", "factor_name", "value"],
                orient="row",
            ).to_arrow(),
        )
        conn.execute("""
            INSERT INTO gold_factor_values
                (feature_set_version, trade_date, asset_id, factor_name, value)
            SELECT 'fsv1', trade_date, asset_id, factor_name, value FROM _g
        """)
        conn.unregister("_g")
        return cat

    @staticmethod
    def _labels() -> pl.DataFrame:
        return pl.DataFrame(
            {
                "asset_id": [f"SSE:60000{j}" for j in range(4)] * 30,
                "trade_date": [d for d in _dates(30) for _ in range(4)],
                "tgt": [0.1] * 120,
            }
        )

    def test_target_in_feature_names_rejected(self, catalog: Catalog) -> None:
        from cquant.ml_lab.datasets import MLDataset

        with pytest.raises(ValueError, match="ML-2H #1|标签泄漏|目标列"):
            MLDataset.from_catalog(
                catalog=catalog,
                feature_set_version="fsv1",
                feature_names=["f1", "tgt"],
                target_name="tgt",
                labels=self._labels(),
            )

    def test_clean_labels_path_still_works(self, catalog: Catalog) -> None:
        from cquant.ml_lab.datasets import MLDataset

        ds = MLDataset.from_catalog(
            catalog=catalog,
            feature_set_version="fsv1",
            feature_names=["f1"],
            target_name="tgt",
            labels=self._labels(),
        )
        assert ds.feature_names == ["f1"]
        assert ds.data.height == 120


class TestPipelineEntryLabelExclusion:
    """#1：selection / pipeline 入口断言 target_col not in feature_names（red-first）。"""

    LGBM_TINY = {"n_estimators": 5, "verbosity": -1}

    def test_selection_rejects_target_in_features(self) -> None:
        from cquant.ml_lab.selection import CandidateSpec, run_model_selection

        with pytest.raises(ValueError, match="ML-2H #1|标签泄漏|目标列"):
            run_model_selection(
                _panel_frame(60),
                [CandidateSpec("x", "lgbm", self.LGBM_TINY, "tgt")],
                feature_names=["f1", "tgt"],
            )

    def test_selection_rejects_registered_label_in_features(self) -> None:
        from cquant.ml_lab.selection import CandidateSpec, run_model_selection

        frame = _panel_frame(60).with_columns(
            pl.lit(0.1).alias("tb_label"),
            pl.lit(0.1).alias("xsec_excess_ret_5d"),
        )
        with pytest.raises(ValueError, match="已注册标签列"):
            run_model_selection(
                frame,
                [CandidateSpec("x", "lgbm", self.LGBM_TINY, "tgt")],
                feature_names=["f1", "xsec_excess_ret_5d"],
            )

    def test_wf_pipeline_rejects_target_in_features(self, tmp_path: Path) -> None:
        from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

        with pytest.raises(ValueError, match="ML-2H #1|标签泄漏|目标列"):
            run_ml_prediction_pipeline(
                catalog=MagicMock(),
                features=_panel_frame(60),
                target_col="tgt",
                feature_names=["f1", "tgt"],
            )

    def test_wf_pipeline_rejects_registered_label_in_features(self) -> None:
        from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

        frame = _panel_frame(60).with_columns(pl.lit(0.1).alias("tb_label"))
        with pytest.raises(ValueError, match="已注册标签列"):
            run_ml_prediction_pipeline(
                catalog=MagicMock(),
                features=frame,
                target_col="tgt",
                feature_names=["f1", "tb_label"],
            )


# ---------------------------------------------------------------------------
# #2 run 唯一 model_version
# ---------------------------------------------------------------------------


class TestRunUniqueId:
    @pytest.fixture()
    def catalog(self, tmp_path: Path) -> Catalog:
        cat = Catalog(db_path=tmp_path / "h2.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        return cat

    def _deploy(self, catalog: Catalog, prefix: str, run_tag: str | None = None) -> str:
        from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

        return run_ml_prediction_pipeline(
            catalog=catalog,
            features=_panel_frame(70),
            target_col="tgt",
            model_id_prefix=prefix,
            n_splits=2,
            gap_days=10,
            horizon="1d",
            model_type="lgbm",
            model_params={"n_estimators": 5, "verbosity": -1},
            label_horizon_trading_days=1,
            feature_names=["f1"],
            run_tag=run_tag,
        )

    def test_composite_id_unique_per_run(self, catalog: Catalog) -> None:
        """red-first：同参两次部署必须产出互异复合 id（旧行为恒 'p_wf_2folds'）。"""
        id1 = self._deploy(catalog, "u")
        id2 = self._deploy(catalog, "u")
        assert id1 != id2, "复合 id 必须每次 run 唯一，否则跨 run 预测行混合"

    def test_run_tag_deterministic_override(self, catalog: Catalog) -> None:
        assert self._deploy(catalog, "u", run_tag="fixed01").endswith("_fixed01")

    def test_no_cross_run_row_mixing(self, catalog: Catalog) -> None:
        """run1 行在 run2 后保持原样（旧 id 混写/覆盖面为零）。"""
        id1 = self._deploy(catalog, "u")
        n1 = catalog.query(
            "SELECT COUNT(*) n FROM gold_predictions WHERE model_version LIKE ?",
            [f"{id1}%"],
        )["n"][0]
        self._deploy(catalog, "u")
        n1_after = catalog.query(
            "SELECT COUNT(*) n FROM gold_predictions WHERE model_version LIKE ?",
            [f"{id1}%"],
        )["n"][0]
        assert n1 == n1_after > 0


# ---------------------------------------------------------------------------
# #3 LIKE 通配符 → 精确前缀枚举
# ---------------------------------------------------------------------------


class TestPrefixEnumeration:
    """red-first：LIKE 的 ``_`` 通配使 'aXb_wf' 匹配模式 'a_b_wf'——必须排除。

    判别诱饵：``_`` 在 LIKE 模式里匹配任意单字符，复合 id 本身必含 ``_``
    （旧 ``LIKE '{composite}%'`` 的解析面）；字面 ``startswith`` 不受影响。
    """

    COMPOSITE = "a_b_wf"
    # 两者均被 LIKE 'a_b_wf%' 误匹配（位置 2/4 的 _ 通配），但字面前缀不同
    DECOYS = ("aXb_wf_fold0", "a_bXwf_fold0")

    @pytest.fixture()
    def catalog(self, tmp_path: Path) -> Catalog:
        cat = Catalog(db_path=tmp_path / "h3.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        conn = cat._get_conn()
        rows = []
        d0 = date(2025, 3, 1)
        # 组合本体 + 正常折：8 个交易日 × 3 资产
        for i in range(8):
            for j in range(3):
                for mv in (self.COMPOSITE, f"{self.COMPOSITE}_fold0"):
                    rows.append((mv, d0 + timedelta(days=i), f"SSE:60000{j}", 0.01 * j))
        # 诱饵：仅 `_` 通配位置的字面差异
        for mv in self.DECOYS:
            rows.append((mv, d0, "SSE:600000", 9.99))
        conn.register(
            "_p",
            pl.DataFrame(
                rows,
                schema=["model_version", "trade_date", "asset_id", "prediction"],
                orient="row",
            ).to_arrow(),
        )
        conn.execute("""
            INSERT INTO gold_predictions
                (model_version, trade_date, asset_id, prediction, horizon, label_name, confidence)
            SELECT model_version, trade_date, asset_id, prediction, '1d', 'tgt', NULL FROM _p
        """)
        conn.unregister("_p")
        return cat

    def test_fetch_excludes_wildcard_decoys(self, catalog: Catalog) -> None:
        from cquant.ml_lab.evaluation import fetch_predictions

        preds = fetch_predictions(catalog, self.COMPOSITE, match="prefix")
        versions = set(preds["model_version"].unique().to_list())
        assert versions == {self.COMPOSITE, f"{self.COMPOSITE}_fold0"}, (
            f"前缀匹配必须字面 startswith（无 _ 通配解析面），实际命中 {versions}"
        )

    def test_prefix_containing_percent_fails_closed(self, catalog: Catalog) -> None:
        """调用方前缀含 %：LIKE 'x%%' 匹配一切 x*；字面语义零匹配 → G5 拒绝。"""
        from cquant.ml_lab.evaluation import fetch_predictions

        with pytest.raises(ValueError, match="G5"):
            fetch_predictions(catalog, f"{self.COMPOSITE[:-1]}%", match="prefix")

    def test_fetch_exact_match(self, catalog: Catalog) -> None:
        from cquant.ml_lab.evaluation import fetch_predictions

        preds = fetch_predictions(catalog, self.COMPOSITE, match="exact")
        assert set(preds["model_version"].unique().to_list()) == {self.COMPOSITE}

    def test_fetch_missing_prefix_raises_g5(self, catalog: Catalog) -> None:
        from cquant.ml_lab.evaluation import fetch_predictions

        with pytest.raises(ValueError, match="G5"):
            fetch_predictions(catalog, "nope_zz", match="prefix")
        with pytest.raises(ValueError, match="G5"):
            fetch_predictions(catalog, "nope_zz", match="exact")

    def test_baseline_fold_window_enumeration(self, catalog: Catalog) -> None:
        from cquant.ml_lab.ml2_baseline import fold_windows_of

        wins = fold_windows_of(catalog, self.COMPOSITE)
        assert set(wins["model_version"].to_list()) == {
            self.COMPOSITE,
            f"{self.COMPOSITE}_fold0",
        }


# ---------------------------------------------------------------------------
# #4 原子持久化 + #2 窗口替换
# ---------------------------------------------------------------------------


class TestAccuracyAtomicPersist:
    @pytest.fixture()
    def catalog(self, tmp_path: Path) -> Catalog:
        cat = Catalog(db_path=tmp_path / "h4.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        return cat

    def test_non_finite_refused_zero_write(self, catalog: Catalog) -> None:
        from cquant.ml_lab.accuracy import AccuracyTracker

        tracker = AccuracyTracker(catalog)
        with pytest.raises(ValueError, match="non-finite|有限"):
            tracker.persist_metrics(
                "m1",
                [
                    ("2025-01-01", "ic", 0.1, 3),
                    ("2025-01-02", "ic", float("nan"), 3),
                ],
            )
        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_prediction_accuracy WHERE model_version='m1'"
        )["n"][0]
        assert n == 0, "批量内任一非有限值 → 整批零写入（原子性）"

    def test_replace_metrics_window(self, catalog: Catalog) -> None:
        from cquant.ml_lab.accuracy import AccuracyTracker

        tracker = AccuracyTracker(catalog)
        # 旧行：窗内过期 metric + 窗外应保留行
        tracker.persist_metrics(
            "m1",
            [
                ("2025-01-01", "stale_metric", 1.0, 3),
                ("2025-12-31", "keep_metric", 2.0, 3),
            ],
        )
        tracker.replace_metrics_window(
            "m1",
            "2025-01-01",
            "2025-01-31",
            [
                ("2025-01-01", "ic", 0.5, 10),
                ("2025-01-02", "rank_ic", 0.6, 10),
            ],
        )
        rows = catalog.query(
            "SELECT eval_date, metric_name, metric_value FROM gold_prediction_accuracy "
            "WHERE model_version='m1' ORDER BY eval_date, metric_name"
        )
        got = {(str(r[0]), r[1]): r[2] for r in rows.iter_rows()}
        assert ("2025-01-01", "stale_metric") not in got, "窗内旧行必须删除"
        assert got[("2025-01-01", "ic")] == 0.5
        assert got[("2025-01-02", "rank_ic")] == 0.6
        assert ("2025-12-31", "keep_metric") in got, "窗外行不受影响"

    def test_replace_validates_before_delete(self, catalog: Catalog) -> None:
        """校验先于删除：非有限批量 → 旧窗内行原样保留（无中间态丢行）。"""
        from cquant.ml_lab.accuracy import AccuracyTracker

        tracker = AccuracyTracker(catalog)
        tracker.persist_metrics("m2", [("2025-01-01", "ic", 0.25, 3)])
        with pytest.raises(ValueError, match="non-finite|有限"):
            tracker.replace_metrics_window(
                "m2",
                "2025-01-01",
                "2025-01-31",
                [
                    ("2025-01-02", "ic", float("inf"), 3),
                ],
            )
        kept = catalog.query(
            "SELECT metric_value FROM gold_prediction_accuracy "
            "WHERE model_version='m2' AND eval_date='2025-01-01'"
        )["metric_value"].to_list()
        assert kept == [0.25]


# ---------------------------------------------------------------------------
# #5 post-gap 执法 + #6 per-asset 成熟度
# ---------------------------------------------------------------------------


def _split_frames(
    train_dates: list[date],
    valid_dates: list[date],
    assets: list[str] = ("A", "B"),
) -> tuple[pl.DataFrame, pl.DataFrame]:
    def frame(dates: list[date]) -> pl.DataFrame:
        return pl.DataFrame(
            {
                "asset_id": [a for _ in dates for a in assets],
                "trade_date": [d for d in dates for _ in assets],
                "f1": 1.0,
            }
        )

    return frame(train_dates), frame(valid_dates)


class TestPostGapEnforcement:
    """间隔度量轴 = 全体切分日期的并集。

    真实 PurgedKFold 里，折 i 的 purged 日期由相邻折的 valid 覆盖进并集
    （valid 块无缝铺满全轴）——手造 fixture 必须同样「折块铺满 + 训练侧
    挖条」才能产生非零 gap；单一切分的独立 gap 日期不在任何帧里，轴坍缩。
    """

    @staticmethod
    def _kfold_like_splits(d: list[date], embargo_strip: int) -> list:
        """三折模拟：V0=d[0:10] V1=d[10:20] V2=d[20:30]，训练侧挖 purge/embargo 条。"""
        return [
            _split_frames(d[20:30], d[0:10]),  # 折 0：post-only
            _split_frames(d[0:5] + d[20 + embargo_strip : 30], d[10:20]),  # 折 1：双侧
            _split_frames(d[0:15], d[20:30]),  # 折 2：pre-only
        ]

    def test_post_gap_below_horizon_rejected(self) -> None:
        """red-first：pre 侧充足（折 1 pre_gap=5）但 post 段紧贴验证窗（gap=0）。"""
        from cquant.ml_lab.selection import verify_split_isolation

        splits = self._kfold_like_splits(_dates(30), embargo_strip=0)
        with pytest.raises(ValueError, match="post|后训练段"):
            verify_split_isolation(splits, horizon_trading_days=5)

    def test_post_gap_adequate_passes(self) -> None:
        from cquant.ml_lab.purged_kfold import PurgedKFold
        from cquant.ml_lab.selection import verify_split_isolation

        frame = _panel_frame(90, n_assets=3)
        splits = PurgedKFold(
            n_splits=3,
            purge_window=15,
            embargo_days=16,
        ).split(frame)
        report = verify_split_isolation(splits, horizon_trading_days=5)
        # purge=15/embargo=16 日历日（fixture 连续日历 = 交易日轴）：
        # 各折 pre_gap=15 ≥ 5、post_gap=16 ≥ 5；末折无 post 段。
        assert all(r["pre_gap_trading_days"] >= 5 for r in report if not r["post_only_train"])
        posts = [r for r in report if r["post_gap_trading_days"] is not None]
        assert posts, "K-fold 前两折必有 post 段"
        assert all(r["post_gap_trading_days"] == 16 for r in posts)
        assert all(r["post_gap_ok"] is True for r in posts)
        assert report[-1]["post_gap_trading_days"] is None  # 末折无 post 段

    def test_embargo_policy_declares_instead_of_raising(self) -> None:
        from cquant.ml_lab.selection import EmbargoPolicy, verify_split_isolation

        splits = self._kfold_like_splits(_dates(30), embargo_strip=5)
        # embargo_strip=5 → 折 1 post_gap=5 ≥ 5 本就通过；置 0 制造违例后声明：
        splits_viol = self._kfold_like_splits(_dates(30), embargo_strip=0)
        report = verify_split_isolation(
            splits_viol,
            5,
            post_gap_policy=EmbargoPolicy(8, note="选型层读数冻结"),
        )
        assert report[1]["post_gap_ok"] is False
        assert "embargo=8" in report[1]["post_gap_policy"]
        # 合规切分 + 声明：ok=True 且政策仍留痕
        report2 = verify_split_isolation(
            splits,
            5,
            post_gap_policy=EmbargoPolicy(8),
        )
        assert all(r["post_gap_ok"] for r in report2 if r["post_gap_trading_days"] is not None)

    def test_pre_gap_rejection_still_enforced(self) -> None:
        """pre 侧执法不受 #5 影响：purge 不足（embargo 充足）仍被拒。"""
        from cquant.ml_lab.purged_kfold import PurgedKFold
        from cquant.ml_lab.selection import verify_split_isolation

        frame = _panel_frame(90, n_assets=2)
        splits = PurgedKFold(n_splits=3, purge_window=2, embargo_days=16).split(frame)
        with pytest.raises(ValueError, match="训练-验证边界间隔"):
            verify_split_isolation(splits, horizon_trading_days=10)

    def test_no_post_segment_vacuous(self) -> None:
        from cquant.ml_lab.selection import verify_split_isolation

        d = _dates(30)
        # 主切分无 post 段；辅切分补齐并集轴的 d15-d19（fold-0 型，
        # post_gap=5 合法，require_pre 默认 False 不约束 post-only 折）。
        splits = [
            _split_frames(d[:15], d[20:30]),  # 主切分（无 post 段）
            _split_frames(d[10:20], d[:5]),  # 补并集轴（fold-0 型）
        ]
        report = verify_split_isolation(splits, 5)
        assert report[0]["post_gap_trading_days"] is None
        assert report[0]["post_gap_ok"] is None


class TestPerAssetMaturity:
    """#6：停牌资产的行轴成熟日越入验证窗 → 全局轴 gap 检查抓不到，per-asset 校验拒绝。

    切分经真实 PurgedKFold 生成（purge/embargo ≥ horizon，全局轴检查全过）；
    违例注入在**成熟度映射**里——停牌资产 A 的行轴成熟日远超全局 d+H。
    """

    HORIZON = 5

    @staticmethod
    def _dense_splits():
        from cquant.ml_lab.purged_kfold import PurgedKFold

        frame = _panel_frame(90, n_assets=2, seed=5)
        return PurgedKFold(n_splits=3, purge_window=15, embargo_days=16).split(frame)

    def _clean_maturity(self) -> pl.DataFrame:
        """连续轴映射：成熟日 = 全局 d + H（无缺口）。"""
        d = _dates(90)
        rows = [
            {
                "asset_id": a,
                "trade_date": dt,
                "label_matures_at": d[i + self.HORIZON] if i + self.HORIZON < len(d) else None,
            }
            for i, dt in enumerate(d)
            for a in ("SSE:600000", "SSE:600001")
        ]
        return pl.DataFrame(rows)

    @staticmethod
    def _maturity(prices: pl.DataFrame, horizon: int) -> pl.DataFrame:
        return label_maturity_dates(prices, horizon)

    def test_maturity_helper_axis_semantics(self) -> None:
        prices = pl.DataFrame(
            {
                "asset_id": ["A"] * 6,
                "trade_date": _dates(6),
            }
        )
        mat = self._maturity(prices, 2)
        assert mat["label_matures_at"].to_list() == _dates(6)[2:] + [None, None]

    def test_helper_capture_suspension_jump(self) -> None:
        """行轴 shift 语义：停牌 10 日的资产，5 行后成熟日跨过停牌窗。"""
        d = _dates(30)
        suspended_axis = d[:10] + d[20:]  # A 停牌 d10-d19
        prices_a = pl.DataFrame(
            {"asset_id": ["A"] * len(suspended_axis), "trade_date": suspended_axis}
        )
        mat = self._maturity(prices_a, 5)
        matures = dict(
            zip(
                mat["trade_date"].to_list(),
                mat["label_matures_at"].to_list(),
            )
        )
        assert matures[d[9]] == d[24], "d9 的标签用第 5 行后（d24）的价格——跨停牌窗"

    def test_suspended_asset_maturity_violation_raises(self) -> None:
        """red-first：全局轴 gap 全过，但 A 的训练标签成熟日落在验证窗内。"""
        from cquant.ml_lab.selection import verify_split_isolation

        maturity = self._clean_maturity().with_columns(
            pl.when(
                (pl.col("asset_id") == "SSE:600000")
                & pl.col("trade_date").is_between(_dates(90)[0], _dates(90)[9])
            )
            .then(pl.lit(_dates(90)[40]))  # 停牌跨界的行轴成熟日
            .otherwise(pl.col("label_matures_at"))
            .alias("label_matures_at")
        )
        with pytest.raises(ValueError, match="per-asset|成熟度"):
            verify_split_isolation(
                self._dense_splits(),
                self.HORIZON,
                label_maturity=maturity,
            )

    def test_mark_mode_records_without_raising(self) -> None:
        from cquant.ml_lab.selection import verify_split_isolation

        maturity = self._clean_maturity().with_columns(
            pl.when(
                (pl.col("asset_id") == "SSE:600000")
                & pl.col("trade_date").is_between(_dates(90)[0], _dates(90)[9])
            )
            .then(pl.lit(_dates(90)[40]))
            .otherwise(pl.col("label_matures_at"))
            .alias("label_matures_at")
        )
        report = verify_split_isolation(
            self._dense_splits(),
            self.HORIZON,
            label_maturity=maturity,
            maturity_mode="mark",
        )
        assert all(r["maturity_checked"] for r in report)
        assert any(r["maturity_pre_violations"] >= 1 for r in report)
        assert any(r["maturity_worst"] is not None for r in report)

    def test_clean_contiguous_frame_passes_maturity(self) -> None:
        from cquant.ml_lab.selection import verify_split_isolation

        report = verify_split_isolation(
            self._dense_splits(),
            self.HORIZON,
            label_maturity=self._clean_maturity(),
        )
        assert len(report) == 3
        assert all(r["maturity_pre_violations"] == 0 for r in report)
        assert all(r["maturity_post_violations"] == 0 for r in report)

    def test_maturity_map_rejects_unknown_columns(self) -> None:
        from cquant.ml_lab.selection import verify_split_isolation

        bad = pl.DataFrame({"asset_id": ["A"], "trade_date": [BASE], "wrong": [BASE]})
        with pytest.raises(ValueError, match="label_matures_at"):
            verify_split_isolation(
                self._dense_splits(),
                self.HORIZON,
                label_maturity=bad,
            )

    def test_maturity_without_horizon_rejected_in_selection(self) -> None:
        """选择性校验禁止：给 maturity 不给 horizon 的入口直接拒绝。"""
        from cquant.ml_lab.selection import CandidateSpec, run_model_selection

        with pytest.raises(ValueError, match="不许选择性校验|label_horizon"):
            run_model_selection(
                _panel_frame(60),
                [CandidateSpec("x", "lgbm", {"n_estimators": 5, "verbosity": -1}, "tgt")],
                feature_names=["f1"],
                label_maturity=self._clean_maturity(),
            )


# ---------------------------------------------------------------------------
# #7 客户端安全错误
# ---------------------------------------------------------------------------


class TestSafeClientError:
    def test_runtime_error_hides_internal_detail(self) -> None:
        """red-first：旧文案含 '{exc}'（内部异常细节直达客户端）。"""
        from cquant.ml_lab import predict_service as ps

        catalog = MagicMock()
        catalog.query = MagicMock(side_effect=_meta_jobs_rows)
        with (
            patch.object(
                ps,
                "_load_model",
                return_value=MagicMock(),
            ),
            patch.object(
                ps,
                "_predict_with_model",
                return_value=pl.Series("prediction", [0.1]),
            ),
            patch(
                "cquant.ml_lab.base.persist_predictions",
                side_effect=ValueError("secret detail: /Users/x/db.duckdb locked"),
            ),
        ):
            with pytest.raises(RuntimeError) as exc_info:
                ps.run_online_prediction(
                    catalog,
                    "m1",
                    target_date="2025-01-01",
                    top_n=1,
                )
        message = str(exc_info.value)
        assert "secret detail" not in message
        assert "/Users/x" not in message
        assert isinstance(exc_info.value.__cause__, ValueError), "服务端 __cause__ 保留"


def _meta_jobs_rows(sql: str, params: list | None = None) -> pl.DataFrame:
    if "meta_ml_jobs" in sql:
        return pl.DataFrame(
            [
                {
                    "job_id": "j1",
                    "trainer_name": "lightgbm",
                    "artifact_path": "/tmp/m.txt",
                    "feature_set_version": "fsv1",
                    "target_name": "tgt",
                }
            ]
        )
    if "DISTINCT factor_name" in sql:
        return pl.DataFrame({"factor_name": ["f1"]})
    if "MAX(trade_date)" in sql:
        return pl.DataFrame({"d": [date(2025, 1, 1)]})
    if "gold_factor_values" in sql:
        return pl.DataFrame(
            {
                "asset_id": ["SSE:600000"],
                "trade_date": [date(2025, 1, 1)],
                "factor_name": ["f1"],
                "value": [1.0],
            }
        )
    return pl.DataFrame()


# ---------------------------------------------------------------------------
# 注册表快照自洽
# ---------------------------------------------------------------------------


def test_label_cols_snapshot_matches_registry() -> None:
    from cquant.ml_lab import labels as labels_mod

    assert LABEL_COLS == frozenset(labels_mod._LABEL_REGISTRY.keys())


def test_known_label_horizons_is_p1_seam() -> None:
    """P1（main 59d9b7c）经 getattr 消费 dict[str, int]——活字典契约。

    tb_label 无 ``*_{N}d`` 后缀，P1 的命名约定回退解析不到——注册表
    是其唯一权威源；register_label 的动态注册须在同对象上可见。
    """
    from cquant.ml_lab import labels as labels_mod
    from cquant.ml_lab.labels import KNOWN_LABEL_HORIZONS

    assert isinstance(KNOWN_LABEL_HORIZONS, dict)
    assert KNOWN_LABEL_HORIZONS["tb_label"] == 10
    assert KNOWN_LABEL_HORIZONS is labels_mod._LABEL_REGISTRY, "必须同对象（活字典）"
    register_label("__p1_seam_probe__", 3)
    try:
        assert labels_mod.KNOWN_LABEL_HORIZONS["__p1_seam_probe__"] == 3
    finally:
        labels_mod._LABEL_REGISTRY.pop("__p1_seam_probe__", None)
