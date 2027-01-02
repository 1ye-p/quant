"""P1: label horizon 全链 fail-closed 接线（ML-2 安全审查 #3）。

覆盖：
- 解析器：命名约定（``*_{N}d``）+ ML-2H 注册表 seam（KNOWN_LABEL_HORIZONS
  优先）；routes/ml 与 pipeline/orchestrator 双实现契约对齐
- 日历换算：H 交易日成熟期在最坏节假日布局下的日历日需求（内置 CN
  日历钉值 + 注入日历的精确构造用例）
- 三态边界（/ml/jobs + /backtests one-click）：未知 horizon 拒 / 显式
  声明过 / 注册表（命名约定）命中；0/负数、低报、gap 不足拒
- 深层接线（G3）：label_horizon_trading_days 真实抵达
  run_ml_prediction_pipeline → verify_split_isolation——同数据下
  gap=17 过、gap=5 被 guard 拒（_run_ml_job WF 分支与 orchestrator
  _stage_ml 两条生产装配路径）
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
import cquant.api_server.routes.ml as ml_routes
from cquant.api_server.app import app
from cquant.api_server.routes.ml import (
    MLJobBody,
    _required_gap_calendar_days,
    _resolve_label_horizon,
    _validate_label_horizon_policy,
)
from cquant.api_server.schemas.common import WalkForwardConfig
from cquant.core.enums import Exchange
from cquant.market_calendar.calendars.cn import CNCalendar
from cquant.market_calendar.service import MarketCalendarService
from cquant.pipeline.config import PipelineConfig
from cquant.pipeline.orchestrator import PipelineOrchestrator
from cquant.pipeline.orchestrator import _resolve_label_horizon as _orch_resolve

# ── 解析器 ─────────────────────────────────────────────────────────────────

_RESOLVE_IMPLS = [
    pytest.param(_resolve_label_horizon, id="routes_ml"),
    pytest.param(_orch_resolve, id="orchestrator"),
]


class TestResolveLabelHorizon:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("ret_5d", 5),
            ("xsec_excess_rank_5d", 5),
            ("xsec_excess_ret_5d", 5),
            ("ret_1d", 1),
            ("fwd_ret_20d", 20),
        ],
    )
    @pytest.mark.parametrize("resolve", _RESOLVE_IMPLS)
    def test_naming_convention_hit(self, resolve, name: str, expected: int) -> None:
        assert resolve(name) == expected

    @pytest.mark.parametrize(
        "name",
        # ML-2H 注册表（KNOWN_LABEL_HORIZONS）落地后 tb_label 从「未知样例」
        # 转为注册命中（=10）——未知样例换真未注册名（测试意图不变：
        # 后缀约定不可解且不在注册表 → None）。
        ["custom_alpha_target", "", "ret_5w", "label5", "ret__d", "xsec_rank_d"],
    )
    @pytest.mark.parametrize("resolve", _RESOLVE_IMPLS)
    def test_unknown_returns_none(self, resolve, name: str) -> None:
        assert resolve(name) is None

    @pytest.mark.parametrize("resolve", _RESOLVE_IMPLS)
    def test_registry_seam_takes_precedence(self, resolve, monkeypatch) -> None:
        """ML-2H 注册表（KNOWN_LABEL_HORIZONS）落地后优先命中。

        tb_label 无 horizon 后缀（命名约定不可解）——只有注册表能给出
        成熟期；注册表同时可覆盖命名约定的读数（权威源）。
        """
        monkeypatch.setattr(
            "cquant.ml_lab.labels.KNOWN_LABEL_HORIZONS",
            {"tb_label": 10, "ret_5d": 6},
            raising=False,
        )
        assert resolve("tb_label") == 10
        assert resolve("ret_5d") == 6  # registry > naming convention

    @pytest.mark.parametrize("resolve", _RESOLVE_IMPLS)
    def test_non_dict_registry_ignored(self, resolve, monkeypatch) -> None:
        """注册表属性类型异常（未落地/被置空）时安全回退到命名约定。"""
        monkeypatch.setattr(
            "cquant.ml_lab.labels.KNOWN_LABEL_HORIZONS", None, raising=False
        )
        assert resolve("ret_5d") == 5
        assert resolve("tb_label") is None


# ── 日历换算 ───────────────────────────────────────────────────────────────


class TestRequiredGapCalendarDays:
    def test_pinned_builtin_cn_calendar_values(self) -> None:
        """内置 CN 日历（2005-2035，含真实节假日）的最坏布局钉值。

        H=5 → 17：2020-01-17 → 2020-02-03（春节 + 疫情延市极值）。
        数值变化仅当内置节假日表变化——那是需要显式评审的语义变更。
        """
        assert _required_gap_calendar_days(1) == 11
        assert _required_gap_calendar_days(5) == 17
        assert _required_gap_calendar_days(10) == 25
        assert _required_gap_calendar_days(20) == 39

    def test_injected_calendar_exact_construction(self) -> None:
        """注入日历的精确用例：一周假期使相邻交易日对跨度 = 10 天。

        holiday_override 完全替换节假日集（周末规则保留）——2026-07-13
        （周一）~ 07-17（周五）全周休市，H=1 最坏对 = 07-10（周五）→
        07-20（周一）= 10 日历日。
        """
        svc = MarketCalendarService()
        svc.register_calendar(
            Exchange.SSE,
            CNCalendar(holiday_override=frozenset(date(2026, 7, 13) + timedelta(days=d) for d in range(5))),
        )
        assert _required_gap_calendar_days(1, service=svc) == 10
        assert _required_gap_calendar_days(2, service=svc) == 11

    def test_invalid_horizon_rejected(self) -> None:
        with pytest.raises(ValueError, match=">= 1"):
            _required_gap_calendar_days(0)


# ── 三态校验策略 ───────────────────────────────────────────────────────────


class TestValidatePolicy:
    def test_state_registry_hit(self) -> None:
        """态③：注册表/命名约定命中 → 生效。"""
        assert _validate_label_horizon_policy("ret_5d", None) == 5

    def test_state_explicit_declared(self) -> None:
        """态②：未知标签 + 显式声明 → 生效（更大声明只收紧守卫）。"""
        assert _validate_label_horizon_policy("tb_label", 10) == 10
        # 显式 ≥ 已知值：接受（用户声明更保守的成熟期）
        assert _validate_label_horizon_policy("ret_5d", 8) == 8

    def test_state_unknown_rejected(self) -> None:
        """态①：未知标签且未显式 → 拒（CWE-636 收口）。

        tb_label 原 P1 未知样例——ML-2H 注册表落地后命中（=10），
        换真未注册名（意图不变）。
        """
        with pytest.raises(ValueError, match="成熟期.*未知"):
            _validate_label_horizon_policy("custom_alpha_target", None)

    @pytest.mark.parametrize("bad", [0, -1, -5])
    def test_non_positive_explicit_rejected(self, bad: int) -> None:
        with pytest.raises(ValueError, match="正整数"):
            _validate_label_horizon_policy("custom_alpha_target", bad)

    def test_low_ball_explicit_rejected(self) -> None:
        """显式声明低于已知成熟期 = 低报（放宽守卫）→ 拒。"""
        with pytest.raises(ValueError, match="低报"):
            _validate_label_horizon_policy("ret_5d", 3)

    def test_gap_insufficient_rejected_with_requirement(self) -> None:
        with pytest.raises(ValueError, match=r"gap_days=16.*≥ 17"):
            _validate_label_horizon_policy("ret_5d", None, gap_days=16)

    def test_gap_sufficient_accepted(self) -> None:
        assert _validate_label_horizon_policy("ret_5d", None, gap_days=17) == 5

    def test_no_gap_means_no_gap_check(self) -> None:
        """非 WF 路径（无 gap 概念）只做 horizon 三态，不校验 gap。"""
        assert _validate_label_horizon_policy("ret_5d", None, gap_days=None) == 5


# ── /ml/jobs 边界（路由级） ────────────────────────────────────────────────


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch):
    """TestClient：mock catalog + 桩后台 runner（accepted 提交不真训练）。"""
    monkeypatch.setattr(ml_routes, "run_job_async", lambda *a, **k: None, raising=True)
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
    app.dependency_overrides[deps.get_catalog] = lambda: MagicMock()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides = {}


def _ml_body(**overrides: Any) -> dict:
    body: dict[str, Any] = {"trainer": "lgbm", "feature_set_version": "fsv"}
    body.update(overrides)
    return body


class TestMlJobsBoundary:
    def test_unknown_label_rejected_422(self, client: TestClient) -> None:
        # tb_label 原未知样例——ML-2H 注册表落地后命中（=10），换真未注册名。
        resp = client.post(
            "/api/v1/ml/jobs", json=_ml_body(target_name="custom_alpha_target")
        )
        assert resp.status_code == 422, resp.text
        assert "成熟期" in resp.json()["detail"]

    def test_rejected_job_not_persisted(self, client: TestClient) -> None:
        catalog = app.dependency_overrides[deps.get_catalog]()
        client.post(
            "/api/v1/ml/jobs", json=_ml_body(target_name="custom_alpha_target")
        )
        assert catalog.execute.call_count == 0

    def test_explicit_horizon_accepted(self, client: TestClient) -> None:
        resp = client.post(
            "/api/v1/ml/jobs",
            json=_ml_body(target_name="tb_label", label_horizon_trading_days=10),
        )
        assert resp.status_code == 202, resp.text
        assert resp.json()["status"] == "submitted"

    @pytest.mark.parametrize("bad", [0, -3])
    def test_non_positive_explicit_rejected(self, client: TestClient, bad: int) -> None:
        resp = client.post(
            "/api/v1/ml/jobs",
            json=_ml_body(target_name="tb_label", label_horizon_trading_days=bad),
        )
        assert resp.status_code == 422, resp.text

    def test_known_label_accepted(self, client: TestClient) -> None:
        """默认标签 ret_5d 经命名约定解析（态③）——存量默认流程不受扰。"""
        resp = client.post("/api/v1/ml/jobs", json=_ml_body())
        assert resp.status_code == 202, resp.text

    def test_low_ball_explicit_rejected(self, client: TestClient) -> None:
        resp = client.post(
            "/api/v1/ml/jobs",
            json=_ml_body(target_name="ret_5d", label_horizon_trading_days=3),
        )
        assert resp.status_code == 422, resp.text
        assert "低报" in resp.json()["detail"]

    def test_wf_gap_insufficient_rejected(self, client: TestClient) -> None:
        """WF 路径 gap=5（历史默认）不足以隔离 5 交易日成熟期 → 422。"""
        resp = client.post(
            "/api/v1/ml/jobs",
            json=_ml_body(
                target_name="ret_5d",
                walk_forward={"n_splits": 3, "gap_days": 5},
            ),
        )
        assert resp.status_code == 422, resp.text
        assert "17" in resp.json()["detail"]

    def test_wf_gap_sufficient_accepted(self, client: TestClient) -> None:
        resp = client.post(
            "/api/v1/ml/jobs",
            json=_ml_body(
                target_name="ret_5d",
                walk_forward={"n_splits": 3, "gap_days": 17},
            ),
        )
        assert resp.status_code == 202, resp.text

    def test_registry_hit_via_seam(self, client: TestClient, monkeypatch) -> None:
        """ML-2H 注册表 seam：KNOWN_LABEL_HORIZONS 命中即放行（态③）。"""
        monkeypatch.setattr(
            "cquant.ml_lab.labels.KNOWN_LABEL_HORIZONS",
            {"tb_label": 10},
            raising=False,
        )
        resp = client.post("/api/v1/ml/jobs", json=_ml_body(target_name="tb_label"))
        assert resp.status_code == 202, resp.text


# ── 深层接线（G3：真实装配路径） ───────────────────────────────────────────


def _weekday_dates(n: int, start: date) -> list[date]:
    out: list[date] = []
    d = start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _synthetic_frame(n_days: int = 80) -> pl.DataFrame:
    """连续工作日轴（无节假日）× 2 资产；gap=17 ⇒ pre_gap≈12 ≥ 5，
    gap=5 ⇒ pre_gap≈2 < 5——同一数据下足以区分守卫通过与拒绝。"""
    dates = _weekday_dates(n_days, date(2025, 1, 1))
    rows = {
        "asset_id": [a for a in ("SSE:600000", "SZSE:000001") for _ in dates],
        "trade_date": dates * 2,
        "ret_5d": [0.01 * (i % 7 - 3) for i in range(n_days)] * 2,
        "f1": [float(i % 5) for i in range(n_days)] * 2,
    }
    return pl.DataFrame(rows)


class _FakeTrainer:
    """run_ml_prediction_pipeline 的最小 trainer 桩（不真训练）。"""

    def fit(self, train_df, valid_df, config):
        return SimpleNamespace(
            model_path="/tmp/fake_model.json",
            metrics={"ic": 0.05},
            feature_names=[],
            trainer_name="fake",
            model_id="fake",
        )

    def predict_and_persist(self, **kwargs) -> None:
        return None


class _FakeDataset:
    def __init__(self, frame: pl.DataFrame) -> None:
        self.data = frame


@pytest.fixture()
def _ml_job_stubs(monkeypatch: pytest.MonkeyPatch):
    """_run_ml_job WF 分支的真实装配路径桩：只有 trainer/tracker/装载打桩，
    切分（WalkForwardValidator）与守卫（verify_split_isolation）走真件。"""
    frame = _synthetic_frame()
    monkeypatch.setattr(ml_routes, "_build_trainer", lambda name: _FakeTrainer())
    monkeypatch.setattr(
        "cquant.ml_lab.datasets.MLDataset.from_catalog",
        classmethod(lambda cls, **kw: _FakeDataset(frame)),
    )
    monkeypatch.setattr(
        "cquant.ml_lab.pipeline._create_trainer",
        lambda model_type, model_params=None: _FakeTrainer(),
    )
    monkeypatch.setattr(
        "cquant.ml_lab.experiments.ExperimentTracker", MagicMock()
    )
    return frame


def _run_direct_ml_job(monkeypatch, walk_forward: WalkForwardConfig) -> MagicMock:
    catalog = MagicMock()
    catalog.query.return_value = pl.DataFrame(
        {"factor_name": ["f1", "ret_5d"]}
    )
    body = MLJobBody(
        trainer="lgbm",
        feature_set_version="fsv",
        target_name="ret_5d",
        walk_forward=walk_forward,
    )
    ml_routes._run_ml_job("job-test", body, catalog)
    return catalog


class TestRunMlJobWiring:
    def test_sufficient_gap_completes(self, _ml_job_stubs, monkeypatch) -> None:
        """gap=17 → 真实 pipeline + 真实守卫通过 → job done。

        证明 label_horizon_trading_days 真实抵达守卫：若未接线（旧态），
        gap=17 同样会过；配合 insufficient 用例构成接线证据对。
        """
        catalog = _run_direct_ml_job(
            monkeypatch, WalkForwardConfig(n_splits=3, gap_days=17)
        )
        sqls = [str(c.args[0]) for c in catalog.execute.call_args_list]
        assert any("status = 'done'" in s for s in sqls), sqls

    def test_insufficient_gap_fails_with_reason(self, _ml_job_stubs, monkeypatch) -> None:
        """gap=5 + horizon=5 → verify_split_isolation 真实拒绝（G5：failed
        带原因，绝无 completed+空数据）。"""
        catalog = _run_direct_ml_job(
            monkeypatch, WalkForwardConfig(n_splits=3, gap_days=5)
        )
        error_calls = [
            c for c in catalog.execute.call_args_list if "status = 'error'" in str(c.args[0])
        ]
        assert error_calls, [str(c.args[0]) for c in catalog.execute.call_args_list]
        assert any("成熟期" in str(c) for c in error_calls)


# ── one-click ML train（POST /backtests） ──────────────────────────────────


class _BtStubCatalog:
    """create_backtest 最小 catalog 桩：按 SQL 关键字分流。"""

    def __init__(self, parsed_config: dict) -> None:
        self._strategy_df = pl.DataFrame(
            {"parsed_config": [json.dumps(parsed_config)]}
        )

    def query(self, sql: str, params: list | None = None):  # noqa: ARG002
        if "meta_strategy_configs" in sql:
            return self._strategy_df
        if "DISTINCT factor_name" in sql:
            return pl.DataFrame({"factor_name": ["f1", "ret_5d"]})
        return pl.DataFrame()

    def execute(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None


@pytest.fixture()
def _bt_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")

    captured: dict[str, Any] = {}

    def _fake_pipeline(**kwargs):
        captured.update(kwargs)
        return "ml_model_1"

    monkeypatch.setattr(
        "cquant.ml_lab.pipeline.run_ml_prediction_pipeline", _fake_pipeline
    )
    monkeypatch.setattr(
        "cquant.ml_lab.datasets.MLDataset.from_catalog",
        classmethod(lambda cls, **kw: _FakeDataset(_synthetic_frame())),
    )
    import cquant.api_server.routes.backtests as bt_routes

    monkeypatch.setattr(bt_routes, "_run_backtest", lambda catalog, spec: "run-9")
    app.dependency_overrides[deps.get_catalog] = lambda: _BtStubCatalog(
        {"strategy_type": "MLModelStrategy"}
    )
    try:
        yield captured
    finally:
        app.dependency_overrides = {}


_BT_BODY: dict[str, Any] = {
    "strategy_id": "s1",
    "dataset_version": "v1",
    "start_date": "2025-01-02",
    "end_date": "2025-06-30",
    "strategy_type": "MLModelStrategy",
    "feature_set_version": "fsv",
}


class TestBacktestsOneClickBoundary:
    def test_gap_insufficient_rejected_422(self, _bt_env) -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/v1/backtests",
                json={**_BT_BODY, "ml_config": {"train_mode": "new", "gap_days": 5}},
            )
        assert resp.status_code == 422, resp.text
        assert "17" in resp.json()["detail"]

    def test_unknown_label_rejected_422(self, _bt_env) -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/v1/backtests",
                json={
                    **_BT_BODY,
                    "label_name": "tb_label",
                    "ml_config": {"train_mode": "new", "gap_days": 17},
                },
            )
        assert resp.status_code == 422, resp.text
        assert "成熟期" in resp.json()["detail"]

    def test_sufficient_gap_wires_horizon_into_pipeline(self, _bt_env) -> None:
        """接受路径：生效 horizon 真实透传到 run_ml_prediction_pipeline。"""
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/v1/backtests",
                json={
                    **_BT_BODY,
                    "ml_config": {"train_mode": "new", "gap_days": 17},
                },
            )
        assert resp.status_code == 201, resp.text
        assert _bt_env["label_horizon_trading_days"] == 5
        assert _bt_env["target_col"] == "ret_5d"

    def test_explicit_horizon_override_wired(self, _bt_env) -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/v1/backtests",
                json={
                    **_BT_BODY,
                    "ml_config": {
                        "train_mode": "new",
                        "gap_days": 40,
                        "label_horizon_trading_days": 20,
                    },
                },
            )
        assert resp.status_code == 201, resp.text
        assert _bt_env["label_horizon_trading_days"] == 20


# ── orchestrator _stage_ml ─────────────────────────────────────────────────


def _prime_orchestrator(gap_days: int) -> PipelineOrchestrator:
    orch = PipelineOrchestrator(
        catalog=MagicMock(), config=PipelineConfig(gap_days=gap_days, n_splits=3)
    )
    orch._last_run = {"stages": {"factors": {"feature_set_version": "fsv"}}}
    return orch


class TestOrchestratorStageMl:
    def test_horizon_passed_to_pipeline(self, _ml_job_stubs, monkeypatch) -> None:
        captured: dict[str, Any] = {}

        def _fake_pipeline(**kwargs):
            captured.update(kwargs)
            return "m1"

        monkeypatch.setattr(
            "cquant.ml_lab.pipeline.run_ml_prediction_pipeline", _fake_pipeline
        )
        orch = _prime_orchestrator(gap_days=17)
        result = orch._stage_ml("run-x")
        assert result["status"] == "success"
        assert captured["label_horizon_trading_days"] == 5
        assert captured["target_col"] == "ret_5d"

    def test_default_config_gap_fail_closed(
        self, _ml_job_stubs, monkeypatch
    ) -> None:
        """默认 PipelineConfig(gap_days=5) + ret_5d → 真实守卫拒绝，
        stage error 带原因与当前配置值（fail-closed，非静默降级）。"""
        orch = _prime_orchestrator(gap_days=5)
        result = orch._stage_ml("run-x")
        assert result["status"] == "error"
        assert "成熟期" in result["error"]
        assert "gap_days=5" in result["error"]

    def test_unknown_target_fail_closed(self, _ml_job_stubs, monkeypatch) -> None:
        """防御分支契约：解析器对目标标签不可解时 stage error 拒绝训练，
        而非跳过守卫继续（钉住 _stage_ml 对 horizon=None 的响应）。

        注：钉死标签 "ret_5d" 在命名约定下永远可解——此用例直接将解析
        置 None 以覆盖未来 target_col 可配置时的防御路径。
        """
        monkeypatch.setattr(
            "cquant.pipeline.orchestrator._resolve_label_horizon",
            lambda name: None,
        )
        orch = _prime_orchestrator(gap_days=17)
        result = orch._stage_ml("run-x")
        assert result["status"] == "error"
        assert "成熟期未知" in result["error"]
