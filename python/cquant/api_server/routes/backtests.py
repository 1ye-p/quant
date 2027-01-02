"""Backtest run routes."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import pathlib
import re
import uuid
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from cquant.api_server.deps import (
    CatalogDep,
    KBServiceDep,
    get_job_cancel_event,
    get_job_progress,
    run_job_async,
    set_job_stage,
)
from cquant.backtest_vector.sensitivity import GridSearchSensitivity
from cquant.core.jobs import JobCancelledError
from cquant.datahub.catalog import Catalog

if TYPE_CHECKING:
    # Q1: pandas 仅用于个别函数的懒加载与注解（原引号注解触发 F821）。
    # Q2-1: 注解专用类型（future annotations 惰性求值，不参与运行时导入）。
    import pandas as pd

    from cquant.backtest_vector.engine import BacktestResult, BacktestSpec
    from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
    from cquant.knowledge_base import KnowledgeBaseService

_ARTIFACTS_BASE = pathlib.Path("data/backtest_artifacts").resolve()
_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _safe_metrics_path(run_id: str) -> pathlib.Path | None:
    """Return path to metrics file only if run_id is a valid UUID and resolves within base dir."""
    if not _UUID_RE.match(run_id):
        return None
    p = (_ARTIFACTS_BASE / f"{run_id}.json").resolve()
    if not str(p).startswith(str(_ARTIFACTS_BASE)):
        return None
    return p


def _html_to_pdf(html_bytes: bytes) -> bytes | None:
    """Convert HTML bytes to PDF bytes. Returns None if no PDF engine is available.

    Tries weasyprint first (lighter, no browser process), then playwright as fallback.
    """
    # Try weasyprint
    try:
        from weasyprint import HTML  # type: ignore[import-untyped]

        return HTML(string=html_bytes.decode("utf-8")).write_pdf()
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("weasyprint PDF generation failed: %s", exc)

    # Try playwright (synchronous API)
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html_bytes.decode("utf-8"), wait_until="networkidle")
                pdf = page.pdf(format="A4", print_background=True)
                return pdf
            finally:
                browser.close()
    except ImportError:
        pass
    except Exception as exc:
        logger.warning("playwright PDF generation failed: %s", exc)

    return None


def _fmt_metric(key: str, value: float | None) -> dict:
    """格式化单个指标为模板友好的 dict。

    Tuple format: (label, is_pct, invert)
    invert=True: higher value is worse (e.g. volatility, drawdown) — always show as "negative" class.
    invert=False: higher is better — positive=green, negative=red.
    """
    METRIC_LABELS: dict[str, tuple[str, bool, bool]] = {
        "total_return":       ("总收益率",         True,  False),
        "annualized_return":  ("年化收益",          True,  False),
        "cagr":               ("年化收益（CAGR）",   True,  False),
        "sharpe_ratio":       ("Sharpe Ratio",     False, False),
        "sortino_ratio":      ("Sortino Ratio",    False, False),
        "calmar_ratio":       ("Calmar Ratio",     False, False),
        "win_rate":           ("胜率",              True,  False),
        "max_drawdown":       ("最大回撤",          True,  True),   # always bad
        "annualized_volatility": ("年化波动率",         True,  True),   # always bad
        "information_ratio":  ("信息比率（IR）",      False, False),
        "tracking_error":     ("跟踪误差（TE）",      True,  True),   # always bad
        "alpha":              ("超额收益 Alpha",     True,  False),
        "beta":               ("Beta",              False, False),
    }
    label, is_pct, invert = METRIC_LABELS.get(key, (key, False, False))
    if value is None:
        return {"label": label, "value": "—", "cls": ""}
    display = f"{value * 100:.2f}%" if is_pct else f"{value:.3f}"
    if value == 0:
        cls = ""
    elif invert:
        cls = "negative"          # high value = bad for these metrics
    else:
        cls = "positive" if value > 0 else "negative"
    return {"label": label, "value": display, "cls": cls}


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/backtests", tags=["backtests"])

# ── Job persistence (DuckDB-backed) ──────────────────────────────────────────

_JOB_DDL = """
CREATE TABLE IF NOT EXISTS _api_jobs (
    job_id     VARCHAR PRIMARY KEY,
    job_type   VARCHAR NOT NULL DEFAULT 'backtest',
    status     VARCHAR NOT NULL DEFAULT 'running',
    run_id     VARCHAR,
    error      VARCHAR,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL
)
"""


def _ensure_job_table(catalog: Catalog) -> None:
    """Create the _api_jobs table if it doesn't exist."""
    try:
        catalog.execute(_JOB_DDL)
    except Exception as exc:
        logger.debug("_ensure_job_table: %s (likely already exists)", exc)


_schema_ensured = False


def _ensure_schema_extensions(catalog: Catalog) -> None:
    """Add optional columns to gold_backtest_runs (idempotent, runs once per process)."""
    global _schema_ensured
    if _schema_ensured:
        return
    try:
        catalog.execute(
            "ALTER TABLE gold_backtest_runs ADD COLUMN IF NOT EXISTS benchmark_asset_id VARCHAR DEFAULT ''"
        )
    except Exception as exc:
        logger.debug("_ensure_schema_extensions: %s", exc)
    _schema_ensured = True


def _save_job(catalog: Catalog, job_id: str, job_type: str, status: str,
              run_id: str | None = None, error: str | None = None) -> None:
    """Insert or update a job record in DuckDB. Preserves created_at on updates."""
    now = datetime.now(tz=UTC).isoformat()
    try:
        catalog.execute(
            "INSERT INTO _api_jobs "
            "(job_id, job_type, status, run_id, error, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (job_id) DO UPDATE SET "
            # COALESCE: terminal writes from run_job_async's handler carry no
            # run_id — a bare excluded.run_id would NULL the job→run link
            # the frontend uses to navigate from a cancelled job (review I1).
            "status = excluded.status, "
            "run_id = COALESCE(excluded.run_id, _api_jobs.run_id), "
            "error = excluded.error, created_at = _api_jobs.created_at, "
            "updated_at = excluded.updated_at",
            [job_id, job_type, status, run_id, error, now, now],
        )
    except Exception as exc:
        logger.warning("Failed to persist job %s: %s", job_id, exc)


def _job_ts(value: Any) -> str:  # noqa: ANN401 — DuckDB TIMESTAMP 列读出类型不定（datetime/str/None）
    """Normalize _api_jobs timestamps for API export.

    _api_jobs.created_at/updated_at are naive TIMESTAMP columns: the aware-UTC
    values written by _save_job lose their offset on insert. Export them with
    an explicit +00:00 so frontend ``new Date()`` parsing doesn't misread UTC
    wall-clock digits as local time (8h display skew on UTC+8 machines).
    """
    if value is None:
        return ""
    s = value.isoformat() if hasattr(value, "isoformat") else str(value)
    t = s.find("T")
    if t > 0 and "+" not in s[t:] and not s.endswith("Z"):
        s += "+00:00"
    return s


def _terminal_reason_set(job_id: str) -> bool:
    """True when the registry already decided a terminal outcome (timeout /
    cancel). Completion writes must not clobber that state (review M5)."""
    from cquant.api_server.deps import JOB_REGISTRY

    handle = JOB_REGISTRY.get(job_id)
    return handle is not None and handle.terminal_reason is not None


def _load_job(catalog: Catalog, job_id: str) -> dict | None:
    """Load a job record from DuckDB. Returns None if not found."""
    try:
        df = catalog.query(
            "SELECT job_id, job_type, status, run_id, error FROM _api_jobs WHERE job_id = ?",
            [job_id],
        )
        if df.is_empty():
            return None
        row = df.to_dicts()[0]
        return {
            "status": row["status"],
            "run_id": row["run_id"],
            "error": row["error"],
        }
    except Exception:
        return None


from cquant.api_server.schemas.common import WalkForwardConfig


class MLTrainConfig(BaseModel):
    """Configuration for one-click ML training before backtest.

    Only used when strategy_type == "MLModelStrategy" and train_mode == "new".
    """
    train_mode: str = "existing"  # "existing" | "new"
    model_type: str = "lgbm"  # "lgbm" | "xgb" | qlib model types
    model_id_prefix: str = "ml"  # prefix for the generated model_id
    n_splits: int = 3  # walk-forward folds
    gap_days: int = 5  # purge gap between train/validation (calendar days)
    model_params: dict | None = None  # hyperparameter overrides
    # P1 fail-closed：标签成熟期（交易日）。None = 从 label_name 注册表 /
    # 命名约定解析（解析不到 → 422）；显式值必须 ≥ 已知成熟期。接线链
    # （G4）：本字段 → 下方 one-click 训练块边界校验
    # （routes/ml._validate_label_horizon_policy）→
    # run_ml_prediction_pipeline(label_horizon_trading_days=...) →
    # selection.verify_split_isolation 逐折执法。
    label_horizon_trading_days: int | None = None


def _benchmark_source_tag(body: BacktestCreateBody) -> str:
    """S1-T2: 基准来源留痕（仿 risk_source 模式）。

    - ``default``  —— 请求未传该字段，Body 默认回落 SSE:000300
    - ``explicit`` —— 请求显式指定了基准
    - ``none``     —— 请求显式传空串（尊重显式空，不回落）
    """
    if "benchmark_asset_id" in body.model_fields_set:
        return "explicit" if body.benchmark_asset_id else "none"
    return "default"


class BacktestCreateBody(BaseModel):
    strategy_id: str
    dataset_version: str
    start_date: str  # ISO date
    end_date: str  # ISO date
    top_n: int = 10
    sort_factor: str = "ret_20d"
    feature_set_version: str = ""
    # ML strategy support
    strategy_type: str = "StaticTopN"  # "StaticTopN" | "MLModelStrategy" | "MultiFactor" | "MarketNeutral" | "SectorRotation" | "Combo"
    model_version: str = ""  # required when strategy_type == "MLModelStrategy" (and train_mode != "new")
    label_name: str = "ret_5d"  # prediction label for MLModelStrategy
    # One-click ML train+backtest config
    ml_config: MLTrainConfig | None = None
    # Dataset split (OOS)
    train_end_date: str = ""  # if set, backtest only runs on data after this date (OOS)
    # Walk-forward config (optional)
    walk_forward: WalkForwardConfig | None = None
    # MarketNeutral params
    short_n: int = 10
    # SectorRotation params
    sector_map: dict[str, str] = {}
    top_sectors: int = 3
    top_n_per_sector: int = 3
    # Combo params
    sub_strategy_configs: list[dict] = []
    combo_method: str = "equal_weight"
    # CustomWeightStrategy params
    custom_weights: dict[str, float] | None = None
    # IndicatorSignalStrategy params
    entry_conditions: list[str] | None = None
    exit_conditions: list[str] | None = None
    indicator_specs: list[dict] | None = None
    # Universe filtering
    universe_id: str = "all"
    # S0-T4: 临时自定义股票池（主路径）——提交回测时直接携带资产列表，
    # 不持久化。与 universe_id / dsl_spec.universe 互斥（同传 422）、
    # 空列表 422。解析优先级：custom_asset_ids > universe_id > 默认。
    custom_asset_ids: list[str] | None = None
    # Benchmark — S1-T2: 默认挂载沪深300（与前端 RunModal 预填、
    # run.DEFAULT_BENCHMARK_ASSET_ID 一致）；显式传空串 = 无基准
    # （tags.benchmark=none，不回落）
    benchmark_asset_id: str = "SSE:000300"
    # Cross-sectional scoring integration
    scoring_run_id: str = ""  # if set, use pre-computed scores as ranking signal
    # MultiFactor missing-factor handling
    missing_factor_strategy: str = "fill_0"
    penalty_per_missing: float = 0.5
    # MultiFactor weights (UI strategy config -> engine). None = legacy fallback.
    factor_weights: dict[str, float] | None = None
    # DSL strategy spec (StrategyDSL dict). None = read from strategy config
    # when strategy_type == "DSL" (same config-priority semantics as factor_weights).
    dsl_spec: dict | None = None
    # BreakoutPullback params
    breakout_config: dict | None = None
    # Rebalance frequency (P0'): '1d' | '1w' | '1mo' (first trading day of week/month)
    rebalance_frequency: Literal["1d", "1w", "1mo"] = "1d"
    # Risk policies (S0-T3): elements {"name": str, "params": dict}. None =
    # inherit the strategy config's risk_policies/risk_policy_params; an
    # explicit list overrides for this single run. DSL strategies are
    # exempt (they own their risk section — rejected here to avoid
    # double risk control).
    risk_policies: list[dict] | None = None


def _run_backtest(catalog: Catalog, spec: BacktestRunSpec) -> str:
    """Run backtest in thread pool (CPU-bound)."""
    from cquant.backtest_vector.run import BacktestRunner

    runner = BacktestRunner(catalog)
    return runner.run(spec)


def _resolve_request_universe(
    body_universe_id: str, dsl_spec: dict | None, parsed: dict
) -> str:
    """A4/D7-A: universe 解析优先级（消除 dsl_spec.universe 死字段）。

    1. ``body.universe_id`` 显式指定（≠ "all"）时优先；
    2. 否则 ``dsl_spec.universe`` 非 "all" 时作为引擎 preset 名直达
       ``resolve_universe``（sse/szse/cyb/kcb/bse/idx_*）；
    3. 否则沿既有逻辑取策略配置的 ``universe_id``（默认 "all"）。

    dsl_spec 为 None / universe 为 "all" 时与旧表达式 bit-for-bit 一致。
    未知 preset 名在此拦截并返回 400：引擎的 ``resolve_universe`` 对未知
    名字静默回退全市场，typo（如 "hs300" 应为 "idx_hs300"）会在错误的
    股票池上跑出看似合理的结果——正是 A2 批次要消除的静默错行为类别。
    S0-T4 例外：``custom_*`` 前缀是保存池 ID（meta_custom_universes），
    不在 UNIVERSE_PRESETS 中——放行给引擎解析（存在性由装配点 fail-fast）。
    """
    if body_universe_id != "all":
        resolved = body_universe_id
    else:
        dsl_universe = (dsl_spec or {}).get("universe", "all")
        resolved = dsl_universe if dsl_universe != "all" else parsed.get("universe_id", "all")

    if resolved != "all" and not resolved.startswith("custom_"):
        from cquant.backtest_vector.universe import UNIVERSE_PRESETS

        if resolved not in UNIVERSE_PRESETS:
            valid = ", ".join(sorted(UNIVERSE_PRESETS))
            raise HTTPException(
                status_code=400,
                detail=(
                    f"未知股票池 '{resolved}'。引擎会对未知名静默回退全市场，"
                    f"已在请求层拦截。可选值: all, {valid}"
                ),
            )
    return resolved


def _build_universe_tags(resolved: str, dsl_spec: dict | None) -> dict[str, str]:
    """F1: universe 留痕 tags（回测可复现性——只加可见性，不改优先级语义）。

    - ``universe_resolved``：无条件记录实际生效的股票池（与 DSL 一致、
      非 DSL、纯 body 覆盖均记——回测结果可复现的前提）；
    - ``universe_override``：仅当 dsl_spec 声明了非 "all" 的 universe 且
      实际解析结果与之不同时记录，形如 ``"{dsl}->{resolved}"``。
    """
    tags = {"universe_resolved": resolved}
    dsl_universe = (dsl_spec or {}).get("universe", "all")
    if dsl_spec and dsl_universe != "all" and resolved != dsl_universe:
        tags["universe_override"] = f"{dsl_universe}->{resolved}"
    return tags


def _validate_factor_weights(
    factor_weights: dict[str, float] | None,
    factors: list[str],
) -> dict[str, float] | None:
    """Validate factor_weights against the strategy's factor list.

    Rules:
    - None (legacy strategies without weights) passes through unchanged.
    - Every key must be in the strategy's factors list — unknown keys are
      rejected (with a warning log) rather than silently ignored.
    - All-zero weights are rejected (degenerate composite score).

    Raises ValueError on invalid input.
    """
    if factor_weights is None:
        return None
    if not factor_weights:
        raise ValueError("factor_weights 不能为空：请在策略配置中为各因子设置权重")
    unknown = [k for k in factor_weights if k not in factors]
    if unknown:
        logger.warning(
            "factor_weights 包含策略 factors 之外的因子（将被拒绝）: %s (factors=%s)",
            unknown, factors,
        )
        raise ValueError(
            f"factor_weights 含无效因子: {unknown}，不在策略因子列表 {factors} 中"
        )
    if all(w == 0 for w in factor_weights.values()):
        raise ValueError("factor_weights 全为零：合成得分恒为 0，请设置非零权重")
    return factor_weights


def _validate_sub_strategy_configs(
    configs: list[dict], depth: int = 0
) -> None:
    """Eagerly validate Combo sub_strategy_configs (A2).

    Mirrors engine-side rules so misconfigurations fail with 400 at request
    time instead of asynchronously in the background job:
    - every sub config must carry an explicit ``strategy_type`` (the silent
      StaticTopN fallback was removed);
    - nested Combo depth is capped at 3.
    """
    for idx, cfg in enumerate(configs):
        if not isinstance(cfg, dict) or not cfg.get("strategy_type"):
            raise ValueError(
                f"sub_strategy_configs[{idx}]: 'strategy_type' is required "
                "(silent StaticTopN fallback was removed)"
            )
        if cfg["strategy_type"] == "Combo":
            if depth + 1 >= 3:
                raise ValueError(
                    f"combo nesting exceeds depth limit 3 "
                    f"(at sub_strategy_configs[{idx}])"
                )
            _validate_sub_strategy_configs(
                cfg.get("sub_strategy_configs") or [], depth=depth + 1
            )


def _load_metrics(path: pathlib.Path) -> dict:
    """Load metrics JSON from an artifacts file (blocking I/O, run via to_thread)."""
    with open(path) as f:
        return json.load(f)


# ── S0-T3: risk policy wiring ────────────────────────────────────────────────
# Before S0-T3 the UI-written config keys ``risk_policies`` /
# ``risk_policy_params`` / ``risk_limits`` were never read by
# ``create_backtest`` — non-DSL backtests ran with spec.risk_policies == []
# (no risk control at all) and results were systematically inflated.

# UI quick-fill name → shared-factory name (StrategyBuilder.tsx uses the
# short "stop_loss" label for what the factory calls "fixed_stop_loss").
_RISK_NAME_ALIASES = {"stop_loss": "fixed_stop_loss"}


def _normalize_risk_policy_entry(name: str, params: dict) -> tuple[str, dict]:
    """Normalize one UI/body policy entry to the shared factory's contract.

    Name aliases:
    - ``stop_loss`` → ``fixed_stop_loss``

    Parameter aliases (UI quick-fill shapes → constructor kwargs):
    - fixed_stop_loss: ``stop_loss_pct`` (any sign, e.g. 0.05) →
      ``stop_pct`` (abs — the factory re-applies the negative sign)
    - drawdown_breaker: ``max_drawdown_pct`` (positive pct, e.g. 0.15) →
      ``max_drawdown`` (negative)

    Everything else (incl. ``global_stop``) passes through unchanged —
    the UI GlobalRiskConfig already stores constructor-native signs.
    """
    canonical = _RISK_NAME_ALIASES.get(name, name)
    params = dict(params or {})
    if canonical == "fixed_stop_loss" and "stop_loss_pct" in params:
        params["stop_pct"] = abs(params.pop("stop_loss_pct"))
    elif canonical == "drawdown_breaker" and "max_drawdown_pct" in params:
        params["max_drawdown"] = -abs(params.pop("max_drawdown_pct"))
    return canonical, params


def _assemble_risk_policies(
    body_policies: list[dict] | None,
    parsed: dict,
    strategy_type: str,
) -> tuple[list, str]:
    """Assemble RiskPolicy instances for a backtest run (S0-T3).

    Source priority (mirrors factor_weights semantics):
    1. ``body_policies`` explicit (``[{name, params}]``) → ``"body"``
    2. strategy config ``risk_policies`` (list of names) +
       ``risk_policy_params`` (``{name: params}``) → ``"config"``
    3. none → ``"none"`` (empty list)

    Additional rules:
    - DSL strategies are exempt: their risk section is built by
      ``DSLStrategy.build_risk_policies`` in the engine (run.py falls back
      to it when spec.risk_policies is empty) — assembling here too would
      double-apply risk control. Explicit body policies on a DSL strategy
      are rejected (silent ignore would be a dead config).
    - ``config.risk_limits`` (``{max_position_pct, max_gross_leverage}``,
      always written by StrategyBuilder) is merged in as synthesized
      ``position_limit`` / ``leverage_limit`` policies when the resolved
      policy list doesn't already contain them.

    Returns ``(policies, risk_source)``; risk_source ∈ dsl|body|config|none
    and is stamped into the run tags for traceability.

    Raises:
        ValueError: unknown policy name or invalid constructor params —
        caller translates to HTTP 422 so failures never land inside the
        async background job.
    """
    from cquant.riskguard.policies import build_risk_policy

    if strategy_type == "DSL":
        if body_policies is not None:
            raise ValueError(
                "DSL 策略通过 DSL risk 段管理风控，不支持 body.risk_policies "
                "（避免双重风控）；请把风控写进 DSL spec 的 risk 段"
            )
        return [], "dsl"

    entries: list[tuple[str, dict]] = []
    if body_policies is not None:
        for item in body_policies:
            if not isinstance(item, dict) or not item.get("name"):
                raise ValueError(
                    f"risk_policies 元素必须为 {{name, params}} 形状，got: {item!r}"
                )
            entries.append(
                _normalize_risk_policy_entry(str(item["name"]), item.get("params") or {})
            )
        source = "body"
    else:
        cfg_names = parsed.get("risk_policies") or []
        if isinstance(cfg_names, str):
            cfg_names = [cfg_names]
        cfg_params = parsed.get("risk_policy_params") or {}
        for raw in cfg_names:
            if isinstance(raw, dict):
                # legacy/tolerated: config entries may carry inline params
                name, params = str(raw.get("name", "")), raw.get("params") or {}
                if not name:
                    raise ValueError(f"risk_policies 配置项缺少 name: {raw!r}")
            else:
                name, params = str(raw), cfg_params.get(str(raw), {})
            entries.append(_normalize_risk_policy_entry(name, params))
        source = "config" if entries else "none"

    # risk_limits 并入（策略级兜底限制，body/config 路径均生效）
    resolved_names = {name for name, _ in entries}
    risk_limits = parsed.get("risk_limits") or {}
    if risk_limits.get("max_position_pct") is not None and "position_limit" not in resolved_names:
        entries.append(("position_limit", {"max_position_pct": risk_limits["max_position_pct"]}))
        resolved_names.add("position_limit")
    # leverage_limit 仅在构成实际约束（< 1.0）时合成：
    # - UI 默认 1.0 = 「不加杠杆」，对权重和 ≤ 1 的多头策略是结构性
    #   成立的 no-op，合成只会让 pretrade 检查在换仓日双重计数误杀买单；
    # - 用户显式选择 leverage_limit 策略（risk_policies 列表）时不受
    #   此门槛限制，按原样构造。
    max_gross_lev = risk_limits.get("max_gross_leverage")
    if (
        max_gross_lev is not None
        and 0 < max_gross_lev < 1.0
        and "leverage_limit" not in resolved_names
    ):
        entries.append(("leverage_limit", {"max_gross_leverage": max_gross_lev}))

    policies = []
    for name, params in entries:
        try:
            policies.append(build_risk_policy(name, params))
        except ValueError as exc:
            raise ValueError(f"风控策略 '{name}' 构造失败: {exc}") from exc
    return policies, source


@router.post("", status_code=201)
async def create_backtest(
    body: BacktestCreateBody,
    background_tasks: BackgroundTasks,
    catalog: CatalogDep,
) -> dict:
    """触发回测，立即返回 job_id（后台异步执行）。"""
    # Look up strategy config to get top_n / sort_factor if not overridden
    strat_df = catalog.query(
        "SELECT parsed_config FROM meta_strategy_configs WHERE strategy_id = ?",
        [body.strategy_id],
    )
    if strat_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Strategy '{body.strategy_id}' not found")

    parsed = json.loads(strat_df["parsed_config"].item()) if strat_df["parsed_config"].item() else {}

    # ML strategy params: read from strategy config first, then request body
    # （需先于 top_n 解析——下方 max_positions 映射依赖 strategy_type）
    strategy_type = body.strategy_type if body.strategy_type != "StaticTopN" else parsed.get("strategy_type", "StaticTopN")

    # Use strategy config values as defaults, allow overrides from request body.
    # 哨兵语义不变：显式 body.top_n != 10 恒优先。
    if body.top_n != 10:
        top_n = body.top_n
    elif strategy_type in ("IndicatorSignal", "BreakoutPullback") and parsed.get("max_positions"):
        # S0-T5 小接线：这两类策略在 UI 侧配置的是 max_positions（引擎内
        # 持仓上限；run.py 用 spec.top_n 构造 strategy 的 max_positions），
        # 哨兵位上优先取 max_positions，消除「UI 填了最大持仓数但回测
        # 恒用默认 10」的死配置。
        top_n = int(parsed["max_positions"])
    else:
        top_n = parsed.get("top_n", 10)
    sort_factor = body.sort_factor if body.sort_factor != "ret_20d" else (
        parsed.get("factors", ["ret_20d"])[0] if parsed.get("factors") else "ret_20d"
    )

    # MultiFactor weights: strategy config first (UI stores factor_weights
    # here as part of the saved config); an explicit non-None body value
    # overrides for a single run (including {} which is then rejected by
    # validation). None for legacy strategies → engine falls back to the
    # historical {sort_factor: 1.0} behavior.
    cfg_factors = list(parsed.get("factors", []))
    factor_weights_raw = parsed.get("factor_weights")
    if body.factor_weights is not None:
        factor_weights_raw = body.factor_weights
    try:
        factor_weights = _validate_factor_weights(factor_weights_raw, cfg_factors)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # DSL spec: strategy config first (dslToStrategyConfig stores dsl_spec in
    # the saved config); an explicit non-None body value overrides for a
    # single run (same semantics as factor_weights above).
    dsl_spec = body.dsl_spec
    if dsl_spec is None and strategy_type == "DSL":
        dsl_spec = parsed.get("dsl_spec")

    # Request-time DSL validation: reject malformed/missing specs with 400
    # instead of failing asynchronously inside the background job.
    if strategy_type == "DSL":
        if not dsl_spec:
            raise HTTPException(
                status_code=400,
                detail="dsl_spec is required for DSL strategy (in request body or saved strategy config).",
            )
        from pydantic import ValidationError as PydanticValidationError

        from cquant.strategy_dsl.schema import StrategyDSL
        try:
            StrategyDSL.from_dict(dsl_spec)
        except PydanticValidationError as e:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid dsl_spec: {e.errors()[:5]}",
            )

    model_version = body.model_version or parsed.get("model_id", "")
    label_name = body.label_name if body.label_name != "ret_5d" else parsed.get("label_name", "ret_5d")

    # S0-T3: risk policy assembly — body explicit > strategy config > none.
    # DSL exempt (own risk section). Unknown names / bad params → 422 here,
    # never inside the async job.
    try:
        risk_policies, risk_source = _assemble_risk_policies(
            body.risk_policies, parsed, strategy_type
        )
    except ValueError as e:
        logger.warning("risk_policies 装配失败 (strategy=%s): %s", body.strategy_id, e)
        raise HTTPException(status_code=422, detail=str(e))

    # ── One-click ML train+backtest ───────────────────────────────────────────
    # If strategy_type == "MLModelStrategy" and ml_config.train_mode == "new",
    # train the model first and inject model_id into backtest.
    ml_config = body.ml_config
    if strategy_type == "MLModelStrategy" and ml_config and ml_config.train_mode == "new":
        # P1 (fail-closed): one-click ML 训练与 /ml/jobs 同一 horizon 守卫——
        # 未知标签成熟期 / gap_days 不足以隔离成熟期（最坏节假日布局）→
        # 422，不进入训练（安全审查 #3：opt-in 守卫从不生效的跨端点收口）。
        from cquant.api_server.routes.ml import _validate_label_horizon_policy

        try:
            ml_label_horizon = _validate_label_horizon_policy(
                label_name,
                ml_config.label_horizon_trading_days,
                gap_days=ml_config.gap_days,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        # Auto-detect feature_set_version for ML training if not set
        ml_feature_set = body.feature_set_version
        if not ml_feature_set:
            fsv_df = catalog.query(
                "SELECT feature_set_version FROM gold_factor_values "
                "GROUP BY feature_set_version ORDER BY MAX(trade_date) DESC LIMIT 1"
            )
            if not fsv_df.is_empty():
                ml_feature_set = fsv_df["feature_set_version"].item()
        if not ml_feature_set:
            raise HTTPException(
                status_code=422,
                detail="ML train_mode='new' requires feature_set_version. "
                       "Run the factor pipeline first or provide feature_set_version.",
            )

        # Infer feature names from factor values
        factor_df = catalog.query(
            "SELECT DISTINCT factor_name FROM gold_factor_values WHERE feature_set_version = ?",
            [ml_feature_set],
        )
        all_factors = factor_df["factor_name"].to_list() if not factor_df.is_empty() else []
        feature_names = [f for f in all_factors if f != label_name]
        if not feature_names:
            raise HTTPException(
                status_code=422,
                detail=f"No factor values found for feature_set_version='{ml_feature_set}'. "
                       "Run the factor pipeline first.",
            )

        # Load dataset
        from cquant.ml_lab.datasets import MLDataset

        dataset = MLDataset.from_catalog(
            catalog=catalog,
            feature_set_version=ml_feature_set,
            feature_names=feature_names,
            target_name=label_name,
        )

        # Run the ML pipeline synchronously (inside the async endpoint via to_thread)
        from cquant.ml_lab.pipeline import run_ml_prediction_pipeline

        try:
            model_version = await asyncio.to_thread(
                run_ml_prediction_pipeline,
                catalog=catalog,
                features=dataset.data,
                target_col=label_name,
                model_id_prefix=ml_config.model_id_prefix,
                n_splits=ml_config.n_splits,
                gap_days=ml_config.gap_days,
                model_type=ml_config.model_type,
                model_params=ml_config.model_params,
                label_horizon_trading_days=ml_label_horizon,
            )
            logger.info("One-click ML training completed: model_id=%s", model_version)
        except Exception:
            logger.exception("One-click ML training failed")
            raise HTTPException(
                status_code=500,
                detail="ML training failed. Check server logs for details.",
            )
    # ── End one-click ML train+backtest ───────────────────────────────────────

    # MarketNeutral / SectorRotation / Combo params
    short_n = body.short_n if body.short_n != 10 else parsed.get("short_n", 10)
    sector_map = body.sector_map or parsed.get("sector_map", {})
    top_sectors = body.top_sectors if body.top_sectors != 3 else parsed.get("top_sectors", 3)
    top_n_per_sector = body.top_n_per_sector if body.top_n_per_sector != 3 else parsed.get("top_n_per_sector", 3)
    sub_strategy_configs = body.sub_strategy_configs or parsed.get("sub_strategy_configs", [])
    # A2: eager Combo child validation — 400 instead of async job failure
    if strategy_type == "Combo":
        try:
            _validate_sub_strategy_configs(sub_strategy_configs)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    combo_method = body.combo_method if body.combo_method != "equal_weight" else parsed.get("combo_method", "equal_weight")
    custom_weights = body.custom_weights or parsed.get("custom_weights", {}) or {}
    entry_conditions = body.entry_conditions or parsed.get("entry_conditions", [])
    exit_conditions = body.exit_conditions or parsed.get("exit_conditions", [])
    indicator_specs = body.indicator_specs or parsed.get("indicator_specs", [])
    universe_id = _resolve_request_universe(body.universe_id, dsl_spec, parsed)
    # ── S1-T5: idx_* 预设 fail-fast（422）─────────────────────────────────
    # 成分股表 meta_index_constituents 无导入管道，缺失/空时引擎层曾静默
    # 回退全市场。此处请求期显式拒绝（G5），不把「池缺数据」留到异步 job。
    if universe_id.startswith("idx_"):
        from cquant.backtest_vector.universe import UNIVERSE_PRESETS

        _idx_code = UNIVERSE_PRESETS[universe_id]["index_code"]
        try:
            _cnt_df = catalog.query(
                "SELECT COUNT(*) AS n FROM meta_index_constituents "
                "WHERE index_code = ? AND is_current = TRUE",
                [_idx_code],
            )
            _idx_n = int(_cnt_df["n"][0]) if not _cnt_df.is_empty() else 0
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"指数 {_idx_code} 成分股数据未导入——请先执行成分股导入"
                    f"或改用 all/sse/szse（读取 meta_index_constituents 失败: "
                    f"{str(exc)[:150]}）"
                ),
            )
        if _idx_n == 0:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"指数 {_idx_code} 成分股数据未导入"
                    f"（meta_index_constituents 中该指数 0 行）——"
                    f"请先执行成分股导入或改用 all/sse/szse"
                ),
            )
    # ── S0-T4: 自定义股票池双路径装配 ─────────────────────────────────────
    # 路径 1（临时池主路径）：body.custom_asset_ids 显式资产列表，不持久化。
    # body 未显式时继承策略配置的 custom_asset_ids（StrategyBuilder 保存的
    # 自定义池——与 factor_weights 同一 config-priority 语义）。
    # 路径 2（保存池）：universe_id 为 custom_* 前缀 → 引擎从
    # meta_custom_universes 查表解析；此处 fail-fast 校验存在性（404），
    # 不把「池不存在」留到异步 job 里才失败。
    custom_asset_ids: list[str] | None = None
    config_custom_ids = parsed.get("custom_asset_ids")
    if body.custom_asset_ids is not None or config_custom_ids is not None:
        source = (
            "body.custom_asset_ids"
            if body.custom_asset_ids is not None
            else "策略配置 custom_asset_ids"
        )
        raw_ids = (
            body.custom_asset_ids
            if body.custom_asset_ids is not None
            else config_custom_ids
        )
        if not raw_ids:
            raise HTTPException(
                status_code=422,
                detail=f"{source} 不能为空列表——空股票池不会被"
                       f"静默回退全市场，请提供至少一个股票代码",
            )
        if body.universe_id != "all":
            raise HTTPException(
                status_code=422,
                detail=f"custom_asset_ids 与 universe_id('{body.universe_id}') "
                       f"互斥，两者同传语义不明——请只保留其一",
            )
        if parsed.get("universe_id", "all") not in (None, "all"):
            raise HTTPException(
                status_code=422,
                detail=f"custom_asset_ids 与策略配置 universe_id"
                       f"('{parsed.get('universe_id')}') 互斥——请只保留其一",
            )
        dsl_universe_conflict = (dsl_spec or {}).get("universe", "all")
        if dsl_universe_conflict != "all":
            raise HTTPException(
                status_code=422,
                detail=f"custom_asset_ids 与 dsl_spec.universe"
                       f"('{dsl_universe_conflict}') 互斥——请只保留其一",
            )
        # 归一化：strip / 去空 / 保序去重
        seen_ids: set[str] = set()
        custom_asset_ids = []
        for raw_id in raw_ids:
            aid = str(raw_id).strip()
            if aid and aid not in seen_ids:
                seen_ids.add(aid)
                custom_asset_ids.append(aid)
        if not custom_asset_ids:
            raise HTTPException(
                status_code=422,
                detail="custom_asset_ids 解析后为空（全部为空白项）",
            )
        # fail-fast：资产清洗（无行情/指数剔除）在提交时校验，不进异步 job 才报错
        from cquant.backtest_vector.universe import resolve_explicit_assets

        try:
            resolve_explicit_assets(catalog, custom_asset_ids)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        universe_id = "all"  # 引擎按 custom_asset_ids 分支解析，不走预设
    elif universe_id.startswith("custom_"):
        try:
            pool_df = catalog.query(
                "SELECT name FROM meta_custom_universes WHERE universe_id = ?",
                [universe_id],
            )
        except Exception as exc:
            raise HTTPException(
                status_code=404,
                detail=f"自定义股票池 '{universe_id}' 不可用: {exc}",
            )
        if pool_df.is_empty():
            raise HTTPException(
                status_code=404,
                detail=f"自定义股票池 '{universe_id}' 不存在——已拒绝执行，"
                       f"不会静默回退全市场",
            )
    missing_factor_strategy = body.missing_factor_strategy if body.missing_factor_strategy != "fill_0" else parsed.get("missing_factor_handling", "fill_0")
    penalty_per_missing = body.penalty_per_missing if body.penalty_per_missing != 0.5 else parsed.get("penalty_per_missing", 0.5)

    from cquant.backtest_vector.run import BacktestRunSpec

    # S1-T2: 基准来源留痕（default/explicit/none，见 _benchmark_source_tag）
    benchmark_tag = _benchmark_source_tag(body)

    try:
        start = date.fromisoformat(body.start_date)
        end = date.fromisoformat(body.end_date)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"Invalid date format: {e}")

    # OOS split: if train_end_date is set, adjust backtest start to next day
    if body.train_end_date:
        try:
            train_end = date.fromisoformat(body.train_end_date)
            oos_start = date.fromordinal(train_end.toordinal() + 1)
            if oos_start > start:
                start = oos_start
                logger.info("OOS split: adjusted start_date to %s (train_end_date=%s)", start, train_end)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"Invalid train_end_date format: {e}")

    # ── S0-T1: walk-forward 提交预校验（400 快速失败，替代静默空结果）───────
    if body.walk_forward is not None:
        wf = body.walk_forward
        # R3: 未接线字段显式拒绝（禁止死配置）
        if wf.step_days is not None:
            raise HTTPException(
                status_code=400,
                detail="walk_forward.step_days 暂不支持（未接入引擎），请勿设置该字段",
            )
        if wf.purge_window != 0:
            raise HTTPException(
                status_code=400,
                detail="walk_forward.purge_window 暂不支持（未接入引擎），请保持默认值 0",
            )
        if wf.window_type not in ("expanding", "sliding"):
            raise HTTPException(
                status_code=400,
                detail=f"walk_forward.window_type 必须为 'expanding' 或 'sliding'，"
                       f"当前为 '{wf.window_type}'",
            )
        # 交易日切分预校验：按数据集实际交易日数判断区间是否可切分
        # （train_ratio=0.7 与 _run_walk_forward 中的传参保持一致）。
        try:
            from cquant.bt_analyzer.walk_forward_refit import (
                min_required_trading_days,
            )

            n_days_df = catalog.query(
                "SELECT COUNT(DISTINCT trade_date) AS n FROM silver_prices_1d "
                "WHERE trade_date >= ? AND trade_date <= ?",
                [start.isoformat(), end.isoformat()],
            )
            n_trading_days = (
                int(n_days_df["n"][0]) if not n_days_df.is_empty() else 0
            )
            required = min_required_trading_days(
                n_folds=wf.n_splits,
                train_ratio=0.7,
                min_fold_days=20,
                gap_days=wf.gap_days,
            )
        except Exception as exc:  # 预检失败不拦截提交，交给执行期显式报错
            logger.warning("walk-forward precheck failed, deferring to run time: %s", exc)
        else:
            if n_trading_days < required:
                raise HTTPException(
                    status_code=400,
                    detail=f"区间 {start}~{end} 按当前配置"
                           f"（n_folds={wf.n_splits}, min_fold_days=20）不可切分："
                           f"实际 {n_trading_days} 个交易日，至少需要约 {required} 个交易日",
                )

    # Scoring run 校验 + 日期范围截断
    scoring_date_warning: str = ""
    if body.scoring_run_id:
        try:
            scoring_meta = catalog.query(
                "SELECT start_date, end_date, status FROM meta_scoring_runs WHERE run_id = ?",
                [body.scoring_run_id],
            )
            if scoring_meta.is_empty():
                raise HTTPException(
                    status_code=404,
                    detail=f"打分任务 '{body.scoring_run_id}' 不存在",
                )
            scoring_status = scoring_meta["status"][0]
            if scoring_status != "completed":
                raise HTTPException(
                    status_code=422,
                    detail=f"打分任务 '{body.scoring_run_id}' 尚未完成（当前状态: {scoring_status}），"
                           f"请等待打分完成后再提交回测",
                )
            s_start = str(scoring_meta["start_date"].item()).split()[0]
            s_end = str(scoring_meta["end_date"].item()).split()[0]
            bt_start = body.start_date
            bt_end = body.end_date
            effective_start = max(bt_start, s_start)
            effective_end = min(bt_end, s_end)
            if effective_start > effective_end:
                raise HTTPException(
                    status_code=400,
                    detail=f"回测日期范围 ({bt_start}~{bt_end}) 与打分结果范围 ({s_start}~{s_end}) 无交集",
                )
            if effective_start != bt_start or effective_end != bt_end:
                scoring_date_warning = (
                    f"回测范围已截断为 {effective_start}~{effective_end}（受打分数据范围限制）"
                )
                body = body.model_copy(update={
                    "start_date": effective_start,
                    "end_date": effective_end,
                })
                # Re-parse start/end so BacktestRunSpec receives truncated dates
                start = date.fromisoformat(effective_start)
                end = date.fromisoformat(effective_end)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Failed to check scoring date range: %s", e)

    # Auto-detect feature_set_version if not provided
    feature_set_version = body.feature_set_version
    if not feature_set_version:
        fsv_df = catalog.query(
            "SELECT feature_set_version FROM gold_factor_values "
            "GROUP BY feature_set_version ORDER BY MAX(trade_date) DESC LIMIT 1"
        )
        if not fsv_df.is_empty():
            feature_set_version = fsv_df["feature_set_version"].item()

    # ── P3-6: regime indicator coverage precheck (warn, not gate) ─────────────
    # DSL 策略含 regime 段时同步预检指标覆盖；任何预检异常都不得阻断创建。
    regime_warnings: list[str] = []
    has_regime = bool(dsl_spec and dsl_spec.get("regime"))
    if has_regime:
        try:
            from cquant.api_server.routes.indicator_coverage import (
                check_regime_indicator_coverage,
            )
            regime_warnings = check_regime_indicator_coverage(
                catalog,
                (dsl_spec or {}).get("regime", {}).get("indicators") or {},
                start,
                end,
            )
        except Exception as exc:  # pragma: no cover - defensive, warn-level
            logger.warning("regime indicator coverage precheck failed: %s", exc)
            regime_warnings = []

    spec = BacktestRunSpec(
        dataset_version=body.dataset_version,
        strategy_id=body.strategy_id,
        start_date=start,
        end_date=end,
        feature_set_version=feature_set_version,
        top_n=top_n,
        sort_factor=sort_factor,
        tags={
            **parsed.get("risk_limits", {}),
            "rebalance_frequency": body.rebalance_frequency,
            # S0-T3: risk 来源留痕（dsl=DSL risk 段 / body=请求显式 /
            # config=策略配置装配 / none=无风控）——回测可复现性前提
            "risk_source": risk_source,
            # S1-T2: 基准来源留痕（default/explicit/none；缺数据另记
            # benchmark_data=missing，由 runner 落盘）
            "benchmark": benchmark_tag,
            **_build_universe_tags(universe_id, dsl_spec),
            # S0-T4: 临时池留痕——universe_id 固定 "all" 无信息量，
            # 覆写为显式资产数（回测可复现性）
            **(
                {"universe_resolved": f"custom_asset_ids(n={len(custom_asset_ids)})"}
                if custom_asset_ids
                else {}
            ),
        },
        strategy_type=strategy_type,
        model_version=model_version,
        label_name=label_name,
        walk_forward=body.walk_forward,
        short_n=short_n,
        sector_map=sector_map,
        top_sectors=top_sectors,
        top_n_per_sector=top_n_per_sector,
        sub_strategy_configs=sub_strategy_configs,
        combo_method=combo_method,
        custom_weights=custom_weights,
        entry_conditions=entry_conditions,
        exit_conditions=exit_conditions,
        indicator_specs=indicator_specs,
        universe_id=universe_id,
        custom_asset_ids=custom_asset_ids,
        benchmark_asset_id=body.benchmark_asset_id,
        scoring_run_id=body.scoring_run_id,
        missing_factor_strategy=missing_factor_strategy,
        penalty_per_missing=penalty_per_missing,
        breakout_config=body.breakout_config or parsed.get("breakout_config", {}),
        factor_weights=factor_weights,
        dsl_spec=dsl_spec or {},
        rebalance_frequency=body.rebalance_frequency,
        risk_policies=risk_policies,
    )

    _ensure_schema_extensions(catalog)
    _ensure_job_table(catalog)
    job_id = str(uuid.uuid4())
    _save_job(catalog, job_id, job_type="backtest", status="running")

    def _run_job() -> None:
        # P5: cooperative cancel + staged progress. The cancel event lives in
        # the job registry (created by run_job_async before this body starts);
        # engine/fill day-loop checkpoints raise JobCancelledError which must
        # propagate (handled + persisted by run_job_async).
        spec.cancel_event = get_job_cancel_event(job_id)
        spec.stage_cb = lambda stage: set_job_stage(job_id, stage)
        set_job_stage(job_id, "loading")
        try:
            run_id = _run_backtest(catalog, spec)
            set_job_stage(job_id, "persisting")
            if not _terminal_reason_set(job_id):
                _save_job(catalog, job_id, "backtest", "completed", run_id=run_id)
            # Auto-trigger overfitting analysis after successful backtest
            try:
                set_job_stage(job_id, "analyzing")
                from cquant.bt_analyzer.run import (
                    AnalysisRunner,
                    AnalysisRunSpec,
                    load_result,
                )
                runner = AnalysisRunner(catalog)
                runner.run(
                    load_result(run_id, catalog),
                    AnalysisRunSpec(backtest_run_id=run_id),
                )
                logger.info("Auto-analysis completed for run %s", run_id)
            except JobCancelledError:
                raise
            except Exception as analysis_exc:
                # Annotate the failure in the job record's error field, but keep
                # the backtest's completed status — the backtest itself succeeded
                # and its run_id is valid; only the follow-up analysis failed.
                logger.exception("Auto-analysis failed for run %s", run_id)
                _save_job(
                    catalog, job_id, "backtest", "completed", run_id=run_id,
                    error=(
                        f"Backtest completed (run_id={run_id}) but auto-analysis "
                        f"failed: {str(analysis_exc)[:200]}"
                    ),
                )
        except JobCancelledError:
            # 取消/超时——run_job_async 负责终态持久化（诊断优先：已写产物保留）
            raise
        except Exception as exc:
            logger.exception("Backtest job %s failed", job_id)
            _save_job(catalog, job_id, "backtest", "failed", error=f"Backtest failed: {str(exc)[:200]}")

    background_tasks.add_task(run_job_async, _run_job, job_id=job_id, job_type="backtest", catalog=catalog)
    resp: dict[str, Any] = {"job_id": job_id, "strategy_id": body.strategy_id, "status": "running", "warning": scoring_date_warning}
    # P3-6: warnings 仅在 dsl_spec 含 regime 段时出现（可能为空列表）；
    # 非 DSL / 无 regime 创建路径响应零变化。
    if has_regime:
        resp["warnings"] = regime_warnings
    return resp


@router.get("/jobs/{job_id}")
async def get_job_status(job_id: str, catalog: CatalogDep) -> dict:
    """查询回测任务运行状态。

    Returns {job_id, status: running|completed|failed, run_id: str|None, error: str|None}
    P5: running 时额外附带 job 注册表的实时进度（stage / elapsed_s /
    cancel_requested / stage_history），供前端展示「当前阶段+已用时」。
    """
    _ensure_job_table(catalog)
    job = _load_job(catalog, job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    progress = get_job_progress(job_id)
    if progress is not None and job.get("status") == "running":
        job["stage"] = progress["stage"]
        job["elapsed_s"] = progress["elapsed_s"]
        job["cancel_requested"] = progress["cancel_requested"]
        job["stage_history"] = progress["stage_history"]
    return {"job_id": job_id, **job}


@router.get("")
async def list_backtests(
    catalog: CatalogDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    status: str = "",
    engine: str = "",
    strategy_id: str = "",
    start_date: str = "",
    end_date: str = "",
    sort_by: str = "started_at",
    sort_order: str = "desc",
) -> dict:
    """List backtest runs, including in-flight jobs from _api_jobs."""
    _ensure_job_table(catalog)

    # Build dynamic WHERE clauses for non-empty filters
    conditions = []
    params: list = []
    if status:
        conditions.append("status = ?")
        params.append(status)
    if engine:
        conditions.append("engine = ?")
        params.append(engine)
    if strategy_id:
        conditions.append("strategy_id = ?")
        params.append(strategy_id)
    if start_date:
        conditions.append("started_at >= ?")
        params.append(start_date)
    if end_date:
        # Ensure end_date covers the full day (handle both YYYY-MM-DD and full datetime)
        end_ts = end_date if "T" in end_date else end_date + "T23:59:59"
        conditions.append("started_at <= ?")
        params.append(end_ts)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    # Validate sort column to prevent SQL injection
    # Metric columns are resolved from on-disk JSON files, not from SQL
    _METRIC_SORTS = {"sharpe_ratio", "total_return", "max_drawdown"}
    allowed_sorts = {"started_at", "strategy_id", "status", "engine", "completed_at"} | _METRIC_SORTS
    sort_col = sort_by if sort_by in allowed_sorts else "started_at"
    sort_dir = "ASC" if sort_order.lower() == "asc" else "DESC"

    # 1. Normal backtest list from gold_backtest_runs
    total_df = catalog.query(
        f"SELECT COUNT(*) as cnt FROM gold_backtest_runs {where}", params
    )
    total = total_df["cnt"].item() if not total_df.is_empty() else 0

    if sort_col in _METRIC_SORTS:
        # Metric-based sorting: load all matching runs, resolve metrics from disk, sort in Python
        df = catalog.query(
            f"SELECT run_id, engine, strategy_id, dataset_version, started_at, "
            f"completed_at, status FROM gold_backtest_runs {where}",
            params,
        )
        all_runs = df.to_dicts()

        # Enrich with metric values from on-disk JSON files
        _metric_vals: dict[str, float | None] = {}
        for row in all_runs:
            rid = row["run_id"]
            mpath = _safe_metrics_path(rid)
            if mpath and mpath.exists():
                try:
                    m = json.loads(mpath.read_text())
                    raw = m.get(sort_col)
                    _metric_vals[rid] = float(raw) if raw is not None else None
                except (json.JSONDecodeError, ValueError, TypeError):
                    _metric_vals[rid] = None
            else:
                _metric_vals[rid] = None

        reverse = sort_dir == "DESC"
        # Sort non-null by metric value; nulls always last regardless of direction
        non_null = [r for r in all_runs if _metric_vals.get(r["run_id"]) is not None]
        nulls = [r for r in all_runs if _metric_vals.get(r["run_id"]) is None]
        # (Q1: non_null 已过滤 None —— mypy 无法跨 dict.get 收窄，ignore 带码。)
        non_null.sort(
            key=lambda r: _metric_vals[r["run_id"]],  # type: ignore[return-value, arg-type]
            reverse=reverse,
        )
        all_runs = non_null + nulls

        items = all_runs[offset: offset + limit]
    else:
        df = catalog.query(
            f"SELECT run_id, engine, strategy_id, dataset_version, started_at, "
            f"completed_at, status FROM gold_backtest_runs {where} "
            f"ORDER BY {sort_col} {sort_dir} LIMIT ? OFFSET ?",
            params + [limit, offset],
        )
        items = df.to_dicts()

    # 2. Running/pending jobs from _api_jobs (always count for total; merge items only on first page)
    running_df = catalog.query(
        "SELECT job_id, status, created_at, error, run_id "
        "FROM _api_jobs "
        "WHERE job_type = 'backtest' AND status IN ('running', 'pending')"
    )
    running_rows = running_df.to_dicts() if not running_df.is_empty() else []
    if offset == 0 and running_rows:
        existing_run_ids = {item.get("run_id") for item in items}
        for row in running_rows:
            if row.get("run_id") and row["run_id"] in existing_run_ids:
                continue
            items.insert(0, {
                "run_id": row.get("run_id") or row["job_id"],
                "engine": "",
                "strategy_id": "",
                "dataset_version": "",
                "started_at": _job_ts(row.get("created_at")),
                "completed_at": None,
                "status": row["status"],
                "error": row.get("error"),
                "is_running_job": True,  # W-3: flag for frontend to disable detail navigation
            })
    total += len(running_rows)

    return {"items": items, "total": total}


@router.get("/compare")
async def compare_backtests(run_ids: str, catalog: CatalogDep) -> dict:
    """批量获取多个回测的关键指标和净值曲线，用于横向对比。

    Args:
        run_ids: 逗号分隔的 run_id，最多 6 个
    """
    ids = [r.strip() for r in run_ids.split(",") if r.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="run_ids 不能为空")
    if len(ids) > 6:
        raise HTTPException(status_code=400, detail="最多同时对比 6 个回测")

    # 批量查询所有 run 的元数据 — 1 次 DB 查询
    in_ph = ",".join(["?" for _ in ids])
    runs_df = catalog.query(
        f"SELECT run_id, strategy_id, engine, status, started_at, dataset_version "
        f"FROM gold_backtest_runs WHERE run_id IN ({in_ph})",
        ids,
    )
    runs_by_id = {r["run_id"]: r for r in runs_df.to_dicts()}

    # 批量查询所有 run 的净值快照 — 1 次 DB 查询
    snaps_df = catalog.query(
        f"SELECT run_id, trade_date, nav FROM gold_portfolio_snapshots "
        f"WHERE run_id IN ({in_ph}) ORDER BY run_id, trade_date",
        ids,
    )
    snaps_by_run: dict[str, list[dict]] = {}
    for row in snaps_df.to_dicts():
        snaps_by_run.setdefault(row["run_id"], []).append(
            {"date": str(row["trade_date"]), "nav": float(row["nav"])}
        )

    # 从磁盘加载指标（无法批量，但是纯 I/O）
    results = []
    for run_id in ids:
        run_info = runs_by_id.get(run_id)
        if not run_info:
            continue

        metrics: dict = {}
        metrics_path = _safe_metrics_path(run_id)
        if metrics_path and metrics_path.exists():
            try:
                metrics = json.loads(metrics_path.read_text())
            except Exception:
                pass

        results.append({
            "run_id": run_id,
            "strategy_id": run_info.get("strategy_id", ""),
            "engine": run_info.get("engine", ""),
            "status": run_info.get("status", ""),
            "started_at": str(run_info.get("started_at", "")),
            "dataset_version": run_info.get("dataset_version", ""),
            "metrics": metrics,
            "nav_series": snaps_by_run.get(run_id, []),
        })

    return {"runs": results}


class StatisticalTestBody(BaseModel):
    """Request body for statistical significance test between backtests."""
    backtest_ids: list[str]
    test_type: str = "psr_diff"  # "psr_diff" | "bootstrap" | "mcs"
    confidence: float = Field(default=0.95, ge=0.5, le=0.999)
    block_size: int | None = Field(default=None, ge=1, description="Block size for block bootstrap (auto if omitted)")


@router.post("/compare/statistical-test")
async def statistical_test(
    body: StatisticalTestBody,
    catalog: CatalogDep,
) -> dict:
    """Run statistical significance test between backtests.

    Compares return distributions of multiple backtests using one of:
    - psr_diff: Jobson & Korkie (1981) Sharpe ratio difference test
    - bootstrap: Bootstrap confidence interval for Sharpe difference
    - mcs: Model Confidence Set to identify statistically best strategies

    Args:
        body: backtest_ids (2-6 run IDs), test_type, confidence level.
    """
    import numpy as np

    if len(body.backtest_ids) < 2:
        raise HTTPException(status_code=400, detail="At least 2 backtest IDs required")
    if len(body.backtest_ids) > 6:
        raise HTTPException(status_code=400, detail="Maximum 6 backtests for comparison")
    if body.test_type not in ("psr_diff", "bootstrap", "mcs"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid test_type '{body.test_type}'. Use: psr_diff, bootstrap, mcs",
        )

    # Validate UUIDs
    for bid in body.backtest_ids:
        if not _UUID_RE.match(bid):
            raise HTTPException(status_code=400, detail=f"Invalid backtest ID format: '{bid}'")

    # Load returns for each backtest
    in_ph = ",".join(["?" for _ in body.backtest_ids])
    returns_df = catalog.query(
        f"SELECT run_id, portfolio_return FROM gold_portfolio_snapshots "
        f"WHERE run_id IN ({in_ph}) ORDER BY run_id, trade_date",
        body.backtest_ids,
    )
    if returns_df.is_empty():
        raise HTTPException(status_code=404, detail="No return data found for provided backtest IDs")

    # Q1: 注解修正 —— 值先聚合为 list[float]（下方才转 np.ndarray，原注解颠倒）。
    returns_by_run: dict[str, list[float]] = {}
    for row in returns_df.to_dicts():
        returns_by_run.setdefault(row["run_id"], []).append(float(row["portfolio_return"]))

    # Convert to numpy arrays, preserving order from request
    returns_arrays = []
    valid_ids = []
    for bid in body.backtest_ids:
        arr = returns_by_run.get(bid)
        if arr and len(arr) >= 2:
            returns_arrays.append(np.array(arr))
            valid_ids.append(bid)

    if len(returns_arrays) < 2:
        raise HTTPException(status_code=422, detail="Need at least 2 backtests with sufficient return data")

    from cquant.bt_analyzer.statistical_tests import (
        bootstrap_test,
        mcs_test,
        psr_difference,
    )

    if body.test_type == "psr_diff":
        if len(valid_ids) != 2:
            raise HTTPException(
                status_code=422,
                detail="psr_diff test requires exactly 2 backtests",
            )
        result = psr_difference(returns_arrays[0], returns_arrays[1])
        return {
            "test_type": "psr_diff",
            "backtest_ids": valid_ids,
            "result": result,
        }

    elif body.test_type == "bootstrap":
        if len(valid_ids) != 2:
            raise HTTPException(
                status_code=422,
                detail="bootstrap test requires exactly 2 backtests",
            )
        result = bootstrap_test(returns_arrays[0], returns_arrays[1], block_size=body.block_size)
        return {
            "test_type": "bootstrap",
            "backtest_ids": valid_ids,
            "result": result,
        }

    else:  # mcs
        result = mcs_test(returns_arrays, confidence=body.confidence)
        # Map indices back to run IDs
        for r in result["results"]:
            r["run_id"] = valid_ids[r["index"]]
        return {
            "test_type": "mcs",
            "backtest_ids": valid_ids,
            "result": result,
        }


@router.get("/best-recent")
async def best_recent_backtest(catalog: CatalogDep, days: int = 7) -> dict:
    """返回最近 N 天 Sharpe 最高的已完成回测摘要（用于 Dashboard）。"""
    days = max(1, min(365, int(days)))

    cutoff = f"CURRENT_DATE - INTERVAL '{days} days'"
    df = catalog.query(
        f"SELECT run_id, strategy_id, started_at FROM gold_backtest_runs "
        f"WHERE status = 'completed' AND started_at >= {cutoff} "
        f"ORDER BY started_at DESC LIMIT 20"
    )
    if df.is_empty():
        return {"run_id": None, "strategy_id": None, "sharpe": None, "max_drawdown": None, "cagr": None}

    best = None
    best_sharpe = float('-inf')
    for row in df.to_dicts():
        mpath = _safe_metrics_path(row["run_id"])
        if not mpath or not mpath.exists():
            continue
        try:
            m = json.loads(mpath.read_text())
        except Exception:
            continue
        s = m.get("sharpe_ratio")
        if s is not None and float(s) > best_sharpe:
            best_sharpe = float(s)
            best = {
                "run_id": row["run_id"],
                "strategy_id": row["strategy_id"],
                "sharpe": round(float(s), 3),
                "max_drawdown": round(float(m.get("max_drawdown") or 0) * 100, 2),
                "cagr": round(float(m.get("cagr") or 0) * 100, 2),
            }

    return best or {"run_id": None, "strategy_id": None, "sharpe": None, "max_drawdown": None, "cagr": None}


def _infer_strategy_type(catalog: Catalog, strategy_id: str) -> str:
    """Fallback strategy_type lookup from meta_strategy_configs (legacy runs)."""
    if not strategy_id:
        return ""
    try:
        df = catalog.query(
            "SELECT parsed_config FROM meta_strategy_configs WHERE strategy_id = ?",
            [strategy_id],
        )
        if df.is_empty() or df["parsed_config"].item() is None:
            return ""
        parsed = json.loads(df["parsed_config"].item())
        return parsed.get("strategy_type", "") or ""
    except Exception:
        return ""


@router.get("/{run_id}")
async def get_backtest(run_id: str, catalog: CatalogDep) -> dict:
    """Get a specific backtest run with metrics."""
    df = catalog.query(
        "SELECT * FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    result = df.to_dicts()[0]

    # strategy_type: persisted on the run row for new runs; for pre-migration
    # runs fall back to the saved strategy config (ML tabs in the UI depend
    # on this field).
    if not result.get("strategy_type"):
        result["strategy_type"] = _infer_strategy_type(
            catalog, result.get("strategy_id", "")
        )

    # Load metrics from artifacts file (offload to thread to avoid blocking event loop)
    metrics_path = _safe_metrics_path(run_id)
    if metrics_path and metrics_path.exists():
        try:
            result["metrics"] = await asyncio.to_thread(_load_metrics, metrics_path)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load metrics for run %s: %s", run_id, e)
            result["metrics"] = {}
    else:
        result["metrics"] = {}

    # S2-T3: tags.external_indicators → 结构化 external_indicators 字段
    # 回传（tags 原样保留）。旧 run / 无引用 / tags 损坏 → 字段缺席，
    # 前端锚点位退化显示 —，绝不让审计解析错误 500 detail 端点（G5）。
    tags_obj: dict | None = None
    raw_tags = result.get("tags")
    if isinstance(raw_tags, dict):
        tags_obj = raw_tags
    elif isinstance(raw_tags, str) and raw_tags.strip():
        try:
            parsed_tags = json.loads(raw_tags)
            tags_obj = parsed_tags if isinstance(parsed_tags, dict) else None
        except json.JSONDecodeError:
            logger.warning("Run %s has malformed tags JSON, skipping", run_id)
    if tags_obj and isinstance(tags_obj.get("external_indicators"), dict):
        result["external_indicators"] = [
            {"key": key, **(meta if isinstance(meta, dict) else {})}
            for key, meta in sorted(tags_obj["external_indicators"].items())
        ]

    return result


class AnalysisTriggerBody(BaseModel):
    """Request body for triggering overfitting analysis."""
    embargo_days: int = Field(default=0, ge=0, le=365)


@router.post("/{run_id}/analyze")
async def trigger_analysis(
    run_id: str,
    background_tasks: BackgroundTasks,
    catalog: CatalogDep,
    body: AnalysisTriggerBody | None = None,
) -> dict:
    """触发指定回测的过拟合分析（后台异步执行）。

    分析结果写入 gold_bt_analysis_runs。
    通过 GET /backtests/{run_id}/analysis 查看结果。
    """
    # 验证回测存在且已完成
    df = catalog.query(
        "SELECT run_id, status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")
    if df["status"][0] != "completed":
        raise HTTPException(status_code=422, detail="Only completed backtests can be analyzed")

    embargo_days = body.embargo_days if body else 0

    _ensure_job_table(catalog)
    job_id = str(uuid.uuid4())
    _save_job(catalog, job_id, job_type="analysis", status="running")

    def _run_analysis() -> None:
        set_job_stage(job_id, "analyzing")
        try:
            from cquant.bt_analyzer.run import (
                AnalysisRunner,
                AnalysisRunSpec,
                load_result,
            )
            # Reconstruct the BacktestResult from persisted artifacts and pass
            # it separately from the AnalysisRunSpec — the runner signature is
            # run(result: BacktestResult, spec: AnalysisRunSpec).
            result = load_result(run_id, catalog)
            runner = AnalysisRunner(catalog)
            report = runner.run(result, AnalysisRunSpec(
                backtest_run_id=run_id,
                embargo_days=embargo_days,
            ))
            if not _terminal_reason_set(job_id):
                _save_job(catalog, job_id, "analysis", "completed", run_id=report.analysis_run_id)
        except JobCancelledError:
            raise  # P5: 终态由 run_job_async 持久化
        except Exception as exc:
            logger.exception("Analysis job %s failed", job_id)
            _save_job(catalog, job_id, "analysis", "failed", run_id=run_id, error=f"Analysis failed: {str(exc)[:200]}")

    background_tasks.add_task(run_job_async, _run_analysis, job_id=job_id, job_type="analysis", catalog=catalog)
    return {"job_id": job_id, "run_id": run_id, "status": "running"}


@router.get("/{run_id}/analysis", response_model=None)
async def get_backtest_analysis(run_id: str, catalog: CatalogDep) -> dict | JSONResponse:
    """Get post-backtest analysis report for a run."""
    df = catalog.query(
        "SELECT * FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No analysis found for run '{run_id}'")
    return df.to_dicts()[0]


@router.get("/{run_id}/attribution", response_model=None)
async def get_backtest_attribution(run_id: str, catalog: CatalogDep) -> dict | JSONResponse:
    """Get Brinson attribution for the latest analysis run of a backtest.

    三态 404（body 为 ``{"reason": ...}``，按判定顺序逐级）：
    - ``run_not_found``   — gold_backtest_runs 无此 run
    - ``no_analysis_run`` — run 存在但无分析记录
    - ``no_attribution``  — 最新 analysis run 无归因行（无 benchmark / 无行业
      映射时分析器不产归因）；旧数据 daily_json / sector_details_json 畸形
      亦按此态降级（log warning，绝不 500）。
    """
    run_df = catalog.query(
        "SELECT run_id FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if run_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "run_not_found"})

    analysis_df = catalog.query(
        "SELECT analysis_run_id FROM gold_bt_analysis_runs "
        "WHERE backtest_run_id = ? ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if analysis_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "no_analysis_run"})

    analysis_run_id = analysis_df["analysis_run_id"][0]
    attr_df = catalog.query(
        "SELECT * FROM gold_bt_attribution WHERE analysis_run_id = ?",
        [analysis_run_id],
    )
    if attr_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "no_attribution"})

    row = attr_df.to_dicts()[0]

    def _parse_json_column(raw: Any, column: str) -> list | dict | None:  # noqa: ANN401 — DuckDB JSON 列读出 str/list/dict/None
        # 旧数据畸形 JSON → 按 no_attribution 降级（防御性解析，不许 500）
        if raw is None:
            return []
        if isinstance(raw, (list, dict)):
            return raw
        try:
            return json.loads(str(raw))
        except (ValueError, TypeError):
            logger.warning(
                "Malformed %s for analysis run %s — treating as no_attribution",
                column, analysis_run_id,
            )
            return None

    periods = _parse_json_column(row.get("daily_json"), "daily_json")
    sectors_raw = _parse_json_column(row.get("sector_details_json"), "sector_details_json")
    if periods is None or sectors_raw is None:
        return JSONResponse(status_code=404, content={"reason": "no_attribution"})
    # sector_details 持久化为 {sector: metrics} 对象；列表化便于前端渲染
    sectors = (
        [{"sector": name, **metrics} for name, metrics in sorted(sectors_raw.items())]
        if isinstance(sectors_raw, dict)
        else sectors_raw
    )

    return {
        "analysis_run_id": analysis_run_id,
        "summary": {
            "total_return": row.get("total_return"),
            "benchmark_return": row.get("benchmark_return"),
            "active_return": row.get("active_return"),
            "allocation": row.get("allocation_effect"),
            "selection": row.get("selection_effect"),
            "interaction": row.get("interaction_effect"),
        },
        "periods": periods,
        "sectors": sectors,
    }


#: Strategy types whose runs can carry gold_bt_signal_details rows (B2).
#: StaticTopN / ML / neutral etc. never expose per-factor score detail.
# CompositeStrategy (Combo) 不在此列：它不产出 last_score_detail 分项，
# 白名单它会让每个 Combo 回测都 404 且提示误导（B1/B2 评审 I1）。
_SIGNAL_DETAIL_STRATEGY_TYPES = {"DSL", "MultiFactor"}


@router.get("/{run_id}/signals", response_model=None)
async def get_backtest_signals(
    run_id: str,
    catalog: CatalogDep,
    date: str | None = Query(default=None),
    page: int = Query(default=0, ge=0),
    page_size: int = Query(default=50, ge=1, le=500),
) -> dict | JSONResponse:
    """Get per-rebalance signal details for a backtest run (B2).

    双语义（``date`` 参数二态）：
    - 无 ``date``  → 调仓日列表 ``{dates: [...], total}``（DISTINCT
      trade_date，只取自 gold_bt_signal_details 本表——数据自洽）。
    - 有 ``date``  → 该日明细 ``{items, total, page, page_size}``，rank
      升序、NULL rank 最后；``factor_scores_json`` 解析为 dict（畸形
      JSON 降级为 ``{}`` 并 log warning，绝不 500）。

    404 判定顺序（body 为 ``{"reason": ...}``）：
    - ``run_not_found``            — gold_backtest_runs 无此 run
    - ``unsupported_strategy_type`` — run 的 strategy_type 不在
      DSL/MultiFactor/Combo 白名单（先查类型再查明细行）
    - ``no_signal_details``        — 类型支持但明细表无行（旧 run / 落盘失败）
    """
    run_df = catalog.query(
        "SELECT strategy_type, strategy_id FROM gold_backtest_runs "
        "WHERE run_id = ?",
        [run_id],
    )
    if run_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "run_not_found"})

    strategy_type = run_df["strategy_type"][0] or ""
    if not strategy_type:
        # Pre-migration runs: fall back to the saved strategy config
        # (same precedence as get_backtest).
        strategy_type = _infer_strategy_type(catalog, run_df["strategy_id"][0] or "")
    if strategy_type not in _SIGNAL_DETAIL_STRATEGY_TYPES:
        return JSONResponse(
            status_code=404, content={"reason": "unsupported_strategy_type"}
        )

    if date is None:
        dates_df = catalog.query(
            "SELECT DISTINCT trade_date FROM gold_bt_signal_details "
            "WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )
        if dates_df.is_empty():
            return JSONResponse(status_code=404, content={"reason": "no_signal_details"})
        dates = [str(d) for d in dates_df["trade_date"].to_list()]
        return {"dates": dates, "total": len(dates)}

    count_df = catalog.query(
        "SELECT COUNT(*) AS cnt FROM gold_bt_signal_details "
        "WHERE run_id = ? AND trade_date = ?",
        [run_id, date],
    )
    total = count_df["cnt"].item() if not count_df.is_empty() else 0
    if total == 0:
        # 明细表完全无行 → no_signal_details；有其他日期行但本日无数据 → 空列表
        any_df = catalog.query(
            "SELECT 1 AS one FROM gold_bt_signal_details WHERE run_id = ? LIMIT 1",
            [run_id],
        )
        if any_df.is_empty():
            return JSONResponse(status_code=404, content={"reason": "no_signal_details"})
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    df = catalog.query(
        "SELECT asset_id, score, rank, action, prev_weight, new_weight, "
        "factor_scores_json FROM gold_bt_signal_details "
        "WHERE run_id = ? AND trade_date = ? "
        "ORDER BY rank ASC NULLS LAST LIMIT ? OFFSET ?",
        [run_id, date, page_size, page * page_size],
    )

    def _parse_factor_scores(raw: Any) -> dict:  # noqa: ANN401 — 同上：畸形 JSON 防御性解析入参
        # 防御性解析：畸形 JSON → {}（log warning，不许 500）
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            parsed = json.loads(str(raw))
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            logger.warning(
                "Malformed factor_scores_json for run %s %s — returning {}",
                run_id, date,
            )
            return {}

    items = [
        {
            "asset_id": row["asset_id"],
            "score": row["score"],
            "rank": row["rank"],
            "action": row["action"],
            "prev_weight": row["prev_weight"],
            "new_weight": row["new_weight"],
            "factor_scores": _parse_factor_scores(row["factor_scores_json"]),
        }
        for row in df.iter_rows(named=True)
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/{run_id}/positions-series", response_model=None)
async def get_backtest_positions_series(
    run_id: str,
    catalog: CatalogDep,
    metric: str = Query(default="weight", pattern="^(weight|industry)$"),
    top_n: int = Query(default=10, ge=1, le=50),
) -> dict | JSONResponse:
    """Get point-in-time positions as a date-ordered series for charting (B4b).

    双 metric 形态（trade_date 升序）：
    - ``weight``   → ``{series: [{trade_date, positions:
      [{asset_id, weight, industry}]}]}``；每日按权重取 Top ``top_n``，其余
      合并为 ``asset_id: "__other__"``（weight = 余量和，industry = None）。
      industry 经 silver_assets 左连接；无映射 → None。
    - ``industry`` → ``{series: [{trade_date, weights: {industry: sum}}]}``
      按行业求和的堆叠序列；空 industry / 无映射统一归 ``'未知'``
      （后端归一，前端 i18n 展示）。

    .. note::
        真实库 silver_assets.industry 抽查（B4b-0, 2026-10-05）：非空率
        100%（6977/6977），但取值是上市板块（Main/BSE/ChiNext/STAR）而非
        真实行业分类——industry 形态当前只能按板块粒度展示。

    404 判定顺序（body 为 ``{"reason": ...}``）：
    - ``run_not_found``    — gold_backtest_runs 无此 run
    - ``no_position_data`` — run 存在但 gold_positions 无行（旧 run）
    """
    run_df = catalog.query(
        "SELECT run_id FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if run_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "run_not_found"})

    pos_df = catalog.query(
        "SELECT p.trade_date AS trade_date, p.asset_id AS asset_id, "
        "       p.weight AS weight, a.industry AS industry "
        "FROM gold_positions p "
        "LEFT JOIN silver_assets a ON p.asset_id = a.asset_id "
        "WHERE p.run_id = ? ORDER BY p.trade_date ASC, p.weight DESC",
        [run_id],
    )
    if pos_df.is_empty():
        return JSONResponse(status_code=404, content={"reason": "no_position_data"})

    # Group rows by trade_date (query already sorts by date asc, weight desc)
    by_date: dict[str, list[dict]] = {}
    for row in pos_df.iter_rows(named=True):
        date_key = str(row["trade_date"])
        by_date.setdefault(date_key, []).append(row)

    series: list[dict] = []
    if metric == "weight":
        for date_key, rows in by_date.items():
            positions = [
                {
                    "asset_id": row["asset_id"],
                    "weight": (
                        float(row["weight"]) if row["weight"] is not None else None
                    ),
                    "industry": row["industry"],
                }
                for row in rows[:top_n]
            ]
            rest = rows[top_n:]
            if rest:
                other_weight = sum(
                    float(r["weight"]) for r in rest if r["weight"] is not None
                )
                positions.append(
                    {"asset_id": "__other__", "weight": other_weight, "industry": None}
                )
            series.append({"trade_date": date_key, "positions": positions})
    else:  # industry
        for date_key, rows in by_date.items():
            weights: dict[str, float] = {}
            for row in rows:
                industry = row["industry"] or "未知"
                w = float(row["weight"]) if row["weight"] is not None else 0.0
                weights[industry] = weights.get(industry, 0.0) + w
            series.append({"trade_date": date_key, "weights": weights})

    return {"run_id": run_id, "metric": metric, "top_n": top_n, "series": series}


@router.get("/{run_id}/risk")
async def get_backtest_risk(run_id: str, catalog: CatalogDep, limit: int = 20) -> dict:
    """Get risk snapshots for a backtest run."""
    df = catalog.query(
        "SELECT * FROM gold_risk_snapshots WHERE run_id = ? "
        "ORDER BY snapshot_ts DESC LIMIT ?",
        [run_id, limit],
    )
    return {"items": df.to_dicts(), "total": df.height}


@router.get("/{run_id}/risk-rolling")
async def get_risk_rolling(
    run_id: str,
    catalog: CatalogDep,
    window: int = Query(default=60, ge=1, le=504),
) -> dict:
    """Get rolling risk metrics for a backtest run."""
    df = catalog.query(
        'SELECT trade_date, "window", '
        "rolling_var AS var_95, rolling_cvar AS cvar_95, "
        "rolling_vol AS volatility, rolling_sharpe AS sharpe_ratio, "
        'rolling_beta AS beta '
        'FROM gold_risk_rolling WHERE run_id = ? AND "window" = ? ORDER BY trade_date',
        [run_id, window],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No rolling risk data for run '{run_id}'")
    return {
        "run_id": run_id,
        "window": window,
        "data": df.to_dicts(),
    }


@router.get("/{run_id}/drawdowns")
async def get_drawdowns(
    run_id: str,
    catalog: CatalogDep,
) -> dict:
    """Get drawdown periods for a backtest run."""
    df = catalog.query(
        "SELECT * FROM gold_drawdown_periods WHERE run_id = ? ORDER BY period_id",
        [run_id],
    )
    if df.is_empty():
        return {"run_id": run_id, "periods": []}
    return {
        "run_id": run_id,
        "periods": df.to_dicts(),
    }


@router.get("/{run_id}/drawdown-timeseries")
async def get_drawdown_timeseries(
    run_id: str,
    catalog: CatalogDep,
) -> dict:
    """Get daily underwater drawdown values for charting."""
    df = catalog.query(
        "SELECT trade_date, nav FROM gold_portfolio_snapshots "
        "WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No return data for run '{run_id}'")

    navs = df["nav"].to_list()
    dates = df["trade_date"].to_list()
    # Compute daily returns from NAV series
    returns = [0.0] + [(navs[i] - navs[i - 1]) / navs[i - 1] if navs[i - 1] > 0 else 0.0 for i in range(1, len(navs))]
    nav = 1.0
    peak = 1.0
    data = []
    for i, r in enumerate(returns):
        nav *= (1 + r)
        peak = max(peak, nav)
        dd = (nav - peak) / peak if peak > 0 else 0.0
        data.append({"trade_date": str(dates[i]), "drawdown": dd})

    return {"run_id": run_id, "data": data}


@router.get("/{run_id}/regime-timeline")
async def get_regime_timeline(run_id: str, catalog: CatalogDep) -> dict:
    """Regime state intervals, cycle stats, and contribution split.

    Non-regime runs (no persisted ``regime_scale_history``, or a constant
    scale of 1.0) get ``{"applicable": false}`` so the UI can show an
    explicit not-applicable state instead of hiding the tab.
    """
    from cquant.backtest_vector.regime_timeline import (
        MIN_REGIME_CYCLES,
        build_regime_intervals,
        compute_contribution,
        count_cycles,
        is_meaningful_scale_history,
    )

    run_df = catalog.query(
        "SELECT run_id, benchmark_asset_id FROM gold_backtest_runs "
        "WHERE run_id = ? LIMIT 1",
        [run_id],
    )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    regime_path = pathlib.Path("data/backtest_artifacts") / f"{run_id}_regime.parquet"
    dates: list[str] = []
    scales: list[float | None] = []  # Q1: parquet 列可空（comp 显式产生 None）
    actual_scales: list[float | None] = []
    if regime_path.exists():
        try:
            import polars as pl

            hist = pl.read_parquet(regime_path).sort("trade_date")
            dates = [str(d) for d in hist["trade_date"].to_list()]
            scales = [None if s is None else float(s) for s in hist["desired_scale"].to_list()]
            if "actual_scale" in hist.columns:
                actual_scales = [None if s is None else float(s) for s in hist["actual_scale"].to_list()]
        except Exception as e:
            logger.warning("Failed to read regime history for %s: %s", run_id, e)

    if not is_meaningful_scale_history(scales):
        return {
            "run_id": run_id,
            "applicable": False,
            "reason": "no_regime_history",
            "min_cycles": MIN_REGIME_CYCLES,
        }

    # Portfolio NAV/returns aligned to regime dates.
    snap_df = catalog.query(
        "SELECT trade_date, nav, portfolio_return FROM gold_portfolio_snapshots "
        "WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    snap_by_date: dict[str, dict] = {}
    if not snap_df.is_empty():
        for row in snap_df.to_dicts():
            snap_by_date[str(row["trade_date"])] = {
                "nav": float(row["nav"]) if row.get("nav") is not None else None,
                "ret": float(row["portfolio_return"]) if row.get("portfolio_return") is not None else 0.0,
            }

    nav_series: list[dict] = []
    portfolio_returns: list[float] = []
    nav_values: list[float | None] = []
    nav = 1.0
    for d in dates:
        snap = snap_by_date.get(d)
        ret = snap["ret"] if snap else 0.0
        if snap and snap["nav"] is not None and nav_series and snap["nav"] > 0:
            prev = nav_series[-1]["nav"]
            ret = (snap["nav"] / prev - 1.0) if prev > 0 else 0.0
        portfolio_returns.append(ret)
        nav *= 1.0 + ret
        nav_series.append({"date": d, "nav": round(nav, 6)})
        nav_values.append(nav_series[-1]["nav"])

    # Benchmark returns aligned by date (optional).
    benchmark_returns: list[float] | None = None
    benchmark_asset_id = ""
    try:
        benchmark_asset_id = run_df["benchmark_asset_id"].item() or ""
        if benchmark_asset_id:
            bm_df = catalog.query(
                "SELECT trade_date, close FROM silver_prices_1d "
                "WHERE asset_id = ? AND trade_date >= ? AND trade_date <= ? "
                "ORDER BY trade_date",
                [benchmark_asset_id, dates[0], dates[-1]],
            )
            if not bm_df.is_empty():
                close_by_date = {
                    str(r["trade_date"]): float(r["close"]) for r in bm_df.to_dicts()
                }
                prev_close: float | None = None
                bm_rets: list[float] = []
                for d in dates:
                    c = close_by_date.get(d)
                    if c is not None and prev_close and prev_close > 0:
                        bm_rets.append(c / prev_close - 1.0)
                    else:
                        bm_rets.append(0.0)
                    if c is not None:
                        prev_close = c
                benchmark_returns = bm_rets
    except Exception as e:
        logger.warning("Failed to load benchmark for regime timeline %s: %s", run_id, e)

    # (Q1: 冻结区 regime_timeline 签名为 list[float]；desired_scale 为可空列，
    # None 进入区间合并语义需领域裁决 —— Q1 移交清单 #M1，先带码 ignore。)
    intervals = build_regime_intervals(dates, scales, nav_values)  # type: ignore[arg-type]
    cycles = count_cycles(intervals)
    contribution = compute_contribution(
        dates, scales, portfolio_returns, benchmark_returns  # type: ignore[arg-type]
    )

    return {
        "run_id": run_id,
        "applicable": True,
        "benchmark_asset_id": benchmark_asset_id,
        "intervals": [itv.to_dict() for itv in intervals],
        "cycles": cycles,
        "min_cycles": MIN_REGIME_CYCLES,
        "sufficient": cycles >= MIN_REGIME_CYCLES,
        "contribution": contribution,
        "nav_series": nav_series,
        "scale_series": [
            {"date": d, "desired": s, "actual": a}
            for d, s, a in zip(dates, scales, actual_scales or [None] * len(dates))
        ],
    }


@router.get("/{run_id}/return-distribution")
async def get_return_distribution(
    run_id: str,
    catalog: CatalogDep,
    bins: int = Query(default=50, ge=2, le=1000),
) -> dict:
    """Get return distribution histogram data for a backtest run."""
    import numpy as np

    df = catalog.query(
        "SELECT portfolio_return FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No return data for run '{run_id}'")

    returns = df["portfolio_return"].to_numpy()
    counts, bin_edges = np.histogram(returns, bins=bins)

    data = []
    for i in range(len(counts)):
        data.append({
            "bin_start": float(bin_edges[i]),
            "bin_end": float(bin_edges[i + 1]),
            "count": int(counts[i]),
            "bin_label": f"{bin_edges[i]:.3f}",
        })

    return {
        "run_id": run_id,
        "bins": bins,
        "data": data,
        "stats": {
            "mean": float(np.mean(returns)),
            "std": float(np.std(returns)),
            "skewness": float(np.mean(((returns - np.mean(returns)) / np.std(returns)) ** 3)) if np.std(returns) > 0 else 0.0,
            "kurtosis": float(np.mean(((returns - np.mean(returns)) / np.std(returns)) ** 4)) if np.std(returns) > 0 else 0.0,
            "min": float(np.min(returns)),
            "max": float(np.max(returns)),
        },
    }


def _fetch_position_prices(catalog: Catalog, run_id: str) -> tuple[list[str], pd.DataFrame]:
    """Fetch asset IDs and price data for a backtest run.

    Returns (asset_ids, pandas DataFrame with trade_date, asset_id, close).
    Raises HTTPException on missing data.
    """

    pos_df = catalog.query(
        "SELECT DISTINCT asset_id FROM gold_positions WHERE run_id = ?",
        [run_id],
    )
    if pos_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No positions found for run '{run_id}'")
    asset_ids = pos_df["asset_id"].to_list()

    snap_df = catalog.query(
        "SELECT MIN(trade_date) as start_date, MAX(trade_date) as end_date "
        "FROM gold_portfolio_snapshots WHERE run_id = ?",
        [run_id],
    )
    if snap_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No snapshots for run '{run_id}'")
    start_date = str(snap_df["start_date"].item()).split()[0]
    end_date = str(snap_df["end_date"].item()).split()[0]

    asset_ph = ",".join(["?" for _ in asset_ids])
    price_df = catalog.query(
        f"SELECT trade_date, asset_id, close FROM silver_prices_1d "
        f"WHERE asset_id IN ({asset_ph}) AND trade_date >= ? AND trade_date <= ? "
        f"ORDER BY trade_date",
        asset_ids + [start_date, end_date],
    )
    if price_df.is_empty():
        raise HTTPException(status_code=404, detail="No price data available")

    return asset_ids, price_df.to_pandas()


@router.get("/{run_id}/correlation")
async def get_correlation_matrix(
    run_id: str,
    catalog: CatalogDep,
    window: int = Query(default=60, ge=2, le=504),
) -> dict:
    """Get asset correlation matrix for a backtest run."""
    from cquant.backtest_vector.risk_analysis import compute_correlation_matrix

    _, pdf = _fetch_position_prices(catalog, run_id)
    return compute_correlation_matrix(pdf, window=window)


@router.get("/{run_id}/factor-exposure")
async def get_factor_exposure(
    run_id: str,
    catalog: CatalogDep,
    window: int = Query(default=20, ge=5, le=120),
) -> dict:
    """Get factor exposure time series for a backtest run."""
    from cquant.backtest_vector.risk_analysis import compute_factor_exposures

    _, pdf = _fetch_position_prices(catalog, run_id)
    return compute_factor_exposures(pdf, window=window)


@router.get("/{run_id}/stress-test")
async def get_stress_test(
    run_id: str,
    catalog: CatalogDep,
    custom_start: str | None = Query(default=None, description="Custom stress period start (YYYY-MM-DD)"),
    custom_end: str | None = Query(default=None, description="Custom stress period end (YYYY-MM-DD)"),
) -> dict:
    """Run stress test scenarios on a backtest run."""
    from cquant.backtest_vector.risk_analysis import run_stress_test

    # Validate date format
    for label, val in [("custom_start", custom_start), ("custom_end", custom_end)]:
        if val is not None:
            try:
                date.fromisoformat(val)
            except (ValueError, TypeError):
                raise HTTPException(status_code=422, detail=f"Invalid {label} format: '{val}'. Use YYYY-MM-DD.")

    # Get portfolio returns with trade dates
    ret_df = catalog.query(
        "SELECT trade_date, portfolio_return FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    if ret_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No return data for run '{run_id}'")

    returns = ret_df["portfolio_return"].to_numpy()
    trade_dates = ret_df["trade_date"].to_numpy()

    # Get NAV series
    snap_df = catalog.query(
        "SELECT nav FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    nav_series = snap_df["nav"].to_numpy() if not snap_df.is_empty() else None

    result = run_stress_test(
        returns,
        nav_series=nav_series,
        trade_dates=trade_dates,
        custom_start=custom_start,
        custom_end=custom_end,
    )
    return result


@router.get("/{run_id}/risk-contribution")
async def get_risk_contribution(
    run_id: str,
    catalog: CatalogDep,
    window: int = Query(default=60, ge=2, le=504),
) -> dict:
    """Get risk contribution by asset for a backtest run."""
    from cquant.backtest_vector.risk_analysis import compute_risk_contribution

    # Get latest positions with weights
    pos_df = catalog.query(
        "SELECT asset_id, weight FROM gold_positions WHERE run_id = ? "
        "AND trade_date = (SELECT MAX(trade_date) FROM gold_positions WHERE run_id = ?)",
        [run_id, run_id],
    )
    if pos_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No positions found for run '{run_id}'")

    weights = {row["asset_id"]: float(row["weight"]) for row in pos_df.to_dicts()}

    _, pdf = _fetch_position_prices(catalog, run_id)
    return compute_risk_contribution(weights, pdf, window=window)


_EMPTY_IS = {
    "total_is_bps": 0.0,
    "total_is_pct": 0.0,
    "components": {"delay_cost_bps": 0.0, "trading_cost_bps": 0.0, "missed_trade_cost_bps": 0.0},
    "by_asset": [],
    "by_date": [],
    "by_order_size": [],
    "timeseries": [],
}


def _compute_implementation_shortfall(catalog: Catalog, run_id: str) -> dict:
    """Compute Implementation Shortfall (IS) analysis for a backtest run.

    For each fill:
    - Decision price = close on the previous trading day (signal date)
    - Execution price = fill price
    - IS = (exec_price - decision_price) / decision_price * direction
    - Delay cost = (open_on_exec_day - decision_price) / decision_price * direction
    - Trading cost = (exec_price - open_on_exec_day) / open_on_exec_day * direction
    """
    fills_df = catalog.query(
        "SELECT fill_id, trade_date, asset_id, side, qty, price, notional "
        "FROM gold_fills WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    if fills_df.is_empty():
        return _EMPTY_IS

    asset_ids = fills_df["asset_id"].unique().to_list()

    # Get all trade dates we need: fill dates + previous trading days
    all_fill_dates = fills_df["trade_date"].unique().sort()
    min_date = str(all_fill_dates[0])
    max_date = str(all_fill_dates[-1])

    # Query prices for all needed dates (a buffer before min_date for prev-day lookup)
    asset_ph = ",".join(["?" for _ in asset_ids])
    prices_df = catalog.query(
        f"SELECT trade_date, asset_id, open, close FROM silver_prices_1d "
        f"WHERE asset_id IN ({asset_ph}) AND trade_date >= (?::DATE - INTERVAL 10 DAY) "
        f"AND trade_date <= ?::DATE ORDER BY asset_id, trade_date",
        asset_ids + [min_date, max_date],
    )
    if prices_df.is_empty():
        return _EMPTY_IS

    # Build price lookup: (asset_id, trade_date) -> {open, close}
    price_lookup: dict[tuple[str, str], dict[str, float]] = {}
    for row in prices_df.iter_rows(named=True):
        key = (row["asset_id"], str(row["trade_date"]))
        price_lookup[key] = {
            "open": float(row["open"]) if row["open"] else 0.0,
            "close": float(row["close"]) if row["close"] else 0.0,
        }

    # Build sorted date list per asset for prev-day lookup
    dates_by_asset: dict[str, list[str]] = {}
    for row in prices_df.iter_rows(named=True):
        aid = row["asset_id"]
        d = str(row["trade_date"])
        dates_by_asset.setdefault(aid, [])
        if not dates_by_asset[aid] or dates_by_asset[aid][-1] != d:
            dates_by_asset[aid].append(d)
    # Already sorted from ORDER BY

    def _prev_trade_date(asset_id: str, trade_date: str) -> str | None:
        """Get the previous trading date for an asset before trade_date."""
        dates = dates_by_asset.get(asset_id, [])
        for i, d in enumerate(dates):
            if d == trade_date and i > 0:
                return dates[i - 1]
        return None

    # Compute IS for each fill
    per_fill = []
    for row in fills_df.iter_rows(named=True):
        td = str(row["trade_date"])
        aid = row["asset_id"]
        side = row["side"]
        exec_price = float(row["price"])
        notional = float(row["notional"])
        direction = 1.0 if side == "buy" else -1.0

        prev_td = _prev_trade_date(aid, td)
        if prev_td is None:
            continue

        decision_key = (aid, prev_td)
        exec_key = (aid, td)
        decision_data = price_lookup.get(decision_key)
        exec_data = price_lookup.get(exec_key)

        if not decision_data or not exec_data:
            continue

        decision_price = decision_data["close"]  # close on signal date
        open_price = exec_data["open"]  # open on execution date

        if decision_price <= 0 or open_price <= 0 or exec_price <= 0:
            continue

        # IS = (exec - decision) / decision * direction (positive = worse for buyer)
        is_pct = (exec_price - decision_price) / decision_price * direction
        delay_pct = (open_price - decision_price) / decision_price * direction
        trading_pct = (exec_price - open_price) / open_price * direction

        per_fill.append({
            "asset_id": aid,
            "trade_date": td,
            "side": side,
            "notional": notional,
            "is_bps": is_pct * 10000,
            "delay_bps": delay_pct * 10000,
            "trading_bps": trading_pct * 10000,
            "num_trades": 1,
        })

    if not per_fill:
        return _EMPTY_IS

    import polars as pl

    pf = pl.DataFrame(per_fill)

    # Weighted average IS by notional
    # (Q1: notional 为 Decimal 单元格列与 float 混算 —— polars 运行时正常，stub 精度不足，带码 ignore。)
    total_notional = float(pf["notional"].sum())
    total_is_bps = float((pf["is_bps"] * pf["notional"]).sum() / total_notional) if total_notional > 0 else 0.0  # type: ignore[operator]
    total_delay_bps = float((pf["delay_bps"] * pf["notional"]).sum() / total_notional) if total_notional > 0 else 0.0  # type: ignore[operator]
    total_trading_bps = float((pf["trading_bps"] * pf["notional"]).sum() / total_notional) if total_notional > 0 else 0.0  # type: ignore[operator]

    # By asset
    by_asset_df = pf.group_by("asset_id").agg([
        pl.col("is_bps").mean().alias("is_bps"),
        pl.col("num_trades").sum().alias("num_trades"),
    ]).sort("is_bps", descending=True)
    by_asset = [
        {"asset_id": r["asset_id"], "is_bps": round(float(r["is_bps"]), 2), "num_trades": int(r["num_trades"])}
        for r in by_asset_df.iter_rows(named=True)
    ]

    # By date
    by_date_df = pf.group_by("trade_date").agg(
        ((pl.col("is_bps") * pl.col("notional")).sum() / pl.col("notional").sum()).alias("weighted_is_bps")
    ).sort("trade_date")
    by_date_rows = [
        {"date": r["trade_date"], "is_bps": round(float(r["weighted_is_bps"]), 2)}
        for r in by_date_df.iter_rows(named=True)
    ]

    # By order size bucket
    pf_with_bucket = pf.with_columns(
        pl.when(pl.col("notional") < 50_000)
        .then(pl.lit("<50K"))
        .when(pl.col("notional") < 200_000)
        .then(pl.lit("50K-200K"))
        .when(pl.col("notional") < 500_000)
        .then(pl.lit("200K-500K"))
        .when(pl.col("notional") < 1_000_000)
        .then(pl.lit("500K-1M"))
        .otherwise(pl.lit(">1M"))
        .alias("bucket")
    )
    by_size_df = pf_with_bucket.group_by("bucket").agg([
        pl.col("is_bps").mean().alias("is_bps"),
        pl.col("num_trades").sum().alias("count"),
    ]).sort("is_bps", descending=True)
    by_order_size = [
        {"bucket": r["bucket"], "is_bps": round(float(r["is_bps"]), 2), "count": int(r["count"])}
        for r in by_size_df.iter_rows(named=True)
    ]

    # Cumulative IS timeseries
    ts_df = pf.group_by("trade_date").agg(
        ((pl.col("is_bps") * pl.col("notional")).sum() / pl.col("notional").sum()).alias("weighted_is_bps")
    ).sort("trade_date")
    cum_is = 0.0
    timeseries = []
    for r in ts_df.iter_rows(named=True):
        daily_is = float(r["weighted_is_bps"])
        cum_is += daily_is
        timeseries.append({"date": r["trade_date"], "cumulative_is_bps": round(cum_is, 2)})

    return {
        "total_is_bps": round(total_is_bps, 2),
        "total_is_pct": round(total_is_bps / 100, 4),
        "components": {
            "delay_cost_bps": round(total_delay_bps, 2),
            "trading_cost_bps": round(total_trading_bps, 2),
            "missed_trade_cost_bps": 0.0,  # requires order-level data with intended vs filled qty
        },
        "by_asset": by_asset,
        "by_date": by_date_rows,
        "by_order_size": by_order_size,
        "timeseries": timeseries,
    }


@router.get("/{run_id}/tca")
async def get_backtest_tca(run_id: str, catalog: CatalogDep) -> dict:
    """Get TCA for a backtest run, including Implementation Shortfall analysis."""
    df = catalog.query(
        "SELECT * FROM gold_bt_tca WHERE analysis_run_id IN "
        "(SELECT analysis_run_id FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
        "ORDER BY created_at DESC LIMIT 1)",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No TCA data for run '{run_id}'")
    result = df.to_dicts()[0]
    try:
        result["implementation_shortfall"] = _compute_implementation_shortfall(catalog, run_id)
    except Exception:
        logger.warning("IS computation failed for run %s", run_id, exc_info=True)
    return result



# ── HTML Report SVG helpers ───────────────────────────────────────────────────

def _nav_to_svg(
    nav_dates: list[str],
    nav_values: list[float],
    bm_values: list[float] | None = None,
    width: int = 900,
    height: int = 320,
) -> str:
    """Render NAV + optional benchmark as an inline SVG (no external dependencies)."""
    if not nav_values:
        return '<p style="text-align:center;color:#94a3b8;padding:40px">暂无净值数据</p>'
    PL, PR, PT, PB = 62, 20, 20, 32
    cw, ch = width - PL - PR, height - PT - PB
    all_vals = list(nav_values) + (list(bm_values) if bm_values else [])
    lo, hi = min(all_vals), max(all_vals)
    rng = (hi - lo) or 0.01
    n = len(nav_values)

    def px(i: int, total: int = 0) -> float:
        return PL + i * cw / max((total or n) - 1, 1)

    def py(v: float) -> float:
        return PT + ch - (v - lo) / rng * ch

    def polyline(vals: list[float], total: int = 0) -> str:
        return " ".join(f"{px(i, total):.1f},{py(v):.1f}" for i, v in enumerate(vals))

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
        f'<rect x="{PL}" y="{PT}" width="{cw}" height="{ch}" fill="#f8fafc" rx="4"/>',
    ]
    # Y grid + labels
    for t in range(5):
        frac = t / 4
        v = lo + frac * rng
        y = PT + ch * (1 - frac)
        parts += [
            f'<line x1="{PL}" y1="{y:.0f}" x2="{PL + cw}" y2="{y:.0f}" stroke="#e2e8f0" stroke-dasharray="3,3"/>',
            f'<text x="{PL - 6}" y="{y + 4:.0f}" text-anchor="end" font-size="10" fill="#94a3b8">{v:.3f}</text>',
        ]
    # X labels (up to 6)
    x_step = max(1, n // 6)
    for i in range(0, n, x_step):
        lbl = html.escape(nav_dates[i][:7] if len(nav_dates[i]) >= 7 else nav_dates[i])
        parts.append(f'<text x="{px(i):.0f}" y="{height - 4}" text-anchor="middle" font-size="10" fill="#94a3b8">{lbl}</text>')
    # Benchmark
    if bm_values:
        parts.append(f'<polyline points="{polyline(bm_values, len(bm_values))}" fill="none" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="5,3"/>')
    # Area fill — use chart bottom (py(lo)) so polygon is always inside the viewBox
    # Using py(max(lo, 1.0)) would break when all values < 1.0 (yields negative Y)
    base_y = float(PT + ch)
    pts = polyline(nav_values)
    parts.append(f'<polygon points="{PL:.0f},{base_y:.0f} {pts} {PL + cw:.0f},{base_y:.0f}" fill="rgba(37,99,235,0.07)"/>')
    # Line
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#2563eb" stroke-width="2" stroke-linejoin="round"/>')
    # Axes
    parts += [
        f'<line x1="{PL}" y1="{PT}" x2="{PL}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        f'<line x1="{PL}" y1="{PT + ch}" x2="{PL + cw}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        '</svg>',
    ]
    return ''.join(parts)


def _annual_returns_svg(years: list[str], rets: list[float], width: int = 600, height: int = 220) -> str:
    """Render annual returns as an inline SVG bar chart."""
    if not years or not rets:
        return ''
    PL, PR, PT, PB = 48, 20, 16, 28
    cw, ch = width - PL - PR, height - PT - PB
    max_abs = max(abs(r) for r in rets) or 0.01
    zero_y = PT + ch / 2
    scale = ch / 2 / max_abs
    n = len(years)
    bar_w = max(6, cw / n * 0.55)
    gap = cw / n
    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
        f'<line x1="{PL}" y1="{zero_y:.0f}" x2="{PL + cw}" y2="{zero_y:.0f}" stroke="#e2e8f0"/>',
    ]
    for i, (year, ret) in enumerate(zip(years, rets)):
        cx = PL + gap * i + gap / 2
        bh = abs(ret) * scale
        by = zero_y - bh if ret >= 0 else zero_y
        col = "#16a34a" if ret >= 0 else "#dc2626"
        parts += [
            f'<rect x="{cx - bar_w / 2:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" fill="{col}" rx="2"/>',
            f'<text x="{cx:.0f}" y="{PT + ch + PB - 3}" text-anchor="middle" font-size="10" fill="#64748b">{year}</text>',
            f'<text x="{cx:.0f}" y="{(by - 3 if ret >= 0 else by + bh + 11):.0f}" text-anchor="middle" font-size="9" fill="{col}">{ret * 100:.1f}%</text>',
        ]
    parts.append('</svg>')
    return ''.join(parts)


def _drawdown_to_svg(drawdowns: list[dict], width: int = 800, height: int = 200) -> str:
    """Render drawdown underwater chart as inline SVG polyline.

    Args:
        drawdowns: list of dicts with 'trade_date' and 'drawdown' keys (drawdown <= 0).
        width: SVG width in pixels.
        height: SVG height in pixels.
    """
    if not drawdowns:
        return '<p style="text-align:center;color:#94a3b8;padding:40px">暂无回撤数据</p>'
    PL, PR, PT, PB = 52, 20, 16, 28
    cw, ch = width - PL - PR, height - PT - PB
    vals = [float(d.get("drawdown", 0)) for d in drawdowns]
    dates = [str(d.get("trade_date", "")) for d in drawdowns]
    lo = min(vals) if min(vals) < 0 else -0.01
    hi = 0.0
    rng = hi - lo
    n = len(vals)

    def px(i: int) -> float:
        return PL + i * cw / max(n - 1, 1)

    def py(v: float) -> float:
        return PT + ch - (v - lo) / rng * ch

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
        f'<rect x="{PL}" y="{PT}" width="{cw}" height="{ch}" fill="#fef2f2" rx="4"/>',
    ]
    # Y grid
    for t in range(5):
        frac = t / 4
        v = lo + frac * rng
        y = PT + ch * (1 - frac)
        parts += [
            f'<line x1="{PL}" y1="{y:.0f}" x2="{PL + cw}" y2="{y:.0f}" stroke="#fee2e2" stroke-dasharray="3,3"/>',
            f'<text x="{PL - 6}" y="{y + 4:.0f}" text-anchor="end" font-size="10" fill="#94a3b8">{v * 100:.1f}%</text>',
        ]
    # X labels
    x_step = max(1, n // 6)
    for i in range(0, n, x_step):
        lbl = html.escape(dates[i][:7] if len(dates[i]) >= 7 else dates[i])
        parts.append(f'<text x="{px(i):.0f}" y="{height - 4}" text-anchor="middle" font-size="10" fill="#94a3b8">{lbl}</text>')
    # Zero line
    parts.append(f'<line x1="{PL}" y1="{py(0):.0f}" x2="{PL + cw}" y2="{py(0):.0f}" stroke="#fca5a5" stroke-width="1"/>')
    # Area fill
    base_y = float(PT + ch)
    pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
    parts.append(f'<polygon points="{PL:.0f},{base_y:.0f} {pts} {PL + cw:.0f},{base_y:.0f}" fill="rgba(220,38,38,0.12)"/>')
    # Line
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#dc2626" stroke-width="1.5" stroke-linejoin="round"/>')
    # Axes
    parts += [
        f'<line x1="{PL}" y1="{PT}" x2="{PL}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        f'<line x1="{PL}" y1="{PT + ch}" x2="{PL + cw}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        '</svg>',
    ]
    return ''.join(parts)


def _rolling_vol_to_svg(data: list[dict], width: int = 800, height: int = 200) -> str:
    """Render rolling volatility line chart as inline SVG.

    Args:
        data: list of dicts with 'trade_date' and 'volatility' keys.
        width: SVG width in pixels.
        height: SVG height in pixels.
    """
    if not data:
        return '<p style="text-align:center;color:#94a3b8;padding:40px">暂无滚动波动率数据</p>'
    PL, PR, PT, PB = 52, 20, 16, 28
    cw, ch = width - PL - PR, height - PT - PB
    vals = [float(d.get("volatility", 0)) for d in data]
    dates = [str(d.get("trade_date", "")) for d in data]
    lo = min(vals)
    hi = max(vals)
    rng = (hi - lo) or 0.01
    n = len(vals)

    def px(i: int) -> float:
        return PL + i * cw / max(n - 1, 1)

    def py(v: float) -> float:
        return PT + ch - (v - lo) / rng * ch

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
        f'<rect x="{PL}" y="{PT}" width="{cw}" height="{ch}" fill="#f8fafc" rx="4"/>',
    ]
    # Y grid
    for t in range(5):
        frac = t / 4
        v = lo + frac * rng
        y = PT + ch * (1 - frac)
        parts += [
            f'<line x1="{PL}" y1="{y:.0f}" x2="{PL + cw}" y2="{y:.0f}" stroke="#e2e8f0" stroke-dasharray="3,3"/>',
            f'<text x="{PL - 6}" y="{y + 4:.0f}" text-anchor="end" font-size="10" fill="#94a3b8">{v * 100:.1f}%</text>',
        ]
    # X labels
    x_step = max(1, n // 6)
    for i in range(0, n, x_step):
        lbl = html.escape(dates[i][:7] if len(dates[i]) >= 7 else dates[i])
        parts.append(f'<text x="{px(i):.0f}" y="{height - 4}" text-anchor="middle" font-size="10" fill="#94a3b8">{lbl}</text>')
    # Area fill
    base_y = float(PT + ch)
    pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
    parts.append(f'<polygon points="{PL:.0f},{base_y:.0f} {pts} {PL + cw:.0f},{base_y:.0f}" fill="rgba(234,179,8,0.10)"/>')
    # Line
    parts.append(f'<polyline points="{pts}" fill="none" stroke="#eab308" stroke-width="1.5" stroke-linejoin="round"/>')
    # Axes
    parts += [
        f'<line x1="{PL}" y1="{PT}" x2="{PL}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        f'<line x1="{PL}" y1="{PT + ch}" x2="{PL + cw}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        '</svg>',
    ]
    return ''.join(parts)


def _return_dist_to_svg(returns: list[float], bins: int = 30, width: int = 800, height: int = 200) -> str:
    """Render return distribution histogram as inline SVG.

    Args:
        returns: list of daily return values.
        bins: number of histogram bins.
        width: SVG width in pixels.
        height: SVG height in pixels.
    """
    if not returns:
        return '<p style="text-align:center;color:#94a3b8;padding:40px">暂无收益率数据</p>'
    PL, PR, PT, PB = 52, 20, 16, 28
    cw, ch = width - PL - PR, height - PT - PB

    # Manual histogram binning (no numpy dependency)
    lo_r, hi_r = min(returns), max(returns)
    if lo_r == hi_r:
        lo_r -= 0.001
        hi_r += 0.001
    bin_w = (hi_r - lo_r) / bins
    counts = [0] * bins
    for r in returns:
        idx = int((r - lo_r) / bin_w)
        if idx >= bins:
            idx = bins - 1
        counts[idx] += 1

    max_count = max(counts) or 1
    bar_w = max(2, cw / bins - 1)
    lo_hi_range = hi_r - lo_r

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
        f'<rect x="{PL}" y="{PT}" width="{cw}" height="{ch}" fill="#f8fafc" rx="4"/>',
    ]
    # Bars
    for i, cnt in enumerate(counts):
        x = PL + i * (cw / bins)
        bh = cnt / max_count * ch
        by = PT + ch - bh
        center = lo_r + (i + 0.5) * bin_w
        color = "#16a34a" if center >= 0 else "#dc2626"
        parts.append(f'<rect x="{x:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" fill="{color}" opacity="0.7" rx="1"/>')
    # Zero line
    zero_x = PL + (0 - lo_r) / lo_hi_range * cw
    if PL <= zero_x <= PL + cw:
        parts.append(f'<line x1="{zero_x:.0f}" y1="{PT}" x2="{zero_x:.0f}" y2="{PT + ch}" stroke="#475569" stroke-width="1" stroke-dasharray="4,2"/>')
    # X labels
    for i in range(0, bins, max(1, bins // 8)):
        val = lo_r + (i + 0.5) * bin_w
        x = PL + (i + 0.5) * (cw / bins)
        parts.append(f'<text x="{x:.0f}" y="{height - 4}" text-anchor="middle" font-size="9" fill="#94a3b8">{val * 100:.1f}%</text>')
    # Axes
    parts += [
        f'<line x1="{PL}" y1="{PT}" x2="{PL}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        f'<line x1="{PL}" y1="{PT + ch}" x2="{PL + cw}" y2="{PT + ch}" stroke="#e2e8f0"/>',
        '</svg>',
    ]
    return ''.join(parts)


def _tca_pie_svg(tca: dict, width: int = 400, height: int = 300) -> str:
    """Render TCA breakdown as inline SVG pie chart.

    Args:
        tca: dict with keys like 'total_commission', 'total_slippage', 'total_stamp_duty'.
        width: SVG width in pixels.
        height: SVG height in pixels.
    """
    cx, cy, r = width / 2, (height - 40) / 2, min(width, height - 40) / 2 - 10
    slices = [
        ("佣金", float(tca.get("total_commission", 0)), "#3b82f6"),
        ("滑点", float(tca.get("total_slippage", 0)), "#f59e0b"),
        ("印花税", float(tca.get("total_stamp_duty", 0)), "#8b5cf6"),
    ]
    total = sum(s[1] for s in slices)
    if total <= 0:
        return '<p style="text-align:center;color:#94a3b8;padding:40px">暂无交易成本数据</p>'

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" style="width:100%;height:auto">',
    ]

    # Draw pie slices
    angle = -math.pi / 2  # start from top
    for _label, val, color in slices:
        if val <= 0:
            continue
        frac = val / total
        end_angle = angle + frac * 2 * math.pi
        if frac >= 0.999:
            # Full circle — draw a circle element instead of a degenerate arc
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" '
                f'fill="{color}" stroke="#fff" stroke-width="2"/>'
            )
        else:
            large_arc = 1 if frac > 0.5 else 0
            x1 = cx + r * math.cos(angle)
            y1 = cy + r * math.sin(angle)
            x2 = cx + r * math.cos(end_angle)
            y2 = cy + r * math.sin(end_angle)
            parts.append(
                f'<path d="M {cx:.1f},{cy:.1f} L {x1:.1f},{y1:.1f} '
                f'A {r:.1f},{r:.1f} 0 {large_arc},1 {x2:.1f},{y2:.1f} Z" '
                f'fill="{color}" stroke="#fff" stroke-width="2"/>'
            )
        # Label
        mid_angle = angle + frac * math.pi
        lx = cx + (r * 0.65) * math.cos(mid_angle)
        ly = cy + (r * 0.65) * math.sin(mid_angle)
        if frac > 0.05:
            parts.append(
                f'<text x="{lx:.0f}" y="{ly:.0f}" text-anchor="middle" dominant-baseline="middle" '
                f'font-size="11" fill="#fff" font-weight="600">{frac * 100:.0f}%</text>'
            )
        angle = end_angle

    # Legend
    legend_y = height - 28
    legend_x = 20
    for label, val, color in slices:
        if val > 0:
            parts.append(f'<rect x="{legend_x}" y="{legend_y}" width="10" height="10" fill="{color}" rx="2"/>')
            parts.append(f'<text x="{legend_x + 14}" y="{legend_y + 9}" font-size="11" fill="#475569">{label}: {val:.2f}</text>')
            legend_x += len(label) * 14 + 60

    parts.append('</svg>')
    return ''.join(parts)


@router.get("/{run_id}/export")
async def export_backtest_report(
    run_id: str,
    catalog: CatalogDep,
    format: str = "html",
) -> Response:
    """生成回测独立报告（内嵌 SVG 图表，无外部依赖）。
    支持 format=html（默认）和 format=pdf。
    """
    from datetime import datetime as dt

    from jinja2 import Environment, FileSystemLoader, select_autoescape

    if format not in ("html", "pdf"):
        raise HTTPException(status_code=400, detail=f"Unsupported format '{format}'. Supported: 'html', 'pdf'.")

    # 1. 加载运行元数据（合并为单次查询）
    try:
        run_df = catalog.query(
            "SELECT run_id, strategy_id, engine, status, dataset_version, "
            "benchmark_asset_id, started_at, completed_at "
            "FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
    except Exception as exc:
        # Legacy schema without the ALTER-added benchmark_asset_id column
        logger.warning("export: benchmark_asset_id missing for %s: %s", run_id, exc)
        run_df = catalog.query(
            "SELECT run_id, strategy_id, engine, status, dataset_version, "
            "started_at, completed_at "
            "FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")
    run_info = run_df.to_dicts()[0]

    # 2. 加载指标
    metrics: dict = {}
    mpath = _safe_metrics_path(run_id)
    if mpath and mpath.exists():
        try:
            metrics = json.loads(mpath.read_text())
        except Exception:
            pass

    key_metrics = [
        _fmt_metric(k, metrics.get(k))
        for k in [
            "total_return", "annualized_return", "sharpe_ratio", "max_drawdown",
            "sortino_ratio", "calmar_ratio", "win_rate", "annualized_volatility",
            "information_ratio", "tracking_error", "alpha", "beta",
        ]
    ]

    # 3. 加载净值曲线
    snaps_df = catalog.query(
        "SELECT trade_date, nav FROM gold_portfolio_snapshots "
        "WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    snaps = snaps_df.to_dicts() if not snaps_df.is_empty() else []
    nav_dates = [str(r["trade_date"]) for r in snaps]
    nav_values = [float(r["nav"]) for r in snaps]

    # 4. 加载基准曲线（如果有）
    bm_values: list[float] = []
    bm_asset = run_info.get("benchmark_asset_id") or ""
    if bm_asset and nav_dates:
        try:
            bm_df = catalog.query(
                "SELECT trade_date, close FROM silver_prices_1d "
                "WHERE asset_id = ? AND trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
                [bm_asset, nav_dates[0], nav_dates[-1]],
            )
            if not bm_df.is_empty():
                first = float(bm_df["close"][0])
                bm_values = [float(r["close"]) / first for r in bm_df.to_dicts()]
        except Exception as exc:
            logger.warning("export: benchmark curve unavailable for %s: %s", run_id, exc)

    # 5. 年度收益
    annual_returns: list[tuple[str, float]] = []
    if nav_dates and nav_values:
        import polars as pl
        df_nav = pl.DataFrame({"date": nav_dates, "nav": nav_values}).with_columns(
            pl.col("date").str.slice(0, 4).alias("year")
        )
        for year in sorted(df_nav["year"].unique().to_list()):
            yr_df = df_nav.filter(pl.col("year") == year).sort("date")
            if len(yr_df) >= 2:
                annual_returns.append((year, float(yr_df["nav"][-1]) / float(yr_df["nav"][0]) - 1))

    # 6. 最近 20 笔交易
    fills_df = catalog.query(
        "SELECT trade_date, asset_id, side, qty, price FROM gold_fills "
        "WHERE run_id = ? ORDER BY trade_date DESC LIMIT 20",
        [run_id],
    )
    fills = fills_df.to_dicts() if not fills_df.is_empty() else []

    # 7. 加载回撤数据
    drawdown_periods: list[dict] = []
    try:
        dd_df = catalog.query(
            "SELECT * FROM gold_drawdown_periods WHERE run_id = ? ORDER BY period_id",
            [run_id],
        )
        if not dd_df.is_empty():
            drawdown_periods = dd_df.to_dicts()
    except Exception as exc:
        logger.warning("export: drawdown periods unavailable for %s: %s", run_id, exc)

    # Compute daily drawdown series for chart
    drawdown_series: list[dict] = []
    if nav_dates and nav_values:
        peak = nav_values[0]
        for _i, (d, v) in enumerate(zip(nav_dates, nav_values)):
            peak = max(peak, v)
            dd = (v - peak) / peak if peak > 0 else 0.0
            drawdown_series.append({"trade_date": d, "drawdown": dd})

    # 8. 加载滚动风险指标
    rolling_risk: list[dict] = []
    try:
        risk_rolling_df = catalog.query(
            'SELECT trade_date, rolling_vol AS volatility '
            'FROM gold_risk_rolling WHERE run_id = ? AND "window" = 60 ORDER BY trade_date',
            [run_id],
        )
        if not risk_rolling_df.is_empty():
            rolling_risk = risk_rolling_df.to_dicts()
    except Exception as exc:
        logger.warning("export: rolling risk unavailable for %s: %s", run_id, exc)

    # 9. 加载收益率分布
    returns_list: list[float] = []
    ret_df = catalog.query(
        "SELECT portfolio_return FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )
    if not ret_df.is_empty():
        returns_list = ret_df["portfolio_return"].to_list()

    # 10. 加载 TCA 数据
    tca_data: dict = {}
    try:
        tca_df = catalog.query(
            "SELECT * FROM gold_bt_tca WHERE analysis_run_id IN "
            "(SELECT analysis_run_id FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
            "ORDER BY created_at DESC LIMIT 1)",
            [run_id],
        )
        if not tca_df.is_empty():
            tca_data = tca_df.to_dicts()[0]
            tca_data["implementation_shortfall"] = _compute_implementation_shortfall(catalog, run_id)
    except Exception as exc:
        logger.warning("export: TCA data unavailable for %s: %s", run_id, exc)


    # 12. 生成服务端 SVG 图表（无外部依赖，离线可用）
    nav_svg = _nav_to_svg(nav_dates, nav_values, bm_values=bm_values or None)
    annual_svg = _annual_returns_svg(
        [y for y, _ in annual_returns], [r for _, r in annual_returns]
    )
    drawdown_svg = _drawdown_to_svg(drawdown_series)
    rolling_vol_svg = _rolling_vol_to_svg(rolling_risk)
    return_dist_svg = _return_dist_to_svg(returns_list)
    tca_svg = _tca_pie_svg(tca_data)

    # 13. 渲染 HTML（启用 autoescape 防止 XSS）
    tmpl_dir = pathlib.Path(__file__).parent.parent / "templates"
    env = Environment(
        loader=FileSystemLoader(str(tmpl_dir)),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("backtest_report.html")

    html_content = template.render(
        run_id=run_id,
        strategy_id=run_info.get("strategy_id", ""),
        engine=run_info.get("engine", ""),
        status=run_info.get("status", ""),
        dataset_version=run_info.get("dataset_version", ""),
        start_date=nav_dates[0] if nav_dates else "—",
        end_date=nav_dates[-1] if nav_dates else "—",
        key_metrics=key_metrics,
        nav_svg=nav_svg,
        annual_svg=annual_svg,
        fills=fills,
        has_annual=bool(annual_returns),
        generated_at=dt.now().strftime("%Y-%m-%d %H:%M"),
        # New sections
        drawdown_svg=drawdown_svg,
        drawdown_periods=drawdown_periods,
        has_drawdown=bool(drawdown_series),
        rolling_vol_svg=rolling_vol_svg,
        has_rolling_vol=bool(rolling_risk),
        return_dist_svg=return_dist_svg,
        has_return_dist=bool(returns_list),
        tca_svg=tca_svg,
        tca_data=tca_data,
        has_tca=bool(tca_data),
    )

    # 9. 文件大小守护（PRD: < 2MB）
    content_bytes = html_content.encode("utf-8")
    if len(content_bytes) > 2 * 1024 * 1024:
        logger.warning("HTML report for %s is %d bytes (> 2MB)", run_id, len(content_bytes))

    # 10. 根据 format 返回 HTML 或 PDF
    if format == "pdf":
        pdf_bytes = _html_to_pdf(content_bytes)
        if pdf_bytes is None:
            raise HTTPException(
                status_code=501,
                detail="PDF generation requires weasyprint or playwright. Install with: pip install weasyprint",
            )
        filename = f"backtest_report_{run_id[:12]}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    filename = f"backtest_report_{run_id[:12]}.html"
    return HTMLResponse(
        content=content_bytes.decode("utf-8"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{run_id}/tearsheet")
async def get_tearsheet(run_id: str, catalog: CatalogDep) -> dict:
    """Portfolio returns time series for tearsheet rendering."""
    run_df = catalog.query(
        "SELECT run_id, engine, strategy_id, status FROM gold_backtest_runs WHERE run_id = ? LIMIT 1",
        [run_id],
    )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    analysis_df = catalog.query(
        "SELECT overall_overfit_score, psr, dsr, summary "
        "FROM gold_bt_analysis_runs WHERE backtest_run_id = ? ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    analysis = analysis_df.to_dicts()[0] if not analysis_df.is_empty() else {}

    risk_df = catalog.query(
        "SELECT snapshot_ts, drawdown, gross_leverage, var_95 "
        "FROM gold_risk_snapshots WHERE run_id = ? ORDER BY snapshot_ts",
        [run_id],
    )

    snapshots_df = catalog.query(
        "SELECT trade_date, nav, cash, positions_count "
        "FROM gold_portfolio_snapshots WHERE run_id = ? ORDER BY trade_date",
        [run_id],
    )

    # Load benchmark NAV series
    benchmark_nav: list[dict] = []
    benchmark_asset_id = ""
    try:
        run_meta = catalog.query(
            "SELECT benchmark_asset_id, started_at, completed_at "
            "FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
        if not run_meta.is_empty():
            row = run_meta.to_dicts()[0]
            benchmark_asset_id = row.get("benchmark_asset_id") or ""
            if benchmark_asset_id and not snapshots_df.is_empty():
                dates = snapshots_df["trade_date"].to_list()
                start_d = str(min(dates))
                end_d = str(max(dates))
                bm_df = catalog.query(
                    "SELECT trade_date, close FROM silver_prices_1d "
                    "WHERE asset_id = ? AND trade_date >= ? AND trade_date <= ? "
                    "ORDER BY trade_date",
                    [benchmark_asset_id, start_d, end_d],
                )
                if not bm_df.is_empty():
                    first_close = float(bm_df["close"][0])
                    if first_close > 0:
                        benchmark_nav = [
                            {
                                "date": str(r["trade_date"]),
                                "nav": float(r["close"]) / first_close,
                            }
                            for r in bm_df.to_dicts()
                        ]
    except Exception as e:
        logger.warning("Failed to load benchmark NAV for %s: %s", run_id, e)

    # Load rebalance dates from fills (distinct trade dates where fills occurred)
    rebalance_dates: list[str] = []
    try:
        fills_df = catalog.query(
            "SELECT DISTINCT trade_date FROM gold_fills WHERE run_id = ? ORDER BY trade_date",
            [run_id],
        )
        if not fills_df.is_empty():
            rebalance_dates = [str(d) for d in fills_df["trade_date"].to_list()]
    except Exception as e:
        logger.warning("Failed to load rebalance dates for %s: %s", run_id, e)

    # Load net-of-fee NAV series (only present when a fee_model was configured)
    net_nav: list[dict] = []
    try:
        from pathlib import Path

        import polars as _pl
        net_path = Path("data/backtest_artifacts") / f"{run_id}_net_returns.parquet"
        if net_path.exists():
            net_df = _pl.read_parquet(net_path)
            if not net_df.is_empty() and "net_nav" in net_df.columns:
                net_nav = [
                    {"date": str(r["trade_date"]), "nav": float(r["net_nav"])}
                    for r in net_df.select(["trade_date", "net_nav"]).to_dicts()
                ]
    except Exception as e:
        logger.warning("Failed to load net-fee series for %s: %s", run_id, e)

    return {
        "run": run_df.to_dicts()[0],
        "analysis": analysis,
        "risk_series": risk_df.to_dicts(),
        "snapshots": snapshots_df.to_dicts() if not snapshots_df.is_empty() else [],
        "note": "portfolio_returns are not yet persisted; use risk_series for PnL approximation",
        "benchmark_asset_id": benchmark_asset_id,
        "benchmark_nav": benchmark_nav,
        "rebalance_dates": rebalance_dates,
        "net_nav": net_nav,
    }


@router.get("/{run_id}/validation-windows")
async def get_validation_windows(run_id: str, catalog: CatalogDep) -> dict:
    """Walk-forward and CPCV validation windows for overfitting analysis."""
    analysis_df = catalog.query(
        "SELECT analysis_run_id FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if analysis_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No analysis found for run '{run_id}'")

    analysis_run_id = analysis_df["analysis_run_id"].item()
    wf_df = catalog.query(
        "SELECT * FROM gold_bt_validation_windows WHERE analysis_run_id = ? AND method = 'walk_forward'",
        [analysis_run_id],
    )
    cpcv_df = catalog.query(
        "SELECT * FROM gold_bt_validation_windows WHERE analysis_run_id = ? AND method = 'cpcv'",
        [analysis_run_id],
    )
    return {"walk_forward": wf_df.to_dicts(), "cpcv": cpcv_df.to_dicts()}


@router.get("/{run_id}/multiple-testing")
async def get_multiple_testing(run_id: str, catalog: CatalogDep) -> dict:
    """Multiple hypothesis testing corrections."""
    analysis_df = catalog.query(
        "SELECT analysis_run_id FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if analysis_df.is_empty():
        raise HTTPException(status_code=404, detail=f"No analysis found for run '{run_id}'")

    analysis_run_id = analysis_df["analysis_run_id"].item()
    mt_df = catalog.query(
        "SELECT method, n_trials, alpha, results_json, accepted "
        "FROM gold_bt_multiple_testing WHERE analysis_run_id = ?",
        [analysis_run_id],
    )
    return {m["method"]: m for m in mt_df.to_dicts()}


@router.get("/{run_id}/fills")
async def get_backtest_fills(
    run_id: str,
    catalog: CatalogDep,
    offset: int = 0,
    limit: int = 50,
    sort_by: str = "trade_date",
    sort_order: str = "desc",
) -> dict:
    """Get fill records for a backtest run with pagination and sorting."""
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    allowed_sorts = {"trade_date", "asset_id", "side", "qty", "price", "notional", "total_cost"}
    if sort_by not in allowed_sorts:
        sort_by = "trade_date"
    order = "DESC" if sort_order.lower() == "desc" else "ASC"

    count_df = catalog.query(
        "SELECT COUNT(*) as cnt FROM gold_fills WHERE run_id = ?", [run_id]
    )
    total = count_df["cnt"].item() if not count_df.is_empty() else 0

    df = catalog.query(
        f"SELECT trade_date, asset_id, side, qty, price, notional, "
        f"commission, stamp_duty, slippage, total_cost "
        f"FROM gold_fills WHERE run_id = ? ORDER BY {sort_by} {order} LIMIT ? OFFSET ?",
        [run_id, limit, offset],
    )
    return {"items": df.to_dicts(), "total": total, "offset": offset, "limit": limit}


@router.get("/{run_id}/round-trips")
async def get_backtest_round_trips(
    run_id: str,
    catalog: CatalogDep,
) -> dict:
    """Match fills into round-trip trades with MFE/MAE.

    Uses FIFO matching: for each asset, the earliest buy is matched with the
    earliest sell to form a round-trip. For each round-trip, computes P&L,
    holding days, and Maximum Favorable/Adverse Excursion (MFE/MAE) by looking
    up intraperiod prices from silver_prices_1d.
    """
    # 1. Validate run exists
    run_df = catalog.query(
        "SELECT run_id, status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    # 2. Load all fills sorted by asset, then date
    fills_df = catalog.query(
        "SELECT trade_date, asset_id, side, price, qty "
        "FROM gold_fills WHERE run_id = ? ORDER BY asset_id, trade_date",
        [run_id],
    )
    if fills_df.is_empty():
        return {
            "total_round_trips": 0,
            "avg_holding_days": 0.0,
            "win_rate": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "round_trips": [],
        }

    fills = fills_df.to_dicts()

    def _parse_date(date_str: str) -> date:
        """Parse date string to date object."""
        return date.fromisoformat(str(date_str)[:10])

    # 3. FIFO match buys to sells per asset
    queues: dict[str, list[dict]] = {}  # asset_id -> list of open buy fills
    round_trips: list[dict] = []
    assets_needing_prices: set[str] = set()
    min_date = None
    max_date = None

    for fill in fills:
        asset_id = fill["asset_id"]
        side = fill["side"]
        trade_date = str(fill["trade_date"])[:10]
        price = float(fill["price"])
        qty = int(fill["qty"])

        if side == "buy":
            queues.setdefault(asset_id, []).append({
                "date": trade_date,
                "price": price,
                "qty": qty,
            })
        elif side == "sell":
            queue = queues.get(asset_id, [])
            remaining_sell = qty
            while queue and remaining_sell > 0:
                buy = queue[0]
                matched_qty = min(buy["qty"], remaining_sell)
                direction = "long"
                direction_mult = 1.0

                buy_price = buy["price"]
                sell_price = price
                pnl = (sell_price - buy_price) * matched_qty * direction_mult
                pnl_pct = (sell_price / buy_price - 1) * direction_mult if buy_price > 0 else 0.0

                try:
                    bd = _parse_date(buy["date"])
                    sd = _parse_date(trade_date)
                    holding_days = max(1, (sd - bd).days)
                except Exception:
                    holding_days = 1

                rt = {
                    "asset_id": asset_id,
                    "direction": direction,
                    "entry_date": buy["date"],
                    "entry_price": buy_price,
                    "exit_date": trade_date,
                    "exit_price": sell_price,
                    "holding_days": holding_days,
                    "pnl": round(pnl, 4),
                    "pnl_pct": round(pnl_pct, 6),
                    "mfe": 0.0,
                    "mae": 0.0,
                }
                round_trips.append(rt)
                assets_needing_prices.add(asset_id)

                # Track date range for price lookup
                if min_date is None or buy["date"] < min_date:
                    min_date = buy["date"]
                if max_date is None or trade_date > max_date:
                    max_date = trade_date

                buy["qty"] -= matched_qty
                remaining_sell -= matched_qty
                if buy["qty"] <= 0:
                    queue.pop(0)

    if not round_trips:
        return {
            "total_round_trips": 0,
            "avg_holding_days": 0.0,
            "win_rate": 0.0,
            "avg_win_pct": 0.0,
            "avg_loss_pct": 0.0,
            "round_trips": [],
        }

    # 4. Fetch price data for MFE/MAE calculation
    asset_list = sorted(assets_needing_prices)
    asset_ph = ",".join(["?" for _ in asset_list])
    price_df = catalog.query(
        f"SELECT trade_date, asset_id, close FROM silver_prices_1d "
        f"WHERE asset_id IN ({asset_ph}) AND trade_date >= ? AND trade_date <= ? "
        f"ORDER BY asset_id, trade_date",
        asset_list + [min_date, max_date],
    )

    # Build price lookup: (asset_id, date_str) -> close
    price_map: dict[tuple[str, str], float] = {}
    if not price_df.is_empty():
        for row in price_df.to_dicts():
            key = (row["asset_id"], str(row["trade_date"])[:10])
            price_map[key] = float(row["close"])

    # 5. Compute MFE/MAE for each round-trip
    for rt in round_trips:
        aid = rt["asset_id"]
        entry_date = rt["entry_date"]
        exit_date = rt["exit_date"]
        entry_price = rt["entry_price"]
        direction = rt["direction"]

        # Collect all prices during the holding period (inclusive)
        period_prices: list[float] = []
        for (p_asset, p_date), p_close in price_map.items():
            if p_asset == aid and entry_date <= p_date <= exit_date:
                period_prices.append(p_close)

        # Include entry and exit prices even if no market data
        if not period_prices:
            period_prices = [entry_price, rt["exit_price"]]

        if direction == "long":
            mfe = max(period_prices) - entry_price
            mae = entry_price - min(period_prices)
        else:  # short
            mfe = entry_price - min(period_prices)
            mae = max(period_prices) - entry_price

        rt["mfe"] = round(mfe, 4)
        rt["mae"] = round(mae, 4)

    # 6. Compute summary stats
    total = len(round_trips)
    avg_holding = sum(rt["holding_days"] for rt in round_trips) / total
    wins = [rt for rt in round_trips if rt["pnl"] > 0]
    losses = [rt for rt in round_trips if rt["pnl"] <= 0]
    win_rate = len(wins) / total if total > 0 else 0.0
    avg_win_pct = (
        sum(rt["pnl_pct"] for rt in wins) / len(wins) if wins else 0.0
    )
    avg_loss_pct = (
        sum(rt["pnl_pct"] for rt in losses) / len(losses) if losses else 0.0
    )

    return {
        "total_round_trips": total,
        "avg_holding_days": round(avg_holding, 2),
        "win_rate": round(win_rate, 4),
        "avg_win_pct": round(avg_win_pct, 6),
        "avg_loss_pct": round(avg_loss_pct, 6),
        "round_trips": round_trips,
    }


@router.get("/{run_id}/walk-forward-folds")
async def get_walk_forward_folds(run_id: str, catalog: CatalogDep) -> dict:
    """Get walk-forward fold details for a run."""
    run_df = catalog.query(
        "SELECT is_walk_forward, aggregated_metrics_json FROM gold_backtest_runs WHERE run_id = ?",
        [run_id],
    )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    run = run_df.to_dicts()[0]
    if not run.get("is_walk_forward"):
        raise HTTPException(status_code=400, detail="This run is not a walk-forward backtest")

    folds_df = catalog.query(
        "SELECT * FROM gold_wf_folds WHERE run_id = ? ORDER BY fold_id",
        [run_id],
    )

    folds = []
    for row in folds_df.to_dicts():
        fold_metrics = {}
        metrics_path = _safe_metrics_path(row["fold_run_id"])
        if metrics_path and metrics_path.exists():
            try:
                fold_metrics = json.loads(metrics_path.read_text())
            except Exception:
                pass
        folds.append({**row, "metrics": fold_metrics})

    aggregated = {}
    if run.get("aggregated_metrics_json"):
        try:
            aggregated = json.loads(run["aggregated_metrics_json"])
        except Exception:
            pass

    return {
        "run_id": run_id,
        "n_folds": len(folds),
        "folds": folds,
        "aggregated": aggregated,
    }


# ── Strategy Ranking and Sensitivity Analysis ─────────────────────────────────


class StrategyRankBody(BaseModel):
    """Request body for strategy ranking."""
    run_ids: list[str]
    weights: dict[str, float] | None = None


class SensitivityBody(BaseModel):
    """Request body for parameter sensitivity analysis."""
    param_grid: dict[str, list]
    primary_metric: str = "sharpe_ratio"
    max_combinations: int = 100


@router.post("/rank")
async def rank_strategies(
    body: StrategyRankBody,
    catalog: CatalogDep,
) -> dict:
    """Rank multiple strategies across multiple dimensions.

    Accepts a list of run_ids and optional custom weights, returns
    ranked strategies with composite scores.
    """
    if not body.run_ids:
        raise HTTPException(status_code=400, detail="run_ids cannot be empty")
    if len(body.run_ids) > 20:
        raise HTTPException(status_code=400, detail="Maximum 20 strategies for ranking")

    # Load metrics for each run
    results = []
    for run_id in body.run_ids:
        metrics_path = _safe_metrics_path(run_id)
        if not metrics_path or not metrics_path.exists():
            logger.warning("Metrics not found for run %s, skipping", run_id)
            continue

        try:
            metrics = json.loads(metrics_path.read_text())
            # Add strategy_id if not present
            if "strategy_id" not in metrics:
                run_df = catalog.query(
                    "SELECT strategy_id FROM gold_backtest_runs WHERE run_id = ?",
                    [run_id],
                )
                if not run_df.is_empty():
                    metrics["strategy_id"] = run_df["strategy_id"].item()
            results.append((run_id, metrics))
        except Exception as e:
            logger.warning("Failed to load metrics for run %s: %s", run_id, e)

    if not results:
        raise HTTPException(status_code=404, detail="No valid metrics found for provided run_ids")

    # Parse weights if provided
    from cquant.backtest_vector.strategy_ranker import RankingWeights, StrategyRanker

    weights = None
    if body.weights:
        try:
            weights = RankingWeights(**body.weights)
        except Exception as e:
            raise HTTPException(status_code=422, detail=f"Invalid weights: {e}")

    # Run ranking
    try:
        ranking_result = StrategyRanker.from_backtest_results(results, weights=weights)
        return {
            "ranked_strategies": ranking_result.ranked_strategies,
            "summary": ranking_result.summary(),
            "weights": ranking_result.weights,
        }
    except Exception as e:
        logger.exception("Strategy ranking failed")
        raise HTTPException(status_code=500, detail=f"Ranking failed: {str(e)[:200]}")


@router.post("/{run_id}/sensitivity")
async def run_sensitivity_analysis(
    run_id: str,
    body: SensitivityBody,
    background_tasks: BackgroundTasks,
    catalog: CatalogDep,
) -> dict:
    """Run parameter sensitivity analysis for a backtest run.

    Tests all combinations of parameters in the grid and returns
    robustness metrics.
    """
    # Validate run exists
    run_df = catalog.query(
        "SELECT run_id, status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if run_df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")
    if run_df["status"][0] != "completed":
        raise HTTPException(status_code=422, detail="Only completed backtests can be analyzed")

    # Validate parameter grid
    if not body.param_grid:
        raise HTTPException(status_code=400, detail="param_grid cannot be empty")

    # Check total combinations
    total_combinations = 1
    for values in body.param_grid.values():
        total_combinations *= len(values)
    if total_combinations > body.max_combinations:
        raise HTTPException(
            status_code=422,
            detail=f"Too many combinations ({total_combinations}). Max allowed: {body.max_combinations}"
        )

    # Ensure job table exists
    _ensure_job_table(catalog)

    # Generate job_id and save initial status
    job_id = str(uuid.uuid4())
    _save_job(catalog, job_id, job_type="sensitivity", status="running", run_id=run_id)

    def _run_sensitivity() -> None:
        # P5: 旧的运行前单点假超时预检（1800s、只在跑之前检查一次、跑起来
        # 之后永不生效）已删除——超时统一走 job 层 deadline watcher
        # （CQUANT_JOB_TIMEOUT_SEC，默认 3600s）+ 引擎/fill 协作检查点。
        set_job_stage(job_id, "loading")
        try:
            # Load original backtest run info
            run_row = catalog.query(
                "SELECT strategy_id, dataset_version, start_date, end_date, tags, "
                "signal_set_version, benchmark_asset_id "
                "FROM gold_backtest_runs WHERE run_id = ?",
                [run_id],
            )
            if run_row.is_empty():
                raise ValueError(f"Backtest run '{run_id}' not found")

            run_info = run_row.to_dicts()[0]

            # Load the backtest spec to reconstruct for sensitivity analysis
            from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec

            # Parse tags to get strategy parameters
            tags = json.loads(run_info.get("tags") or "{}")

            # Build a BacktestRunSpec from the original run
            spec = BacktestRunSpec(
                dataset_version=run_info["dataset_version"],
                strategy_id=run_info["strategy_id"],
                start_date=date.fromisoformat(run_info["start_date"]),
                end_date=date.fromisoformat(run_info["end_date"]),
                feature_set_version=run_info.get("signal_set_version") or "",
                benchmark_asset_id=run_info.get("benchmark_asset_id") or "",
                top_n=tags.get("top_n", 10),
                sort_factor=tags.get("sort_factor", "ret_20d"),
                tags=tags,
                rebalance_frequency=tags.get("rebalance_frequency", "1d"),
            )

            # Build the BacktestSpec using the runner
            runner = BacktestRunner(catalog)
            prices = runner._load_prices(spec)
            if prices.is_empty():
                raise ValueError(f"No price data for {spec.start_date} to {spec.end_date}")

            features = runner._load_features(spec)
            strategy = runner._build_strategy(spec)
            cost_model = runner._detect_cost_model(prices)

            from cquant.backtest_vector.engine import BacktestSpec

            base_spec = BacktestSpec(
                strategy=strategy,
                prices=prices,
                start_date=spec.start_date,
                end_date=spec.end_date,
                initial_cash=spec.initial_cash,
                cost_model=cost_model,
                features=features,
                tags=spec.tags,
                risk_policies=spec.risk_policies,
                extra={"catalog": catalog},
                # B1 装配：DSL regime 段 → 状态机（无 regime 保持 None）
                regime_sm=runner._regime_sm_for_strategy(strategy),
                # P5: 协作取消 + 阶段进度传入引擎/fill 日循环检查点
                cancel_event=get_job_cancel_event(job_id),
                stage_cb=lambda stage: set_job_stage(job_id, stage),
            )

            # Create ParameterGrid and run sensitivity analysis
            from cquant.backtest_vector.sensitivity import GridSearchSensitivity, ParameterGrid

            param_grid = ParameterGrid(body.param_grid)
            analyzer = GridSearchSensitivity(
                base_spec=base_spec,
                param_grid=param_grid,
                primary_metric=body.primary_metric,
                # B1 装配（fix）：变体 spec 需自带 regime 状态机——base_spec 上
                # 的 regime_sm 此前在逐字段重建时被丢弃（死接线）。工厂保证
                # 每个变体拿到全新实例（变体顺序执行，共享会泄漏 latch 状态）。
                regime_sm_factory=lambda: runner._regime_sm_for_strategy(strategy),
            )

            set_job_stage(job_id, "grid_search")
            result = analyzer.run(catalog)

            # Save results
            result_data = {
                "summary": result.summary(),
                "best_params": result.best_params,
                "best_metric_value": result.best_metric_value,
                "robustness_score": result.robustness_score,
                "param_grid": body.param_grid,
                "primary_metric": body.primary_metric,
                "total_combinations": len(result.combinations),
            }

            # Save result to artifacts
            set_job_stage(job_id, "persisting")
            result_dir = pathlib.Path("data/sensitivity_artifacts")
            result_dir.mkdir(parents=True, exist_ok=True)
            result_path = result_dir / f"{job_id}.json"
            result_path.write_text(json.dumps(result_data, indent=2, default=str))

            if not _terminal_reason_set(job_id):
                _save_job(catalog, job_id, "sensitivity", "completed", run_id=run_id)
            logger.info("Sensitivity analysis completed for job %s", job_id)

        except JobCancelledError:
            raise  # P5: 终态由 run_job_async 持久化（产物保留，诊断优先）
        except Exception as e:
            logger.exception("Sensitivity analysis failed for job %s", job_id)
            _save_job(catalog, job_id, "sensitivity", "failed",
                      run_id=run_id, error=f"Sensitivity failed: {str(e)[:300]}")

    background_tasks.add_task(run_job_async, _run_sensitivity, job_id=job_id, job_type="sensitivity", catalog=catalog)
    return {"job_id": job_id, "run_id": run_id, "status": "running"}


@router.get("/{run_id}/sensitivity/{job_id}")
async def get_sensitivity_result(
    run_id: str,
    job_id: str,
    catalog: CatalogDep,
) -> dict:
    """Get sensitivity analysis result.

    Returns job status and results when completed.
    """
    _ensure_job_table(catalog)
    job = _load_job(catalog, job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")

    if job.get("run_id") and job["run_id"] != run_id:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' does not belong to run '{run_id}'")

    if not _UUID_RE.match(job_id):
        raise HTTPException(status_code=400, detail="Invalid job_id format")

    result = None
    if job["status"] == "completed":
        result_path = pathlib.Path("data/sensitivity_artifacts") / f"{job_id}.json"
        if result_path.exists():
            result = json.loads(result_path.read_text())

    return {
        "job_id": job_id,
        "run_id": run_id,
        "status": job["status"],
        "result": result,
        "error": job.get("error"),
    }


@router.get("/{run_id}/sensitivity/history")
async def get_sensitivity_history(run_id: str, catalog: CatalogDep) -> dict:
    """Get sensitivity scan history for a backtest run."""
    if not _UUID_RE.match(run_id):
        raise HTTPException(status_code=400, detail="Invalid run_id format")
    _ensure_job_table(catalog)
    try:
        df = catalog.query(
            "SELECT job_id, status, created_at, updated_at, error "
            "FROM _api_jobs WHERE job_type = 'sensitivity' AND run_id = ? "
            "ORDER BY created_at DESC LIMIT 10",
            [run_id],
        )
        rows = []
        for row in df.to_dicts():
            rows.append({
                "job_id": row["job_id"],
                "status": row["status"],
                "created_at": _job_ts(row["created_at"]),
                "completed_at": _job_ts(row["updated_at"]) if row["status"] in ("completed", "failed") else None,
                "error": row.get("error"),
            })
        return {"history": rows}
    except Exception as exc:
        logger.warning("Failed to fetch sensitivity history for run %s: %s", run_id, exc)
        return {"history": []}


# ── One-click Validation Suite (Phase 4 T1) ──────────────────────────────────

_VALIDATION_SUITE_DDL = """
CREATE TABLE IF NOT EXISTS gold_validation_suites (
    suite_id       VARCHAR PRIMARY KEY,
    run_id         VARCHAR NOT NULL,
    psr            DOUBLE,
    dsr            DOUBLE,
    checklist_json JSON,
    steps_json     JSON,
    created_at     TIMESTAMPTZ NOT NULL
)
"""

# ── Checklist thresholds（醒目记录：checklist 输出中带同名常量，便于前端展示）──
PSR_PASS_THRESHOLD = 0.95          # psr_pass: PSR > 95%
FOLD_STABILITY_CV_MAX = 0.5        # fold_stable: fold sharpe std/mean < 0.5
SENSITIVITY_CV_MAX = 0.5           # sensitivity_flat: 扰动下 sharpe CV < 0.5
MIN_REGIME_CYCLES = 6              # regime_cycles_sufficient: 周期数 >= 6
MAX_SENSITIVITY_COMBOS = 50        # 与既有 /sensitivity 约束一致的上限
WF_SUITE_N_FOLDS = 4               # 套件内 walk-forward fold 数


def _ensure_validation_table(catalog: Catalog) -> None:
    """Create gold_validation_suites if missing (idempotent)."""
    try:
        catalog.execute(_VALIDATION_SUITE_DDL)
    except Exception as exc:
        logger.debug("_ensure_validation_table: %s", exc)


from dataclasses import asdict, dataclass


@dataclass
class ValidationChecklist:
    """一键验证套件聚合清单（三态语义：True/False=有值判定，None=步失败或不适用）。"""

    psr_pass: bool | None                   # PSR > PSR_PASS_THRESHOLD（None=PSR 步失败）
    fold_stable: bool | None                # WF fold sharpe CV < FOLD_STABILITY_CV_MAX
                                            # （None=WF 步失败，或 fold_source=returns_slice
                                            #  切片估计不构成样本外折，不作真/假判定）
    sensitivity_flat: bool | None           # 参数扰动下 sharpe CV < SENSITIVITY_CV_MAX
                                            # （None=敏感性步失败/无值/跳过）
    fold_source: str | None                 # "walk_forward" | "returns_slice" | None（步失败）
    regime_cycles_sufficient: bool | None   # regime 周期数 >= MIN_REGIME_CYCLES（None=非 regime）
    cost_assumptions: dict                  # 滑点/佣金/冲击假设（run spec cost_model + 默认值）

    def to_dict(self) -> dict:
        d = asdict(self)
        d["thresholds"] = {
            "psr_pass": PSR_PASS_THRESHOLD,
            "fold_stability_cv_max": FOLD_STABILITY_CV_MAX,
            "sensitivity_cv_max": SENSITIVITY_CV_MAX,
            "min_regime_cycles": MIN_REGIME_CYCLES,
        }
        return d


def _resolve_dsl_spec(catalog: Catalog, strategy_id: str, tags: dict) -> dict | None:
    """Resolve the run's DSL spec: run tags first, then strategy config."""
    dsl = tags.get("dsl_spec")
    if dsl:
        return dsl
    try:
        strat_df = catalog.query(
            "SELECT parsed_config FROM meta_strategy_configs WHERE strategy_id = ?",
            [strategy_id],
        )
        if not strat_df.is_empty():
            parsed = json.loads(strat_df["parsed_config"].item() or "{}")
            return parsed.get("dsl_spec")
    except Exception as exc:
        logger.debug("_resolve_dsl_spec: %s", exc)
    return None


def _dsl_param_space(dsl: dict) -> dict[str, list[float]]:
    """从 dsl_spec 提取参数空间（各值 ±10%）。

    - 因子权重：score[].weight（非零项）±10%
    - regime 阈值：threshold rules[].position_scale / switch states[].position_scale
      （可确定的标量）±10%；when/enter_when 表达式内数值不做改写（非确定标量）
    """
    space: dict[str, list[float]] = {}
    for item in dsl.get("score") or []:
        w = float(item.get("weight") or 0.0)
        if w != 0:
            space[f"score_weight:{item['factor']}"] = [round(w * 0.9, 10), round(w * 1.1, 10)]
    regime = dsl.get("regime") or None
    if regime:
        for i, rule in enumerate(regime.get("rules") or []):
            if "position_scale" in rule:
                s = float(rule["position_scale"])
                space[f"regime_scale:rules[{i}]"] = [round(s * 0.9, 10), round(s * 1.1, 10)]
        for i, state in enumerate(regime.get("states") or []):
            if "position_scale" in state:
                s = float(state["position_scale"])
                space[f"regime_scale:states[{i}]"] = [round(s * 0.9, 10), round(s * 1.1, 10)]
    return space


def _cap_param_space(space: dict[str, list], max_combos: int) -> tuple[dict, list[str]]:
    """按声明顺序保留参数直到组合数超限；返回（截断后空间, 被丢弃的参数名）。"""
    capped: dict[str, list] = {}
    dropped: list[str] = []
    n = 1
    for key, values in space.items():
        if n * len(values) > max_combos:
            dropped.append(key)
            continue
        capped[key] = values
        n *= len(values)
    return capped, dropped


def _fallback_param_space(top_n: int) -> dict[str, list]:
    """非 DSL 策略退化空间：top_n ±10%（去重后不足两点则视为无可扫参数）。"""
    lo = max(1, round(top_n * 0.9))
    hi = max(1, round(top_n * 1.1))
    values = sorted({lo, top_n, hi} - {top_n}) or []
    if not values:
        return {}
    return {"top_n": sorted({lo, hi})}


class _SuiteSensitivity(GridSearchSensitivity):
    """GridSearchSensitivity 的套件适配：DSL 权重 / regime scale / top_n 参数
    通过重建策略生效（基类只 merge extra，无法影响已构建的 strategy）。"""

    def __init__(
        self,
        *,
        runner: BacktestRunner,
        run_spec: BacktestRunSpec,
        dsl_base: dict | None,
        **kwargs: Any,  # noqa: ANN401 — 透传 GridSearchSensitivity 基类构造参数
    ) -> None:
        super().__init__(**kwargs)
        self._suite_runner = runner
        self._suite_run_spec = run_spec
        self._suite_dsl = dsl_base

    def _create_spec_with_params(self, params: dict) -> BacktestSpec:
        import copy
        from dataclasses import replace as dc_replace

        dsl = copy.deepcopy(self._suite_dsl) if self._suite_dsl else None
        run_spec = self._suite_run_spec
        extra_params: dict = {}
        rebuild = False
        for key, val in params.items():
            if dsl is not None and key.startswith("score_weight:"):
                factor = key.split(":", 1)[1]
                for item in dsl.get("score") or []:
                    if item.get("factor") == factor:
                        item["weight"] = float(val)
                rebuild = True
            elif dsl is not None and key.startswith("regime_scale:"):
                path = key.split(":", 1)[1]           # e.g. rules[0] / states[1]
                kind, idx = path[:-1].split("[")
                target = (dsl.get("regime") or {}).get(kind) or []
                i = int(idx)
                if i < len(target) and "position_scale" in target[i]:
                    target[i]["position_scale"] = float(val)
                rebuild = True
            elif key == "top_n":
                run_spec = dc_replace(run_spec, top_n=int(val))
                rebuild = True
            else:
                extra_params[key] = val

        strategy = (
            self._suite_runner._build_strategy(
                dc_replace(run_spec, dsl_spec=dsl or run_spec.dsl_spec)
            )
            if rebuild
            else self._base_spec.strategy
        )
        new_extra = {**self._base_spec.extra, **extra_params}
        return type(self._base_spec)(
            strategy=strategy,
            prices=self._base_spec.prices,
            start_date=self._base_spec.start_date,
            end_date=self._base_spec.end_date,
            initial_cash=self._base_spec.initial_cash,
            cost_model=self._base_spec.cost_model,
            sizer=self._base_spec.sizer,
            risk_policies=self._base_spec.risk_policies,
            rebalance_frequency=self._base_spec.rebalance_frequency,
            benchmark_asset_id=self._base_spec.benchmark_asset_id,
            universe_id=self._base_spec.universe_id,
            features=self._base_spec.features,
            tags=self._base_spec.tags,
            optimizer=self._base_spec.optimizer,
            extra=new_extra,
            random_seed=self._base_spec.random_seed,
            # B1 装配（fix）：变体 spec 需自带 regime 状态机。基于（可能已
            # 重建的）strategy 重新构造：regime_scale:* 变体的 strategy 已用
            # 改过 scale 的 regime 定义重建 → 状态机扫描的是变体强度；
            # 每次调用返回全新实例，变体间无 latch 泄漏。
            regime_sm=self._suite_runner._regime_sm_for_strategy(strategy),
            # T7 review Finding 1：变体 spec 同样透传协作取消事件
            cancel_event=self._base_spec.cancel_event,
        )


def _cv(values: list[float]) -> float:
    """变异系数 std/|mean|（mean≈0 且 std≈0 时返回 0，否则 inf）。"""
    import statistics as _stats

    if len(values) < 2:
        return 0.0
    mean = _stats.fmean(values)
    std = _stats.pstdev(values)
    if std < 1e-12:
        return 0.0
    if abs(mean) < 1e-12:
        return float("inf")
    return std / abs(mean)


def _slice_fold_sharpes(result: BacktestResult, n_folds: int) -> list[float]:
    """兜底 fold 指标：把已持久化的 portfolio_returns 切成 n 折，逐折算 sharpe。"""
    from cquant.backtest_vector.metrics import compute_metrics

    rets = result.portfolio_returns.get_column("portfolio_return").fill_null(0.0)
    n = len(rets)
    if n < n_folds * 2:
        return []
    size = n // n_folds
    return [
        compute_metrics(rets[i * size: (i + 1) * size]).sharpe_ratio
        for i in range(n_folds)
    ]


def _execute_validation_suite(catalog: Catalog, run_id: str, job_id: str | None = None) -> dict:
    """执行套件各步（单步失败隔离），返回 {steps, psr, dsr, checklist}。

    ``job_id`` 透传 cancel_event 到 suite 内部回测（T7 review Finding 1），
    使取消/超时在敏感性重跑的引擎检查点即时生效。
    """
    from cquant.bt_analyzer.run import (
        AnalysisRunner,
        AnalysisRunSpec,
        load_result,
    )

    result = load_result(run_id, catalog)  # 产物缺失 → 整个套件 failed

    run_row = catalog.query(
        "SELECT strategy_id, dataset_version, tags, "
        "signal_set_version, benchmark_asset_id, cost_model_config "
        "FROM gold_backtest_runs WHERE run_id = ?",
        [run_id],
    )
    run_info = run_row.to_dicts()[0] if not run_row.is_empty() else {}
    tags = json.loads(run_info.get("tags") or "{}")
    dsl_spec = _resolve_dsl_spec(catalog, run_info.get("strategy_id") or "", tags)

    steps: list[dict] = []
    psr: float | None = None
    dsr: float | None = None

    # ── Step 1: PSR/DSR（复用 AnalysisRunner，落 gold_bt_analysis_runs） ──────
    try:
        report = AnalysisRunner(catalog).run(
            result, AnalysisRunSpec(backtest_run_id=run_id)
        )
        psr, dsr = report.psr, report.dsr
        steps.append({"step": "psr_dsr", "status": "completed",
                      "psr": psr, "dsr": dsr})
    except Exception as exc:
        logger.exception("validation-suite psr/dsr failed for %s", run_id)
        steps.append({"step": "psr_dsr", "status": "failed",
                      "error": str(exc)[:300]})

    # ── Step 2: walk-forward（复用 WalkForwardRefit；0 成功折 → 兜底切returns）─
    fold_sharpes: list[float] = []
    fold_source: str | None = None
    try:
        from cquant.bt_analyzer.walk_forward_refit import WalkForwardRefit

        wf = WalkForwardRefit.from_backtest_result(result, n_folds=WF_SUITE_N_FOLDS)
        payload = {
            "step": "walk_forward", "status": "completed",
            "summary": wf.summary(),
            "n_folds": wf.total_folds,
            "successful_folds": wf.successful_folds,
        }
        if wf.successful_folds >= 2:
            fold_sharpes = [
                f.test_metrics.get("sharpe_ratio", 0.0)
                for f in wf.folds if f.success
            ]
            fold_source = "walk_forward"
        else:
            # 重建 spec 无 prices → 引擎无法重跑折；退化为对已持久化收益切片
            fold_sharpes = _slice_fold_sharpes(result, WF_SUITE_N_FOLDS)
            fold_source = "returns_slice"
        payload["fold_source"] = fold_source
        if dsl_spec is not None:
            # D7 标注：套件内 WF 不对 DSL 因子权重做逐折重估
            payload["weights_refit"] = False
            payload["weights_refit_note"] = "权重未重估（walk-forward 复用原始因子权重，不对每折重估权重）"
        payload["fold_sharpes"] = fold_sharpes
        steps.append(payload)
    except Exception as exc:
        logger.exception("validation-suite walk-forward failed for %s", run_id)
        steps.append({"step": "walk_forward", "status": "failed",
                      "error": str(exc)[:300]})

    fold_stable: bool | None = None
    if fold_sharpes:
        fold_cv = _cv(fold_sharpes)
        steps[-1]["fold_sharpe_cv"] = fold_cv
        if fold_source == "returns_slice":
            # 切片估计不构成样本外折：不作稳定/不稳定判定，附注说明数据来源
            steps[-1]["fold_stable"] = None
            steps[-1]["fold_stable_note"] = (
                "分段稳定性为全程切片估计，非样本外折（walk-forward 无成功折，"
                "已退化为对已持久化收益的等分切片）"
            )
        else:
            fold_stable = fold_cv < FOLD_STABILITY_CV_MAX
            steps[-1]["fold_stable"] = fold_stable

    # ── Step 3: 参数敏感性（DSL 权重/regime scale ±10%；非 DSL 退化 top_n） ──
    sensitivity_flat: bool | None = None
    try:
        from cquant.backtest_vector.engine import BacktestSpec
        from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
        from cquant.backtest_vector.sensitivity import ParameterGrid

        if dsl_spec is not None:
            space = _dsl_param_space(dsl_spec)
            mode = "dsl"
        else:
            space = _fallback_param_space(int(tags.get("top_n", 10)))
            mode = "fallback"
        space, dropped = _cap_param_space(space, MAX_SENSITIVITY_COMBOS)
        if not space:
            steps.append({
                "step": "sensitivity", "status": "skipped", "mode": mode,
                "reason": "无可扫描的确定标量参数（DSL 无权重/regime，或 top_n ±10% 无变化）",
            })
        else:
            runner = BacktestRunner(catalog)
            run_spec = BacktestRunSpec(
                dataset_version=run_info.get("dataset_version") or "v1",
                strategy_id=run_info.get("strategy_id") or "",
                # gold_backtest_runs has no start/end columns — use the dates
                # reconstructed from the run's portfolio snapshots instead.
                start_date=result.spec.start_date,
                end_date=result.spec.end_date,
                feature_set_version=run_info.get("signal_set_version") or "",
                benchmark_asset_id=run_info.get("benchmark_asset_id") or "",
                top_n=int(tags.get("top_n", 10)),
                sort_factor=tags.get("sort_factor", "ret_20d"),
                tags=tags,
                rebalance_frequency=tags.get("rebalance_frequency", "1d"),
                strategy_type="DSL" if dsl_spec is not None else "StaticTopN",
                dsl_spec=dsl_spec or {},
                # T7 review Finding 1：suite 内回测透传协作取消事件
                cancel_event=get_job_cancel_event(job_id) if job_id else None,
            )
            prices = runner._load_prices(run_spec)
            if prices.is_empty():
                raise ValueError("no price data for sensitivity re-run")
            features = runner._load_features(run_spec)
            base_strategy = runner._build_strategy(run_spec)
            cost_model = runner._detect_cost_model(prices)
            base_spec = BacktestSpec(
                strategy=base_strategy, prices=prices,
                start_date=run_spec.start_date, end_date=run_spec.end_date,
                initial_cash=run_spec.initial_cash, cost_model=cost_model,
                features=features, tags=tags,
                risk_policies=run_spec.risk_policies,
                extra={"catalog": catalog},
                # B1 装配：DSL regime 段 → 状态机（无 regime 保持 None）
                regime_sm=runner._regime_sm_for_strategy(base_strategy),
                cancel_event=run_spec.cancel_event,
            )
            analyzer = _SuiteSensitivity(
                runner=runner, run_spec=run_spec, dsl_base=dsl_spec,
                base_spec=base_spec, param_grid=ParameterGrid(space),
                primary_metric="sharpe_ratio",
            )
            sens = analyzer.run(catalog)
            primary = [
                v for v in sens.results_df["primary_metric"].to_list()
                if v is not None and math.isfinite(v)
            ]
            sens_cv = _cv(primary) if primary else None
            if sens_cv is not None:
                sensitivity_flat = sens_cv < SENSITIVITY_CV_MAX
            steps.append({
                "step": "sensitivity", "status": "completed", "mode": mode,
                "param_space": space, "dropped_params": dropped,
                "n_combinations": len(sens.combinations),
                "robustness_score": sens.robustness_score,
                "primary_metric_cv": sens_cv,
                "sensitivity_flat": sensitivity_flat,
                "best_params": sens.best_params,
            })
    except JobCancelledError:
        raise  # T7：suite 内回测检查点取消 → 整个套件按已取消收尾（不吞成单步 failed）
    except Exception as exc:
        logger.exception("validation-suite sensitivity failed for %s", run_id)
        steps.append({"step": "sensitivity", "status": "failed",
                      "error": str(exc)[:300]})

    # ── Step 4: regime 周期统计（仅 DSL + regime 段时执行） ────────────────────
    regime_cycles: int | None = None
    regime_sufficient: bool | None = None
    try:
        regime_def = None
        if dsl_spec is not None and dsl_spec.get("regime"):
            from cquant.strategy_dsl.schema import StrategyDSL

            regime_def = StrategyDSL.from_dict(dsl_spec).regime
        if regime_def is None:
            steps.append({"step": "regime_cycles", "status": "skipped",
                          "reason": "非 regime 策略（dsl_spec 无 regime 段）"})
        else:
            # 同源原则（B1 Step4）：优先从实际回测产物的 regime_scale_history
            # （{run_id}_regime.parquet）数状态切换，不另起状态机各算各的；
            # 产物缺失（B1 接线前的历史 run）才退回独立重估。
            transitions: int | None = None
            regime_artifact = pathlib.Path("data/backtest_artifacts") / f"{run_id}_regime.parquet"
            if regime_artifact.exists():
                import polars as pl

                hist = pl.read_parquet(regime_artifact)
                scales = hist.sort("trade_date")["desired_scale"].to_list()
                transitions = sum(
                    1 for a, b in zip(scales, scales[1:])
                    if round(float(a), 6) != round(float(b), 6)
                )
            else:
                from cquant.strategy_dsl.market_context import MarketSeriesContext
                from cquant.strategy_dsl.regime import RegimeStateMachine

                logger.warning(
                    "regime artifact %s missing — falling back to independent "
                    "state-machine re-evaluation (legacy run)",
                    regime_artifact,
                )
                sm = RegimeStateMachine(regime_def, MarketSeriesContext(catalog))
                trade_dates = result.portfolio_returns.get_column("trade_date").to_list()
                prev_key = None
                transitions = 0
                for td in trade_dates:
                    rr = sm.evaluate(td)
                    key = (rr.state, round(float(rr.position_scale), 6))
                    if prev_key is not None and key != prev_key:
                        transitions += 1
                    prev_key = key
            regime_cycles = transitions
            regime_sufficient = transitions >= MIN_REGIME_CYCLES
            steps.append({
                "step": "regime_cycles", "status": "completed",
                "cycles": regime_cycles,
                "min_required": MIN_REGIME_CYCLES,
                "sufficient": regime_sufficient,
            })
    except Exception as exc:
        logger.exception("validation-suite regime cycles failed for %s", run_id)
        steps.append({"step": "regime_cycles", "status": "failed",
                      "error": str(exc)[:300]})

    # ── cost assumptions（醒目展示默认值） ────────────────────────────────────
    from cquant.backtest_vector.costs import CostModel

    try:
        cm_cfg = json.loads(run_info.get("cost_model_config") or "{}")
    except Exception:
        cm_cfg = {}
    defaults = CostModel()
    cost_assumptions = {
        "run_config": cm_cfg,
        "defaults": {
            "commission_rate": str(defaults.commission_rate),
            "min_commission": str(defaults.min_commission),
            "stamp_duty_rate": str(defaults.stamp_duty_rate),
            "stamp_duty_side": defaults.stamp_duty_side,
            "slippage_rate": str(defaults.slippage_rate),
            "market_impact_rate": str(defaults.market_impact_rate),
        },
        "defaults_used": cm_cfg in ({}, {"model": "default"}),
    }
    if cost_assumptions["defaults_used"]:
        cost_assumptions["note"] = (
            "该回测使用默认成本假设（佣金/印花税/滑点/冲击均为默认值）——"
            "结论依赖这些假设，请确认与目标市场的实际成本一致"
        )

    checklist = ValidationChecklist(
        # 三态：None=PSR 步失败（无法计算），非 False
        psr_pass=(None if psr is None else psr > PSR_PASS_THRESHOLD),
        fold_stable=fold_stable,
        sensitivity_flat=sensitivity_flat,
        fold_source=fold_source,
        regime_cycles_sufficient=regime_sufficient,
        cost_assumptions=cost_assumptions,
    )
    return {"steps": steps, "psr": psr, "dsr": dsr, "checklist": checklist}


class ValidationSuiteBody(BaseModel):
    """Request body for the one-click validation suite (reserved)."""
    n_folds: int | None = None


@router.post("/{run_id}/validation-suite")
async def run_validation_suite(
    run_id: str,
    background_tasks: BackgroundTasks,
    catalog: CatalogDep,
    body: ValidationSuiteBody | None = None,
) -> dict:
    """一键验证套件：walk-forward + PSR/DSR + 参数敏感性 + regime 周期统计。

    复用 JOB_SEMAPHORE 的 job 生命周期（_save_job + GET /backtests/jobs/{job_id}
    轮询）；套件内各步骤独立 try/except——单步失败不炸整个套件，结果里标
    failed + 原因。聚合 ValidationSuiteResult 落 gold_validation_suites，
    通过 GET /backtests/{run_id}/validation-suite 读取最近结果。
    """
    df = catalog.query(
        "SELECT run_id, status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")
    if df["status"][0] != "completed":
        raise HTTPException(status_code=422, detail="Only completed backtests can be validated")

    _ensure_job_table(catalog)
    _ensure_validation_table(catalog)
    job_id = str(uuid.uuid4())
    _save_job(catalog, job_id, job_type="validation_suite", status="running", run_id=run_id)

    def _run_suite() -> None:
        try:
            _ensure_validation_table(catalog)
            outcome = _execute_validation_suite(catalog, run_id, job_id=job_id)
            suite_id = str(uuid.uuid4())
            created = datetime.now(tz=UTC).isoformat()
            catalog.execute(
                "INSERT INTO gold_validation_suites "
                "(suite_id, run_id, psr, dsr, checklist_json, steps_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    suite_id, run_id, outcome["psr"], outcome["dsr"],
                    json.dumps(outcome["checklist"].to_dict(), default=str),
                    json.dumps(outcome["steps"], default=str),
                    created,
                ],
            )
            if not _terminal_reason_set(job_id):
                _save_job(catalog, job_id, "validation_suite", "completed", run_id=run_id)
        except JobCancelledError:
            raise  # P5: 终态由 run_job_async 持久化
        except Exception as exc:
            logger.exception("Validation suite job %s failed", job_id)
            _save_job(catalog, job_id, "validation_suite", "failed", run_id=run_id,
                      error=f"Validation suite failed: {str(exc)[:200]}")

    background_tasks.add_task(run_job_async, _run_suite, job_id=job_id, job_type="validation_suite", catalog=catalog)
    return {"job_id": job_id, "run_id": run_id, "status": "running"}


@router.get("/{run_id}/validation-suite")
async def get_validation_suite(run_id: str, catalog: CatalogDep) -> dict:
    """读取最近一次验证套件结果（前端轮询）。"""
    _ensure_validation_table(catalog)
    df = catalog.query(
        "SELECT suite_id, run_id, psr, dsr, checklist_json, steps_json, created_at "
        "FROM gold_validation_suites WHERE run_id = ? ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No validation suite found for run '{run_id}'")
    row = df.to_dicts()[0]

    def _parse(raw: object) -> object:
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {}
        return raw

    return {
        "suite_id": row["suite_id"],
        "run_id": row["run_id"],
        "psr": row["psr"],
        "dsr": row["dsr"],
        "checklist": _parse(row.get("checklist_json")),
        "steps": _parse(row.get("steps_json")),
        "created_at": str(row.get("created_at", "")),
    }


# ── AI Research Report (Phase 4 T6) ──────────────────────────────────────────

_RESEARCH_REPORT_DDL = """
CREATE TABLE IF NOT EXISTS gold_research_reports (
    report_id   VARCHAR PRIMARY KEY,
    run_id      VARCHAR NOT NULL,
    content_md  VARCHAR NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL
)
"""


def _ensure_research_report_table(catalog: Catalog) -> None:
    """Create gold_research_reports if missing (idempotent)."""
    try:
        catalog.execute(_RESEARCH_REPORT_DDL)
    except Exception as exc:
        logger.debug("_ensure_research_report_table: %s", exc)


_REPORT_METRIC_KEYS = (
    "total_return", "annualized_return", "sharpe_ratio", "sortino_ratio",
    "calmar_ratio", "max_drawdown", "win_rate", "annualized_volatility",
    "information_ratio", "alpha", "beta",
)


def _build_report_context(catalog: Catalog, run_id: str) -> tuple[dict, str]:
    """Collect run metadata + metrics + analysis + validation checklist.

    Returns (meta dict for the fallback writer, markdown context string).
    Each section is individually tolerated-missing.
    """
    meta: dict = {"run_id": run_id}
    try:
        df = catalog.query(
            "SELECT run_id, strategy_id, engine, status, dataset_version, "
            "started_at, completed_at FROM gold_backtest_runs WHERE run_id = ?",
            [run_id],
        )
        if not df.is_empty():
            meta.update(df.to_dicts()[0])
    except Exception as exc:
        logger.warning("report context: run meta unavailable for %s: %s", run_id, exc)

    metrics: dict = {}
    mpath = _safe_metrics_path(run_id)
    if mpath and mpath.exists():
        try:
            metrics = json.loads(mpath.read_text())
        except Exception as exc:
            logger.warning("report context: metrics unreadable for %s: %s", run_id, exc)
    meta["metrics"] = metrics

    analysis: dict = {}
    try:
        adf = catalog.query(
            "SELECT psr, dsr, overall_overfit_score, summary "
            "FROM gold_bt_analysis_runs WHERE backtest_run_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            [run_id],
        )
        if not adf.is_empty():
            analysis = adf.to_dicts()[0]
    except Exception as exc:
        logger.debug("report context: analysis unavailable for %s: %s", run_id, exc)
    meta["analysis"] = analysis

    checklist: dict = {}
    try:
        cdf = catalog.query(
            "SELECT checklist_json FROM gold_validation_suites WHERE run_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            [run_id],
        )
        if not cdf.is_empty():
            raw = cdf["checklist_json"].item()
            if isinstance(raw, str):
                checklist = json.loads(raw)
            elif raw is not None:
                checklist = raw
    except Exception as exc:
        logger.debug("report context: validation checklist unavailable for %s: %s", run_id, exc)
    meta["validation_checklist"] = checklist

    lines = [
        f"# 回测上下文（run_id={run_id}）",
        f"- 策略: {meta.get('strategy_id') or '—'}（引擎 {meta.get('engine') or '—'}）",
        f"- 数据集: {meta.get('dataset_version') or '—'}",
        f"- 时间: {meta.get('started_at') or '—'} ~ {meta.get('completed_at') or '—'}",
        "## 核心指标",
    ]
    for k in _REPORT_METRIC_KEYS:
        v = metrics.get(k)
        lines.append(f"- {k}: {v if v is not None else '—'}")
    if analysis:
        lines.append("## 过拟合分析（若已有）")
        lines.append(
            f"- PSR: {analysis.get('psr')}  DSR: {analysis.get('dsr')}  "
            f"过拟合得分: {analysis.get('overall_overfit_score')}"
        )
        if analysis.get("summary"):
            lines.append(f"- 摘要: {analysis['summary']}")
    if checklist:
        lines.append("## 验证套件清单（若已有）")
        for k in ("psr_pass", "fold_stable", "sensitivity_flat", "regime_cycles_sufficient"):
            if k in checklist:
                lines.append(f"- {k}: {checklist[k]}")
    return meta, "\n".join(lines)


def _fallback_report_md(meta: dict) -> str:
    """Deterministic Chinese markdown when no LLM provider is available."""
    m = meta.get("metrics") or {}
    a = meta.get("analysis") or {}

    def pct(key: str) -> str:
        v = m.get(key)
        return "—" if v is None else f"{float(v) * 100:.2f}%"

    return "\n".join([
        "# 回测研究报告（自动生成）",
        f"run_id: {meta.get('run_id', '')}  策略: {meta.get('strategy_id') or '—'}  "
        f"数据集: {meta.get('dataset_version') or '—'}",
        "## 核心指标",
        f"- 总收益率 {pct('total_return')}，年化收益 {pct('annualized_return')}，"
        f"Sharpe {m.get('sharpe_ratio', '—')}",
        f"- 最大回撤 {pct('max_drawdown')}，胜率 {pct('win_rate')}，"
        f"年化波动率 {pct('annualized_volatility')}",
        "## 统计检验",
        f"- PSR {a.get('psr', '—')} / DSR {a.get('dsr', '—')}（> 0.95 视为通过）",
        "## 风险与不确定性",
        "- 以上结果基于历史数据与成本假设回测得出，存在过拟合、市场状态切换与成本假设偏差风险。",
        "- 本报告仅供研究参考，不构成投资建议，禁止据此执行真实交易。",
    ])


def _invoke_report_writer(context_md: str, meta: dict) -> str:
    """Run the report_writer agent over the run context.

    Falls back to a deterministic Chinese summary when no LLM provider is
    configured or the agent call fails (offline-friendly).
    """

    async def _run() -> str:
        from cquant.ai_advisor import SafetyPolicy
        from cquant.ai_advisor.agents import ReportWriterAgent
        from cquant.api_server.routes.advisor import _build_provider

        agent = ReportWriterAgent(_build_provider(), SafetyPolicy(), max_tokens=3072)
        turn = await agent.act(
            context_md + "\n\n请基于以上上下文用中文撰写结构化研究报告。",
            [],
        )
        return turn.content.strip()

    content = ""
    try:
        content = asyncio.run(_run())
    except Exception as exc:
        logger.warning("report_writer agent failed for %s: %s — using fallback",
                       meta.get("run_id"), exc)
    if not content or "api key is not configured" in content.lower():
        content = _fallback_report_md(meta)
    return content


def _append_report_charts(catalog: Catalog, content_md: str, meta: dict) -> str:
    """Append ``[CHART:...]`` spec markers to the report markdown (backlog #6).

    Wires ``ai_advisor.chart_generator`` into the report path: a metric-cards
    block for the headline metrics and (when snapshots exist) a NAV line
    chart. Markers ride inside ``content_md`` — the report tab renders them
    verbatim as chart specs. Best-effort: any failure keeps the text report.
    """
    try:
        from cquant.ai_advisor.chart_generator import ChartGenerator

        gen = ChartGenerator()
        m = meta.get("metrics") or {}

        def pct(key: str) -> str:
            v = m.get(key)
            return "—" if v is None else f"{float(v) * 100:.2f}%"

        cards = [
            {"label": "总收益率", "value": pct("total_return")},
            {"label": "年化收益", "value": pct("annualized_return")},
            {"label": "Sharpe", "value": m.get("sharpe_ratio", "—")},
            {"label": "最大回撤", "value": pct("max_drawdown")},
            {"label": "胜率", "value": pct("win_rate")},
            {"label": "年化波动率", "value": pct("annualized_volatility")},
        ]
        parts = [content_md, gen.metric_cards(cards, title="核心指标").to_marker()]

        nav_df = catalog.query(
            "SELECT trade_date, nav FROM gold_portfolio_snapshots "
            "WHERE run_id = ? ORDER BY trade_date",
            [meta.get("run_id")],
        )
        if not nav_df.is_empty():
            nav_points = [
                {"date": str(d), "nav": float(v)}
                for d, v in zip(nav_df["trade_date"].to_list(), nav_df["nav"].to_list())
            ]
            parts.append(
                gen.line(nav_points, y_keys=["nav"], title="组合净值曲线").to_marker()
            )
        return "\n\n".join(parts)
    except Exception as exc:
        logger.warning("report chart append failed for %s: %s", meta.get("run_id"), exc)
        return content_md


def _mirror_report_to_knowledge_base(
    kb: KnowledgeBaseService, report_id: str, run_id: str, content_md: str
) -> bool:
    """Persist the report markdown into the knowledge base (best-effort).

    The report is written to a .md file and ingested as a research document.
    Failure is tolerated (warning only) — DuckDB remains the source of truth.
    """
    try:
        from cquant.knowledge_base.schemas.document import IngestRequest

        out_dir = pathlib.Path("knowledge/raw_generated")
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{report_id}.md"
        path.write_text(content_md, encoding="utf-8")
        kb.ingest(IngestRequest(
            uri=str(path),
            logical_type="research",
            source_name="cQuant AI Advisor",
            title=f"AI 研报 — 回测 {run_id[:12]}",
        ))
        return True
    except Exception as exc:
        logger.warning("Knowledge-base mirror failed for report %s: %s", report_id, exc)
        return False


@router.post("/{run_id}/report")
async def generate_research_report(
    run_id: str,
    background_tasks: BackgroundTasks,
    catalog: CatalogDep,
    kb: KBServiceDep,
) -> dict:
    """触发 AI 研究报告生成（后台异步执行，job 轮询同 /analyze）。

    以 run 元数据 + 核心指标 + 过拟合分析 + 验证清单为上下文调用
    report_writer agent，产出中文 Markdown 研报；结果落 gold_research_reports
    并尽力镜像到知识库（失败仅 warning）。
    """
    df = catalog.query(
        "SELECT run_id, status FROM gold_backtest_runs WHERE run_id = ?", [run_id]
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")
    if df["status"][0] != "completed":
        raise HTTPException(status_code=422, detail="Only completed backtests can be reported")

    _ensure_job_table(catalog)
    _ensure_research_report_table(catalog)
    job_id = str(uuid.uuid4())
    _save_job(catalog, job_id, job_type="report", status="running", run_id=run_id)

    def _run_report() -> None:
        try:
            _ensure_research_report_table(catalog)
            meta, ctx_md = _build_report_context(catalog, run_id)
            content_md = _invoke_report_writer(ctx_md, meta)
            content_md = _append_report_charts(catalog, content_md, meta)
            report_id = str(uuid.uuid4())
            catalog.execute(
                "INSERT INTO gold_research_reports (report_id, run_id, content_md, created_at) "
                "VALUES (?, ?, ?, ?)",
                [report_id, run_id, content_md, datetime.now(tz=UTC).isoformat()],
            )
            if not _mirror_report_to_knowledge_base(kb, report_id, run_id, content_md):
                logger.warning("Report %s persisted to DuckDB only (KB mirror failed)", report_id)
            if not _terminal_reason_set(job_id):
                _save_job(catalog, job_id, "report", "completed", run_id=run_id)
        except JobCancelledError:
            raise  # P5: 终态由 run_job_async 持久化
        except Exception as exc:
            logger.exception("Report job %s failed", job_id)
            _save_job(catalog, job_id, "report", "failed", run_id=run_id,
                      error=f"Report failed: {str(exc)[:200]}")

    background_tasks.add_task(run_job_async, _run_report, job_id=job_id, job_type="report", catalog=catalog)
    return {"job_id": job_id, "run_id": run_id, "status": "running"}


@router.get("/{run_id}/report")
async def get_research_report(run_id: str, catalog: CatalogDep) -> dict:
    """返回最新一次 AI 研究报告（Markdown）。无报告时 404。"""
    _ensure_research_report_table(catalog)
    df = catalog.query(
        "SELECT report_id, run_id, content_md, created_at FROM gold_research_reports "
        "WHERE run_id = ? ORDER BY created_at DESC LIMIT 1",
        [run_id],
    )
    if df.is_empty():
        raise HTTPException(status_code=404, detail=f"No research report found for run '{run_id}'")
    row = df.to_dicts()[0]
    row["created_at"] = str(row.get("created_at", ""))
    return row


# ── Calendar Analysis ───────────────────────────────────────────────────────


@router.get("/{run_id}/calendar-analysis")
async def get_calendar_analysis(run_id: str, catalog: CatalogDep) -> dict:
    """Calendar effect analysis for a backtest run (month, weekday, month-end)."""
    import polars as pl

    from cquant.bt_analyzer.calendar_analysis import CalendarAnalyzer

    metrics_path = _safe_metrics_path(run_id)
    if metrics_path is None:
        raise HTTPException(status_code=400, detail="Invalid run_id format")

    # Load portfolio returns from the backtest artifacts
    if not metrics_path.exists():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    with open(metrics_path) as f:
        bt_data = json.load(f)

    # Extract nav series and convert to returns
    snapshots = bt_data.get("snapshots", [])
    if not snapshots:
        raise HTTPException(status_code=422, detail="No snapshot data available for calendar analysis")

    nav_data = []
    prev_nav = None
    for snap in snapshots:
        nav = snap.get("nav", 1.0)
        ret = (nav / prev_nav - 1) if prev_nav and prev_nav > 0 else 0.0
        nav_data.append({"trade_date": snap.get("trade_date", ""), "returns": ret})
        prev_nav = nav

    df = pl.DataFrame(nav_data)
    analyzer = CalendarAnalyzer()
    result = analyzer.analyze(df)
    return result.to_dict()


# ── Trade Analysis ──────────────────────────────────────────────────────────


@router.get("/{run_id}/trade-analysis")
async def get_trade_analysis(run_id: str, catalog: CatalogDep) -> dict:
    """Trade-level analysis: holding periods, win/loss streaks, profit factor."""

    from cquant.bt_analyzer.trade_analysis import TradeAnalyzer

    metrics_path = _safe_metrics_path(run_id)
    if metrics_path is None:
        raise HTTPException(status_code=400, detail="Invalid run_id format")

    if not metrics_path.exists():
        raise HTTPException(status_code=404, detail=f"Backtest run '{run_id}' not found")

    # Load fills from the fills table
    try:
        fills_df = catalog.query(
            "SELECT trade_date, asset_id, side, price, qty, notional "
            "FROM silver_fills WHERE run_id = ? ORDER BY asset_id, trade_date",
            [run_id],
        )
    except Exception:
        # Fallback: try loading from artifacts
        fills_df = None

    if fills_df is None or fills_df.is_empty():
        raise HTTPException(status_code=422, detail="No trade/fill data available for trade analysis")

    analyzer = TradeAnalyzer()
    result = analyzer.analyze(fills_df)
    return result.to_dict()
