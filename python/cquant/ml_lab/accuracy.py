"""cquant.ml_lab.accuracy — Prediction accuracy tracking.

Computes IC, Rank IC, and Hit Rate by comparing predictions to realized
returns.  Results are persisted to the ``gold_prediction_accuracy`` table.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import numpy as np
import polars as pl

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS gold_prediction_accuracy (
    model_version   VARCHAR NOT NULL,
    eval_date       VARCHAR NOT NULL,
    metric_name     VARCHAR NOT NULL,
    metric_value    DOUBLE NOT NULL,
    sample_count    INTEGER NOT NULL DEFAULT 0,
    computed_at     TIMESTAMP NOT NULL,
    PRIMARY KEY (model_version, eval_date, metric_name)
);
"""


def _validated_metric_rows(
    model_version: str,
    metric_rows: list[tuple[str, str, float, int]],
) -> list[tuple[Any, ...]]:
    """整批校验有限性并组装行（ML-2H #4：校验先于任何写）。

    任一非有限值 → ValueError（G5：坏指标不得静默落库，且**整批**拒绝——
    不留部分写入中间态）。
    """
    now = datetime.now(tz=UTC).isoformat()
    rows: list[tuple[Any, ...]] = []
    for eval_date, name, value, n in metric_rows:
        if not math.isfinite(value):
            raise ValueError(
                f"non-finite metric {name}={value} for model "
                f"{model_version} @ {eval_date} — refusing to persist"
            )
        rows.append((model_version, str(eval_date), name, float(value), int(n), now))
    return rows


def _pearson_correlation(x: np.ndarray, y: np.ndarray) -> float:
    """Compute Pearson correlation coefficient (IC)."""
    if x.size < 2:
        return 0.0
    xm = x - x.mean()
    ym = y - y.mean()
    denom = math.sqrt(float((xm * xm).sum() * (ym * ym).sum()))
    if denom == 0:
        return 0.0
    return float((xm * ym).sum() / denom)


def _rank_ic(pred: np.ndarray, actual: np.ndarray) -> float:
    """Compute Spearman rank correlation (Rank IC)."""
    from scipy.stats import spearmanr

    if pred.size < 2:
        return 0.0
    corr, _ = spearmanr(pred, actual)
    return float(corr) if not np.isnan(corr) else 0.0


def _hit_rate(pred: np.ndarray, actual: np.ndarray) -> float:
    """Fraction of predictions where the sign matches the actual return."""
    if pred.size == 0:
        return 0.0
    return float((np.sign(pred) == np.sign(actual)).mean())


class AccuracyTracker:
    """Tracks prediction accuracy by comparing predictions to realized returns.

    Parameters
    ----------
    catalog
        An initialised ``Catalog`` (DuckDB) instance.
    """

    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        # Ensure table exists
        self._catalog.execute(_DDL)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def compute_accuracy(
        self,
        model_version: str,
        eval_date: str,
        predictions: pl.DataFrame,
        realized_returns: pl.DataFrame,
    ) -> dict[str, float]:
        """Compute accuracy metrics for a given model and evaluation date.

        Parameters
        ----------
        model_version
            The model version identifier.
        eval_date
            The evaluation date (YYYY-MM-DD).
        predictions
            DataFrame with columns ``[asset_id, prediction]``.
        realized_returns
            DataFrame with columns ``[asset_id, return]``.

        Returns
        -------
        dict with keys ``ic``, ``rank_ic``, ``hit_rate``, ``sample_count``.
        """
        # Join predictions with realized returns on asset_id
        joined = predictions.join(realized_returns, on="asset_id", how="inner")
        if joined.is_empty():
            logger.warning(
                "No matching assets between predictions and realized returns for %s on %s",
                model_version, eval_date,
            )
            return {"ic": 0.0, "rank_ic": 0.0, "hit_rate": 0.0, "sample_count": 0}

        pred_arr = joined["prediction"].to_numpy().astype(np.float64)
        actual_arr = joined["return"].to_numpy().astype(np.float64)

        # Drop NaN pairs
        mask = ~(np.isnan(pred_arr) | np.isnan(actual_arr))
        pred_arr = pred_arr[mask]
        actual_arr = actual_arr[mask]
        n = int(pred_arr.size)

        ic = _pearson_correlation(pred_arr, actual_arr)
        rank_ic = _rank_ic(pred_arr, actual_arr)
        hr = _hit_rate(pred_arr, actual_arr)

        # Persist
        now = datetime.now(tz=UTC).isoformat()
        metrics = {"ic": ic, "rank_ic": rank_ic, "hit_rate": hr}
        rows = [
            (model_version, eval_date, name, value, n, now)
            for name, value in metrics.items()
        ]
        self._catalog.upsert(
            "gold_prediction_accuracy",
            ["model_version", "eval_date", "metric_name", "metric_value", "sample_count", "computed_at"],
            rows,
            ["model_version", "eval_date", "metric_name"],
        )

        logger.info(
            "Accuracy for %s on %s: IC=%.4f, RankIC=%.4f, HitRate=%.4f (n=%d)",
            model_version, eval_date, ic, rank_ic, hr, n,
        )
        return {"ic": ic, "rank_ic": rank_ic, "hit_rate": hr, "sample_count": n}

    def persist_metrics(
        self,
        model_version: str,
        metric_rows: list[tuple[str, str, float, int]],
    ) -> None:
        """Batch-persist precomputed metrics (ML-2 evaluation wiring).

        ``metric_rows``: ``(eval_date, metric_name, metric_value, sample_count)``
        tuples — one upsert for the whole batch (the per-date
        :meth:`compute_accuracy` path does one upsert per date; evaluation
        panels produce hundreds of per-date rows and must stay batched).

        Values are validated finite; NaN/inf rows raise ValueError (G5:
        bad metrics must not silently land in the accuracy table) — the
        whole batch is validated **before** any write (ML-2H #4：零部分写).
        """
        rows = _validated_metric_rows(model_version, metric_rows)
        if not rows:
            return
        self._catalog.upsert(
            "gold_prediction_accuracy",
            ["model_version", "eval_date", "metric_name", "metric_value", "sample_count", "computed_at"],
            rows,
            ["model_version", "eval_date", "metric_name"],
        )
        logger.info(
            "Persisted %d accuracy metric rows for model %s", len(rows), model_version,
        )

    def replace_metrics_window(
        self,
        model_version: str,
        eval_date_start: str,
        eval_date_end: str,
        metric_rows: list[tuple[str, str, float, int]],
    ) -> None:
        """窗口替换持久化（ML-2H #2/#4：评估重跑的幂等落库）。

        语义：先**全量校验** ``metric_rows`` 有限性（任一非有限 →
        ValueError，零写入、旧行原样保留），再删除该 model_version 评估窗
        ``[eval_date_start, eval_date_end]``（ISO 字符串字典序 = 时间序）
        内旧行，最后**单批** upsert 新行——评估面板（daily + panel_* 汇总）
        作为一个原子批次落库，杜绝「daily 批已写、panel 批校验失败」的
        部分持久化中间态。

        删除与插入非同事务（catalog 无事务面）：两步之间进程崩溃会留下
        「窗内无行」的中间态，重跑本评估即自愈（幂等）。窗外行不受影响
        （历史窗口的读数仍有效——model_version 已 run 唯一，窗内数据不会
        被另一次 run 改写）。
        """
        rows = _validated_metric_rows(model_version, metric_rows)
        self._catalog.execute(
            "DELETE FROM gold_prediction_accuracy "
            "WHERE model_version = ? AND eval_date >= ? AND eval_date <= ?",
            [model_version, str(eval_date_start), str(eval_date_end)],
        )
        if not rows:
            return
        self._catalog.upsert(
            "gold_prediction_accuracy",
            ["model_version", "eval_date", "metric_name", "metric_value", "sample_count", "computed_at"],
            rows,
            ["model_version", "eval_date", "metric_name"],
        )
        logger.info(
            "Replaced accuracy window [%s, %s] for model %s: %d metric rows",
            eval_date_start, eval_date_end, model_version, len(rows),
        )

    def get_accuracy_history(
        self,
        model_version: str,
        metric_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve accuracy history for a model.

        Parameters
        ----------
        model_version
            The model version identifier.
        metric_name
            Filter by metric (e.g. ``'ic'``).  ``None`` returns all metrics.
        """
        params: list[Any] = [model_version]
        clause = "WHERE model_version = ?"
        if metric_name:
            clause += " AND metric_name = ?"
            params.append(metric_name)

        df = self._catalog.query(
            f"SELECT * FROM gold_prediction_accuracy {clause} ORDER BY eval_date DESC",
            params,
        )
        return df.to_dicts() if not df.is_empty() else []

    def get_latest_accuracy(self, model_version: str) -> dict[str, float] | None:
        """Return the latest accuracy metrics for a model (most recent eval_date)."""
        df = self._catalog.query(
            """SELECT metric_name, metric_value, eval_date
               FROM gold_prediction_accuracy
               WHERE model_version = ?
               ORDER BY eval_date DESC
               LIMIT 3""",
            [model_version],
        )
        if df.is_empty():
            return None
        rows = df.to_dicts()
        result: dict[str, Any] = {"eval_date": str(rows[0]["eval_date"])}
        for row in rows:
            result[row["metric_name"]] = row["metric_value"]
        return result
