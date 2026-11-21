"""S0-T3: risk_policies 接线与归一化测试（死配置修复）。

覆盖（任务卡任务项 5）：
- 名字/参数归一化：三组 UI quick-fill 形状（stop_loss / drawdown_breaker /
  global_stop）各一例
- global_stop 构造（含 tiers 透传与符号校验）
- 未知名 → ValueError（API 层 422，含端点级断言）
- risk_limits 合成 position_limit / leverage_limit
- body 覆盖语义（body 显式 > 策略 config）
- DSL 豁免（config 不装配 + body 显式拒绝）
"""

from __future__ import annotations

import json

import polars as pl
import pytest
from fastapi.testclient import TestClient

from cquant.api_server.routes.backtests import _assemble_risk_policies
from cquant.riskguard.policies import (
    DrawdownBreakerPolicy,
    FixedStopLossPolicy,
    GlobalStopPolicy,
    LeverageLimitPolicy,
    PositionLimitPolicy,
    TrailingStopLossPolicy,
    build_risk_policy,
)


# ── 归一化映射 ────────────────────────────────────────────────────────────────

class TestNormalization:
    def test_ui_stop_loss_alias_and_param_shape(self) -> None:
        """UI quick-fill：risk_policies=["stop_loss"] + stop_loss_pct 正数百分比。"""
        parsed = {
            "risk_policies": ["stop_loss"],
            "risk_policy_params": {
                "stop_loss": {"stop_loss_pct": 0.05, "exit_fraction": 0.5},
            },
        }
        policies, source = _assemble_risk_policies(None, parsed, "StaticTopN")
        assert source == "config"
        assert len(policies) == 1
        pol = policies[0]
        assert isinstance(pol, FixedStopLossPolicy)
        # stop_loss_pct=0.05（正数）→ stop_pct=-0.05（工厂内取负）
        assert pol._stop_pct == pytest.approx(-0.05)
        assert pol._exit_fraction == pytest.approx(0.5)

    def test_ui_drawdown_breaker_param_shape(self) -> None:
        """UI quick-fill：max_drawdown_pct 正数百分比 → max_drawdown 负数。"""
        parsed = {
            "risk_policies": ["drawdown_breaker"],
            "risk_policy_params": {"drawdown_breaker": {"max_drawdown_pct": 0.15}},
        }
        policies, _ = _assemble_risk_policies(None, parsed, "MultiFactor")
        pol = policies[0]
        assert isinstance(pol, DrawdownBreakerPolicy)
        assert pol._levels[0][0] == pytest.approx(-0.15)

    def test_ui_global_stop_passthrough(self) -> None:
        """global_stop 参数原样透传（UI 已存构造器原生符号）。"""
        parsed = {
            "risk_policies": ["global_stop"],
            "risk_policy_params": {
                "global_stop": {
                    "stop_loss_pct": -0.08,
                    "take_profit_pct": 0.20,
                    "tier_rearm_buffer": 0.01,
                },
            },
        }
        policies, _ = _assemble_risk_policies(None, parsed, "StaticTopN")
        assert isinstance(policies[0], GlobalStopPolicy)

    def test_global_stop_tiers_passthrough(self) -> None:
        pol = build_risk_policy("global_stop", {
            "stop_loss_tiers": [{"threshold": -0.05, "fraction": 0.5}],
        })
        assert isinstance(pol, GlobalStopPolicy)
        assert pol._stop_loss_tiers == [{"threshold": -0.05, "fraction": 0.5}]

    def test_global_stop_positive_stop_loss_pct_rejected(self) -> None:
        """构造器符号校验不被归一化掩盖：正数 stop_loss_pct → ValueError。"""
        with pytest.raises(ValueError, match="stop_loss_pct"):
            build_risk_policy("global_stop", {"stop_loss_pct": 0.05})


# ── 工厂 ─────────────────────────────────────────────────────────────────────

class TestFactory:
    def test_unknown_name_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Unknown risk policy"):
            build_risk_policy("no_such_policy", {})

    def test_registry_single_source(self) -> None:
        """risk.py 不再内嵌构造 registry（薄封装引用共享工厂）。"""
        from cquant.api_server.routes import risk as risk_routes

        src = inspect_source(risk_routes)
        assert "FixedStopLossPolicy(" not in src, "risk.py 不得保留构造 registry"
        assert "build_risk_policy" in src

    def test_shared_factory_in_riskguard(self) -> None:
        """工厂定义仅 factory.py 一处（验收标准）。"""
        from cquant.api_server.routes import backtests as bt_routes
        from cquant.api_server.routes import risk as risk_routes

        for mod in (risk_routes, bt_routes):
            src = inspect_source(mod)
            # 路由层只允许 import 工厂，不允许出现 lambda 构造表
            assert '"fixed_stop_loss": lambda' not in src


def inspect_source(module) -> str:
    import inspect

    return inspect.getsource(module)


# ── 装配语义 ─────────────────────────────────────────────────────────────────

class TestAssemblySemantics:
    def test_risk_limits_synthesis(self) -> None:
        """config.risk_limits → 合成 position_limit / leverage_limit（未含时；
        leverage 仅在 < 1.0 构成实际约束时合成）。"""
        parsed = {
            "risk_policies": ["stop_loss"],
            "risk_policy_params": {"stop_loss": {"stop_loss_pct": 0.05}},
            "risk_limits": {"max_position_pct": 0.05, "max_gross_leverage": 0.8},
        }
        policies, _ = _assemble_risk_policies(None, parsed, "StaticTopN")
        types = {type(p) for p in policies}
        assert types == {FixedStopLossPolicy, PositionLimitPolicy, LeverageLimitPolicy}
        pos = next(p for p in policies if isinstance(p, PositionLimitPolicy))
        assert pos._max_pct == pytest.approx(0.05)
        lev = next(p for p in policies if isinstance(p, LeverageLimitPolicy))
        assert lev._max_leverage == pytest.approx(0.8)

    def test_risk_limits_leverage_noop_default_not_synthesized(self) -> None:
        """UI 默认 max_gross_leverage=1.0（不加杠杆，多头结构性成立）不合成
        ——避免 pretrade 双重计数在换仓日误杀买单。"""
        parsed = {
            "risk_policies": [],
            "risk_policy_params": {},
            "risk_limits": {"max_position_pct": 0.1, "max_gross_leverage": 1.0},
        }
        policies, _ = _assemble_risk_policies(None, parsed, "StaticTopN")
        assert not any(isinstance(p, LeverageLimitPolicy) for p in policies)
        assert any(isinstance(p, PositionLimitPolicy) for p in policies)

    def test_risk_limits_no_duplicate_when_explicit(self) -> None:
        """策略列表已含 position_limit 时不重复合成。"""
        parsed = {
            "risk_policies": ["position_limit"],
            "risk_policy_params": {"position_limit": {"max_position_pct": 0.3}},
            "risk_limits": {"max_position_pct": 0.1, "max_gross_leverage": 1.0},
        }
        policies, _ = _assemble_risk_policies(None, parsed, "StaticTopN")
        pos_limits = [p for p in policies if isinstance(p, PositionLimitPolicy)]
        assert len(pos_limits) == 1
        assert pos_limits[0]._max_pct == pytest.approx(0.3)

    def test_body_overrides_config(self) -> None:
        parsed = {
            "risk_policies": ["stop_loss"],
            "risk_policy_params": {"stop_loss": {"stop_loss_pct": 0.05}},
        }
        policies, source = _assemble_risk_policies(
            [{"name": "trailing_stop_loss", "params": {"trail_pct": 0.10}}],
            parsed,
            "StaticTopN",
        )
        assert source == "body"
        assert len(policies) == 1
        assert isinstance(policies[0], TrailingStopLossPolicy)

    def test_empty_config_no_limits_none(self) -> None:
        policies, source = _assemble_risk_policies(None, {}, "StaticTopN")
        assert policies == []
        assert source == "none"

    def test_dsl_exempt_from_config_assembly(self) -> None:
        parsed = {
            "risk_policies": ["stop_loss"],
            "risk_policy_params": {"stop_loss": {"stop_loss_pct": 0.05}},
            "risk_limits": {"max_position_pct": 0.1, "max_gross_leverage": 1.0},
        }
        policies, source = _assemble_risk_policies(None, parsed, "DSL")
        assert policies == []
        assert source == "dsl"

    def test_dsl_body_explicit_rejected(self) -> None:
        """DSL + body.risk_policies → 显式报错（防静默忽略/双重风控）。"""
        with pytest.raises(ValueError, match="DSL"):
            _assemble_risk_policies(
                [{"name": "stop_loss", "params": {}}], {}, "DSL"
            )

    def test_unknown_config_policy_name(self) -> None:
        parsed = {"risk_policies": ["not_a_policy"], "risk_policy_params": {}}
        with pytest.raises(ValueError, match="Unknown risk policy"):
            _assemble_risk_policies(None, parsed, "StaticTopN")

    def test_malformed_body_entry(self) -> None:
        with pytest.raises(ValueError, match="name"):
            _assemble_risk_policies([{"params": {}}], {}, "StaticTopN")


# ── 端点级：422 在请求时返回（不落后台 job） ─────────────────────────────────

class _StubCatalog:
    """最小 catalog 桩：只服务 create_backtest 的策略配置查询。"""

    def __init__(self, parsed_config: dict) -> None:
        self._df = pl.DataFrame({"parsed_config": [json.dumps(parsed_config)]})

    def query(self, sql: str, params: list | None = None):  # noqa: ARG002
        return self._df


class TestEndpointGuard:
    def test_create_backtest_unknown_policy_422(self, monkeypatch) -> None:
        from cquant.api_server import deps
        from cquant.api_server.app import app

        monkeypatch.delenv("CQUANT_API_KEY", raising=False)
        monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
        app.dependency_overrides[deps.get_catalog] = lambda: _StubCatalog(
            {"strategy_type": "StaticTopN", "risk_policies": ["bogus_policy"],
             "risk_policy_params": {}}
        )
        try:
            with TestClient(app) as client:
                resp = client.post("/api/v1/backtests", json={
                    "strategy_id": "s1", "dataset_version": "v1",
                    "start_date": "2025-01-02", "end_date": "2025-01-31",
                })
                assert resp.status_code == 422
                assert "bogus_policy" in resp.json()["detail"]
        finally:
            app.dependency_overrides = {}

    def test_create_backtest_dsl_body_risk_rejected_422(self, monkeypatch) -> None:
        from cquant.api_server import deps
        from cquant.api_server.app import app

        monkeypatch.delenv("CQUANT_API_KEY", raising=False)
        monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
        dsl_spec = {
            "name": "x", "universe": "all", "frequency": "daily",
            "score": [{"factor": "momentum_60d", "weight": 1.0}],
            "position": {"method": "equal_weight"}, "risk": [],
            "benchmark": "", "regime": None,
        }
        app.dependency_overrides[deps.get_catalog] = lambda: _StubCatalog(
            {"strategy_type": "DSL", "dsl_spec": dsl_spec}
        )
        try:
            with TestClient(app) as client:
                resp = client.post("/api/v1/backtests", json={
                    "strategy_id": "s1", "dataset_version": "v1",
                    "start_date": "2025-01-02", "end_date": "2025-01-31",
                    "strategy_type": "DSL",
                    "risk_policies": [{"name": "stop_loss", "params": {}}],
                })
                assert resp.status_code == 422
                assert "DSL" in resp.json()["detail"]
        finally:
            app.dependency_overrides = {}
