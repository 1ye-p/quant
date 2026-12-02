"""total_trades 使用真实成交笔数而非交易日数。

R0-G2 契约更新：原「无信号策略 → total_trades == 0」断言固化的是 S1-T5
之前的静默空结果行为；零信号运行现在必须显式失败
（StrategyProducedNoSignalsError，G5 异常显式化）。因此：
- 零信号用例改为断言 raise（失败可见，带原因）；
- 「total_trades == 真实成交笔数」契约改由有信号的运行承载。
"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.engine import (
    BacktestSpec,
    StrategyProducedNoSignalsError,
    VectorBacktestEngine,
)
from cquant.backtest_vector.strategy import Strategy, StrategyContext


class _EmptyStrategy(Strategy):
    @property
    def strategy_id(self) -> str:
        return "empty"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame(
            schema={
                "asset_id": pl.Utf8, "signal_date": pl.Date,
                "direction": pl.Utf8, "strength": pl.Float64, "confidence": pl.Float64,
            }
        )


class _BuyAndHoldStrategy(Strategy):
    """Always targets the single asset — deterministic fill path."""

    def __init__(self, asset_id: str) -> None:
        self._asset_id = asset_id

    @property
    def strategy_id(self) -> str:
        return "buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        return pl.DataFrame({
            "asset_id": [self._asset_id],
            "signal_date": [ctx.as_of_date],
            "direction": ["long"],
            "strength": [1.0],
            "confidence": [1.0],
        })


def _make_prices(n: int = 15) -> pl.DataFrame:
    rng = np.random.default_rng(42)
    dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(n)]
    rows = []
    p = 50.0
    for d in dates:
        p *= 1 + rng.normal(0.001, 0.01)
        rows.append({
            "asset_id": "SSE:600036", "trade_date": d,
            "open": p, "high": p*1.01, "low": p*0.99,
            "close": p, "volume": 1e6, "amount": p*1e6,
            "adj_factor": 1.0, "adj_close": p, "is_suspended": False,
        })
    return pl.DataFrame(rows)


class TestTotalTradesFix:
    def test_empty_strategy_fails_loudly(self) -> None:
        """S1-T5：零信号运行显式失败，而非静默返回 0 指标空结果。"""
        engine = VectorBacktestEngine()
        spec = BacktestSpec(
            strategy=_EmptyStrategy(),
            prices=_make_prices(15),
            start_date=date(2025, 1, 3),
            end_date=date(2025, 1, 15),
        )
        with pytest.raises(StrategyProducedNoSignalsError):
            engine.run(spec)

    def test_total_trades_equals_real_fill_count(self) -> None:
        """有信号运行：total_trades == 真实成交笔数（非交易日数）。"""
        engine = VectorBacktestEngine()
        spec = BacktestSpec(
            strategy=_BuyAndHoldStrategy("SSE:600036"),
            prices=_make_prices(15),
            start_date=date(2025, 1, 3),
            end_date=date(2025, 1, 15),
        )
        result = engine.run(spec)
        n_fills = len(result.fills) if not result.fills.is_empty() else 0
        assert result.metrics.total_trades == n_fills
        assert n_fills > 0  # 非空跑：真实发生过成交
