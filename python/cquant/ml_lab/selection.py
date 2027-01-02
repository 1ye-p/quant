"""cquant.ml_lab.selection — ML-2 选型层：PurgedKFold 候选评估。

双层训练结构的**选型层**（任务卡现实约束 #2/#3 的裁决落地）：

- 选型层（本模块）：PurgedKFold（purge + embargo 双侧防泄漏，M5-18）对
  候选「模型类型 × 超参 × 标签」组合做 K 折 OOS Rank IC 评估，按折均
  OOS IC 选最优。**不写 gold_predictions**——选型试验的预测不属于部署
  面，混入会污染 MLModelStrategy 的前缀消费与后续评估读数。
- 部署层（``pipeline.run_ml_prediction_pipeline``，WalkForwardValidator）：
  用选型胜出配置做时序 walk-forward 再训练，产出唯一的部署 OOS 预测。

诚实性边界（约束 #3）：PurgedKFold 非末折训练集含验证窗之后的数据
（K-fold 固有性质），组合 OOS 读数偏乐观——**选型读数只用于候选排序，
论文级读数一律来自部署层 WF OOS 或选型末折（is_chronological）**。
``SelectionReport.n_trials`` 记录评估过的候选总数，供 DSR 的
multiple-testing 惩罚使用（Bailey & Lopez de Prado）。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import polars as pl

from cquant.factorlab.evaluation import FactorEvaluator
from cquant.ml_lab.purged_kfold import PurgedKFold

if TYPE_CHECKING:
    from cquant.ml_lab.experiments import ExperimentTracker

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 切分隔离度验证（防泄漏红线：gap ≥ label horizon 的逐切分精确证明）
# ---------------------------------------------------------------------------

def verify_split_isolation(
    splits: list[tuple[pl.DataFrame, pl.DataFrame]],
    horizon_trading_days: int,
    date_column: str = "trade_date",
    require_pre: bool = False,
) -> list[dict[str, Any]]:
    """逐切分验证「训练-验证边界间隔 ≥ 标签成熟期」（交易日语义）。

    对每个 (train, valid) 切分，在**全数据唯一交易日轴**上度量：

    - ``pre_gap``：验证窗起点与它之前最近一个训练日之间的交易日语义
      间隔（跨度 - 1）。训练样本日期 ``d`` 的标签在 ``d + H``（H =
      horizon 交易日）成熟；无泄漏要求 ``pre_gap ≥ H``——验证窗内
      任何信息（含验证窗首日）都不出现在任何训练标签的成熟窗内。
    - ``post_gap``：验证窗终点与它之后最近一个训练日之间的交易日间隔
      （仅 K-fold 型切分存在后段训练数据；WF 型切分为 None）。

    K-fold 折 0（验证窗=首块）：训练集全部位于验证窗之后，不存在前置
    边界——``pre_gap=None``、``post_only_train=True``（无前置边界即无
    越界泄漏可验；该折训练集含未来数据的读数偏乐观问题由「选型读数
    仅作参考」策略覆盖，见模块 docstring）。``require_pre=True``（WF
    部署型切分）时无前置训练段即抛错——walk-forward 不允许无历史训练。

    相比「日历日换算」（×7/5 + 节假日假设），直接在已实现交易日轴上
    计数是**精确**的——节假日、停牌日天然计入间隔，无需保守近似。

    返回逐切分结果列表（供报告留痕）；任一存在的 pre_gap < horizon
    即抛 ValueError（G5：泄漏风险显式失败，不静默继续）。
    """
    if horizon_trading_days <= 0:
        raise ValueError("horizon_trading_days must be >= 1")

    all_dates = sorted(
        {
            d
            for train_df, valid_df in splits
            for d in train_df[date_column].unique().to_list()
            + valid_df[date_column].unique().to_list()
        }
    )
    date_index = {d: i for i, d in enumerate(all_dates)}

    reports: list[dict[str, Any]] = []
    for i, (train_df, valid_df) in enumerate(splits):
        valid_dates = sorted(valid_df[date_column].unique().to_list())
        valid_start, valid_end = valid_dates[0], valid_dates[-1]
        train_dates = train_df[date_column].unique().to_list()
        before = [d for d in train_dates if d < valid_start]
        after = [d for d in train_dates if d > valid_end]

        if not before:
            if require_pre:
                raise ValueError(
                    f"Split {i}: 训练集无早于验证窗的样本——WF 部署型切分"
                    "必须有时序前置训练段（无法做时序训练）"
                )
            post_gap = date_index[min(after)] - date_index[valid_end] - 1 if after else None
            reports.append({
                "split": i,
                "pre_gap_trading_days": None,
                "post_gap_trading_days": post_gap,
                "post_only_train": True,
                "horizon_trading_days": horizon_trading_days,
                "ok": True,
            })
            continue

        pre_gap = date_index[valid_start] - date_index[max(before)] - 1
        post_gap = (
            date_index[min(after)] - date_index[valid_end] - 1 if after else None
        )

        if pre_gap < horizon_trading_days:
            raise ValueError(
                f"Split {i}: 训练-验证边界间隔 {pre_gap} 个交易日 < 标签成熟期 "
                f"{horizon_trading_days} 个交易日——训练标签窗将越入验证窗"
                "（purge/gap 不足，防泄漏红线，拒绝执行）"
            )
        reports.append({
            "split": i,
            "pre_gap_trading_days": pre_gap,
            "post_gap_trading_days": post_gap,
            "post_only_train": False,
            "horizon_trading_days": horizon_trading_days,
            "ok": True,
        })
    return reports


# ---------------------------------------------------------------------------
# 候选定义与结果
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CandidateSpec:
    """一个选型候选：模型类型 × 超参 × 标签（换标签即换候选，同一切分面）。"""

    name: str
    model_type: str = "lgbm"
    model_params: dict[str, Any] | None = None
    target_col: str = "ret_5d"


@dataclass(frozen=True)
class CandidateResult:
    """单候选的选型读数（purged-CV，仅作选型参考——非论文级读数）。"""

    spec: CandidateSpec
    fold_rank_ics: tuple[float, ...]
    mean_oos_rank_ic: float
    last_fold_rank_ic: float
    n_train_rows: int
    n_valid_rows: int


@dataclass(frozen=True)
class SelectionReport:
    """选型层总结：胜者 + 全体读数 + 供 DSR 使用的诚实试验计数。"""

    results: tuple[CandidateResult, ...]
    winner: str
    n_trials: int
    n_splits: int
    purge_window: int
    embargo_days: int
    isolation: list[dict[str, Any]] = field(default_factory=list)

    def result_of(self, name: str) -> CandidateResult:
        for r in self.results:
            if r.spec.name == name:
                return r
        raise KeyError(f"no candidate named '{name}'")


# ---------------------------------------------------------------------------
# 选型层主入口
# ---------------------------------------------------------------------------

def run_model_selection(
    features: pl.DataFrame,
    candidates: list[CandidateSpec],
    *,
    n_splits: int = 4,
    purge_window: int = 15,
    embargo_days: int = 8,
    label_horizon_trading_days: int | None = None,
    feature_names: list[str] | None = None,
    seed: int = 42,
    tracking_uri: str | None = None,
    model_dir: str | None = None,
) -> SelectionReport:
    """PurgedKFold 选型：候选按折均 OOS Rank IC 排序，胜者供部署层使用。

    切分只算一次（所有候选共享同一 PurgedKFold 切分——公平且确定）；
    每候选每折 ``trainer.fit`` 后在验证窗内预测（**内存态，不持久化**），
    折读数 = 验证窗逐日 Rank IC 的均值。若提供
    ``label_horizon_trading_days``，切分先经 :func:`verify_split_isolation`
    逐折验证（gap ≥ 标签成熟期，交易日语义精确证明；不足即抛错）。

    确定性：候选未显式给随机种子时统一注入 ``seed``（LGBM/XGB sklearn
    API 均接受 ``random_state``）；固定数据 + 固定切分 + 固定种子 ⇒ 可复现。

    参数
    ----
    features:
        ``[asset_id, trade_date, feature_cols..., target_col...]`` 宽表；
        每个候选用自己的 ``target_col``（标签对比实验=多候选不同标签）。
    candidates:
        候选列表（至少 1 个）。报告的 ``n_trials = len(candidates)``。
    feature_names:
        显式特征列。**强烈建议提供**——frame 同时挂多套标签做对比实验时，
        省缺推断（``infer_feature_names``）会把非目标标签列（前向-looking）
        当作特征吸入，构成标签泄漏；显式传入即排除。
    n_splits / purge_window / embargo_days:
        PurgedKFold 参数（日历日语义）。purge_window 应 ≥ 标签成熟期的
        日历跨度（如 10 交易日标签 ≈ 14+ 日历日，取 15）。
    label_horizon_trading_days:
        标签成熟期（交易日）。提供即启用逐折隔离度验证（推荐）。
    tracking_uri / model_dir:
        MLflow file store 与模型工件目录覆盖（测试/冒烟隔离用）。
    """
    from cquant.ml_lab.experiments import ExperimentTracker
    from cquant.ml_lab.pipeline import _create_trainer

    if not candidates:
        raise ValueError("candidates must not be empty")
    names = [c.name for c in candidates]
    if len(set(names)) != len(names):
        raise ValueError(f"candidate names must be unique: {names}")

    pkf = PurgedKFold(n_splits=n_splits, purge_window=purge_window, embargo_days=embargo_days)
    splits = pkf.split(features)
    isolation = verify_split_isolation(
        splits, horizon_trading_days=label_horizon_trading_days or 1
    ) if label_horizon_trading_days else []

    tracker: ExperimentTracker | None = (
        ExperimentTracker(tracking_uri=tracking_uri) if tracking_uri else None
    )

    results: list[CandidateResult] = []
    for spec in candidates:
        params = {**(spec.model_params or {})}
        params.setdefault("random_state", seed)
        trainer = _create_trainer(spec.model_type, params)

        fold_ics: list[float] = []
        n_train_total = 0
        n_valid_total = 0
        for i, (train_df, valid_df) in enumerate(splits):
            train_fit = train_df.drop_nulls([spec.target_col])
            valid_fit = valid_df.drop_nulls([spec.target_col])
            if train_fit.is_empty() or valid_fit.is_empty():
                raise ValueError(
                    f"候选 {spec.name} 折 {i}：drop_nulls(target) 后训练/验证集为空"
                    "——标签覆盖不足或 purge/embargo 过大"
                )
            artifact = trainer.fit(
                train_fit,
                valid_fit,
                {
                    "target_name": spec.target_col,
                    **({"feature_names": feature_names} if feature_names else {}),
                    "model_id": f"sel_{spec.name}_fold{i}",
                    "params": params,
                    **({"model_dir": model_dir} if model_dir else {}),
                    "metadata": {"layer": "ml2_selection", "candidate": spec.name, "fold": i},
                },
            )
            preds = trainer.predict(valid_fit, artifact)
            fold_ics.append(_daily_rank_ic(valid_fit, preds, spec.target_col))
            n_train_total += train_fit.height
            n_valid_total += valid_fit.height

        mean_ic = float(sum(fold_ics) / len(fold_ics)) if fold_ics else float("nan")
        if tracker is not None:
            with tracker.start_run(
                run_name=f"ml2_sel_{spec.name}",
                tags={"pipeline": "ml2_selection", "candidate": spec.name},
            ):
                tracker.log_params({
                    "model_type": spec.model_type,
                    "target_col": spec.target_col,
                    "n_splits": n_splits,
                    "purge_window": purge_window,
                    "embargo_days": embargo_days,
                    "seed": seed,
                    **{f"param_{k}": v for k, v in (spec.model_params or {}).items()},
                })
                tracker.log_metrics({
                    "mean_oos_rank_ic": mean_ic,
                    "last_fold_rank_ic": fold_ics[-1] if fold_ics else float("nan"),
                    **{f"fold{i}_rank_ic": v for i, v in enumerate(fold_ics)},
                })

        results.append(CandidateResult(
            spec=spec,
            fold_rank_ics=tuple(fold_ics),
            mean_oos_rank_ic=mean_ic,
            last_fold_rank_ic=fold_ics[-1] if fold_ics else float("nan"),
            n_train_rows=n_train_total,
            n_valid_rows=n_valid_total,
        ))
        logger.info(
            "选型候选 %s：折均 OOS Rank IC=%.4f，末折=%.4f（folds=%s）",
            spec.name, mean_ic, results[-1].last_fold_rank_ic,
            [round(v, 4) for v in fold_ics],
        )

    winner = max(results, key=lambda r: r.mean_oos_rank_ic).spec.name
    logger.info("选型完成：胜者=%s（n_trials=%d）", winner, len(results))
    return SelectionReport(
        results=tuple(results),
        winner=winner,
        n_trials=len(results),
        n_splits=n_splits,
        purge_window=purge_window,
        embargo_days=embargo_days,
        isolation=isolation,
    )


def _daily_rank_ic(
    valid_fit: pl.DataFrame, preds: pl.Series, target_col: str
) -> float:
    """折读数：验证窗逐日 Spearman Rank IC 的均值（截面 ≥3 才计）。"""
    factor = valid_fit.select("asset_id", "trade_date").with_columns(preds.alias("prediction"))
    realized = valid_fit.select("asset_id", "trade_date", target_col)
    evaluator = FactorEvaluator(factor_col="prediction", return_col=target_col, method="rank")
    ic = evaluator.ic_series(factor, realized)["ic"].to_numpy()
    return float(ic.mean()) if ic.size else float("nan")


def required_calendar_days(horizon_trading_days: int) -> int:
    """标签成熟期的日历日保守下界（×7/5 上取整）。

    仅供 purge_window/gap_days 的**参数选择**参考；精确验证一律走
    :func:`verify_split_isolation` 的交易日语义（节假日天然计入）。
    """
    return int(math.ceil(horizon_trading_days * 7 / 5))
