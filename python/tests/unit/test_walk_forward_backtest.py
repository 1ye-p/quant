"""Walk-forward backtest runner tests.

S0-T1 R4: the old tests exercised ``BacktestRunner._generate_splits_static``,
a private static method that production never called (dead code). They are
replaced by tests against ``WalkForwardRefit._split_dates`` — the splitter
the production path actually uses — plus the run() routing tests.

End-to-end production-assembly coverage lives in
``python/tests/unit/test_wf_production_path.py`` (G3 smoke).
"""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import polars as pl
import pytest

from cquant.backtest_vector.run import BacktestRunSpec, StaticTopNStrategy
from cquant.bt_analyzer.walk_forward_refit import (
    WalkForwardRefit,
    min_required_trading_days,
)


def _make_spec(walk_forward=True) -> BacktestRunSpec:
    """Create a minimal BacktestRunSpec for testing."""
    from cquant.api_server.schemas.common import WalkForwardConfig

    wf = WalkForwardConfig(n_splits=2, gap_days=5, window_type="expanding") if walk_forward else None
    return BacktestRunSpec(
        dataset_version="test_v1",
        strategy_id="test_strat",
        start_date=date(2020, 1, 1),
        end_date=date(2023, 12, 31),
        strategy_type="MLModelStrategy",
        model_version="test_model",
        walk_forward=wf,
    )


def _make_refit(
    n_days: int = 300,
    n_folds: int = 3,
    train_ratio: float = 0.7,
    gap_days: int = 0,
    min_fold_days: int = 5,
    window_type: str = "sliding",
) -> tuple[WalkForwardRefit, list[date]]:
    """Build a WalkForwardRefit over a synthetic price calendar.

    The fixture uses contiguous calendar days, so calendar-day differences
    map 1:1 onto trading-day index differences.
    """
    from cquant.backtest_vector.engine import BacktestSpec

    dates = [date(2025, 1, 1) + timedelta(days=i) for i in range(n_days)]
    prices = pl.DataFrame({
        "asset_id": ["SSE:600036"] * n_days,
        "trade_date": dates,
        "close": [10.0] * n_days,
    })
    spec = BacktestSpec(
        strategy=StaticTopNStrategy("wf_split_test", top_n=5, sort_factor="ret_20d"),
        prices=prices,
        start_date=dates[0],
        end_date=dates[-1],
    )
    refit = WalkForwardRefit(
        base_spec=spec,
        n_folds=n_folds,
        train_ratio=train_ratio,
        gap_days=gap_days,
        min_fold_days=min_fold_days,
        window_type=window_type,
    )
    return refit, dates


# ── BacktestRunSpec plumbing ──────────────────────────────────────────────────

def test_backtest_run_spec_has_walk_forward():
    spec = _make_spec()
    assert spec.walk_forward is not None
    assert spec.walk_forward.n_splits == 2
    assert spec.walk_forward.gap_days == 5


def test_backtest_run_spec_without_walk_forward():
    spec = _make_spec(walk_forward=False)
    assert spec.walk_forward is None


def test_run_method_branches_to_walk_forward():
    """Test that run() delegates to _run_walk_forward when walk_forward is set."""
    from cquant.backtest_vector.run import BacktestRunner

    catalog = MagicMock()
    runner = BacktestRunner(catalog)

    spec = _make_spec(walk_forward=True)

    with patch.object(runner, '_run_walk_forward', return_value='wf-run-id') as mock_wf:
        result = runner.run(spec)
        mock_wf.assert_called_once_with(spec)
        assert result == 'wf-run-id'


def test_run_method_branches_to_single():
    """Test that run() delegates to _run_single when walk_forward is None."""
    from cquant.backtest_vector.run import BacktestRunner

    catalog = MagicMock()
    runner = BacktestRunner(catalog)

    spec = _make_spec(walk_forward=False)

    with patch.object(runner, '_run_single', return_value='single-run-id') as mock_single:
        result = runner.run(spec)
        mock_single.assert_called_once_with(spec)
        assert result == 'single-run-id'


# ── WalkForwardRefit._split_dates (production splitter) ────────────────────────

def test_split_dates_sliding():
    """Sliding windows: each fold's train start moves forward, no overlap."""
    refit, dates = _make_refit(n_folds=3, window_type="sliding")
    splits = refit._split_dates(dates[0], dates[-1])

    assert len(splits) == 3
    first_train_start = splits[0][0]
    for train_start, train_end, test_start, test_end in splits:
        assert train_start <= train_end < test_start <= test_end
    # Fold 2+ train windows slide forward past fold 1's train start.
    assert splits[1][0] > first_train_start
    # Consecutive folds do not overlap: next train starts after prev test end.
    for i in range(len(splits) - 1):
        assert splits[i + 1][0] > splits[i][3]


def test_split_dates_expanding():
    """Expanding windows: every fold's train start is pinned to the range start."""
    refit, dates = _make_refit(n_folds=3, window_type="expanding")
    splits = refit._split_dates(dates[0], dates[-1])

    assert len(splits) == 3
    for train_start, train_end, test_start, test_end in splits:
        assert train_start == dates[0]
        assert train_start <= train_end < test_start <= test_end
    # Train windows grow: fold 2's train end is later than fold 1's.
    assert splits[1][1] > splits[0][1]


def test_split_dates_gap():
    """gap_days reserves trading days between train end and test start."""
    gap = 7
    refit, dates = _make_refit(n_folds=3, gap_days=gap, min_fold_days=5)
    splits = refit._split_dates(dates[0], dates[-1])

    assert len(splits) == 3
    for train_start, train_end, test_start, test_end in splits:
        # Contiguous fixture: calendar-day diff == trading-day index diff.
        assert (test_start - train_end).days >= gap + 1


def test_split_dates_short_range_raises_with_required_trading_days():
    """Too few trading days: explicit error naming the required count."""
    n_folds, min_fold_days, gap_days = 5, 20, 3
    refit, dates = _make_refit(
        n_days=100, n_folds=n_folds, min_fold_days=min_fold_days, gap_days=gap_days,
    )

    required = min_required_trading_days(
        n_folds=n_folds, train_ratio=0.7,
        min_fold_days=min_fold_days, gap_days=gap_days,
    )
    assert 100 < required

    with pytest.raises(ValueError, match=str(required)) as exc_info:
        refit._split_dates(dates[0], dates[99])
    assert "交易日" in str(exc_info.value)


def test_split_dates_trading_day_semantics():
    """min_fold_days counts trading days, not calendar days (R2).

    A range with far fewer trading days than calendar days (weekends skipped)
    must be judged on the trading-day count: 40 business days with
    min_fold_days=10 and 2 folds is exactly the minimum (2 * 20) and must
    split, even though the calendar span is ~54 days.
    """
    # 8 weeks * 5 business days = 40 trading days spanning ~54 calendar days
    business_days = []
    d = date(2025, 1, 6)  # Monday
    while len(business_days) < 40:
        if d.weekday() < 5:
            business_days.append(d)
        d += timedelta(days=1)

    from cquant.backtest_vector.engine import BacktestSpec

    prices = pl.DataFrame({
        "asset_id": ["SSE:600036"] * len(business_days),
        "trade_date": business_days,
        "close": [10.0] * len(business_days),
    })
    spec = BacktestSpec(
        strategy=StaticTopNStrategy("wf_bday_test", top_n=5, sort_factor="ret_20d"),
        prices=prices,
        start_date=business_days[0],
        end_date=business_days[-1],
    )
    refit = WalkForwardRefit(
        base_spec=spec, n_folds=2, train_ratio=0.5, gap_days=0, min_fold_days=10,
    )

    splits = refit._split_dates(business_days[0], business_days[-1])
    assert len(splits) == 2
    for train_start, train_end, test_start, test_end in splits:
        # train/test windows hold >= 10 trading days each
        assert sum(
            1 for dd in business_days if train_start <= dd <= train_end
        ) >= 10
        assert sum(
            1 for dd in business_days if test_start <= dd <= test_end
        ) >= 10


def test_window_type_validation():
    """Unknown window_type is rejected at construction time."""
    refit, dates = _make_refit(window_type="sliding")
    assert refit._window_type == "sliding"
    with pytest.raises(ValueError, match="window_type"):
        _make_refit(window_type="rolling")
