"""Unit-test-suite process defaults (B1 test-debt: checkpoint thread leak).

Why this file exists
--------------------
``Catalog.__init__`` starts a periodic-CHECKPOINT daemon thread for every
writable catalog (``CQUANT_CHECKPOINT_INTERVAL_SEC``, default 600s). Tests
that build catalogs via fixtures/generators and never call ``close()`` leak
both the DuckDB connection and that thread; once the suite runs longer than
the interval the leaked threads wake mid-test and run CHECKPOINT against
connections whose tmp databases are gone, and the interleaving shows up as
*random* setup ERRORs in unrelated tests (R1 worker report, B1 task card #1).

Tests that explicitly exercise the checkpoint thread (test_wal_governance)
monkeypatch ``CQUANT_CHECKPOINT_INTERVAL_SEC`` per test and override this
default. The root cure — generators/fixtures calling ``catalog.close()`` —
is applied separately; this default is the deterministic suite-wide floor.
"""
from __future__ import annotations

import os

# Hard-set (not setdefault): the suite must be deterministic even when the
# developer exports a positive interval in their shell.
os.environ["CQUANT_CHECKPOINT_INTERVAL_SEC"] = "0"
