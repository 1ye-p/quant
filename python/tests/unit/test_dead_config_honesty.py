"""S0-T5 死配置诚实化批 — regression tests.

Covers:
1. ``eval_mode`` removed from BacktestCreateBody (dead field; OOS uses
   ``train_end_date`` only). Engine-internal fold ``eval_mode="test"`` in
   run.py is untouched (not an API surface).
2. G4: ``WalkForwardConfig.train_ratio`` reaches ``WalkForwardRefit`` through
   ``BacktestRunner._run_walk_forward`` (production assembly path, not a
   bypassed pure function).
3. ``max_positions`` small wiring: strategy config ``max_positions`` maps
   into ``spec.top_n`` for IndicatorSignal/BreakoutPullback; explicit
   ``body.top_n`` still wins (sentinel semantics).
4. ``GET /ml/jobs/supported-trainers`` returns the single-source whitelist
   constant; POST /ml/jobs rejects unknown trainers with 422.
"""
from __future__ import annotations

import json
from datetime import date
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import cquant.api_server.deps as deps
from cquant.api_server.app import app
from cquant.api_server.routes.ml import _SUPPORTED_TRAINERS, _TRAINER_DISPLAY_NAMES
from cquant.api_server.routes.backtests import BacktestCreateBody
from cquant.api_server.schemas.common import WalkForwardConfig


# ── 1. eval_mode 删除 ───────────────────────────────────────────────────────


class TestEvalModeRemoved:
    def test_backtest_create_body_has_no_eval_mode_field(self) -> None:
        assert "eval_mode" not in BacktestCreateBody.model_fields

    def test_legacy_requests_with_eval_mode_are_ignored(self) -> None:
        # 存量请求体带 eval_mode key：pydantic 默认忽略（无害）
        body = BacktestCreateBody.model_validate({
            "strategy_id": "s1",
            "dataset_version": "d1",
            "start_date": "2025-01-01",
            "end_date": "2025-06-30",
            "eval_mode": "test",
        })
        assert not hasattr(body, "eval_mode")


# ── 2. train_ratio G4 链（config → run.py → WalkForwardRefit） ─────────────


class TestTrainRatioWiring:
    def _make_spec(self, wf: WalkForwardConfig):
        from cquant.backtest_vector.run import BacktestRunSpec

        return BacktestRunSpec(
            dataset_version="d1",
            strategy_id="s1",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 12, 31),
            strategy_type="StaticTopN",
            walk_forward=wf,
        )

    def _stubbed_runner(self, monkeypatch) -> tuple[MagicMock, dict]:
        """BacktestRunner with all I/O seams stubbed — the assembly logic
        under test (WalkForwardRefit construction) still runs its real code."""
        from cquant.backtest_vector.run import BacktestRunner

        runner = BacktestRunner(MagicMock())
        monkeypatch.setattr(
            runner, "_load_prices",
            lambda spec: pl.DataFrame({"asset_id": ["A"], "trade_date": [date(2024, 1, 1)]}),
        )
        monkeypatch.setattr(runner, "_load_features", lambda spec: None)
        monkeypatch.setattr(runner, "_build_strategy", lambda spec: MagicMock())
        monkeypatch.setattr(runner, "_detect_cost_model", lambda prices: None)
        monkeypatch.setattr(runner, "_regime_sm_for_strategy", lambda strategy: None)
        monkeypatch.setattr(
            runner, "_persist_walk_forward_result",
            lambda spec, folds, agg, failed_folds=None: "wf-run-1",
        )

        captured: dict = {}

        class _FakeRefit:
            def __init__(self, **kwargs) -> None:
                captured.update(kwargs)

            def run(self):
                result = MagicMock()
                result.folds = []  # no fold sub-runs → no _run_single calls
                result.summary.return_value = {}
                return result

        monkeypatch.setattr(
            "cquant.bt_analyzer.walk_forward_refit.WalkForwardRefit", _FakeRefit
        )
        return runner, captured

    def test_train_ratio_reaches_walk_forward_refit(self, monkeypatch) -> None:
        runner, captured = self._stubbed_runner(monkeypatch)
        spec = self._make_spec(WalkForwardConfig(n_splits=3, train_ratio=0.8))
        run_id = runner._run_walk_forward(spec)
        assert run_id == "wf-run-1"
        assert captured["train_ratio"] == 0.8
        assert captured["n_folds"] == 3

    def test_train_ratio_default_is_0_7(self, monkeypatch) -> None:
        runner, captured = self._stubbed_runner(monkeypatch)
        spec = self._make_spec(WalkForwardConfig(n_splits=3))
        runner._run_walk_forward(spec)
        assert captured["train_ratio"] == 0.7

    @pytest.mark.parametrize("bad", [0.05, 0.95])
    def test_train_ratio_out_of_range_rejected(self, bad: float) -> None:
        with pytest.raises(ValidationError):
            WalkForwardConfig(n_splits=3, train_ratio=bad)

    @pytest.mark.parametrize("bad", [0.05, 0.95])
    def test_train_ratio_422_via_api(self, bad: float) -> None:
        # FastAPI 在进入路由函数前完成 body 校验 → 纯 422，无 catalog 访问
        app.dependency_overrides[deps.get_catalog] = lambda: MagicMock()
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/backtests",
                json={
                    "strategy_id": "s1",
                    "dataset_version": "d1",
                    "start_date": "2025-01-01",
                    "end_date": "2025-06-30",
                    "walk_forward": {"n_splits": 3, "train_ratio": bad},
                },
            )
        app.dependency_overrides = {}
        assert resp.status_code == 422


# ── 3. max_positions 小接线（create_backtest 路由级） ──────────────────────


def _catalog_with_strategy(parsed: dict) -> MagicMock:
    """Catalog stub: meta_strategy_configs 查询返回给定策略配置，
    其余查询（feature_set 自动探测等）一律空表短路。"""
    cat = MagicMock()

    def mock_query(sql, params=None):
        if "meta_strategy_configs" in sql:
            return pl.DataFrame({"parsed_config": [json.dumps(parsed)]})
        return pl.DataFrame()

    cat.query.side_effect = mock_query
    cat.execute.return_value = None
    return cat


@pytest.fixture()
def _no_background_jobs(monkeypatch):
    """TestClient 会同步执行 background tasks——替换 run_job_async 为
    no-op，并用 _run_backtest 捕获 spec 断言 top_n。"""
    captured: dict = {}

    def _fake_run_backtest(catalog, spec):
        captured["top_n"] = spec.top_n
        return "run-stub"

    import cquant.api_server.routes.backtests as bt_mod
    # 同步执行 job 体（而非 no-op）——让捕获点 _run_backtest 真正被调用；
    # job 内其余步骤（_save_job / auto-analysis）在 mock catalog 上短路
    monkeypatch.setattr(bt_mod, "run_job_async", lambda fn, *a, **k: fn())
    monkeypatch.setattr(bt_mod, "_run_backtest", _fake_run_backtest)
    return captured


class TestMaxPositionsWiring:
    def _post(self, client: TestClient, **overrides) -> dict:
        body = {
            "strategy_id": "s1",
            "dataset_version": "d1",
            "start_date": "2025-01-01",
            "end_date": "2025-06-30",
            **overrides,
        }
        resp = client.post("/api/v1/backtests", json=body)
        assert resp.status_code == 201, resp.text
        return resp.json()

    def test_max_positions_maps_to_top_n(self, _no_background_jobs) -> None:
        cat = _catalog_with_strategy({
            "strategy_type": "IndicatorSignal",
            "max_positions": 5,
        })
        app.dependency_overrides[deps.get_catalog] = lambda: cat
        with TestClient(app) as client:
            job = self._post(client)
        app.dependency_overrides = {}
        assert job["job_id"]
        assert _no_background_jobs["top_n"] == 5

    def test_explicit_body_top_n_wins(self, _no_background_jobs) -> None:
        cat = _catalog_with_strategy({
            "strategy_type": "IndicatorSignal",
            "max_positions": 5,
        })
        app.dependency_overrides[deps.get_catalog] = lambda: cat
        with TestClient(app) as client:
            job = self._post(client, top_n=7)
        app.dependency_overrides = {}
        assert job["job_id"]
        assert _no_background_jobs["top_n"] == 7

    def test_non_indicator_strategy_ignores_max_positions(
        self, _no_background_jobs
    ) -> None:
        cat = _catalog_with_strategy({
            "strategy_type": "StaticTopN",
            "max_positions": 5,  # 即使残留也不读
            "top_n": 20,
        })
        app.dependency_overrides[deps.get_catalog] = lambda: cat
        with TestClient(app) as client:
            self._post(client)
        app.dependency_overrides = {}
        assert _no_background_jobs["top_n"] == 20


# ── 4. supported-trainers 单一事实源端点 ───────────────────────────────────


class TestSupportedTrainers:
    def test_endpoint_returns_whitelist_constant(self) -> None:
        app.dependency_overrides[deps.get_catalog] = lambda: MagicMock()
        with TestClient(app) as client:
            resp = client.get("/api/v1/ml/jobs/supported-trainers")
        app.dependency_overrides = {}
        assert resp.status_code == 200
        body = resp.json()
        assert {t["name"] for t in body["trainers"]} == set(_SUPPORTED_TRAINERS)
        assert all(
            t["display_name"] == _TRAINER_DISPLAY_NAMES[t["name"]]
            for t in body["trainers"]
        )

    def test_submit_job_rejects_unknown_trainer(self) -> None:
        cat = MagicMock()
        app.dependency_overrides[deps.get_catalog] = lambda: cat
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/ml/jobs",
                json={
                    "trainer": "lstm",  # 目录里有、白名单外
                    "feature_set_version": "fsv1",
                },
            )
        app.dependency_overrides = {}
        assert resp.status_code == 422
        assert "lstm" in resp.json()["detail"]
