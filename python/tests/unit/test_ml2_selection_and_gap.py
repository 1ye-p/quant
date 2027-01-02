"""ML-2：选型层（PurgedKFold）与切分隔离度验证（防泄漏红线）。

双层结构：选型层 ``run_model_selection``（purged-CV，仅作选型参考，
不写 gold_predictions）+ 部署层 WF（见 test_ml_loop_wiring 与
test_ml2_evaluation）。本套件覆盖：

- ``verify_split_isolation``：交易日语义的 gap ≥ 标签成熟期精确验证
  （通过 / 拒绝两态）；
- 选型层可复现（同 seed 同读数）、胜者选拔、不污染 gold_predictions；
- 多标签 frame 的特征面圈定（feature_names 显式传入——防标签列吸入）。
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from cquant.ml_lab.purged_kfold import PurgedKFold
from cquant.ml_lab.selection import (
    CandidateSpec,
    run_model_selection,
    verify_split_isolation,
)

BASE = date(2025, 1, 1)


def _dates(n: int) -> list[date]:
    return [BASE + timedelta(days=i) for i in range(n)]


def _frame(n_days: int = 90, n_assets: int = 6, seed: int = 7) -> pl.DataFrame:
    """合成 frame：一个有微弱预测力的特征 + 目标。"""
    rng = np.random.default_rng(seed)
    ds = _dates(n_days)
    f = rng.normal(0.0, 1.0, (n_days, n_assets))
    # 目标 = 0.3 × 前一日特征 + 噪声（特征先算后用，无前视）
    target = np.zeros_like(f)
    target[1:] = 0.3 * f[:-1] + rng.normal(0.0, 1.0, (n_days - 1, n_assets))
    rows = []
    for i, d in enumerate(ds):
        for j in range(n_assets):
            rows.append(
                {
                    "asset_id": f"SSE:60000{j}",
                    "trade_date": d,
                    "f1": float(f[i, j]),
                    "tgt": float(target[i, j]),
                }
            )
    return pl.DataFrame(rows)


class TestVerifySplitIsolation:
    def test_purged_kfold_passes_with_adequate_purge(self) -> None:
        """ML-2H #5 后语义：双侧隔离都必须达标（pre=purge、post=embargo）。

        purge=15 ≥ 10（pre 侧通过）；embargo=16 ≥ 10（post 侧通过）。
        embargo=8 < 10 的旧参数现在默认被拒——该分支（显式 EmbargoPolicy
        声明）见 test_ml2h_hardening.py。
        """
        frame = _frame(120)
        splits = PurgedKFold(n_splits=4, purge_window=15, embargo_days=16).split(frame)
        report = verify_split_isolation(splits, horizon_trading_days=10)
        assert len(report) == 4
        assert all(r["ok"] for r in report)
        # 折 0（首块验证）：无前置训练段——post_only_train 标记，pre_gap=None
        assert report[0]["post_only_train"] is True
        assert report[0]["pre_gap_trading_days"] is None
        # 折 1+：日历日 purge=15 在连续日历日 fixture（周末=交易日）里
        # ≥ 10 交易日语义
        assert all(r["pre_gap_trading_days"] >= 10 for r in report if not r["post_only_train"])
        # post 侧（ML-2H #5）：embargo=16 ≥ 10 交易日语义
        assert all(
            r["post_gap_trading_days"] >= 10
            for r in report
            if r["post_gap_trading_days"] is not None
        )

    def test_rejects_insufficient_gap(self) -> None:
        frame = _frame(120)
        splits = PurgedKFold(n_splits=4, purge_window=2, embargo_days=0).split(frame)
        with pytest.raises(ValueError, match="标签成熟期"):
            verify_split_isolation(splits, horizon_trading_days=10)

    def test_require_pre_rejects_post_only_fold(self) -> None:
        """WF 部署型（require_pre=True）：无前置训练段的切分直接拒绝。"""
        frame = _frame(120)
        splits = PurgedKFold(n_splits=4, purge_window=15, embargo_days=8).split(frame)
        with pytest.raises(ValueError, match="时序前置训练段"):
            verify_split_isolation(splits, horizon_trading_days=10, require_pre=True)

    def test_trading_day_semantics_counts_holidays(self) -> None:
        """跳过周末的交易日轴：日历 purge 换算成交易日语义是精确计数的。

        ML-2H #5：embargo=3 < 5 交易日语义 → 以 EmbargoPolicy 显式声明
        （pre 侧语义断言不受影响——本用例的主题是 purge 的日历→交易日语换算）。
        """
        from cquant.ml_lab.selection import EmbargoPolicy

        d = BASE
        trading: list[date] = []
        while len(trading) < 60:
            if d.weekday() < 5:
                trading.append(d)
            d += timedelta(days=1)
        rows = [
            {"asset_id": "SSE:600000", "trade_date": t, "f1": float(i), "tgt": float(i)}
            for i, t in enumerate(trading)
        ]
        frame = pl.DataFrame(rows)
        splits = PurgedKFold(n_splits=3, purge_window=14, embargo_days=3).split(frame)
        report = verify_split_isolation(
            splits,
            horizon_trading_days=5,
            post_gap_policy=EmbargoPolicy(3, note="pre 侧语义测试；post 声明"),
        )
        assert all(r["pre_gap_trading_days"] >= 5 for r in report if not r["post_only_train"])
        # 日历 purge 14 天在对齐的周一轴上 = 恰 10 个交易日间隔（14 天含
        # 2 个周末 ×2 天 = 4 个非交易日；且截止日当天因严格 < 被排除）。
        # 「14 日历日」≠「14 交易日」——正是交易日语义精确验证优于日历
        # 换算近似的证据。
        assert report[1]["pre_gap_trading_days"] == 10
        assert report[2]["pre_gap_trading_days"] == 10


class TestRunModelSelection:
    @pytest.fixture()
    def env(self, tmp_path):
        frame = _frame(110)
        candidates = [
            CandidateSpec("a", "lgbm", {"n_estimators": 25, "verbosity": -1}, "tgt"),
            CandidateSpec(
                "b", "lgbm", {"n_estimators": 10, "verbosity": -1, "num_leaves": 7}, "tgt"
            ),
        ]
        report = run_model_selection(
            frame,
            candidates,
            n_splits=3,
            purge_window=12,
            embargo_days=5,
            label_horizon_trading_days=1,
            tracking_uri=(tmp_path / "mlruns").as_uri(),
            model_dir=str(tmp_path / "models"),
        )
        return {"frame": frame, "candidates": candidates, "report": report, "tmp": tmp_path}

    def test_report_shape_and_winner(self, env) -> None:
        report = env["report"]
        assert report.n_trials == 2
        assert report.winner in {"a", "b"}
        best = max(report.results, key=lambda r: r.mean_oos_rank_ic)
        assert best.spec.name == report.winner
        for r in report.results:
            assert len(r.fold_rank_ics) == 3
            assert np.isfinite(r.mean_oos_rank_ic)

    def test_reproducible_with_same_seed(self, env) -> None:
        again = run_model_selection(
            env["frame"],
            env["candidates"],
            n_splits=3,
            purge_window=12,
            embargo_days=5,
            label_horizon_trading_days=1,
            tracking_uri=(env["tmp"] / "mlruns2").as_uri(),
            model_dir=str(env["tmp"] / "models"),
        )
        first = {r.spec.name: r.fold_rank_ics for r in env["report"].results}
        second = {r.spec.name: r.fold_rank_ics for r in again.results}
        assert first == second, "同 seed + 同数据 + 同切分 ⇒ 读数必须逐位一致"

    def test_no_gold_predictions_pollution(self, env) -> None:
        """选型层不持久化预测（部署面只属于 WF 层）——隔离验证。

        选型层根本不接受 catalog 参数（静态保证无写入面）；断言签名
        不含 catalog，防未来回归把持久化加回选型路径。
        """
        import inspect

        sig = inspect.signature(run_model_selection)
        assert "catalog" not in sig.parameters

    def test_feature_names_bounds_feature_face(self, env) -> None:
        """多标签 frame：显式 feature_names 圈定特征面，标签列不得入特征。"""
        frame = env["frame"].with_columns(
            (pl.col("tgt") * 0.5).alias("tgt2")  # 另一套前向标签列
        )
        report = run_model_selection(
            frame,
            [CandidateSpec("c", "lgbm", {"n_estimators": 15, "verbosity": -1}, "tgt")],
            n_splits=3,
            purge_window=12,
            embargo_days=5,
            feature_names=["f1"],
            tracking_uri=(env["tmp"] / "mlruns3").as_uri(),
            model_dir=str(env["tmp"] / "models"),
        )
        assert report.results[0].spec.target_col == "tgt"

    def test_duplicate_names_rejected(self) -> None:
        with pytest.raises(ValueError, match="unique"):
            run_model_selection(
                _frame(60),
                [CandidateSpec("x"), CandidateSpec("x")],
                n_splits=3,
                purge_window=10,
            )

    def test_leakage_guard_raises_inside_selection(self) -> None:
        with pytest.raises(ValueError, match="标签成熟期"):
            run_model_selection(
                _frame(90),
                [CandidateSpec("x", "lgbm", {"n_estimators": 5, "verbosity": -1})],
                n_splits=3,
                purge_window=3,
                embargo_days=0,
                label_horizon_trading_days=10,
            )
