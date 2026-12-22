"""cquant.core.env_bootstrap — explicit process-entry .env loading (A2).

A2 (2026-12-22) 收敛点：进程内环境变量只在**显式 bootstrap 点**被 dotenv
注入一次；任何模块导入（数据层 / 测试 / 工具脚本）零环境副作用。

本模块是 ``load_dotenv`` 在整个代码库的唯一合法调用点。

调用纪律（TEAM_DESIGN G4 接线的前提）：

* **进程入口**必须最先调用 :func:`ensure_env_loaded`：
  - ``cquant.api_server.app.create_app``（uvicorn / TestClient 装配）
  - ``cquant.cli.main.main``（console-script 入口，覆盖 scheduler / live
    子命令——scheduler 包没有独立进程入口，全部经 CLI 进程）
* **库代码**（cquant 其余一切模块）严禁调用——否则「导入即注入」回归，
  A1/A2 的守卫测试（test_catalog_observation_isolation.py 零注入 tripwire）
  会立即失败。

语义（与 A2 前 ``api_server/app.py`` 模块级 ``load_dotenv()`` 位级对齐）：

* 无参调用走 python-dotenv 默认查找——从本文件位置向上扫描 ``.env``，
  命中 repo root（worktree 下运行会命中主仓 root 的 ``.env``，Q1 已知行为，
  ``tests/conftest.py`` 的 ``CQUANT_API_KEY=""`` pin 继续防御）。
* ``override=False``（默认）：真实 shell 环境优先于 ``.env`` 文件值。
* 幂等：进程内 flag，第二次及以后的调用是 no-op（返回 False）。
  入口启动期天然单线程，flag 无需加锁。
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["ensure_env_loaded", "env_bootstrap_done"]

#: Process-wide "already bootstrapped" flag. ``True`` after the first
#: :func:`ensure_env_loaded` call (including the dotenv-missing no-op path).
_LOADED: bool = False


def env_bootstrap_done() -> bool:
    """Return True when :func:`ensure_env_loaded` has run in this process.

    Diagnostic hook for tests and startup assertions — never loads anything.
    """
    return _LOADED


def ensure_env_loaded(
    env_file: str | os.PathLike[str] | None = None,
    *,
    override: bool = False,
) -> bool:
    """Idempotently load ``.env`` into the process environment (once).

    Parameters
    ----------
    env_file:
        Explicit ``.env`` path. ``None`` (the production default) uses
        python-dotenv's call-site discovery — from this file's location
        upwards, which resolves to the repo-root ``.env``.
    override:
        Passed through to ``load_dotenv``. ``False`` (default) keeps values
        already present in the real environment (shell / CI), matching the
        pre-A2 behaviour that ``tests/conftest.py`` Q1 relies on.

    Returns
    -------
    bool
        ``True`` iff this call performed the (first) load; ``False`` for
        every subsequent call (idempotent no-op) or when python-dotenv is
        not installed (optional dependency — silently skipped, as before).
    """
    global _LOADED
    if _LOADED:
        return False
    _LOADED = True
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    if env_file is not None:
        load_dotenv(dotenv_path=str(Path(env_file)), override=override)
    else:
        load_dotenv(override=override)
    return True
