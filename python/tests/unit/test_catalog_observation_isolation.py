"""Architecture guard: Catalog observation must not pull the API layer (A1).

Regression tripwire for the R3-P2H flake class: ``Catalog.query`` used to
lazily import ``cquant.api_server.routes.metrics``, whose package
``__init__`` assembled the whole FastAPI app — including module-level
proxy-env clearing and ``load_dotenv()`` that injects the repo-root ``.env``
(``CQUANT_RUST_ENGINE=1`` & friends) into whatever process happened to run a
data-layer query. Engine selection then drifted with test order (combo e2e
actually broke; its ``CQUANT_RUST_ENGINE=""`` pin stays as defence-in-depth).

A1 (2026-12-18) moved the DuckDB histogram to the neutral
:mod:`cquant.datahub.observation` module. These tests lock the architecture
in:

* subprocess tripwire — ``Catalog.query``/``execute``/``executemany`` leave
  **no** ``cquant.api_server`` module in ``sys.modules`` (a module-level
  import regression in observation.py would fail this immediately);
* observation still fires after the decoupling (histogram series present);
* the API metrics route re-exports the *same* histogram object, so
  ``/metrics`` output keeps exactly one registered duckdb series set.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[2]

_CHILD = """
import sys
sys.path.insert(0, sys.argv[1])

import polars as pl

from cquant.datahub.catalog import Catalog


class _StubBackend:
    \"\"\"Minimal CatalogBackend — keeps the tripwire off real DuckDB files.\"\"\"

    read_only = True

    def query(self, sql, params=None):
        return pl.DataFrame({"ok": [1]})

    def execute(self, sql, params=None):
        pass

    def executemany(self, sql, rows):
        pass


catalog = Catalog(backend=_StubBackend())
assert catalog.query("SELECT 42 AS ok").height == 1
catalog.execute("INSERT INTO t VALUES (1)")
catalog.executemany("INSERT INTO t VALUES (?)", [(1,), (2,)])

api_modules = sorted(
    m for m in sys.modules
    if m == "cquant.api_server" or m.startswith("cquant.api_server.")
)
assert not api_modules, f"Catalog pulled the API layer into sys.modules: {api_modules}"

# Observation must still fire through the neutral module.
from cquant.datahub.observation import duckdb_query_duration_seconds as hist

assert hist is not None, "prometheus histogram must be constructed"

from prometheus_client import generate_latest

body = generate_latest().decode()
for op in ("query", "execute", "executemany"):
    line = f'duckdb_query_duration_seconds_count{{operation="{op}"}}'
    assert line in body, f"missing observed series for operation={op!r}"
print("CHILD_OK")
"""


def test_catalog_query_does_not_import_api_server(tmp_path):
    """Subprocess tripwire: data-layer queries leave the API layer unloaded.

    Runs in a fresh interpreter (cwd=tmp_path, so no repo-root .env can leak
    in even if a dotenv call sneaks back) with a stub backend — the point is
    the import graph, not DuckDB itself. The package root is passed as
    ``sys.argv[1]`` (not str.format) so braces in the child source stay
    literal.
    """
    child = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_CHILD), str(_PKG_ROOT)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        timeout=120,
    )
    assert child.returncode == 0, (
        "Catalog observation pulled in cquant.api_server (or broke):\n"
        f"stdout:\n{child.stdout}\nstderr:\n{child.stderr}"
    )
    assert "CHILD_OK" in child.stdout


def test_datahub_imports_add_no_api_server_modules():
    """In-process variant: importing the datahub observation surface adds no
    ``cquant.api_server`` entries to ``sys.modules``.

    Compares before/after snapshots so a pre-existing api_server import by an
    earlier test in the same process cannot mask (or fake) a regression.
    (No ``importlib.reload`` here on purpose: reloading observation.py would
    re-construct the Histogram and trip prometheus' duplicate-registration
    guard, whose fallout would poison the shared process.)
    """
    def _api_modules() -> set[str]:
        return {
            m
            for m in sys.modules
            if m == "cquant.api_server" or m.startswith("cquant.api_server.")
        }

    before = _api_modules()
    import cquant.datahub.catalog  # noqa: F401
    import cquant.datahub.observation  # noqa: F401

    assert _api_modules() <= before, (
        "importing cquant.datahub.{catalog,observation} pulled the API layer: "
        f"{_api_modules() - before}"
    )


def test_metrics_route_reexports_neutral_histogram():
    """/metrics side and Catalog side share ONE registered histogram object.

    If either side constructed its own ``Histogram`` with the same name, the
    default registry would raise on duplicate registration; the identity
    check additionally pins the re-export wiring itself.
    """
    from cquant.api_server.routes.metrics import duckdb_query_duration_seconds as api_side
    from cquant.datahub.observation import (
        duckdb_query_duration_seconds as neutral_side,
    )

    assert neutral_side is not None
    assert api_side is neutral_side, (
        "routes/metrics.py must re-export the histogram from "
        "cquant.datahub.observation, not construct a second one"
    )
