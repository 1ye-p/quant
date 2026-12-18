"""cquant.backtest_vector.strategy — Strategy ABC and context."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import polars as pl

from cquant.core.types import SignalFrame

logger = logging.getLogger(__name__)


@dataclass
class StrategyContext:
    """Runtime context provided to a strategy during signal generation."""

    as_of_date: date
    universe_id: str
    feature_set_version: str = ""
    features: pl.DataFrame | None = None    # Gold factor values for the universe
    prices: pl.DataFrame | None = None      # Silver OHLCV
    tradability: pl.DataFrame | None = None  # [trade_date, asset_id, is_suspended, is_limit_up, is_limit_down]
    # R3-P2: per-day partitions of ``features`` (post benchmark-strip), keyed
    # by trade_date — built once per run by the engine when the strategy opts
    # in (``Strategy.uses_features_by_date``). ``None`` for standalone callers
    # / non-opting strategies (the legacy per-day filter path). Contract: for
    # every date *d* present in ``features``, ``features_by_date.get(d)`` is
    # ``.equals()``-identical to ``features.filter(trade_date == d)`` and
    # dates without rows read back ``None`` (gated bit-for-bit by
    # test_mf_features_precompute_equivalence).
    features_by_date: dict[date, pl.DataFrame] | None = None
    extra: dict = field(default_factory=dict)


class Strategy(ABC):
    """Abstract base for all cQuant strategies.

    A strategy is a pure function: given context, return signals.
    Strategies do NOT manage positions, risk, or execution.

    Subclasses may override ``fit()`` to support walk-forward re-fitting.
    The default implementation is a no-op, so strategies that do not require
    training (e.g. StaticTopN, MultiFactor with fixed weights) work without
    modification.

    Class/instance attribute ``required_history_days`` (trading days, default
    0) declares how much pre-window history the strategy needs to see before
    it can signal. Walk-forward fold backtests use it to prepend warmup data
    to the fold window (the fold's ~50-day window alone can never satisfy a
    180-day lookback).
    """

    required_history_days: int = 0

    # R3-P2: declare that ``generate_signals`` slices ``ctx.features`` by
    # trade_date and may consume the engine's precomputed per-day partitions
    # (``ctx.features_by_date``) instead of a per-day full-frame filter. The
    # engine builds the partition only when the spec's strategy opts in, so
    # non-consuming strategies never pay the one-time ``partition_by`` cost.
    # Opting-in strategies MUST keep a filter fallback for standalone
    # callers that build a StrategyContext without the precompute.
    uses_features_by_date: bool = False

    # R3-P3: declare that ``generate_signals`` can consume a run-level
    # price indicator precompute (built once over the engine's window +
    # warmup price frame, handed in via ``ctx.extra``) instead of
    # recomputing rolling/dynamic-window indicators per rebalance day.
    # The engine calls :meth:`build_price_precompute` once per run only
    # when the strategy opts in; opting-in strategies MUST keep the
    # per-day recompute as the fallback for standalone callers (and MUST
    # gate the artifact on a config fingerprint so a mismatched precompute
    # fails loud instead of silently reading wrong values).
    uses_price_precompute: bool = False

    def build_price_precompute(self, prices: pl.DataFrame) -> dict | None:
        """Build the run-level precompute artifacts ONCE per engine run.

        *prices* is the run-level frame (backtest window + warmup) that
        every per-day ``ctx.prices`` is a row subset of. Returns a dict of
        artifacts merged into ``ctx.extra`` for the strategy's own
        ``generate_signals`` consumption, or None to keep the per-day
        recompute path. Default: None (strategy does not opt in).

        The base implementation never runs — ``uses_price_precompute`` is
        the gate; subclasses that set the flag must override this.
        """
        return None

    @property
    @abstractmethod
    def strategy_id(self) -> str:
        """Unique stable identifier for this strategy."""

    @abstractmethod
    def generate_signals(self, ctx: StrategyContext) -> SignalFrame:
        """Generate trading signals for the given context.

        Returns a Polars DataFrame with columns:
            [asset_id (str), signal_date (date), direction (str),
             strength (f64), confidence (f64)]
        """

    def fit(self, train_data: dict[str, Any]) -> None:
        """Re-fit the strategy on training data.

        Called by WalkForwardRefit before each out-of-sample evaluation
        fold.  The default implementation is a no-op.

        Parameters
        ----------
        train_data:
            Dictionary with training-period data.  Common keys:

            - ``"prices"`` (pl.DataFrame): OHLCV for the training window.
            - ``"features"`` (pl.DataFrame): Factor values for the window.
            - ``"train_start"`` / ``"train_end"`` (date): Window boundaries.

            Strategy-specific keys may also be present (e.g. ``"model_id"``
            for MLModelStrategy).
        """
        logger.debug(
            "Strategy.fit() called on '%s' — no-op (override to support re-fit)",
            self.strategy_id,
        )
