"""Shared API schemas."""

from __future__ import annotations

from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T")


class ErrorResponse(BaseModel):
    detail: str
    code: str = "error"


class JobStatus(BaseModel):
    job_id: str
    status: str          # 'pending' | 'running' | 'completed' | 'failed'
    message: str = ""
    result_uri: str = ""


class PaginatedResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    page_size: int = 20


class WalkForwardConfig(BaseModel):
    """Walk-forward rolling configuration for ML training and backtesting.

    S0-T1 R3 wiring status:
    - ``n_splits`` / ``gap_days`` / ``window_type`` are consumed by
      ``WalkForwardRefit`` (see backtest_vector/run.py ``_run_walk_forward``).
    - ``step_days`` / ``purge_window`` are NOT implemented — the API rejects
      non-default values with 400 (deprecated, kept for schema compatibility).
    """
    n_splits: int = 3
    gap_days: int = 5
    # 'sliding' preserves the historical engine behaviour when omitted
    # (window_type used to be a dead field; the pre-wiring production path
    # always behaved as 'sliding').
    window_type: str = "sliding"  # "expanding" | "sliding"
    # deprecated: not wired to the engine — rejected unless default
    step_days: int | None = None
    # deprecated: not wired to the engine — rejected unless default (0)
    purge_window: int = 0


class UniverseCreateBody(BaseModel):
    """自定义股票池创建请求。"""
    name: str
    asset_ids: list[str] = []
    filter_type: str = "all"  # "all" | "exchange" | "custom"
    filter_value: str = ""
