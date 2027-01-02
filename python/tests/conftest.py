"""Shared pytest fixtures for cQuant test suite."""

from __future__ import annotations

import os

# ── Scheduler lock isolation (F3 review C1) ─────────────────────────────────
# api_server.app's lifespan calls start_data_scheduler, which acquires the
# REAL production lock (cwd-relative data/scheduler.lock) and holds the fd for
# the rest of the pytest process. That both pollutes production (a scheduler
# restart during a test run silently registers zero jobs) and makes tests
# order-dependent (the second TestClient loses the lock). The lock path is
# resolved at MODULE IMPORT time, so this must run before any test module
# imports the app — conftest import time is exactly that moment.
os.environ.setdefault("CQUANT_SCHEDULER_LOCK", "/tmp/cquant_pytest_scheduler.lock")
from datetime import date
from decimal import Decimal

import polars as pl
import pytest

from cquant.core.enums import AssetClass, Currency, Exchange
from cquant.core.types import Asset


@pytest.fixture(autouse=True, scope="session")
def _api_dev_auth_mode():
    """Run the suite under CQUANT_AUTH_MODE=dev.

    API auth is default-deny (503 without CQUANT_API_KEY). Most API tests
    exercise endpoints without a key and rely on the historical permissive
    behavior; dev mode preserves that. Tests that assert strict behavior
    (test_auth_strict.py) override this via monkeypatch.

    Q1 (2026-12-10): also force CQUANT_API_KEY to the empty string. On dev
    machines the app's load_dotenv() can pick up a real key from a PARENT
    checkout's .env (worktrees live under the main repo root), which flips
    every keyless request to 401 and breaks the suite. Setting the variable
    to "" (a) reads as "no key" for verify_api_key, and (b) blocks
    load_dotenv(override=False) from re-injecting the ambient key. Strict-auth
    tests are unaffected — they monkeypatch.delenv/setenv per test.
    """
    os.environ.setdefault("CQUANT_AUTH_MODE", "dev")
    os.environ["CQUANT_API_KEY"] = ""
    # C2 (2027-01-02): pin the rust engine/fill flags OFF for the same
    # reason as the API key above. Any test importing cquant.api_server.app
    # triggers ensure_env_loaded(), whose dotenv stack-walk can discover the
    # MAIN checkout's (untracked) .env — on dev machines that file carries
    # CQUANT_RUST_ENGINE=1 / CQUANT_RUST_FILL=1, flipping the whole pytest
    # process onto rust paths (no Python rejection callbacks) for every
    # later test. "" reads as "off" and blocks dotenv override=False from
    # re-injecting. Rust-path tests set these flags per-test (monkeypatch
    # or explicit os.environ assignment), which still takes effect.
    os.environ["CQUANT_RUST_ENGINE"] = ""
    os.environ["CQUANT_RUST_FILL"] = ""
    yield


@pytest.fixture
def sample_asset() -> Asset:
    return Asset(
        asset_id="SSE:600036",
        symbol="600036",
        exchange=Exchange.SSE,
        asset_class=AssetClass.EQUITY,
        currency=Currency.CNY,
        name="招商银行",
        lot_size=100,
        tick_size=Decimal("0.01"),
    )


@pytest.fixture
def sample_prices() -> pl.DataFrame:
    """Minimal price DataFrame for unit tests (5 assets × 10 days)."""
    import random
    from datetime import timedelta

    random.seed(42)
    rows = []
    base_date = date(2026, 1, 5)  # Monday
    assets = ["SSE:600036", "SSE:601318", "SZSE:000858", "SZSE:002415", "SSE:600519"]

    for asset_id in assets:
        price = 50.0
        for i in range(10):
            d = base_date + timedelta(days=i)
            if d.weekday() >= 5:
                continue
            ret = random.uniform(-0.03, 0.03)
            price *= (1 + ret)
            rows.append({
                "asset_id": asset_id,
                "trade_date": d,
                "open": round(price * 0.999, 2),
                "high": round(price * 1.005, 2),
                "low": round(price * 0.995, 2),
                "close": round(price, 2),
                "volume": float(random.randint(100_000, 10_000_000)),
                "amount": float(random.randint(10_000_000, 1_000_000_000)),
                "is_suspended": False,
                "adj_factor": 1.0,
            })

    return pl.DataFrame(rows)
