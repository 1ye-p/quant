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


# ---------------------------------------------------------------------------
# A2 (2026-12-22): zero-injection tripwire — importing any cquant subpackage
# must leave the process environment untouched. Before A2, importing
# ``cquant.api_server`` (any route pulling the package ``__init__``) executed
# module-level proxy-env clearing + ``load_dotenv()`` in app.py, injecting the
# repo-root ``.env`` into whatever process did the import.
# ---------------------------------------------------------------------------

#: Representative import surface for the tripwire. Covers the A1 data-layer
#: modules, the whole API package (including ``app`` and ``deps`` — the lazy
#: JOB_SEMAPHORE / lazy ``app`` attributes must not fire at import), the CLI
#: module (entry bootstrap lives in ``main()``, not at import), scheduler,
#: and the remaining light library packages. Heavy optional-dependency
#: packages (ml_lab / ai_advisor / knowledge_base / mcp_server /
# backtest_event) are excluded: their import cost and optional deps add
#: flake surface without any distinct env-writing path.
_TRIPWIRE_MODULES = (
    "cquant.core.config",
    "cquant.core.env_bootstrap",
    "cquant.core.jobs",
    "cquant.datahub.catalog",
    "cquant.datahub.observation",
    "cquant.datahub.ingest",
    "cquant.factorlab",
    "cquant.riskguard",
    "cquant.backtest_vector",
    "cquant.execution",
    "cquant.portfolio_opt",
    "cquant.registry",
    "cquant.scheduler",
    "cquant.scheduler.data_scheduler",
    "cquant.scheduler.scheduler_lock",
    "cquant.api_server",
    "cquant.api_server.app",
    "cquant.api_server.deps",
    "cquant.cli.main",
    "cquant.bt_analyzer",
    "cquant.strategy_dsl.market_context",
    "cquant.market_calendar",
)

#: Env keys whose *set presence* must not change across the imports. The
#: proxy keys are included because pre-A2 app.py cleared/set them at module
#: level — same import-side-effect class, pinned alongside.
_TRIPWIRE_KEY_PREFIXES = ("CQUANT_", "NO_PROXY", "no_proxy", "HTTP_PROXY",
                          "HTTPS_PROXY", "http_proxy", "https_proxy")


def _tripwire_keys() -> dict[str, str]:
    import os

    return {
        k: os.environ.get(k, "<absent>")
        for k in os.environ
        if k.startswith(_TRIPWIRE_KEY_PREFIXES)
    }


_TRIPWIRE_CHILD = f"""
import importlib
import sys
sys.path.insert(0, sys.argv[1])

snapshot_before = {{
    k: v for k, v in __import__("os").environ.items()
    if k.startswith({_TRIPWIRE_KEY_PREFIXES!r})
}}

for name in {_TRIPWIRE_MODULES!r}:
    importlib.import_module(name)

import os

snapshot_after = {{
    k: os.environ.get(k, "<absent>")
    for k in set(snapshot_before) | {{
        k for k in os.environ if k.startswith({_TRIPWIRE_KEY_PREFIXES!r})
    }}
}}

changed = {{
    k: (snapshot_before.get(k, "<absent>"), v)
    for k, v in snapshot_after.items()
    if snapshot_before.get(k, "<absent>") != v
}}
assert not changed, f"imports mutated the process env: {{changed}}"

# The bootstrap flag must also be untouched: importing modules is not an
# entry point, so .env was never loaded.
from cquant.core.env_bootstrap import env_bootstrap_done

assert env_bootstrap_done() is False, "an import bootstrapped .env"
print("CHILD_OK")
"""


def test_importing_subpackages_injects_no_env(tmp_path):
    """Zero-injection tripwire: the tripwire module set imports cleanly and
    leaves every CQUANT_*/proxy env key (present or absent) byte-identical.

    Fresh interpreter, cwd scrubbed to tmp_path and all CQUANT_* keys
    stripped from the child env — a single ``os.environ[...] = ...`` or
    ``load_dotenv()`` sneaking back into any import path fails this.
    """
    child = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_TRIPWIRE_CHILD), str(_PKG_ROOT)],
        capture_output=True,
        text=True,
        env={
            k: v
            for k, v in __import__("os").environ.items()
            if not k.startswith("CQUANT_")
        },
        cwd=str(tmp_path),
        timeout=300,
    )
    assert child.returncode == 0, (
        "subpackage imports mutated the process env (or broke):\n"
        f"stdout:\n{child.stdout}\nstderr:\n{child.stderr}"
    )
    assert "CHILD_OK" in child.stdout
