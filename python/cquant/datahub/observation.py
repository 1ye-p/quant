"""cquant.datahub.observation — data-layer Prometheus instrumentation.

Neutral home for the DuckDB query-latency histogram. This module has **no
dependency on ``cquant.api_server``** (or any other cquant layer beyond the
stdlib + prometheus_client): the data layer must be importable — and
observable — in processes that never start the API server (CLI jobs,
backtests, unit tests).

Before A1 (2026-12-18) the histogram lived in
``cquant.api_server.routes.metrics`` and :class:`Catalog` lazily imported it
from ``_observe_duckdb``. A single ``Catalog.query`` therefore dragged in the
whole FastAPI app assembly — including its package ``__init__`` module-level
side effects (proxy-env clearing, ``load_dotenv()`` injecting the repo-root
``.env``, e.g. ``CQUANT_RUST_ENGINE=1``) — an inverted dependency that made
engine selection drift with test order (R3-P2H; combo e2e actually broke).

Ownership now: this module constructs and owns
``duckdb_query_duration_seconds``; the API side re-exports it from
``cquant/api_server/routes/metrics.py`` so both layers share one registered
metric object in the default prometheus registry and ``/metrics`` output is
unchanged.

Graceful degradation mirrors the API-side convention: if
``prometheus_client`` is unavailable (it is a conda-env dependency, not a
hard pyproject dependency) the histogram is ``None`` and observation is a
transparent no-op — instrumentation must never break the data path.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

try:
    from prometheus_client import Histogram

    duckdb_query_duration_seconds = Histogram(
        "duckdb_query_duration_seconds",
        "DuckDB SELECT query latency as observed through the data layer.",
        ["operation"],  # operation: query / execute / executemany
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    )
except Exception as _exc:  # pragma: no cover — prometheus_client normally present
    logger.warning(
        "prometheus_client unavailable, DuckDB query observation disabled: %s",
        _exc,
    )
    duckdb_query_duration_seconds = None  # type: ignore[assignment]


@contextmanager
def observe_duckdb(operation: str) -> Iterator[None]:
    """Time a DuckDB operation into ``duckdb_query_duration_seconds``.

    Best-effort by contract: with prometheus_client unavailable (histogram
    is ``None``) this is a transparent no-op, and an ``observe()`` failure
    itself is swallowed — metrics must never break the measured data path.
    The histogram object is resolved at call time (not import time of the
    caller) so importing :mod:`cquant.datahub.catalog` stays free of
    prometheus_client until the first observed operation.
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        # Guard-style (no early return from finally — B012): an exception
        # raised by the observed block must keep propagating regardless of
        # whether observation happens.
        hist = duckdb_query_duration_seconds
        if hist is not None:
            try:
                hist.labels(operation=operation).observe(
                    time.perf_counter() - start
                )
            except Exception:  # pragma: no cover — metrics are best-effort
                pass
