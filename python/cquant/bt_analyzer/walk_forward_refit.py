"""cquant.bt_analyzer.walk_forward_refit — Walk-forward analysis with strategy re-fitting.

Provides WalkForwardRefit for rigorous out-of-sample testing with periodic
strategy re-fitting, enabling robust performance estimation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from cquant.backtest_vector.engine import (
    PERSIST_FILL_TRACE_EXTRA_KEY,
    BacktestResult,
    BacktestSpec,
    VectorBacktestEngine,
    merge_fill_rejection_summaries,
)

logger = logging.getLogger(__name__)


def min_required_trading_days(
    n_folds: int,
    train_ratio: float,
    min_fold_days: int,
    gap_days: int = 0,
) -> int:
    """Minimum total trading days for a splittable walk-forward range.

    Each fold consumes ``train_days + gap_days + test_days`` trading days
    where train/test windows must each hold at least ``min_fold_days``
    trading days. The last fold may absorb leftover days, so this is the
    exact-fit minimum: with exactly this many trading days every fold gets
    full-size train/test windows.
    """
    fold_days = 1
    while True:
        train_days = int(fold_days * train_ratio)
        test_days = fold_days - train_days
        if train_days >= min_fold_days and test_days >= min_fold_days:
            return n_folds * (fold_days + gap_days)
        fold_days += 1


@dataclass
class FoldResult:
    """Result of a single walk-forward fold."""

    fold_id: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    # Training period metrics (IS)
    train_metrics: dict[str, float]
    # Test period metrics (OOS)
    test_metrics: dict[str, float]
    # Strategy parameters used for this fold
    params: dict[str, Any] = field(default_factory=dict)
    # C2H (父聚合): 折内 train+test 两个内部 run 的 fill 拒单汇总合并
    # （{"events": {cat: n}, "assets": {cat: n}}；空 dict = 无拒单）。
    # 内部 run 不写 meta_alert_history（门控），此字段是拒单可见性的
    # 唯一出口——runner 聚合各折后盖进 WF 父 run tags。
    fill_rejection_summary: dict = field(default_factory=dict)
    # Whether the fold completed successfully
    success: bool = True
    error: str | None = None


@dataclass
class WalkForwardResult:
    """Result of walk-forward re-fit analysis."""

    # Per-fold results
    folds: list[FoldResult]
    # Aggregated OOS metrics across all folds
    aggregated_metrics: dict[str, float]
    # Consistency metrics
    oos_sharpe_mean: float
    oos_sharpe_std: float
    oos_sharpe_consistency: float  # Fraction of folds with positive OOS Sharpe
    # Overall statistics
    total_folds: int
    successful_folds: int
    # DataFrame with fold-level results
    folds_df: pl.DataFrame

    def summary(self) -> dict:
        """Return summary of walk-forward analysis."""
        return {
            "total_folds": self.total_folds,
            "successful_folds": self.successful_folds,
            "oos_sharpe_mean": self.oos_sharpe_mean,
            "oos_sharpe_std": self.oos_sharpe_std,
            "oos_sharpe_consistency": self.oos_sharpe_consistency,
            "aggregated_metrics": self.aggregated_metrics,
        }

    def is_robust(self, min_consistency: float = 0.6, min_sharpe: float = 0.0) -> bool:
        """Check if the strategy shows robust out-of-sample performance.

        Args:
            min_consistency: Minimum fraction of folds with positive OOS Sharpe.
            min_sharpe: Minimum mean OOS Sharpe ratio.

        Returns:
            True if strategy passes robustness checks.
        """
        return (
            self.oos_sharpe_consistency >= min_consistency
            and self.oos_sharpe_mean >= min_sharpe
        )


class WalkForwardRefit:
    """Walk-forward analysis with periodic strategy re-fitting.

    Splits the backtest period into N folds, re-fits the strategy on each
    training fold, and evaluates on the subsequent out-of-sample period.

    This provides a more rigorous assessment of strategy robustness by
    testing whether the strategy can adapt to changing market conditions.

    Usage::

        refit = WalkForwardRefit(
            base_spec=spec,
            n_folds=5,
            train_ratio=0.7,
            refit_callback=my_refit_function,
        )

        result = refit.run()
        print(result.summary())
    """

    def __init__(
        self,
        base_spec: BacktestSpec,
        n_folds: int = 5,
        train_ratio: float = 0.7,
        gap_days: int = 0,
        refit_callback: Callable[[BacktestSpec, date, date], BacktestSpec] | None = None,
        engine: VectorBacktestEngine | None = None,
        min_fold_days: int = 20,
        window_type: str = "sliding",
        trading_dates: list[date] | pl.DataFrame | pl.Series | None = None,
    ) -> None:
        """Initialize walk-forward re-fit analyzer.

        Args:
            base_spec: Base backtest specification.
            n_folds: Number of walk-forward folds.
            train_ratio: Fraction of each fold used for training.
            gap_days: Gap between train and test periods, in trading days
                (to avoid lookahead bias).
            refit_callback: Function to re-fit strategy parameters.
                          Takes (base_spec, train_start, train_end) and returns modified spec.
                          If None, uses the base spec without re-fitting.
            engine: Backtest engine instance.
            min_fold_days: Minimum number of trading days in each of the
                train and test windows.
            window_type: ``"sliding"`` — each fold's train window slides
                forward (historical behaviour); ``"expanding"`` — every
                fold's train window starts at the range start and grows.
            trading_dates: Explicit trading calendar for fold splitting.
                When provided it takes precedence over ``base_spec.prices``
                (S0-T1 调和：``from_backtest_result`` 重建的 spec 无 prices，
                交易日历由 result 的收益序列日期供给，否则切分永远得到
                0 个交易日）。
        """
        if n_folds < 2:
            raise ValueError("n_folds must be >= 2")
        if not 0.1 <= train_ratio <= 0.9:
            raise ValueError("train_ratio must be between 0.1 and 0.9")
        if window_type not in ("sliding", "expanding"):
            raise ValueError(
                f"window_type must be 'sliding' or 'expanding', got {window_type!r}"
            )

        self._base_spec = base_spec
        self._n_folds = n_folds
        self._train_ratio = train_ratio
        self._gap_days = gap_days
        self._refit_callback = refit_callback
        self._engine = engine or VectorBacktestEngine()
        self._min_fold_days = min_fold_days
        self._window_type = window_type
        self._trading_dates_override = self._normalize_trading_dates(trading_dates)

    @staticmethod
    def _normalize_trading_dates(
        trading_dates: list[date] | pl.DataFrame | pl.Series | None,
    ) -> list[date] | None:
        """Normalize an explicit trading-calendar input to sorted unique dates.

        Accepts a plain list of dates or a DataFrame/Series with a
        ``trade_date`` column (or being a date Series). Returns None when the
        input is None so the prices-derived fallback stays active.
        """
        if trading_dates is None:
            return None
        if isinstance(trading_dates, pl.DataFrame):
            if "trade_date" not in trading_dates.columns or trading_dates.is_empty():
                return None
            values = trading_dates.get_column("trade_date").to_list()
        elif isinstance(trading_dates, pl.Series):
            values = trading_dates.to_list()
        else:
            values = list(trading_dates)
        return sorted({d.date() if isinstance(d, datetime) else d for d in values})

    def _trading_dates(self, start: date, end: date) -> list[date]:
        """Trading dates in [start, end]: explicit calendar if given, else prices."""
        if self._trading_dates_override is not None:
            return [d for d in self._trading_dates_override if start <= d <= end]
        prices = self._base_spec.prices
        if prices is None or prices.is_empty() or "trade_date" not in prices.columns:
            return []
        window = prices.filter(
            (pl.col("trade_date") >= start) & (pl.col("trade_date") <= end)
        )
        if window.is_empty():
            return []
        return (
            window.get_column("trade_date").unique().sort().to_list()
        )

    def _split_dates(
        self, start: date, end: date
    ) -> list[tuple[date, date, date, date]]:
        """Split the date range into fold boundaries (trading-day based).

        ``min_fold_days`` / ``train_days`` / ``test_days`` / ``gap_days``
        are all counted in TRADING days taken from the actual price
        calendar (``base_spec.prices``), not calendar days.

        Returns:
            List of (train_start, train_end, test_start, test_end) tuples.

        Raises:
            ValueError: when the range cannot be split under the current
                configuration. The message names the minimum number of
                trading days required (S0-T1 R1/R2: split failures must be
                explicit, never silently swallowed into an empty result).
        """
        dates = self._trading_dates(start, end)
        n = len(dates)
        required = min_required_trading_days(
            n_folds=self._n_folds,
            train_ratio=self._train_ratio,
            min_fold_days=self._min_fold_days,
            gap_days=self._gap_days,
        )
        if n < required:
            raise ValueError(
                f"区间 {start}~{end} 按当前配置（n_folds={self._n_folds}, "
                f"min_fold_days={self._min_fold_days}）不可切分：实际 {n} 个交易日，"
                f"至少需要约 {required} 个交易日"
            )

        # Gap days are reserved between train and test inside every fold,
        # so the budget for train+test windows is reduced accordingly.
        fold_days = (n - self._gap_days * self._n_folds) // self._n_folds
        train_days = int(fold_days * self._train_ratio)
        test_days = fold_days - train_days

        if train_days < self._min_fold_days or test_days < self._min_fold_days:
            raise ValueError(
                f"区间 {start}~{end} 按当前配置（n_folds={self._n_folds}, "
                f"min_fold_days={self._min_fold_days}）不可切分：实际 {n} 个交易日，"
                f"至少需要约 {required} 个交易日"
            )

        folds = []
        cur = 0  # index into ``dates``

        for i in range(self._n_folds):
            # Expanding: train always starts at the range start. Sliding:
            # train starts where the previous fold's test ended (+1).
            train_start_idx = 0 if self._window_type == "expanding" else cur
            train_end_idx = cur + train_days - 1
            test_start_idx = train_end_idx + self._gap_days + 1
            # Last fold absorbs any leftover trading days into its test window.
            test_end_idx = n - 1 if i == self._n_folds - 1 else test_start_idx + test_days - 1

            folds.append((
                dates[train_start_idx],
                dates[train_end_idx],
                dates[test_start_idx],
                dates[test_end_idx],
            ))

            # Move to the trading day after this fold's test window.
            cur = test_end_idx + 1

        return folds

    def _run_fold(
        self,
        fold_id: int,
        train_start: date,
        train_end: date,
        test_start: date,
        test_end: date,
    ) -> FoldResult:
        """Run a single walk-forward fold.

        Args:
            fold_id: Fold identifier.
            train_start: Training period start date.
            train_end: Training period end date.
            test_start: Test period start date.
            test_end: Test period end date.

        Returns:
            FoldResult with fold metrics.
        """
        try:
            # Re-fit strategy if callback provided
            if self._refit_callback:
                spec = self._refit_callback(self._base_spec, train_start, train_end)
            else:
                spec = self._base_spec

            # Warmup: fold windows are shorter than strategy lookbacks
            # (e.g. BreakoutPullback's 180-day gate) — prepend pre-window
            # history so fold backtests can actually signal.
            warmup = max(int(getattr(spec, "warmup_days", 0) or 0),
                         int(getattr(spec.strategy, "required_history_days", 0)))

            # C2H (留痕门控): 折内 train/test 是**内部 run**——永不落
            # gold_backtest_runs，结构性摘除留痕标志（即使调用方
            # base_spec 带标志也不写告警表）；拒单可见性经 FoldResult.
            # fill_rejection_summary 聚合到父 run。
            fold_extra = {
                k: v for k, v in spec.extra.items()
                if k != PERSIST_FILL_TRACE_EXTRA_KEY
            }

            # Run training period backtest (for IS metrics)
            train_spec = BacktestSpec(
                strategy=spec.strategy,
                prices=spec.prices,
                start_date=train_start,
                end_date=train_end,
                warmup_days=warmup,
                # P5: 取消信号必须跟进折内 spec——否则 WF 任务（最长的一类
                # 任务）的取消/超时在折循环里全部失效，完成后还会把
                # cancelled 状态覆写成 completed（T7 评审 I1）。
                cancel_event=getattr(spec, "cancel_event", None),
                stage_cb=getattr(spec, "stage_cb", None),
                # B1: regime 状态机透传（实例由 refit_callback 按 fold 重建，
                # 各 fold 从 initial 状态开始；无 regime 时为 None）
                regime_sm=spec.regime_sm,
                initial_cash=spec.initial_cash,
                cost_model=spec.cost_model,
                sizer=spec.sizer,
                risk_policies=spec.risk_policies,
                rebalance_frequency=spec.rebalance_frequency,
                benchmark_asset_id=spec.benchmark_asset_id,
                universe_id=spec.universe_id,
                features=spec.features,
                tags=spec.tags,
                optimizer=spec.optimizer,
                extra=fold_extra,
            )

            # Run test period backtest (OOS)
            test_spec = BacktestSpec(
                strategy=spec.strategy,
                prices=spec.prices,
                start_date=test_start,
                end_date=test_end,
                warmup_days=warmup,
                cancel_event=getattr(spec, "cancel_event", None),
                stage_cb=getattr(spec, "stage_cb", None),
                # B1: 与 train_spec 同一 fold 实例（callback 已按 fold 重建）
                regime_sm=spec.regime_sm,
                initial_cash=spec.initial_cash,
                cost_model=spec.cost_model,
                sizer=spec.sizer,
                risk_policies=spec.risk_policies,
                rebalance_frequency=spec.rebalance_frequency,
                benchmark_asset_id=spec.benchmark_asset_id,
                universe_id=spec.universe_id,
                features=spec.features,
                tags=spec.tags,
                optimizer=spec.optimizer,
                extra=fold_extra,
            )

            # Run both backtests
            train_result = self._engine.run(train_spec)
            test_result = self._engine.run(test_spec)

            # Extract metrics
            train_metrics = self._extract_metrics(train_result)
            test_metrics = self._extract_metrics(test_result)

            # C2H: 折内两 run 的拒单汇总合并（内部 run 不写告警表的
            # 替代出口；runner 聚合各折盖父 run tags）。
            fold_rejection_summary = merge_fill_rejection_summaries([
                getattr(train_result, "fill_rejection_summary", None) or {},
                getattr(test_result, "fill_rejection_summary", None) or {},
            ])

            return FoldResult(
                fold_id=fold_id,
                train_start=train_start,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
                train_metrics=train_metrics,
                test_metrics=test_metrics,
                fill_rejection_summary=fold_rejection_summary,
                success=True,
            )

        except Exception as e:
            logger.warning("Fold %d failed: %s", fold_id, e)
            return FoldResult(
                fold_id=fold_id,
                train_start=train_start,
                train_end=train_end,
                test_start=test_start,
                test_end=test_end,
                train_metrics={},
                test_metrics={},
                success=False,
                error=str(e),
            )

    def _extract_metrics(self, result: BacktestResult) -> dict[str, float]:
        """Extract key metrics from a backtest result.

        Args:
            result: Completed backtest result.

        Returns:
            Dictionary of metric name to value.
        """
        m = result.metrics
        return {
            "total_return": m.total_return,
            "annualized_return": m.annualized_return,
            "sharpe_ratio": m.sharpe_ratio,
            "sortino_ratio": m.sortino_ratio,
            "max_drawdown": m.max_drawdown,
            "calmar_ratio": m.calmar_ratio,
            "win_rate": m.win_rate,
            "profit_factor": m.profit_factor if m.profit_factor != float("inf") else 999.0,
            "total_trades": float(m.total_trades),
            "trading_days": float(m.trading_days),
        }

    def _aggregate_metrics(self, folds: list[FoldResult]) -> dict[str, float]:
        """Aggregate metrics across all successful folds.

        Args:
            folds: List of fold results.

        Returns:
            Aggregated metrics dictionary.
        """
        successful = [f for f in folds if f.success and f.test_metrics]
        if not successful:
            return {}

        # Aggregate OOS metrics
        metric_keys = [
            "total_return", "annualized_return", "sharpe_ratio",
            "sortino_ratio", "max_drawdown", "calmar_ratio",
        ]

        aggregated = {}
        for key in metric_keys:
            values = [f.test_metrics.get(key, 0.0) for f in successful]
            if values:
                aggregated[f"oos_{key}_mean"] = float(np.mean(values))
                aggregated[f"oos_{key}_std"] = float(np.std(values))
                aggregated[f"oos_{key}_median"] = float(np.median(values))

        # Compute consistency metrics
        sharpe_values = [f.test_metrics.get("sharpe_ratio", 0.0) for f in successful]
        positive_sharpe = sum(1 for s in sharpe_values if s > 0)
        aggregated["oos_sharpe_consistency"] = positive_sharpe / len(successful) if successful else 0.0

        return aggregated

    def run(self) -> WalkForwardResult:
        """Run walk-forward re-fit analysis.

        Returns:
            WalkForwardResult with per-fold and aggregated metrics.
        """
        start_date = self._base_spec.start_date
        end_date = self._base_spec.end_date

        logger.info(
            "Starting walk-forward re-fit: %d folds, %s to %s",
            self._n_folds, start_date, end_date,
        )

        # S0-T1 R1: split failures must propagate. The previous behaviour
        # swallowed the ValueError and returned a structurally-valid empty
        # result, which upstream persisted as status='completed' with zero
        # folds — a silent failure with no error surfaced to the user.
        fold_boundaries = self._split_dates(start_date, end_date)

        # Run each fold
        folds = []
        for i, (train_start, train_end, test_start, test_end) in enumerate(fold_boundaries):
            # M3（评审）：折间检查点——上一折落库期间到达的取消不必再拖一整折
            # 数据加载（全市场帧下可达分钟级）才在引擎日循环里触发。
            ev = getattr(self._base_spec, "cancel_event", None)
            if ev is not None and ev.is_set():
                from cquant.core.jobs import JobCancelledError
                raise JobCancelledError(reason="cancelled")
            logger.info(
                "Running fold %d/%d: train=%s to %s, test=%s to %s",
                i + 1, len(fold_boundaries),
                train_start, train_end, test_start, test_end,
            )
            fold_result = self._run_fold(i + 1, train_start, train_end, test_start, test_end)
            folds.append(fold_result)

        # Aggregate results
        aggregated = self._aggregate_metrics(folds)
        successful = [f for f in folds if f.success]

        # Compute summary statistics
        oos_sharpe_values = [f.test_metrics.get("sharpe_ratio", 0.0) for f in successful]
        oos_sharpe_mean = float(np.mean(oos_sharpe_values)) if oos_sharpe_values else 0.0
        oos_sharpe_std = float(np.std(oos_sharpe_values)) if oos_sharpe_values else 0.0
        oos_sharpe_consistency = aggregated.get("oos_sharpe_consistency", 0.0)

        # Build DataFrame
        rows = []
        for f in folds:
            row = {
                "fold_id": f.fold_id,
                "train_start": f.train_start,
                "train_end": f.train_end,
                "test_start": f.test_start,
                "test_end": f.test_end,
                "success": f.success,
                "error": f.error,
            }
            # Add test metrics
            for key, value in f.test_metrics.items():
                row[f"test_{key}"] = value
            # Add train metrics
            for key, value in f.train_metrics.items():
                row[f"train_{key}"] = value
            rows.append(row)

        folds_df = pl.DataFrame(rows) if rows else pl.DataFrame()

        logger.info(
            "Walk-forward complete: %d/%d folds successful, OOS Sharpe=%.3f +/- %.3f",
            len(successful), len(folds), oos_sharpe_mean, oos_sharpe_std,
        )

        return WalkForwardResult(
            folds=folds,
            aggregated_metrics=aggregated,
            oos_sharpe_mean=oos_sharpe_mean,
            oos_sharpe_std=oos_sharpe_std,
            oos_sharpe_consistency=oos_sharpe_consistency,
            total_folds=len(folds),
            successful_folds=len(successful),
            folds_df=folds_df,
        )

    @staticmethod
    def from_backtest_result(
        result: BacktestResult,
        n_folds: int = 5,
        train_ratio: float = 0.7,
        refit_callback: Callable[[BacktestSpec, date, date], BacktestSpec] | None = None,
    ) -> WalkForwardResult:
        """Create walk-forward analysis from an existing backtest result.

        This is a convenience method that extracts the spec from the result
        and runs the walk-forward analysis.

        Args:
            result: Existing backtest result.
            n_folds: Number of walk-forward folds.
            train_ratio: Fraction of each fold used for training.
            refit_callback: Optional strategy re-fit callback.

        Returns:
            WalkForwardResult.
        """
        # S0-T1 调和：重建的 spec（如 validation-suite 的 _ReconstructedSpec）
        # 不带 prices，交易日历改由 result 的收益序列日期供给，否则
        # _split_dates 会报「实际 0 个交易日」的假错误。
        returns_df = getattr(result, "portfolio_returns", None)
        trading_dates: list[date] | None = None
        if isinstance(returns_df, pl.DataFrame) and not returns_df.is_empty() and "trade_date" in returns_df.columns:
            trading_dates = returns_df.get_column("trade_date").to_list()

        refit = WalkForwardRefit(
            base_spec=result.spec,
            n_folds=n_folds,
            train_ratio=train_ratio,
            refit_callback=refit_callback,
            trading_dates=trading_dates,
        )
        return refit.run()
