"""测试 FactorEvaluator.qlib_risk_analysis() 方法。"""
from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from cquant.factorlab.evaluation import FactorEvaluator
from cquant.qlib_bridge._compat import QLIB_AVAILABLE

# CI-T1/A 组：qlib_risk_analysis 在 qlib 缺席时按设计返回 None（降级），
# 实质断言仅在 qlib 可导入时有意义；CI 不装 qlib 是显式决策。
_QLIB_SKIP = pytest.mark.skipif(
    not QLIB_AVAILABLE,
    reason="qlib not installed (qlib_risk_analysis degrades to None by design)",
)


class TestQlibRiskAnalysis:
    @_QLIB_SKIP
    def test_returns_dict_with_required_keys(self) -> None:
        rng = np.random.default_rng(42)
        returns = pl.Series("r", rng.normal(0.001, 0.01, 252))
        ev = FactorEvaluator(factor_col="f", return_col="r")
        result = ev.qlib_risk_analysis(returns)
        assert isinstance(result, dict)
        assert "annualized_return" in result
        assert "information_ratio" in result
        assert "max_drawdown" in result

    @_QLIB_SKIP
    def test_positive_drift_has_positive_ir(self) -> None:
        returns = pl.Series("r", [0.002] * 252)
        ev = FactorEvaluator(factor_col="f", return_col="r")
        result = ev.qlib_risk_analysis(returns)
        assert result is not None
        assert result["information_ratio"] > 0

    def test_empty_returns_returns_none(self) -> None:
        ev = FactorEvaluator(factor_col="f", return_col="r")
        result = ev.qlib_risk_analysis(pl.Series("r", []))
        assert result is None

    def test_max_drawdown_is_non_positive(self) -> None:
        rng = np.random.default_rng(42)
        returns = pl.Series("r", rng.normal(0.0, 0.01, 252))
        ev = FactorEvaluator(factor_col="f", return_col="r")
        result = ev.qlib_risk_analysis(returns)
        if result is not None:
            assert result["max_drawdown"] <= 0
