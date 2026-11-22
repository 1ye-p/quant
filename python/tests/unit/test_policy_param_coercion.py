"""S1-T6: risk-policy factory numeric param coercion.

Production bug: strategy configs edited by hand in the UI can carry numeric
params as JSON strings (``"max_position_pct": "0.22"``). The factory used to
pass them through untouched and the engine died with
``TypeError: '<' not supported between instances of 'str' and 'float'``.
"""

from __future__ import annotations

import pytest

from cquant.riskguard.policies.factory import build_risk_policy


class TestStringCoercion:
    """Numeric strings must be coerced to floats before construction."""

    def test_position_limit_string_pct(self):
        policy = build_risk_policy("position_limit", {"max_position_pct": "0.22"})
        assert policy._max_pct == pytest.approx(0.22)

    def test_position_limit_numeric_unchanged(self):
        policy = build_risk_policy("position_limit", {"max_position_pct": 0.15})
        assert policy._max_pct == pytest.approx(0.15)

    def test_position_limit_default(self):
        policy = build_risk_policy("position_limit", {})
        assert policy._max_pct == pytest.approx(0.10)

    def test_leverage_limit_string(self):
        policy = build_risk_policy("leverage_limit", {"max_gross_leverage": "1.5"})
        assert policy._max_leverage == pytest.approx(1.5)

    def test_drawdown_breaker_string(self):
        policy = build_risk_policy("drawdown_breaker", {"max_drawdown": "-0.15"})
        assert policy._max_dd == pytest.approx(-0.15)

    def test_fixed_stop_loss_strings(self):
        policy = build_risk_policy(
            "fixed_stop_loss", {"stop_pct": "0.05", "exit_fraction": "0.5"}
        )
        assert policy._stop_pct == pytest.approx(-0.05)
        assert policy._exit_fraction == pytest.approx(0.5)

    def test_trailing_stop_loss_string(self):
        policy = build_risk_policy(
            "trailing_stop_loss", {"trail_pct": "0.08", "exit_fraction": "1.0"}
        )
        assert policy._trail_pct == pytest.approx(-0.08)

    def test_atr_stop_loss_string(self):
        policy = build_risk_policy(
            "atr_stop_loss", {"n_atr": "2.5", "exit_fraction": "0.75"}
        )
        assert policy._n_atr == pytest.approx(2.5)

    def test_sector_limit_string(self):
        policy = build_risk_policy("sector_limit", {"max_sector_pct": "0.4"})
        assert policy._max_pct == pytest.approx(0.4)

    def test_max_holding_days_string(self):
        policy = build_risk_policy("max_holding_days", {"max_days": "45"})
        assert policy._max_days == 45

    def test_global_stop_optional_strings(self):
        policy = build_risk_policy(
            "global_stop", {"stop_loss_pct": "-0.08", "take_profit_pct": "0.2"}
        )
        assert policy._stop_loss_pct == pytest.approx(-0.08)
        assert policy._take_profit_pct == pytest.approx(0.2)

    def test_global_stop_none_passthrough(self):
        policy = build_risk_policy("global_stop", {})
        assert policy._stop_loss_pct is None
        assert policy._take_profit_pct is None


class TestInvalidValues:
    """Unconvertible values must raise ValueError naming the parameter."""

    def test_abc_position_limit(self):
        with pytest.raises(ValueError, match="max_position_pct"):
            build_risk_policy("position_limit", {"max_position_pct": "abc"})

    def test_abc_leverage(self):
        with pytest.raises(ValueError, match="max_gross_leverage"):
            build_risk_policy("leverage_limit", {"max_gross_leverage": "abc"})

    def test_none_falls_back_to_default(self):
        # explicit None → default (UI omits untouched fields this way)
        policy = build_risk_policy("position_limit", {"max_position_pct": None})
        assert policy._max_pct == pytest.approx(0.10)

    def test_bool_rejected(self):
        with pytest.raises(ValueError, match="max_position_pct"):
            build_risk_policy("position_limit", {"max_position_pct": True})

    def test_non_integer_days_rejected(self):
        with pytest.raises(ValueError, match="max_days"):
            build_risk_policy("max_holding_days", {"max_days": "3.5"})

    def test_unknown_name_still_raises(self):
        with pytest.raises(ValueError, match="Unknown risk policy"):
            build_risk_policy("no_such_policy", {})
