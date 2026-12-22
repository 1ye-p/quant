"""A2 guard: explicit .env bootstrap + lazy JOB_SEMAPHORE wiring.

Every test here runs its payload in a **fresh subprocess** so the pytest
process environment, the module-level bootstrap flag, and any semaphore
already materialized by earlier tests cannot mask (or fake) a regression.

Wires being pinned (the exact failure mode A1 was rejected over — G4):

* ``.env`` setting ``CQUANT_MAX_CONCURRENT_JOBS=5`` must yield a
  capacity-5 ``JOB_SEMAPHORE`` when the process entry point bootstrapped;
  unset must yield the default 2. **Both** states are pinned.
* bootstrap is idempotent — the second :func:`ensure_env_loaded` call is a
  no-op even with ``override=True`` (single injection per process).
* real environment beats ``.env`` (``override=False`` default) — the
  semantic ``tests/conftest.py`` Q1 relies on.
* :func:`cquant.api_server.app.create_app` actually calls the bootstrap
  (the wire from the API entry point), exactly as A2's app.py ordering
  promises: bootstrap → route imports.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[2]


def _child_env() -> dict[str, str]:
    """Subprocess env with every CQUANT_* key stripped.

    Developer shells (and the main repo's .env, were anything to leak) must
    not influence the child — each test controls its environment from zero.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("CQUANT_")}


def _run_child(script: str, *args: str, cwd: Path) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), str(_PKG_ROOT), *args],
        capture_output=True,
        text=True,
        env=_child_env(),
        cwd=str(cwd),
        timeout=300,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_bootstrap_loads_env_file(tmp_path: Path) -> None:
    """First ensure_env_loaded(env_file) injects the file's keys (returns True)."""
    env_file = tmp_path / "env_a.env"
    env_file.write_text(
        "CQUANT_MAX_CONCURRENT_JOBS=5\nCQUANT_BOOTSTRAP_PROBE=from_file\n",
        encoding="utf-8",
    )
    code, out, err = _run_child(
        """
        import os
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.core.env_bootstrap import ensure_env_loaded

        loaded = ensure_env_loaded(env_file=sys.argv[2])
        assert loaded is True, "first call must report a real load"
        assert os.environ["CQUANT_MAX_CONCURRENT_JOBS"] == "5"
        assert os.environ["CQUANT_BOOTSTRAP_PROBE"] == "from_file"
        print("CHILD_OK")
        """,
        str(env_file),
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_bootstrap_idempotent_single_injection(tmp_path: Path) -> None:
    """Repeat calls never re-run load_dotenv — proven via the override=True path.

    If the second call executed load_dotenv(override=True) again, the probe
    (rewritten to 'second' below) would be stomped back to the file value.
    """
    env_file = tmp_path / "env_b.env"
    env_file.write_text("CQUANT_BOOTSTRAP_PROBE=from_file\n", encoding="utf-8")
    code, out, err = _run_child(
        """
        import os
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.core.env_bootstrap import ensure_env_loaded

        first = ensure_env_loaded(env_file=sys.argv[2], override=True)
        assert first is True
        assert os.environ["CQUANT_BOOTSTRAP_PROBE"] == "from_file"

        # Simulate anything mutating the process env after bootstrap.
        os.environ["CQUANT_BOOTSTRAP_PROBE"] = "mutated"

        second = ensure_env_loaded(env_file=sys.argv[2], override=True)
        assert second is False, "second call must be a no-op"
        # override=True would have restored 'from_file' had it actually run.
        assert os.environ["CQUANT_BOOTSTRAP_PROBE"] == "mutated", (
            "load_dotenv ran twice — bootstrap is not idempotent"
        )
        print("CHILD_OK")
        """,
        str(env_file),
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_bootstrap_real_env_precedence(tmp_path: Path) -> None:
    """Pre-existing process env wins over .env (override=False default).

    This is the exact semantic tests/conftest.py Q1 depends on to keep a
    parent checkout's real CQUANT_API_KEY out of the suite.
    """
    env_file = tmp_path / "env_c.env"
    env_file.write_text("CQUANT_BOOTSTRAP_PROBE=from_file\n", encoding="utf-8")
    code, out, err = _run_child(
        """
        import os
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.core.env_bootstrap import ensure_env_loaded

        os.environ["CQUANT_BOOTSTRAP_PROBE"] = "from_shell"
        ensure_env_loaded(env_file=sys.argv[2])  # override=False default
        assert os.environ["CQUANT_BOOTSTRAP_PROBE"] == "from_shell"
        print("CHILD_OK")
        """,
        str(env_file),
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_job_semaphore_wired_set_state(tmp_path: Path) -> None:
    """G4 wiring, SET state: bootstrap with =5 → semaphore capacity is 5.

    A1's rejection was precisely this wire being cut by a naive lazy-fication
    that froze the import-time environment. The bootstrap → lazy-build
    ordering must hold: env first, semaphore later.
    """
    env_file = tmp_path / "env_d.env"
    env_file.write_text("CQUANT_MAX_CONCURRENT_JOBS=5\n", encoding="utf-8")
    code, out, err = _run_child(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.core.env_bootstrap import ensure_env_loaded
        ensure_env_loaded(env_file=sys.argv[2])

        from cquant.api_server.deps import JOB_SEMAPHORE, job_queue_stats

        assert JOB_SEMAPHORE._value == 5, (
            f"expected capacity 5, got {JOB_SEMAPHORE._value} — "
            "bootstrap→semaphore wiring is cut"
        )
        # The queue-status surface reads the same bootstrapped value at call
        # time (routes/jobs.py /queue), not an import-time frozen copy.
        assert job_queue_stats.snapshot()["max_concurrent"] == 5
        print("CHILD_OK")
        """,
        str(env_file),
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_job_semaphore_wired_default_state(tmp_path: Path) -> None:
    """G4 wiring, DEFAULT state: bootstrap with no setting → capacity 2."""
    # Deliberately absent file: load over a missing path is a documented no-op
    # for python-dotenv, so the child bootstraps without injecting anything.
    absent = tmp_path / "absent.env"
    code, out, err = _run_child(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.core.env_bootstrap import ensure_env_loaded
        ensure_env_loaded(env_file=sys.argv[2])

        from cquant.api_server.deps import JOB_SEMAPHORE, job_queue_stats

        assert JOB_SEMAPHORE._value == 2, (
            f"expected default capacity 2, got {JOB_SEMAPHORE._value}"
        )
        assert job_queue_stats.snapshot()["max_concurrent"] == 2
        print("CHILD_OK")
        """,
        str(absent),
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_job_semaphore_import_without_bootstrap_is_safe(tmp_path: Path) -> None:
    """No bootstrap at all: import deps, touch the semaphore — default 2, no crash.

    Library/tooling processes that never call the entry bootstrap must keep
    working; they simply don't observe .env for this knob (pre-A2 they also
    wouldn't have, unless the API layer happened to be imported).
    """
    code, out, err = _run_child(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        from cquant.api_server.deps import JOB_SEMAPHORE

        assert JOB_SEMAPHORE._value == 2
        print("CHILD_OK")
        """,
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_create_app_bootstraps_env_before_assembly(tmp_path: Path) -> None:
    """The API entry point actually invokes the bootstrap (A2 wiring contract)."""
    code, out, err = _run_child(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        import cquant.core.env_bootstrap as eb

        calls = []
        _orig = eb.ensure_env_loaded
        def _counting(*args, **kwargs):
            calls.append((args, kwargs))
            return _orig(*args, **kwargs)
        eb.ensure_env_loaded = _counting

        from cquant.api_server.app import create_app

        app = create_app()
        assert len(calls) == 1, f"create_app must bootstrap exactly once, got {calls}"
        assert eb.env_bootstrap_done() is True

        # Second assembly still routes through the bootstrap call (the flag,
        # not the call site, provides idempotence — proven separately).
        app2 = create_app()
        assert len(calls) == 2
        assert app2 is not None
        print("CHILD_OK")
        """,
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"


def test_importing_app_module_does_not_bootstrap(tmp_path: Path) -> None:
    """``import cquant.api_server.app`` alone never loads .env (A2 core promise).

    The lazy ``app`` attribute means assembly — and with it the bootstrap —
    happens only when something actually *uses* the entry point.
    """
    code, out, err = _run_child(
        """
        import sys
        sys.path.insert(0, sys.argv[1])

        import cquant.api_server.app as app_module
        from cquant.core.env_bootstrap import env_bootstrap_done

        assert env_bootstrap_done() is False, (
            "importing cquant.api_server.app bootstrapped .env"
        )
        assert not hasattr(app_module, "app_concrete_marker")
        print("CHILD_OK")
        """,
        cwd=tmp_path,
    )
    assert code == 0 and "CHILD_OK" in out, f"stdout:\n{out}\nstderr:\n{err}"
