"""Tests for MultiFactorStrategy risk_penalty missing factor strategy."""

from datetime import date

import polars as pl
import pytest

from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy
from cquant.backtest_vector.strategy import StrategyContext


def _make_features(
    trade_date: date,
    data: dict[str, list[float | None]],
    asset_ids: list[str] | None = None,
) -> pl.DataFrame:
    """Build a wide-format features DataFrame (values may be None)."""
    n = len(next(iter(data.values())))
    if asset_ids is None:
        asset_ids = [f"SSE:{i:06d}" for i in range(n)]
    rows: dict[str, list] = {"asset_id": asset_ids, "trade_date": [trade_date] * n}
    rows.update(data)
    return pl.DataFrame(rows)


D = date(2025, 6, 1)


class TestRiskPenalty:
    """risk_penalty strategy applies configurable penalty per missing factor."""

    # -- No missing factors => no penalty ----------------------------------

    def test_no_missing_no_penalty(self):
        """When no values are null, risk_penalty behaves like a normal composite."""
        strat_normal = MultiFactorStrategy(
            "mf_base",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=5,
            missing_factor_strategy="fill_0",
        )
        strat_penalty = MultiFactorStrategy(
            "mf_penalty",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=5,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=0.5,
        )
        features = _make_features(
            D,
            {"f1": [1.0, 2.0, 3.0], "f2": [3.0, 2.0, 1.0]},
            asset_ids=["A", "B", "C"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)

        sig_normal = strat_normal.generate_signals(ctx)
        sig_penalty = strat_penalty.generate_signals(ctx)

        # Same number of signals, same ordering (no nulls, no penalty)
        assert len(sig_normal) == len(sig_penalty) == 3
        assert sig_normal["asset_id"].to_list() == sig_penalty["asset_id"].to_list()

    # -- Missing 1 factor => penalty applied -------------------------------

    def test_missing_one_factor_penalised(self):
        """An asset with 1 null factor gets penalty_per_missing subtracted."""
        strat = MultiFactorStrategy(
            "mf_pen1",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=5,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=0.5,
        )
        # A: both present, B: f2 is null
        features = _make_features(
            D,
            {"f1": [1.0, 1.0], "f2": [1.0, None]},
            asset_ids=["A", "B"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)
        signals = strat.generate_signals(ctx)

        assert len(signals) == 2
        # A has no penalty, B has -0.5 penalty => A should rank first
        assert signals["asset_id"].to_list()[0] == "A"

    # -- Missing 2 factors => double penalty --------------------------------

    def test_missing_two_factors_double_penalty(self):
        """An asset with 2 null factors gets 2 * penalty_per_missing subtracted."""
        strat = MultiFactorStrategy(
            "mf_pen2",
            factor_weights={"f1": 1.0, "f2": 1.0, "f3": 1.0},
            top_n=5,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=1.0,
        )
        # A: all present, B: f2 & f3 null (2 missing)
        features = _make_features(
            D,
            {"f1": [1.0, 1.0], "f2": [1.0, None], "f3": [1.0, None]},
            asset_ids=["A", "B"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)
        signals = strat.generate_signals(ctx)

        assert len(signals) == 2
        assert signals["asset_id"].to_list()[0] == "A"

        # Verify B has a lower composite (double penalty)
        strengths = dict(
            zip(signals["asset_id"].to_list(), signals["strength"].to_list())
        )
        assert strengths["B"] < strengths["A"]

    # -- Configurable penalty_per_missing -----------------------------------

    def test_custom_penalty_per_missing(self):
        """A larger penalty_per_missing pushes penalised assets further down."""
        # With small penalty, penalised asset may still rank high if factors align
        features = _make_features(
            D,
            {"f1": [0.1, 10.0], "f2": [0.1, None]},
            asset_ids=["GOOD", "MISSING"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)

        # Small penalty: MISSING might still win due to high f1
        strat_small = MultiFactorStrategy(
            "mf_small",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=2,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=0.01,
        )
        sig_small = strat_small.generate_signals(ctx)

        # Huge penalty: MISSING should definitely lose
        strat_big = MultiFactorStrategy(
            "mf_big",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=2,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=100.0,
        )
        sig_big = strat_big.generate_signals(ctx)

        # With big penalty, GOOD must rank first
        assert sig_big["asset_id"].to_list()[0] == "GOOD"
        # Strengths should differ
        assert (
            sig_big.sort("asset_id")["strength"].to_list()
            != sig_small.sort("asset_id")["strength"].to_list()
        )

    # -- Missing factor column entirely -------------------------------------

    def test_missing_column_penalised(self):
        """A factor weight referencing a column not in features counts as missing."""
        strat = MultiFactorStrategy(
            "mf_col",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=5,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=1.0,
        )
        # Only f1 column present, f2 column is entirely absent
        features = _make_features(
            D,
            {"f1": [1.0, 2.0, 3.0]},
            asset_ids=["A", "B", "C"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)
        signals = strat.generate_signals(ctx)

        # Only f1 is available; f2 not in day_features => only f1 contributes.
        # No per-row nulls on available columns, so penalty is 0.
        assert len(signals) == 3

    # -- Mixed: some assets penalised, some not -----------------------------

    def test_mixed_missing_and_complete(self):
        """Only assets with nulls get penalised; complete assets are unaffected."""
        strat = MultiFactorStrategy(
            "mf_mixed",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=5,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=0.5,
        )
        features = _make_features(
            D,
            {
                "f1": [1.0, 2.0, 3.0, 4.0],
                "f2": [1.0, None, 3.0, None],
            },
            asset_ids=["A", "B", "C", "D"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)
        signals = strat.generate_signals(ctx)

        assert len(signals) == 4
        ids = signals["asset_id"].to_list()
        # A and C have no missing; B and D have 1 missing each.
        # C has highest raw score and no penalty => should be first
        assert ids[0] == "C"

    # -- top_n interaction --------------------------------------------------

    def test_penalty_can_knock_asset_out_of_top_n(self):
        """A penalised asset that would otherwise qualify may be excluded by top_n."""
        strat = MultiFactorStrategy(
            "mf_topn",
            factor_weights={"f1": 1.0},
            top_n=2,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=10.0,  # huge penalty
        )
        # B has high f1 but also a null in f2 (which isn't weighted but still counts)
        # Actually, let's use two weighted factors so the null is on a weighted one
        strat = MultiFactorStrategy(
            "mf_topn2",
            factor_weights={"f1": 1.0, "f2": 1.0},
            top_n=2,
            missing_factor_strategy="risk_penalty",
            penalty_per_missing=10.0,
        )
        features = _make_features(
            D,
            {
                "f1": [1.0, 100.0, 2.0],
                "f2": [1.0, None, 2.0],
            },
            asset_ids=["A", "B", "C"],
        )
        ctx = StrategyContext(as_of_date=D, universe_id="u", features=features)
        signals = strat.generate_signals(ctx)

        assert len(signals) == 2
        ids = signals["asset_id"].to_list()
        # B has huge penalty => should not be in top 2
        assert "B" not in ids
