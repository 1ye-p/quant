"""cquant.pipeline.orchestrator — Five-stage automated pipeline.

Stages:
  1. Factors  — materialise factor values from the data warehouse
  2. ML       — walk-forward model training
  3. Backtest — vectorised backtest on OOS predictions
  4. Analysis — compute IC / Sharpe / drawdown metrics
  5. Promotion — optionally promote model to production if threshold met
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

import polars as pl

from cquant.pipeline.config import PipelineConfig

logger = logging.getLogger(__name__)

# ── P1: label horizon fail-closed（ML-2 安全审查 #3，与 routes/ml.py 同一
# 衔接契约的镜像实现）─────────────────────────────────────────────────────
# pipeline 包不反向依赖 api_server 层，故在此镜像最小解析逻辑；注册表
# （cquant.ml_lab.labels.KNOWN_LABEL_HORIZONS，ML-2H 交付）落地后两处应
# 收敛到 ml_lab 单一实现（Lead 协调）。
_PIPELINE_LABEL_HORIZON_RE = re.compile(r"^(.*_)?(\d+)d$")


def _resolve_label_horizon(target_name: str) -> int | None:
    """标签列名 → 成熟期（交易日）；未知返回 None。

    优先查 ML-2H 标签注册表（KNOWN_LABEL_HORIZONS），未落地/未命中时按
    ml_lab.labels 构造器的 ``*_{N}d`` 命名约定解析（ret_5d → 5）。
    行为契约与 ``api_server.routes.ml._resolve_label_horizon`` 一致
    （单测两侧参数化对齐）。
    """
    from cquant.ml_lab import labels as _labels

    registry = getattr(_labels, "KNOWN_LABEL_HORIZONS", None)
    if isinstance(registry, dict):
        known = registry.get(target_name)
        if known is not None:
            return int(known)
    match = _PIPELINE_LABEL_HORIZON_RE.match(target_name or "")
    if match:
        horizon = int(match.group(2))
        if horizon >= 1:
            return horizon
    return None


class PipelineOrchestrator:
    """Run the full cQuant pipeline end-to-end.

    Parameters
    ----------
    catalog
        Initialised ``Catalog`` (DuckDB) instance.
    config
        Pipeline configuration.  Uses defaults when omitted.
    """

    def __init__(self, catalog: Catalog, config: PipelineConfig | None = None) -> None:
        self._catalog = catalog
        self._config = config or PipelineConfig()
        self._last_run: dict[str, Any] | None = None

    @property
    def config(self) -> PipelineConfig:
        return self._config

    @property
    def last_run(self) -> dict[str, Any] | None:
        return self._last_run

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_full_pipeline(self) -> dict[str, Any]:
        """Execute all five stages sequentially.

        Returns
        -------
        dict
            Summary with keys ``run_id``, ``stages``, ``status``, ``started_at``,
            ``finished_at``, and per-stage results.
        """
        run_id = uuid.uuid4().hex[:12]
        started_at = datetime.now(tz=UTC)
        cfg = self._config
        stages: dict[str, Any] = {}
        status = "success"

        logger.info("Pipeline %s started — feature_set=%s, models=%s", run_id, cfg.feature_set_version, cfg.model_types)

        # Stage 1: Factors
        # Build stages incrementally so later stages can read earlier results
        stages["factors"] = self._stage_factors(run_id)
        self._last_run = {"stages": stages}

        stages["ml"] = self._stage_ml(run_id)
        self._last_run = {"stages": stages}

        stages["backtest"] = self._stage_backtest(run_id)
        self._last_run = {"stages": stages}

        stages["analysis"] = self._stage_analysis(run_id)
        self._last_run = {"stages": stages}

        stages["promotion"] = self._stage_promotion(run_id)

        # Check for failures
        for _name, result in stages.items():
            if isinstance(result, dict) and result.get("status") == "error":
                status = "partial_failure"
                break

        finished_at = datetime.now(tz=UTC)
        self._last_run = {
            "run_id": run_id,
            "config": asdict(cfg),
            "stages": stages,
            "status": status,
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "duration_seconds": (finished_at - started_at).total_seconds(),
        }

        logger.info("Pipeline %s finished — status=%s, duration=%.1fs",
                     run_id, status, self._last_run["duration_seconds"])
        return self._last_run

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _load_prices(self, asset_ids: list[str]) -> pl.DataFrame:
        """Load price data from catalog for the configured date range."""
        if not asset_ids:
            return pl.DataFrame()
        placeholders = ",".join(["?"] * len(asset_ids))
        return self._catalog.query(
            f"SELECT asset_id, trade_date, close FROM silver_prices_1d "
            f"WHERE asset_id IN ({placeholders}) "
            f"AND trade_date >= ? AND trade_date <= ? "
            f"ORDER BY trade_date",
            [*asset_ids, str(self._config.start_date), str(self._config.end_date)],
        )

    def _load_backtest_metrics(self, bt_run_id: str) -> dict[str, Any] | None:
        """Load metrics from a backtest run's artifact file."""
        import json
        import pathlib
        artifacts_base = pathlib.Path("data/backtest_artifacts").resolve()
        metrics_path = artifacts_base / f"{bt_run_id}.json"
        if not metrics_path.exists():
            return None
        with open(metrics_path) as f:
            data = json.load(f)
        return data.get("metrics", {})

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    def _stage_factors(self, run_id: str) -> dict[str, Any]:
        """Stage 1: Materialise factor values."""
        logger.info("[%s] Stage 1/5: factor materialisation", run_id)
        try:
            from cquant.factorlab.factor import FactorRegistry
            from cquant.factorlab.materialize import FactorMaterializationSpec, FactorMaterializer

            registry = FactorRegistry()
            mat = FactorMaterializer(self._catalog, registry)
            spec = FactorMaterializationSpec(
                dataset_version=self._config.feature_set_version,
                factor_names=self._config.factor_names or ["ret_5d"],
                start_date=self._config.start_date,
                end_date=self._config.end_date,
            )
            feature_set_version = mat.run(spec)
            # Query row count from the materialized table
            try:
                count_df = self._catalog.query(
                    "SELECT COUNT(*) AS n FROM gold_factor_values WHERE feature_set_version = ?",
                    [feature_set_version],
                )
                rows = int(count_df["n"][0]) if not count_df.is_empty() else 0
            except Exception:
                rows = 0
            return {"status": "success", "feature_set_version": feature_set_version, "rows": rows}
        except Exception as exc:
            logger.error("[%s] Factor stage failed: %s", run_id, exc)
            return {"status": "error", "error": str(exc)}

    def _stage_ml(self, run_id: str) -> dict[str, Any]:
        """Stage 2: Walk-forward ML training."""
        logger.info("[%s] Stage 2/5: ML training (models=%s)", run_id, self._config.model_types)
        try:
            from cquant.ml_lab.datasets import MLDataset
            from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

            # Use feature_set_version from factors stage result
            factors_result = self._last_run.get("stages", {}).get("factors", {})  # type: ignore[union-attr]
            feature_set_version = factors_result.get("feature_set_version")
            if not feature_set_version:
                return {"status": "error", "error": "No feature_set_version from factors stage"}

            # Load features from catalog using MLDataset
            dataset = MLDataset.from_catalog(
                catalog=self._catalog,
                feature_set_version=feature_set_version,
                feature_names=self._config.factor_names or ["ret_5d"],  # default feature
            )

            if dataset.data.is_empty():
                return {"status": "error", "error": "No features available"}

            # P1 fail-closed（安全审查 #3）：walk-forward 训练必须已知标签
            # 成熟期并透传给守卫——此前从不传 label_horizon_trading_days，
            # verify_split_isolation 空转。目标标签沿用 pipeline 既有缺省
            # 语义（run_ml_prediction_pipeline 的 target_col 默认 ret_5d），
            # 此处显式钉住。
            target_col = "ret_5d"
            horizon = _resolve_label_horizon(target_col)
            if horizon is None:
                return {
                    "status": "error",
                    "error": (
                        f"标签 '{target_col}' 成熟期未知——P1 fail-closed 拒绝训练"
                        "（请扩展 ml_lab.labels 标签注册表或改用带 horizon 后缀的标签）"
                    ),
                }

            model_ids: list[str] = []
            for model_type in self._config.model_types:
                mid = run_ml_prediction_pipeline(
                    catalog=self._catalog,
                    features=dataset.data,
                    target_col=target_col,
                    model_id_prefix=f"pipeline_{model_type}",
                    n_splits=self._config.n_splits,
                    gap_days=self._config.gap_days,
                    label_horizon_trading_days=horizon,
                )
                model_ids.append(mid)

            return {"status": "success", "model_ids": model_ids}
        except ValueError as exc:
            # 守卫 ValueError（gap/purge 不足等）附上当前配置值，便于定位；
            # 不改写守卫自身文案（verify_split_isolation 的报错自带原因）
            logger.error("[%s] ML stage failed: %s", run_id, exc)
            return {
                "status": "error",
                "error": (
                    f"{exc}（当前 PipelineConfig: n_splits={self._config.n_splits}, "
                    f"gap_days={self._config.gap_days} 日历日）"
                ),
            }
        except Exception as exc:
            logger.error("[%s] ML stage failed: %s", run_id, exc)
            return {"status": "error", "error": str(exc)}

    def _stage_backtest(self, run_id: str) -> dict[str, Any]:
        """Stage 3: Vectorised backtest on OOS predictions."""
        logger.info("[%s] Stage 3/5: backtest", run_id)
        try:
            from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
            from cquant.backtest_vector.strategies.ml_strategy import MLModelStrategy

            # Get model_ids from ML stage
            model_ids = self._last_run.get("stages", {}).get("ml", {}).get("model_ids", [])  # type: ignore[union-attr]
            if not model_ids:
                return {"status": "error", "error": "No model_ids from ML stage"}

            # Use the first model_id for the strategy
            model_id = model_ids[0]

            strategy = MLModelStrategy(
                strategy_id=f"pipeline_{model_id}",
                model_version=model_id,
                top_n=self._config.top_n,
            )

            engine = VectorBacktestEngine()

            # Load prices from catalog for the backtest period
            prices = self._load_prices(model_ids)
            if prices.is_empty():
                return {"status": "skipped", "reason": "No price data available for backtest"}

            spec = BacktestSpec(
                strategy=strategy,
                prices=prices,
                start_date=self._config.start_date,
                end_date=self._config.end_date,
                initial_cash=self._config.initial_cash,  # type: ignore[arg-type]
            )
            result = engine.run(spec)
            return {"status": "success", "run_id": result.run_id}
        except Exception as exc:
            logger.error("[%s] Backtest stage failed: %s", run_id, exc)
            return {"status": "error", "error": str(exc)}

    def _stage_analysis(self, run_id: str) -> dict[str, Any]:
        """Stage 4: Compute performance metrics."""
        logger.info("[%s] Stage 4/5: analysis", run_id)
        try:
            bt_run_id = self._last_run.get("stages", {}).get("backtest", {}).get("run_id", "")  # type: ignore[union-attr]
            if not bt_run_id:
                return {"status": "skipped", "reason": "No backtest run_id available"}

            # Load metrics from the backtest artifacts
            metrics = self._load_backtest_metrics(bt_run_id)
            if metrics is None:
                return {"status": "skipped", "reason": f"Backtest result not found for {bt_run_id}"}

            return {
                "status": "success",
                "sharpe": metrics.get("sharpe_ratio", 0),
                "annual_return": metrics.get("annualized_return", 0),
                "max_drawdown": metrics.get("max_drawdown", 0),
            }
        except Exception as exc:
            logger.error("[%s] Analysis stage failed: %s", run_id, exc)
            return {"status": "error", "error": str(exc)}

    def _stage_promotion(self, run_id: str) -> dict[str, Any]:
        """Stage 5: Promote model to production if threshold met."""
        logger.info("[%s] Stage 5/5: promotion", run_id)
        try:
            analysis = self._last_run.get("stages", {}).get("analysis", {})  # type: ignore[union-attr]
            sharpe = analysis.get("sharpe", 0)
            threshold = self._config.promotion_threshold

            if not self._config.auto_promote:
                return {"status": "skipped", "reason": "auto_promote disabled"}

            if sharpe < threshold:
                return {
                    "status": "skipped",
                    "reason": f"Sharpe {sharpe:.3f} below threshold {threshold}",
                }

            from cquant.ml_lab.model_registry import ModelRegistry

            registry = ModelRegistry(self._catalog)
            ml_stage = self._last_run.get("stages", {}).get("ml", {})  # type: ignore[union-attr]
            model_ids = ml_stage.get("model_ids", [])

            promoted = []
            for mid in model_ids:
                registry.promote(mid, stage="production")  # type: ignore[call-arg]
                promoted.append(mid)

            return {"status": "success", "promoted_models": promoted}
        except Exception as exc:
            logger.error("[%s] Promotion stage failed: %s", run_id, exc)
            return {"status": "error", "error": str(exc)}
