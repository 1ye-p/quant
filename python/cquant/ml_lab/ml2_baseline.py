"""cquant.ml_lab.ml2_baseline — ML-2 截面排序 20 因子基线（真数据 runner）.

任务卡 ``docs/plans/2026-12-26-ml2-cross-sectional-ranking.md`` 的正式实验
载体，在 **catalog 副本**上执行（生产 catalog 只读复制，禁碰原则）：

    选型层（PurgedKFold，含标签对比） → 部署层（WF 再训练）
    → IC/衰减/分层/换手/净IC 面板（gold_prediction_accuracy 落库）
    → MLModelStrategy 生产装配回测 → PSR/DSR（n_trials=选型候选总数）
    → LGBM gain/split 双口径特征重要性（meta_feature_importance）

诚实性边界：purged-CV 组合读数只用于选型；论文级 IC/回测读数全部来自
WF 部署层 OOS。DSR 的 n_trials 取选型层评估过的候选总数（模型超参 +
标签定义都算一次试验——multiple-testing 惩罚的诚实计数）。

用法::

    conda run -n cQuanty python -m cquant.ml_lab.ml2_baseline \
        --db data/ml2_catalog.duckdb --artifacts data/ml2_artifacts

防泄漏（详见 selection.verify_split_isolation 与最终报告）：
    - 选型层 PurgedKFold：purge_window=15 日历日 / embargo=8 日历日，
      切分经交易日语义逐折验证 pre_gap ≥ 标签成熟期（rank5/excess5=5、
      tb10=10 交易日）；
    - 部署层 WF：gap_days=15 日历日，同样逐折验证；
    - 特征全部为回看窗量价因子（gold_factor_values 现有 20 个），
      标签由 silver_prices_1d 前向收益集中构造。
"""
from __future__ import annotations

import argparse
import json
import logging
import uuid
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Literal

import polars as pl

from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.bt_analyzer.run import AnalysisRunner, AnalysisRunSpec, load_result
from cquant.bt_analyzer.sharpe import SharpeMetrics
from cquant.datahub.catalog import Catalog
from cquant.ml_lab.base import persist_feature_importance
from cquant.ml_lab.datasets import MLDataset
from cquant.ml_lab.evaluation import evaluate_model_predictions
from cquant.ml_lab.experiments import ExperimentTracker
from cquant.ml_lab.labels import (
    DEFAULT_EXCESS_RETURN_LABEL_NAME,
    DEFAULT_LABEL_HORIZON_DAYS,
    DEFAULT_LABEL_NAME,
    cross_sectional_excess_rank_labels,
    cross_sectional_excess_return_labels,
    label_maturity_dates,
    strip_label_columns,
    triple_barrier_labels_fast,
)
from cquant.ml_lab.pipeline import _create_trainer, run_ml_prediction_pipeline
from cquant.ml_lab.selection import (
    CandidateSpec,
    EmbargoPolicy,
    run_model_selection,
)

logger = logging.getLogger(__name__)

# ── 实验常量（防泄漏参数化的落点）─────────────────────────────────────
N_SPLITS = 4
# purge/gap 覆盖最长标签（tb 10 交易日 ≈ 14+ 日历日）取 15 日历日；
# 精确证明由 verify_split_isolation 在已实现交易日轴上逐折完成。
PURGE_WINDOW_CAL = 15
EMBARGO_CAL = 8
WF_GAP_CAL = 15

TB_HORIZON_DAYS = 10  # triple-barrier 前向窗（交易日）
TOP_N = 20            # 部署回测持仓数

# ML-2H #5/#6 读数冻结声明（详见 _run_experiment wiring 处注释）：
# - post-gap：embargo=8 日历日（≈5-6 交易日）< tb10 horizon 10——选型层
#   以 EmbargoPolicy 显式声明（候选共享同一政策，排序公平性保持；论文级
#   读数来自 WF 部署层，无 post 段）；
# - per-asset 成熟度：mark 模式（帧含停牌缺口，违例计数留痕进 isolation
#   报告——任务卡 #6「拒绝/标记」二选一的标记分支；违例不为零说明
#   purged-CV 组合读数的乐观偏差里含此泄漏面，读数仅作选型排序用）。
POST_GAP_POLICY = EmbargoPolicy(
    EMBARGO_CAL,
    note="ML-2 读数冻结：embargo=8 日历日 < tb10 horizon 10 交易日；"
    "候选共享同一政策，排序公平性保持；论文级读数=WF 部署层（无 post 段）",
)
MATURITY_MODE: Literal["raise", "mark"] = "mark"

_REPO_ROOT = Path(__file__).resolve().parents[3]

_LABEL_SPECS: dict[str, dict[str, Any]] = {
    "rank5": {"target": DEFAULT_LABEL_NAME, "horizon": DEFAULT_LABEL_HORIZON_DAYS},
    "excess5": {"target": DEFAULT_EXCESS_RETURN_LABEL_NAME, "horizon": 5},
    "tb10": {"target": "tb_label", "horizon": TB_HORIZON_DAYS},
}


def _horizon_of(target_col: str) -> int:
    for spec in _LABEL_SPECS.values():
        if spec["target"] == target_col:
            return int(spec["horizon"])
    return DEFAULT_LABEL_HORIZON_DAYS


def fold_windows_of(catalog: Catalog, composite_id: str) -> pl.DataFrame:
    """复合 id 的逐折预测窗（ML-2H #3：字面前缀枚举，无 LIKE 解析面）。"""
    distinct = catalog.query("SELECT DISTINCT model_version FROM gold_predictions")
    versions = [
        v for v in distinct["model_version"].to_list()
        if v.startswith(composite_id)
    ]
    if not versions:
        return pl.DataFrame(schema={"model_version": pl.Utf8, "dmin": pl.Utf8, "dmax": pl.Utf8})
    placeholders = ", ".join("?" * len(versions))
    return catalog.query(
        f"SELECT model_version, MIN(trade_date) dmin, MAX(trade_date) dmax "
        f"FROM gold_predictions WHERE model_version IN ({placeholders}) "
        f"GROUP BY 1 ORDER BY 1",
        versions,
    )


def load_frame(
    catalog: Catalog,
    feature_set_version: str,
    feature_names: list[str],
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """universe 同源过滤装载 20 因子 + 三套集中标签（一次装载，三标签复用）。

    返回 ``(frame, prices)``——prices 是标签源轴，供 ML-2H #6 的
    per-asset 成熟度映射（``labels.label_maturity_dates``）预计算。
    """
    prices = catalog.query(
        "SELECT asset_id, trade_date, close FROM silver_prices_1d "
        "ORDER BY asset_id, trade_date"
    )
    rank5 = cross_sectional_excess_rank_labels(
        prices, periods=DEFAULT_LABEL_HORIZON_DAYS, output_col=DEFAULT_LABEL_NAME
    )
    excess5 = cross_sectional_excess_return_labels(
        prices, periods=DEFAULT_LABEL_HORIZON_DAYS,
        output_col=DEFAULT_EXCESS_RETURN_LABEL_NAME,
    )
    tb10 = triple_barrier_labels_fast(prices, max_periods=TB_HORIZON_DAYS)

    ds = MLDataset.from_catalog(
        catalog=catalog,
        feature_set_version=feature_set_version,
        feature_names=feature_names,
        target_name=DEFAULT_LABEL_NAME,
        labels=rank5,
    )
    frame = ds.data.join(
        excess5, on=["asset_id", "trade_date"], how="left"
    ).join(tb10, on=["asset_id", "trade_date"], how="left")

    n_assets = frame["asset_id"].n_unique()
    logger.info(
        "装载完成：%d 行 × %d 列，%d 资产（板块指数已同源剔除），日期 %s..%s",
        frame.height, frame.width, n_assets,
        frame["trade_date"].min(), frame["trade_date"].max(),
    )
    return frame, prices


def _candidate_grid() -> list[CandidateSpec]:
    """选型候选：4 个模型配置（rank5）+ 2 个标签变体（默认配置）。

    n_trials = 6 —— DSR 的 multiple-testing 计数与此一致。
    """
    default_params = {"n_estimators": 200, "verbosity": -1}
    return [
        CandidateSpec("lgbm_default", "lgbm", dict(default_params), DEFAULT_LABEL_NAME),
        CandidateSpec(
            "lgbm_deep", "lgbm",
            {**default_params, "n_estimators": 300, "num_leaves": 63,
             "min_child_samples": 50},
            DEFAULT_LABEL_NAME,
        ),
        CandidateSpec(
            "lgbm_shallow", "lgbm",
            {**default_params, "n_estimators": 150, "num_leaves": 15},
            DEFAULT_LABEL_NAME,
        ),
        CandidateSpec(
            "xgb_d5", "xgb",
            {"n_estimators": 150, "max_depth": 5},
            DEFAULT_LABEL_NAME,
        ),
        CandidateSpec("lgbm_excess5", "lgbm", dict(default_params),
                      DEFAULT_EXCESS_RETURN_LABEL_NAME),
        CandidateSpec("lgbm_tb10", "lgbm", dict(default_params), "tb_label"),
    ]


def run_experiment(
    db_path: str,
    artifacts_dir: str,
    feature_set_version: str | None = None,
) -> dict[str, Any]:
    """端到端：选型 → 部署 → 评估 → 回测 → PSR/DSR → 重要性面板。

    全程 try/finally checkpoint：长跑进程异常退出时，未 checkpoint 的
    WAL 尾部写入会在下次打开时被 catalog 自愈机制隔离丢失（ML-2 实跑
    踩坑——回测腿落库曾因此丢失后重跑恢复）。
    """
    catalog = Catalog(db_path=db_path, repo_root=_REPO_ROOT)
    try:
        return _run_experiment(catalog, artifacts_dir, feature_set_version)
    finally:
        catalog.checkpoint()


def _run_experiment(
    catalog: Catalog,
    artifacts_dir: str,
    feature_set_version: str | None = None,
) -> dict[str, Any]:
    artifacts = Path(artifacts_dir).resolve()  # as_uri() 需要绝对路径
    mlruns = artifacts / "mlruns"
    models = artifacts / "models"
    for p in (artifacts, mlruns, models):
        p.mkdir(parents=True, exist_ok=True)

    if feature_set_version is None:
        row = catalog.query(
            "SELECT feature_set_version FROM gold_factor_values "
            "GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1"
        )
        if row.is_empty():
            raise ValueError("gold_factor_values 为空——先物化因子")
        feature_set_version = row["feature_set_version"][0]
    factor_names = catalog.query(
        "SELECT DISTINCT factor_name FROM gold_factor_values "
        "WHERE feature_set_version = ? ORDER BY 1",
        [feature_set_version],
    )["factor_name"].to_list()
    # ML-2H #1：DB 因子名过标签注册表排除集（标签未入 gold_factor_values
    # 时为 no-op——Lead triage：20 因子纯量价，读数不受影响）。
    factor_names = strip_label_columns(factor_names)
    if not factor_names:
        raise ValueError("strip_label_columns 后特征面为空——因子面全部是已注册标签列（G5）")

    frame, prices = load_frame(catalog, feature_set_version, factor_names)

    # ML-2H #6：per-asset 成熟度映射（标签源轴=prices）。选型层多标签共享
    # 切分 → 按最长 horizon（tb10=10）构造 = 保守上界；部署层按胜者
    # 标签的真实 horizon 构造。违例计数进 isolation 报告（读数留痕）。
    maturity_tb10 = label_maturity_dates(prices, TB_HORIZON_DAYS)

    # ── 选型层（PurgedKFold；purge=15 日历日覆盖最长标签 tb10 的 10 交易日
    #    成熟期；每候选切分共享 + 隔离度逐折验证；feature_names 显式圈定
    #    20 因子——frame 挂三套标签列，省缺推断会吸入前向标签=泄漏）──────
    report = run_model_selection(
        frame,
        _candidate_grid(),
        n_splits=N_SPLITS,
        purge_window=PURGE_WINDOW_CAL,
        embargo_days=EMBARGO_CAL,
        label_horizon_trading_days=TB_HORIZON_DAYS,
        feature_names=factor_names,
        post_gap_policy=POST_GAP_POLICY,
        label_maturity=maturity_tb10,
        maturity_mode=MATURITY_MODE,
        tracking_uri=mlruns.as_uri(),
        model_dir=str(models),
    )
    maturity_violations_total = sum(
        (r.get("maturity_pre_violations") or 0) + (r.get("maturity_post_violations") or 0)
        for r in report.isolation
    )
    if maturity_violations_total:
        logger.warning(
            "选型层 per-asset 成熟度违例合计 %d（isolation 报告逐折留痕；"
            "MATURITY_MODE=mark——purged-CV 组合读数的乐观偏差含此泄漏面，"
            "读数仅作候选排序用，ML-2H #6）",
            maturity_violations_total,
        )
    winner = report.result_of(report.winner)
    winner_spec = winner.spec

    # ── 部署层（WF 再训练；gap=15 日历日 + 逐折隔离验证 + per-asset
    #    成熟度校验 + run 唯一复合 id）───────────────────────────────────
    run_tag = f"{winner_spec.name}_{uuid.uuid4().hex[:8]}"
    composite_id = run_ml_prediction_pipeline(
        catalog=catalog,
        features=frame,
        target_col=winner_spec.target_col,
        model_id_prefix="ml2",
        n_splits=N_SPLITS,
        gap_days=WF_GAP_CAL,
        horizon=f"{_horizon_of(winner_spec.target_col)}d",
        model_type=winner_spec.model_type,
        model_params=winner_spec.model_params,
        label_horizon_trading_days=_horizon_of(winner_spec.target_col),
        feature_names=factor_names,
        label_maturity=label_maturity_dates(
            prices, _horizon_of(winner_spec.target_col),
        ),
        maturity_mode=MATURITY_MODE,
        run_tag=run_tag,
    )

    # ── 评估面板（WF OOS 拼接 = 论文级读数；gold_prediction_accuracy 落库）──
    # realized 基准统一为 5 日截面超额 rank（标签对比的公平同一标尺；
    # tb/excess 候选的读数即「其排序对 5 日前瞻排序的迁移力」）。
    panel = evaluate_model_predictions(
        catalog, composite_id, match="prefix",
        horizon_days=DEFAULT_LABEL_HORIZON_DAYS,
    )

    # ── 生产装配回测（MLModelStrategy，universe 同源 resolve）───────────
    fold_windows = fold_windows_of(catalog, composite_id)
    if fold_windows.is_empty():
        raise ValueError("WF 部署未产生任何 OOS 预测（G5）")
    start = date.fromisoformat(str(fold_windows["dmin"].min()))
    end = date.fromisoformat(str(fold_windows["dmax"].max()))

    runner = BacktestRunner(catalog)
    run_id = runner.run(BacktestRunSpec(
        dataset_version="ml2_baseline",
        strategy_id="ml2_xsec_rank",
        start_date=start,
        end_date=end,
        strategy_type="MLModelStrategy",
        model_version=composite_id,
        label_name=winner_spec.target_col,
        top_n=TOP_N,
        universe_id="all",
        random_seed=42,
    ))
    status = catalog.query(
        "SELECT status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )["status"][0]
    returns = catalog.query(
        "SELECT portfolio_return FROM gold_portfolio_snapshots "
        "WHERE run_id = ? ORDER BY trade_date", [run_id],
    )["portfolio_return"]
    fills = catalog.query(
        "SELECT COUNT(*) AS n FROM gold_fills WHERE run_id = ?", [run_id]
    )["n"][0]

    psr = SharpeMetrics.probabilistic_sharpe_ratio(returns)
    dsr = SharpeMetrics.deflated_sharpe_ratio(returns, n_trials=report.n_trials)

    analysis = None
    if status == "completed" and returns.len() >= 2:
        result = load_result(run_id, catalog)
        analysis = AnalysisRunner(catalog).run(
            result,
            AnalysisRunSpec(
                backtest_run_id=run_id,
                n_oos_windows=2,
                oos_fraction=0.2,
                n_splits=3,
                n_test_splits=1,
                n_trials=report.n_trials,
            ),
        )

    # ── 特征重要性（gain/split 双口径；meta_feature_importance 落库）─────
    # 全样本一次性拟合（重要性面板是描述性读数，非 OOS 声明；OOS 声明在
    # 上面的评估面板与回测）。gain 落 model_id，split 落 model_id::split
    # （meta_feature_importance 主键 = model_id+feature_name，双口径靠
    # model_id 后缀区分，job_id 留实验标记）。ML-2H #2：model_id 带
    # run 唯一段（与部署复合 id 同 tag）——重跑不再覆盖旧 run 的重要性行。
    trainer = _create_trainer(winner_spec.model_type, winner_spec.model_params)
    full_fit = frame.drop_nulls([winner_spec.target_col])
    importance_model_id = f"ml2_importance_{run_tag}"
    importance_artifact = trainer.fit(
        full_fit,
        full_fit.head(0),
        {
            "target_name": winner_spec.target_col,
            "feature_names": factor_names,
            "model_id": importance_model_id,
            "params": winner_spec.model_params,
            "model_dir": str(models),
            "metadata": {"layer": "ml2_importance", "full_sample": True},
        },
    )
    try:
        gain = trainer.feature_importance(importance_artifact, importance_type="gain")
        split = trainer.feature_importance(importance_artifact, importance_type="split")
    except NotImplementedError:
        # 任务卡口径 = LGBM gain/split 双口径；胜者为不暴露重要性的
        # trainer（如 xgb 走基类默认实现）时显式留痕跳过，不静默为空面板。
        logger.warning(
            "winner=%s 的 trainer 不暴露 feature_importance——重要性面板跳过",
            winner_spec.model_type,
        )
        gain, split = {}, {}
    if gain:
        persist_feature_importance(importance_artifact, gain, catalog, job_id="ml2_gain")
        split_artifact = replace(importance_artifact, model_id=f"{importance_artifact.model_id}::split")
        persist_feature_importance(split_artifact, split, catalog, job_id="ml2_split")

    # ── MLflow：部署层读数留痕（选型层已在 run_model_selection 内逐候选落）──
    tracker = ExperimentTracker(tracking_uri=mlruns.as_uri())
    with tracker.start_run(
        run_name=f"{composite_id}_deploy", tags={"pipeline": "ml2_deployment"}
    ):
        tracker.log_params({
            "composite_id": composite_id,
            "winner": winner_spec.name,
            "target_col": winner_spec.target_col,
            "n_trials": report.n_trials,
            "wf_gap_cal": WF_GAP_CAL,
            "purge_window_cal": PURGE_WINDOW_CAL,
            "embargo_cal": EMBARGO_CAL,
            "post_gap_policy": POST_GAP_POLICY.describe(),
            "maturity_mode": MATURITY_MODE,
            "importance_model_id": importance_model_id,
            "backtest_run_id": run_id,
        })
        tracker.log_metrics(panel.mlflow_metrics())
        tracker.log_metrics({"psr": psr, "dsr": dsr})

    readings = {
        "feature_set_version": feature_set_version,
        "selection": {
            "n_trials": report.n_trials,
            "purge_window_cal": report.purge_window,
            "embargo_cal": report.embargo_days,
            "post_gap_policy": POST_GAP_POLICY.describe(),
            "maturity_mode": MATURITY_MODE,
            "isolation": report.isolation,
            "candidates": [
                {
                    "name": r.spec.name,
                    "model_type": r.spec.model_type,
                    "target_col": r.spec.target_col,
                    "fold_rank_ics": list(r.fold_rank_ics),
                    "mean_oos_rank_ic": r.mean_oos_rank_ic,
                    "last_fold_rank_ic": r.last_fold_rank_ic,
                }
                for r in report.results
            ],
            "winner": report.winner,
        },
        "deployment": {
            "composite_id": composite_id,
            "run_tag": run_tag,
            "target_col": winner_spec.target_col,
            "wf_gap_cal": WF_GAP_CAL,
            "maturity_mode": MATURITY_MODE,
            "panel": panel.summary_dict(),
            "decay": panel.decay.to_dicts(),
            "quantiles": panel.quantiles.to_dicts(),
        },
        "backtest": {
            "run_id": run_id,
            "status": status,
            "start": str(start),
            "end": str(end),
            "n_days": returns.len(),
            "n_fills": fills,
            "psr": psr,
            "dsr": dsr,
            "dsr_n_trials": report.n_trials,
            "analysis_run_id": analysis.analysis_run_id if analysis else None,
            "analysis_psr": analysis.psr if analysis else None,
            "analysis_dsr": analysis.dsr if analysis else None,
        },
        "feature_importance": {
            "gain_top10": sorted(gain.items(), key=lambda kv: -kv[1])[:10],
            "split_top10": sorted(split.items(), key=lambda kv: -kv[1])[:10],
        },
    }
    out = artifacts / "ml2_readings.json"
    out.write_text(json.dumps(readings, ensure_ascii=False, indent=2, default=str))
    logger.info("读数已落盘：%s", out)
    return readings


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    parser = argparse.ArgumentParser(description="ML-2 cross-sectional ranking baseline")
    parser.add_argument("--db", default="data/ml2_catalog.duckdb")
    parser.add_argument("--artifacts", default="data/ml2_artifacts")
    parser.add_argument("--feature-set-version", default=None)
    args = parser.parse_args()
    readings = run_experiment(args.db, args.artifacts, args.feature_set_version)
    print(json.dumps(readings, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
