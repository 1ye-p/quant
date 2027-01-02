"""cquant.ml_lab.pipeline — ML 预测管道工具函数。

将特征加载 → 滚动训练 → 预测持久化整合为一键调用的函数。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import polars as pl

from cquant.ml_lab.base import Trainer
from cquant.ml_lab.labels import ensure_no_label_leakage

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog
    from cquant.ml_lab.selection import EmbargoPolicy

logger = logging.getLogger(__name__)


def _run_tag(explicit: str | None) -> str:
    """ML-2H #2：复合 id 的 run 唯一段（显式 tag 或 uuid 短码）。

    复合 id 若跨 run 重名（旧 ``{prefix}_wf_{n}folds``），重跑会与新预测
    行在同一些 fold model_version 下混合/残留——MLModelStrategy 前缀消费
    读到陈旧行。run 唯一段使每次部署的预测面互斥；旧行成为无人消费的
    残留（无害），追踪用显式 run_tag。
    """
    return explicit if explicit else uuid.uuid4().hex[:8]


def _lt(a: Any, b: Any) -> bool:  # noqa: ANN401 — polars 标量联合类型（date/int/…），运行时同列同 dtype
    """Runtime 同 dtype 的标量比较（polars Series.min/max 返回联合类型，
    mypy 拒绝直接 ``<``；运行时两侧来自同一列，类型必然一致）。"""
    return bool(a < b)


@dataclass(frozen=True)
class FoldSummary:
    """ML-1：单个 PurgedKFold 折的接线元数据。

    ``model_version`` 是该折 OOS 预测在 gold_predictions 里的完整键
    （``f"{composite_model_id}_{fold_id}"``）；``valid_start`` / ``valid_end``
    是该折验证窗边界。最后一张折（``is_chronological=True``）的训练集
    完全位于验证窗之前（purge 间隔已扣除），是唯一无未来信息折——
    回测/IC 评估若要严格时序无泄漏，应只用该折。
    """

    fold_id: str
    model_version: str
    valid_start: object  # trade_date dtype (date / int64 ...) 随上游 frame
    valid_end: object
    is_chronological: bool
    artifact_path: str
    metrics: dict[str, float]


@dataclass(frozen=True)
class BaselineRunResult:
    """ML-1 基线训练的返回摘要。"""

    composite_model_id: str
    folds: list[FoldSummary]


def run_purged_cv_pipeline(
    catalog: Catalog,
    features: pl.DataFrame,
    target_col: str = "ret_5d",
    model_id_prefix: str = "ml1",
    n_splits: int = 4,
    purge_window: int = 10,
    embargo_days: int = 5,
    horizon: str = "5d",
    model_type: str = "lgbm",
    model_params: dict | None = None,
    tracking_uri: str | None = None,
    model_dir: str | None = None,
    label_horizon_trading_days: int | None = None,
    feature_names: list[str] | None = None,
    post_gap_policy: EmbargoPolicy | Literal['enforce'] = "enforce",
    run_tag: str | None = None,
) -> BaselineRunResult:
    """ML-1 基线：PurgedKFold 切分训练 + MLflow 工件落盘 + OOS 预测持久化。

    与 :func:`run_ml_prediction_pipeline`（WalkForwardValidator，生产
    walk-forward 训练路径）并列的**基线接线**入口：

    1. ``PurgedKFold(n_splits, purge_window, embargo_days)`` 按既有语义切分
       （purge + embargo 双侧防泄漏，M5-18）；
    2. 每折 ``trainer.fit`` → ``ExperimentTracker`` 逐折记录 params /
       metrics / model 工件（MLflow 落盘，不可用时按既有语义优雅降级）；
    3. 每折在自身验证窗生成 OOS 预测并以 ``{composite}_{fold_id}`` 为
       model_version 写入 gold_predictions（MLModelStrategy 按前缀消费）。

    防泄漏论证（见任务卡 ML-1 约束「gap ≥ label horizon」）：
    标签默认为未来 5 个交易日收益的截面排名
    （``cquant.ml_lab.labels.DEFAULT_LABEL_HORIZON_DAYS``）。purge_window
    默认 10 个**日历**日 ≈ 7 个交易日 > 5 日标签成熟期，训练样本的标签
    窗口不可能越过 purge 边界与验证窗重叠；embargo_days=5 进一步隔离
    验证窗结束后的序列相关。PurgedKFold / WalkForwardValidator 既有
    切分语义零改动——本函数只是新的装配层消费者。

    参数
    ----
    catalog:
        已初始化的 Catalog 连接（写 gold_predictions）。
    features:
        ``[asset_id, trade_date, feature_cols..., target_col]`` 宽表。
    target_col:
        标签列名（ML-1 默认 ``labels.DEFAULT_LABEL_NAME``）。
    model_id_prefix:
        组合 model_id 前缀（``"{prefix}_pcv_{n_splits}folds_{run_tag}"``，
        run_tag 唯一段见 ML-2H #2）。
    n_splits / purge_window / embargo_days:
        PurgedKFold 参数（日历日语义，见 ``purged_kfold.py``）。
    horizon:
        写入 gold_predictions.horizon 的周期标签。
    model_type / model_params:
        透传 ``_create_trainer``。
    tracking_uri:
        MLflow tracking URI 覆盖（测试/离线冒烟用 file:// store）；
        ``None`` → settings 默认（与既有行为一致）。
    model_dir:
        模型工件落盘目录覆盖（测试/冒烟指向独立目录，避免污染仓库
        ``artifacts/``）；``None`` → trainer 默认。

    返回
    ----
    :class:`BaselineRunResult`——组合 model_id + 逐折摘要（含唯一无未来
    信息折的标记，供回测侧选择）。
    """
    from cquant.ml_lab.experiments import ExperimentTracker
    from cquant.ml_lab.purged_kfold import PurgedKFold

    required = {"asset_id", "trade_date", target_col}
    missing = required - set(features.columns)
    if missing:
        raise ValueError(f"features 缺少必要列：{missing}")

    # ML-2H #1：标签列不得入特征面。
    ensure_no_label_leakage(
        feature_names, target_col, context="run_purged_cv_pipeline",
    )

    pkf = PurgedKFold(
        n_splits=n_splits,
        purge_window=purge_window,
        embargo_days=embargo_days,
    )
    splits = pkf.split(features)
    if label_horizon_trading_days is not None:
        from cquant.ml_lab.selection import verify_split_isolation

        verify_split_isolation(
            splits,
            horizon_trading_days=label_horizon_trading_days,
            post_gap_policy=post_gap_policy,  # type: ignore[arg-type]
        )

    trainer = _create_trainer(model_type, model_params)
    composite_id = f"{model_id_prefix}_pcv_{n_splits}folds_{_run_tag(run_tag)}"
    tracker = ExperimentTracker(tracking_uri=tracking_uri)

    fold_summaries: list[FoldSummary] = []
    for i, (train_df, valid_df) in enumerate(splits):
        fold_id = f"fold{i}"
        fold_model_version = f"{composite_id}_{fold_id}"
        valid_dates = valid_df.get_column("trade_date")
        valid_start = valid_dates.min()
        valid_end = valid_dates.max()

        train_fit = train_df.drop_nulls([target_col])
        if train_fit.is_empty():
            raise ValueError(
                f"PurgedKFold 折 {fold_id} 训练集在 drop_nulls(target) 后为空 — "
                "标签覆盖不足或 purge/embargo 过大"
            )

        logger.info(
            "PurgedKFold 训练折 %d/%d，训练集 %d 行，OOS %d 行",
            i + 1, len(splits), len(train_fit), len(valid_df),
        )

        with tracker.start_run(
            run_name=f"{composite_id}_{fold_id}",
            tags={"pipeline": "ml1_purged_cv", "fold": fold_id},
        ):
            tracker.log_params({
                "model_type": model_type,
                "target": target_col,
                "horizon": horizon,
                "n_splits": n_splits,
                "purge_window": purge_window,
                "embargo_days": embargo_days,
                "train_rows": len(train_fit),
                "valid_rows": len(valid_df),
            })
            # 折级唯一 model_id：工件文件按折落盘（不互相覆盖），
            # gold_predictions 完整键 = fold_model_version（fold_id 置空）。
            artifact = trainer.fit(
                train_fit,
                valid_df.drop_nulls([target_col]),
                {
                    "target_name": target_col,
                    **({"feature_names": feature_names} if feature_names else {}),
                    "model_id": fold_model_version,
                    "params": model_params or {},
                    **({"model_dir": model_dir} if model_dir else {}),
                    "metadata": {
                        "prefix": model_id_prefix,
                        "fold": i,
                        "pipeline": "ml1_purged_cv",
                    },
                },
            )
            tracker.log_metrics(artifact.metrics)
            tracker.log_artifact(artifact.model_path)

        # OOS 预测：model_version 即 fold_model_version
        trainer.predict_and_persist(
            features=valid_df,
            model_artifact=artifact,
            catalog=catalog,
            horizon=horizon,
        )

        # 末折训练集全部位于验证窗之前（PurgedKFold 连续分块的固有性质：
        # 最后一块之后无未来数据可入训练集），是唯一严格时序无泄漏折。
        train_dates = train_df.get_column("trade_date")
        train_max = train_dates.max()
        is_chronological = bool(
            not train_df.is_empty() and train_max is not None and _lt(train_max, valid_start)
        )
        fold_summaries.append(
            FoldSummary(
                fold_id=fold_id,
                model_version=fold_model_version,
                valid_start=valid_start,
                valid_end=valid_end,
                is_chronological=is_chronological,
                artifact_path=artifact.model_path,
                metrics=dict(artifact.metrics),
            )
        )

    logger.info(
        "PurgedCV 基线训练完成，共 %d 折，组合 model_id=%s",
        len(fold_summaries), composite_id,
    )
    return BaselineRunResult(
        composite_model_id=composite_id,
        folds=fold_summaries,
    )


def _create_trainer(model_type: str, model_params: dict | None = None) -> Trainer:
    """Create the appropriate trainer based on model type.

    Parameters
    ----------
    model_type:
        Model registry key (e.g. ``"lgbm"``, ``"xgb"``, ``"lstm"``, ``"transformer"``).
    model_params:
        Optional hyperparameter overrides for qlib models.

    Returns
    -------
    A ``Trainer`` instance — either a native tree trainer or ``QlibModelTrainer``.
    """
    from cquant.qlib_bridge.models import is_qlib_model

    if is_qlib_model(model_type):
        from cquant.ml_lab.trainers.qlib_trainer import QlibModelTrainer

        logger.info("Routing model %r to QlibModelTrainer", model_type)
        return QlibModelTrainer(model_type, model_params)

    # Native tree models
    if model_type == "xgb":
        from cquant.ml_lab.trainers.xgb import XGBTrainer
        return XGBTrainer()

    if model_type == "xgb_clf":
        from cquant.ml_lab.trainers.xgb_classifier import XGBClassifierTrainer
        return XGBClassifierTrainer()

    # Default to LightGBM
    from cquant.ml_lab.trainers.lgbm import LGBMTrainer
    return LGBMTrainer()


def run_ml_prediction_pipeline(
    catalog: Catalog,
    features: pl.DataFrame,
    target_col: str = "ret_5d",
    model_id_prefix: str = "ml",
    n_splits: int = 3,
    gap_days: int = 5,
    horizon: str = "5d",
    model_type: str = "lgbm",
    model_params: dict | None = None,
    purge_window: int = 0,
    label_horizon_trading_days: int | None = None,
    feature_names: list[str] | None = None,
    label_maturity: pl.DataFrame | None = None,
    maturity_mode: Literal["raise", "mark"] = "raise",
    run_tag: str | None = None,
) -> str:
    """训练模型并将每个 fold 的 OOS 预测写入 gold_predictions。

    Walk-forward 训练流程（ML-2 双层结构的**部署层**——选型层见
    ``ml_lab.selection.run_model_selection``，胜出配置进入本函数）：
    1. 将数据按时间分割为 n_splits 个 fold
    2. 对每个 fold：训练模型 → 只在 OOS 期间生成预测 → 持久化
    3. 返回组合 model_id（MLModelStrategy 按前缀匹配所有 fold）

    支持的 model_type：
    - 原生模型：``"lgbm"``（默认）、``"xgb"``
    - qlib DL 模型：``"lstm"``, ``"transformer"``, ``"tabnet"``, ``"mlp"``, ``"gru"``,
      ``"tcn"``, ``"wavelet_net"``, ``"double_adapt"``, ``"tra"``, ``"localformer"``
    - qlib 集成模型：``"catboost_ensemble"``, ``"bagging"``, ``"stacking"``,
      ``"voting"``, ``"blending"``
    - qlib 线性模型：``"linear"``, ``"ridge"``, ``"lasso"``, ``"elastic_net"``, ...

    防泄漏守卫（ML-2，红线「标签成熟边界与切分 gap 的关系必须显式」）：
    提供 ``label_horizon_trading_days`` 时，切分经
    ``selection.verify_split_isolation`` 逐折验证——训练集最晚样本的标签
    成熟日（样本日 + horizon 个交易日）必须早于验证窗首日，在**已实现
    交易日轴**上精确计数（节假日天然计入，无日历换算近似）；不足即抛
    ValueError 拒绝训练。有效隔离 = ``max(gap_days, purge_window)``
    （WalkForwardValidator 取两者中更紧的截止日）。

    参数
    ----
    catalog:
        已初始化的 Catalog 连接（用于持久化预测）。
    features:
        包含 [asset_id, trade_date, feature_cols...] 的特征 DataFrame。
        必须包含 target_col 列。
    target_col:
        预测目标列名，例如 ``"ret_5d"``。
    model_id_prefix:
        模型 ID 前缀。
    n_splits:
        WalkForwardValidator 的分割数，默认 3。
    gap_days:
        训练集末尾与验证集开头之间的间隔天数（防泄漏）。
    horizon:
        预测周期标签，写入 gold_predictions.horizon 字段。
    model_type:
        模型类型，自动路由到对应的 Trainer。
    model_params:
        传递给模型的超参数（qlib 模型使用 ModelInfo.default_params 作为基础）。
    purge_window:
        附加 purge 截止日（日历日）；与 gap_days 取更紧者。默认 0 = 仅 gap。
    label_horizon_trading_days:
        标签成熟期（交易日）。提供即启用逐折隔离度验证（强烈推荐：
        生产入口 routes/ml.py 应随 body.target_name 一并传入——ML-3/
        platform 卡范围）。
    feature_names:
        显式特征列。frame 含多套标签列（标签对比实验）时**必须**提供，
        否则省缺推断会把非目标标签列（前向-looking）吸入特征面构成
        标签泄漏。ML-2H #1：含目标列或任何已注册标签列即 raise。
    label_maturity:
        ML-2H #6——``labels.label_maturity_dates`` 从标签源轴预计算的
        成熟日映射；提供即启用 per-asset 成熟度校验（停牌资产的行轴
        成熟日可能越入验证窗，全局轴 gap 检查不覆盖）。
    maturity_mode:
        成熟度违例处置：``raise``（默认，fail-closed）或 ``mark``
        （计数留痕进日志——读数冻结场景的显式标记分支）。
    run_tag:
        ML-2H #2——复合 id 的 run 唯一段（缺省 uuid 短码）。同参重跑
        产出互异复合 id：预测面互斥，杜绝跨 run 旧行混合（旧格式跨
        run 重名时 MLModelStrategy 前缀消费会读到陈旧预测）。

    返回
    ----
    组合 model_id（格式：``"{prefix}_wf_{n_splits}folds_{run_tag}"``）。
    MLModelStrategy 使用此前缀查询所有 fold 的预测。
    """
    from cquant.ml_lab.selection import verify_split_isolation
    from cquant.ml_lab.walk_forward import WalkForwardValidator

    required = {"asset_id", "trade_date", target_col}
    missing = required - set(features.columns)
    if missing:
        raise ValueError(f"features 缺少必要列：{missing}")

    # ML-2H #1：标签列不得入特征面（目标列自身 + 任何已注册标签列）。
    ensure_no_label_leakage(
        feature_names, target_col, context="run_ml_prediction_pipeline",
    )
    if label_maturity is not None and label_horizon_trading_days is None:
        raise ValueError(
            "提供了 label_maturity 但缺 label_horizon_trading_days——per-asset "
            "成熟度校验必须与交易日语义 gap 验证同时启用（防泄漏红线：不许"
            "选择性校验，ML-2H #6）"
        )

    wfv = WalkForwardValidator(n_splits=n_splits, gap_days=gap_days, purge_window=purge_window)
    splits = wfv.split(features)
    if label_horizon_trading_days is not None:
        isolation = verify_split_isolation(
            splits,
            horizon_trading_days=label_horizon_trading_days,
            require_pre=True,
            label_maturity=label_maturity,
            maturity_mode=maturity_mode,
        )
        logger.info(
            "WF 部署切分隔离度验证通过（horizon=%d 交易日）",
            label_horizon_trading_days,
        )
        for row in isolation:
            logger.info(
                "  split %s: pre_gap=%s 交易日, maturity_pre_violations=%s",
                row["split"], row["pre_gap_trading_days"],
                row.get("maturity_pre_violations"),
            )

    trainer = _create_trainer(model_type, model_params)
    composite_id = f"{model_id_prefix}_wf_{n_splits}folds_{_run_tag(run_tag)}"

    for i, (train_df, valid_df) in enumerate(splits):
        fold_id = f"fold{i}"
        logger.info(
            "WalkForward 训练折 %d/%d，训练集 %d 行，OOS %d 行",
            i + 1, len(splits), len(train_df), len(valid_df),
        )

        artifact = trainer.fit(
            train_df.drop_nulls([target_col]),
            valid_df.drop_nulls([target_col]),
            {
                "target_name": target_col,
                **({"feature_names": feature_names} if feature_names else {}),
                "model_id": composite_id,
                "metadata": {"prefix": model_id_prefix, "fold": i},
            },
        )

        # 只在 OOS 期间生成预测，使用 fold_id 标识
        trainer.predict_and_persist(
            features=valid_df,
            model_artifact=artifact,
            catalog=catalog,
            horizon=horizon,
            fold_id=fold_id,
        )

    logger.info(
        "Walk-forward 训练完成，共 %d 个 fold，组合 model_id=%s",
        len(splits), composite_id,
    )
    return composite_id
