"""cquant.ml_lab.evaluation — ML-2 正式评估面板。

对 gold_predictions 里的模型 OOS 预测做论文级评估并落库：

- **IC 面板**：逐日 Rank IC（Spearman）/ IC（Pearson）、ICIR、IC>0 占比、
  Newey-West HAC t 检验；
- **衰减**：Rank IC 随前向 lag（1..max_lag）的衰减曲线 + 半衰期；
- **分层**：按预测分位的平均 realized 标签收益；
- **换手 / 净 IC**：top 分位日度换手率与扣费后净 IC；
- **落库**（gold_prediction_accuracy 接线裁决——ML-1 确认该表零生产
  写入方，ML-2 裁决=接线）：逐日 ``ic`` / ``rank_ic`` / ``hit_rate``
  行 + 面板级 ``panel_*`` 汇总行，主键 (model_version, eval_date,
  metric_name)。

诚实性：realized 标签由 ``silver_prices_1d`` 现算（与训练标签同一集中
构造器），预测样本日期 ``t`` 的标签在 ``t + horizon`` 成熟——评估读取
的是**已实现**的未来收益，这是 OOS 评估的本意（非泄漏）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import numpy as np
import polars as pl

from cquant.factorlab.evaluation import FactorEvaluator
from cquant.ml_lab.accuracy import AccuracyTracker
from cquant.ml_lab.labels import (
    DEFAULT_LABEL_HORIZON_DAYS,
    cross_sectional_excess_rank_labels,
)

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

_REALIZED_COL = "__realized_label"


def _f(value: object) -> float:
    """polars 聚合标量（联合类型）→ float；None/非数值 → NaN。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return float("nan")


def _dates_normalized(frame: pl.DataFrame, date_col: str = "trade_date") -> pl.DataFrame:
    """ic_series 输出的 trade_date 列规范化（tuple 键 → list 列 → 标量）。

    ``FactorEvaluator._ic_per_date`` 以 group_by 迭代构造行——polars 的
    分组键是 tuple（单键亦然），落进 DataFrame 后 trade_date 变成
    ``List(date)`` 列。本模块需要以日期做 dict 键 / 与原生日期列互操作，
    统一 ``list.first()`` 还原标量（factorlab 侧的根治归 factor 卡）。
    """
    if frame.schema[date_col].base_type() is pl.List:
        return frame.with_columns(pl.col(date_col).list.first())
    return frame


@dataclass(frozen=True)
class PredictionEvalPanel:
    """单模型 OOS 预测的完整评估面板（论文级读数载体）。"""

    model_version: str
    n_eval_dates: int
    n_pred_rows: int
    mean_rank_ic: float
    mean_ic: float
    ic_ir: float
    ic_positive_pct: float
    ic_ttest: dict[str, float]
    turnover: float
    net_ic: float
    half_life_days: float | None
    decay: pl.DataFrame
    quantiles: pl.DataFrame
    daily_ic: pl.DataFrame

    def summary_dict(self) -> dict[str, object]:
        """Flat dict for reports（DataFrame 字段除外）。"""
        return {
            "model_version": self.model_version,
            "n_eval_dates": self.n_eval_dates,
            "n_pred_rows": self.n_pred_rows,
            **self.mlflow_metrics(),
        }

    def mlflow_metrics(self) -> dict[str, float]:
        """纯 float 指标面（ExperimentTracker.log_metrics 契约）。"""
        return {
            "mean_rank_ic": self.mean_rank_ic,
            "mean_ic": self.mean_ic,
            "ic_ir": self.ic_ir,
            "ic_positive_pct": self.ic_positive_pct,
            "ic_t_stat": self.ic_ttest.get("t_stat", float("nan")),
            "ic_p_value": self.ic_ttest.get("p_value", float("nan")),
            "turnover": self.turnover,
            "net_ic": self.net_ic,
            "half_life_days": (
                self.half_life_days if self.half_life_days is not None else float("nan")
            ),
        }


def fetch_predictions(
    catalog: Catalog,
    model_version: str,
    *,
    match: Literal["exact", "prefix"] = "exact",
) -> pl.DataFrame:
    """按 model_version 取预测行（ML-2H #3：无 LIKE 通配符解析面）。

    - ``exact``：``model_version = ?``（参数化精确匹配）；
    - ``prefix``：``SELECT DISTINCT model_version`` 后在客户端做字面
      ``startswith`` 过滤，再以 ``model_version IN (...)`` 精确取行——
      ``%`` / ``_`` 在 SQL LIKE 里是通配符（``_`` 匹配任意单字符，
      复合 id 必然含 ``_``），版本号含这些字符时 LIKE 语义漂移且构成
      注入面；枚举+IN 一律字面匹配，无解析面。

    无匹配行抛 ValueError（G5）。
    """
    if match == "prefix":
        distinct = catalog.query(
            "SELECT DISTINCT model_version FROM gold_predictions"
        )
        versions = [
            v for v in distinct["model_version"].to_list()
            if v.startswith(model_version)
        ]
        if not versions:
            raise ValueError(
                f"gold_predictions 无 model_version 前缀 '{model_version}' 的行——"
                "先运行训练/部署管道（G5：拒绝评估不存在的模型）"
            )
        placeholders = ", ".join("?" * len(versions))
        return catalog.query(
            f"SELECT trade_date, asset_id, prediction, model_version "
            f"FROM gold_predictions WHERE model_version IN ({placeholders})",
            versions,
        )
    preds = catalog.query(
        "SELECT trade_date, asset_id, prediction, model_version "
        "FROM gold_predictions WHERE model_version = ?",
        [model_version],
    )
    if preds.is_empty():
        raise ValueError(
            f"gold_predictions 无 model_version = '{model_version}' 的行——"
            "先运行训练/部署管道（G5：拒绝评估不存在的模型）"
        )
    return preds


def evaluate_model_predictions(
    catalog: Catalog,
    model_version: str,
    *,
    horizon_days: int = DEFAULT_LABEL_HORIZON_DAYS,
    match: Literal["exact", "prefix"] = "exact",
    start_date: object | None = None,
    end_date: object | None = None,
    cost_rate: float = 0.003,
    top_pct: float = 0.2,
    n_quantiles: int = 5,
    max_decay_lag: int = 10,
    persist: bool = True,
    prices: pl.DataFrame | None = None,
) -> PredictionEvalPanel:
    """评估一个（或前缀匹配的一组）model_version 的 OOS 预测。

    参数
    ----
    catalog:
        已初始化 Catalog（读 gold_predictions / silver_prices_1d，
        写 gold_prediction_accuracy）。
    model_version:
        精确版本号；``match="prefix"`` 时按字面前缀枚举匹配
        （:func:`fetch_predictions`——无 LIKE 通配符解析面；WF 组合 id
        的全部折拼接评估——折窗互斥，逐日 IC 可直接拼接）。
    horizon_days:
        realized 标签成熟期（交易日），须与训练标签一致（rank 标签的
        逐日 Spearman 对标签的单调变换不敏感，但 IC 量纲仍按同一 horizon
        陈述）。
    start_date / end_date:
        可选评估窗过滤（含端点）。
    prices:
        可选预取价格帧（``[asset_id, trade_date, close]``）——不提供则
        按 preds 日期窗从 silver_prices_1d 装载。
    persist:
        True（默认）= gold_prediction_accuracy 接线落库（逐日 3 指标 +
        面板级 panel_* 汇总）。
    """
    preds = fetch_predictions(catalog, model_version, match=match)
    # 窗口过滤：lit 显式 cast 到 trade_date 的 dtype——调用方传 ISO 字符串
    # 或原生 date 均可（polars 不做 str/date 隐式比较）。
    date_dtype = preds.schema["trade_date"]
    if start_date is not None:
        preds = preds.filter(
            pl.col("trade_date") >= pl.lit(start_date).cast(date_dtype)
        )
    if end_date is not None:
        preds = preds.filter(
            pl.col("trade_date") <= pl.lit(end_date).cast(date_dtype)
        )
    if preds.is_empty():
        raise ValueError("日期窗过滤后预测集为空（G5）")
    preds = preds.sort(["trade_date", "asset_id"])

    if prices is None:
        dmin = preds["trade_date"].min()
        dmax = preds["trade_date"].max()
        # realized 截面与预测面同域（板块指数不入截面均值/排名）——
        # universe 对齐约束在评估侧的延伸：不同域的截面基准会系统性
        # 平移超额与排名读数。
        from cquant.datahub.universe import INDEX_EXCLUSION_SQL

        prices = catalog.query(
            f"SELECT asset_id, trade_date, close FROM silver_prices_1d "
            f"WHERE trade_date >= ? AND trade_date <= ? AND {INDEX_EXCLUSION_SQL} "
            f"ORDER BY asset_id, trade_date",
            [dmin, dmax],
        )
    realized = cross_sectional_excess_rank_labels(
        prices, periods=horizon_days, output_col=_REALIZED_COL
    ).drop_nulls(_REALIZED_COL)
    if realized.is_empty():
        raise ValueError(
            "realized 标签全为 null——prices 窗口无法覆盖任何标签成熟期（G5）"
        )

    evaluator = FactorEvaluator(
        factor_col="prediction", return_col=_REALIZED_COL, method="rank"
    )
    daily_rank_ic = _dates_normalized(
        evaluator.ic_series(preds, realized)
    ).rename({"ic": "rank_ic"})
    pearson_eval = FactorEvaluator(
        factor_col="prediction", return_col=_REALIZED_COL, method="pearson"
    )
    daily_ic = _dates_normalized(pearson_eval.ic_series(preds, realized))
    daily = daily_rank_ic.join(daily_ic, on="trade_date", how="inner").sort("trade_date")

    n_dates = daily.height
    if n_dates == 0:
        raise ValueError("预测与 realized 标签在 (asset_id, trade_date) 上无交集（G5）")

    joined_counts = (
        preds.join(realized, on=["asset_id", "trade_date"], how="inner")
        .group_by("trade_date")
        .len()
        .sort("trade_date")
    )
    ttest = evaluator.ic_ttest(daily_rank_ic.rename({"rank_ic": "ic"}))

    decay = evaluator.rank_ic_decay(preds, realized, max_lag=max_decay_lag)
    quantiles = evaluator.quantile_returns(preds, realized, n_quantiles=n_quantiles)
    turnover = evaluator.factor_turnover(preds, top_pct=top_pct)
    net_ic = evaluator.net_ic(preds, realized, cost_rate=cost_rate)
    half_life = evaluator.half_life(decay)

    rank_mean = _f(daily["rank_ic"].mean())
    rank_std = _f(daily["rank_ic"].std())
    panel = PredictionEvalPanel(
        model_version=model_version,
        n_eval_dates=n_dates,
        n_pred_rows=preds.height,
        mean_rank_ic=rank_mean,
        mean_ic=_f(daily["ic"].mean()),
        ic_ir=rank_mean / rank_std if rank_std > 0 else float("nan"),
        ic_positive_pct=_f((daily["rank_ic"] > 0).mean()) * 100.0,
        ic_ttest={k: _f(v) for k, v in ttest.items()},
        turnover=turnover,
        net_ic=net_ic,
        half_life_days=half_life,
        decay=decay,
        quantiles=quantiles,
        daily_ic=daily,
    )

    if persist:
        _persist_panel(catalog, panel, joined_counts, preds, realized, horizon_days)

    logger.info(
        "评估面板 %s：dates=%d，mean RankIC=%.4f，ICIR=%.3f，IC>0=%.1f%%，"
        "turnover=%.3f，netIC=%.4f",
        model_version, n_dates, panel.mean_rank_ic, panel.ic_ir,
        panel.ic_positive_pct, turnover, net_ic,
    )
    return panel


def _persist_panel(
    catalog: Catalog,
    panel: PredictionEvalPanel,
    joined_counts: pl.DataFrame,
    preds: pl.DataFrame,
    realized: pl.DataFrame,
    horizon_days: int,
) -> None:
    """gold_prediction_accuracy 接线：逐日 3 指标 + 面板级汇总行。

    ML-2H #2/#4：daily 与 panel 行合并为**一个**批次，经
    ``AccuracyTracker.replace_metrics_window`` 窗口替换落库——先整批校验
    有限性（任一非有限 → ValueError 零写入），再删该 model_version 评估
    窗内旧行，最后单批 upsert。旧实现的两次 persist_metrics 调用存在
    「daily 批已写、panel 批校验失败」的部分持久化中间态。
    """
    tracker = AccuracyTracker(catalog)

    counts = dict(zip(
        joined_counts["trade_date"].to_list(),
        joined_counts["len"].to_list(),
    ))
    # 逐日 hit_rate：预测与 realized 标签同号比例（rank 标签 >0 = 当日
    # 超额收益高于截面中位）。
    hit = (
        preds.join(realized, on=["asset_id", "trade_date"], how="inner")
        .group_by("trade_date")
        .agg(
            ((pl.col("prediction") > 0) == (pl.col(_REALIZED_COL) > 0)).mean()
            .alias("hit_rate")
        )
        .sort("trade_date")
    )
    hit_map = dict(zip(hit["trade_date"].to_list(), hit["hit_rate"].to_list()))

    rows: list[tuple[str, str, float, int]] = []
    for row in panel.daily_ic.iter_rows(named=True):
        d = row["trade_date"]
        n = int(counts.get(d, 0))
        iso = str(d)
        rows.append((iso, "ic", float(row["ic"]), n))
        rows.append((iso, "rank_ic", float(row["rank_ic"]), n))
        hr = hit_map.get(d)
        if hr is not None and np.isfinite(hr):
            rows.append((iso, "hit_rate", float(hr), n))

    anchor = str(panel.daily_ic["trade_date"][-1])
    summary = panel.summary_dict()

    def _finite(value: object) -> float | None:
        try:
            v = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return v if np.isfinite(v) else None

    # 可选指标（half-life 不可估 / ICIR 零方差等）允许缺失——跳过而非
    # 写入 NaN（replace_metrics_window 对非有限值显式拒绝，G5）。
    optional: dict[str, object] = {
        "panel_ic_ir": summary["ic_ir"],
        "panel_ic_t_stat": summary["ic_t_stat"],
        "panel_ic_p_value": summary["ic_p_value"],
        "panel_half_life_days": summary["half_life_days"],
    }
    panel_rows: list[tuple[str, str, float, int]] = [
        (anchor, "panel_mean_rank_ic", _f(summary["mean_rank_ic"]), panel.n_eval_dates),
        (anchor, "panel_mean_ic", _f(summary["mean_ic"]), panel.n_eval_dates),
        (anchor, "panel_ic_positive_pct", _f(summary["ic_positive_pct"]), panel.n_eval_dates),
        (anchor, "panel_turnover", _f(summary["turnover"]), panel.n_eval_dates),
        (anchor, "panel_net_ic", _f(summary["net_ic"]), panel.n_eval_dates),
        (anchor, "panel_label_horizon_days", float(horizon_days), panel.n_eval_dates),
    ]
    for name, value in optional.items():
        v = _finite(value)
        if v is not None:
            panel_rows.append((anchor, name, v, panel.n_eval_dates))
    for q in panel.decay.iter_rows(named=True):
        panel_rows.append((
            anchor, f"panel_decay_ic_lag{int(q['lag'])}", float(q["ic"]), panel.n_eval_dates,
        ))
    for q in panel.quantiles.iter_rows(named=True):
        panel_rows.append((
            anchor, f"panel_quantile{int(q['quantile'])}_mean_ret",
            float(q["mean_return"]), panel.n_eval_dates,
        ))

    all_rows = rows + panel_rows
    if not all_rows:
        return
    window = min(r[0] for r in all_rows), max(r[0] for r in all_rows)
    tracker.replace_metrics_window(panel.model_version, window[0], window[1], all_rows)
