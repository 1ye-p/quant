"""Request-time whitelist validation for ML trainer submissions (S0-T6).

The UI's modelsCatalog advertises many trainers (catboost/lstm/...) that the
execution layer does not support. Submitting one used to be accepted (202)
and fail asynchronously; these tests pin the honest request-time 422.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
import cquant.api_server.routes.ml as ml_routes
from cquant.api_server.app import app


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch):
    """TestClient with a mock catalog and a stubbed background runner.

    run_job_async is stubbed so accepted submissions never actually start a
    training job (no threads, no JOB_REGISTRY/prometheus side effects).
    """
    monkeypatch.setattr(
        ml_routes, "run_job_async", lambda *a, **k: None, raising=True
    )
    # Pin auth env (a CQUANT_API_KEY in the ambient env would override the
    # session-wide dev mode and 401 every request).
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
    app.dependency_overrides[deps.get_catalog] = lambda: MagicMock()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides = {}


def _body(trainer: str) -> dict:
    return {"trainer": trainer, "feature_set_version": "test_fsv"}


def test_submit_catboost_returns_422(client: TestClient) -> None:
    """catboost is in the UI catalog but not supported by the execution layer.

    Must be rejected at request time (422), not accepted (202) and failed
    asynchronously.
    """
    resp = client.post("/api/v1/ml/jobs", json=_body("catboost"))
    assert resp.status_code == 422, resp.text


class TestWhitelistAccepted:
    """a) Whitelisted trainers (xgb/lgbm/xgb_clf) are accepted with 202."""

    @pytest.mark.parametrize("trainer", ["xgb", "lgbm", "xgb_clf"])
    def test_supported_trainer_accepted(self, client: TestClient, trainer: str) -> None:
        resp = client.post("/api/v1/ml/jobs", json=_body(trainer))
        assert resp.status_code == 202, resp.text
        data = resp.json()
        assert data["status"] == "submitted"
        assert data["job_id"]


class TestWhitelistRejected:
    """b) Non-whitelisted trainers get 422 naming the support list."""

    @pytest.mark.parametrize(
        "trainer",
        ["catboost", "lstm", "transformer", "linear", "not_a_trainer!"],
    )
    def test_unsupported_trainer_rejected_422(
        self, client: TestClient, trainer: str
    ) -> None:
        resp = client.post("/api/v1/ml/jobs", json=_body(trainer))
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        # Error names the rejected value and every supported trainer.
        assert trainer in detail
        for supported in ("xgb", "lgbm", "xgb_clf"):
            assert supported in detail

    def test_rejected_job_not_persisted(self, client: TestClient) -> None:
        """422 happens before the INSERT — no phantom pending row is created."""
        catalog = app.dependency_overrides[deps.get_catalog]()
        client.post("/api/v1/ml/jobs", json=_body("catboost"))
        assert catalog.execute.call_count == 0


class TestSingleSourceOfTruth:
    """c) The whitelist constant and the execution-layer registry cannot drift."""

    def test_constant_derives_from_registry(self) -> None:
        assert ml_routes._SUPPORTED_TRAINERS == frozenset(ml_routes._TRAINER_REGISTRY)

    def test_supported_set_is_exactly_expected(self) -> None:
        # Pins the supported set; if a trainer is added/removed here, the
        # request-time gate and the UI catalog sync (S0-T5) must follow.
        assert set(ml_routes._SUPPORTED_TRAINERS) == {"xgb", "lgbm", "xgb_clf"}

    def test_registry_entries_resolve_to_trainer_classes(self) -> None:
        """Every registry entry imports to a class with a fit() method."""
        import importlib

        for name, (module_path, class_name) in ml_routes._TRAINER_REGISTRY.items():
            cls = getattr(importlib.import_module(module_path), class_name)
            assert callable(getattr(cls, "fit", None)), name
