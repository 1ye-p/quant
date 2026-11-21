"""Shared API schemas."""

from __future__ import annotations

from typing import Generic, TypeVar

from pydantic import BaseModel, Field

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

    ``train_ratio`` (S0-T5 G4): fraction of each fold's span used for the
    training window; the remainder is the OOS test window. Wired through
    ``BacktestRunner._run_walk_forward`` into ``WalkForwardRefit(train_ratio=)``.
    """
    n_splits: int = 3
    gap_days: int = 5
    window_type: str = "expanding"  # "expanding" | "sliding"
    step_days: int | None = None
    purge_window: int = 0
    train_ratio: float = Field(default=0.7, ge=0.1, le=0.9)


class UniverseCreateBody(BaseModel):
    """自定义股票池创建请求。"""
    name: str
    asset_ids: list[str] = []
    filter_type: str = "all"  # "all" | "exchange" | "custom"
    filter_value: str = ""
