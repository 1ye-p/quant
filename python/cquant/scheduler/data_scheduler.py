"""cquant.scheduler.data_scheduler — APScheduler-based data pipeline scheduler.

Runs recurring jobs (all times CST):
  1.  price_ingest             — daily at 16:35
  2.  fundamentals             — daily at 17:00
  3.  valuation_daily          — daily at 17:30
  4.  alerts                   — daily at 18:00
  5.  health                   — daily at 08:00
  6.  daily_prediction         — daily at 18:05
  7.  weekly_retrain           — Sunday 20:00 (full ML pipeline)
  8.  gold_cleanup             — daily at 03:00
  9.  daily_prices             — daily at 18:00 (post-close price ingest)
  10. daily_valuation          — daily at 18:30 (post-close valuation update)
  11. quarterly_fundamentals   — daily at 19:00 (end-of-day fundamentals refresh)
  12. ext_indicator_refresh    — daily at 18:15 (builtin external indicators)
  16. minute_ingest            — daily at 18:40 (T1-A minute bars → parquet lake)
  17. fundflow_ingest          — daily at 18:50 (L2-T1 THS_HF 资金流 → fundflow 湖)
  18. l2_indicator_refresh     — daily at 19:00 (L2-T2 指标引擎 → gold_l2_indicators
                                 + D4 日聚合 S2 桥；排在 fundflow_ingest 之后)
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from cquant.scheduler.scheduler_lock import acquire_scheduler_lock, lock_path_from_env

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

T = TypeVar("T")

logger = logging.getLogger(__name__)

# F3: single-instance lock — shared with the api host (api_server/data_scheduler).
_SCHEDULER_LOCK_PATH = lock_path_from_env()

# Job ids registered by this host's start() — logged when the lock is lost so
# operators see exactly which pipelines are (not) covered.
_HOST_JOB_IDS = (
    "price_ingest",
    "fundamentals",
    "valuation_daily",
    "alerts",
    "health",
    "daily_prediction",
    "weekly_retrain",
    "gold_cleanup",
    "strategy_optimization",
    "ext_indicator_refresh",
    "catalog_backup",
    "minute_ingest",
    "fundflow_ingest",
    "l2_indicator_refresh",
)

# Jobs only this host registers (the api host covers the ingest/refresh pair):
# if this host yields the lock, these run nowhere.
_HOST_EXCLUSIVE_JOBS = ("gold_cleanup", "weekly_retrain", "strategy_optimization")

# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------

def _with_retry(
    fn: Callable[..., T],
    *args: Any,  # noqa: ANN401 — 透传给 fn 的位置参数，类型由 fn 契约持有
    max_retries: int = 3,
    base_delay: float = 2.0,
    **kwargs: Any,  # noqa: ANN401 — 透传给 fn 的关键字参数，类型由 fn 契约持有
) -> T:
    """Call *fn* with exponential-backoff retry.

    Parameters
    ----------
    fn
        Callable to invoke.
    *args, **kwargs
        Forwarded to *fn*.
    max_retries
        Maximum number of retry attempts (default 3).
    base_delay
        Initial delay in seconds; doubled on each retry.

    Returns
    -------
    Any
        Return value of *fn* on success.

    Raises
    ------
    Exception
        Re-raises the last exception after all retries exhausted.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            delay = base_delay * (2 ** (attempt - 1))
            logger.warning(
                "Attempt %d/%d failed (%s), retrying in %.1fs ...",
                attempt, max_retries, exc, delay,
            )
            time.sleep(delay)
    raise last_exc  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Job implementations
# ---------------------------------------------------------------------------

def _job_price_ingest(catalog: Catalog) -> None:
    """Incremental price ingestion: latest silver date -> today."""
    from cquant.core.enums import Frequency, Market
    from cquant.datahub.connectors.akshare_connector import AKShareConnector
    from cquant.datahub.ingest import IngestionSpec, MarketIngestionOrchestrator

    latest_df = catalog.query("SELECT MAX(trade_date) as last_date FROM silver_prices_1d")
    if latest_df.is_empty() or latest_df["last_date"][0] is None:
        from datetime import date, timedelta
        start_date = date.today() - timedelta(days=30)
    else:
        from datetime import date, timedelta
        start_date = latest_df["last_date"][0] + timedelta(days=1)

    from datetime import date
    end_date = date.today()
    if start_date > end_date:
        logger.info("DataScheduler: data is up to date, skipping price ingest")
        return

    logger.info("DataScheduler: price ingest %s -> %s", start_date, end_date)
    orchestrator = MarketIngestionOrchestrator(catalog, [AKShareConnector()])
    spec = IngestionSpec(
        market=Market.CN,
        symbols=[],  # empty = ingest all available
        start_date=start_date,
        end_date=end_date,
        frequency=Frequency.D1,
    )
    orchestrator.ingest(spec)
    logger.info("DataScheduler: price ingest completed")


def _job_fundamentals(catalog: Catalog) -> None:
    """Update fundamentals from the configured data source."""
    from cquant.datahub.pipelines.fundamentals_updater import update_fundamentals

    count = update_fundamentals(catalog, source="akshare")
    logger.info("DataScheduler: fundamentals updated (%d rows)", count)


def _job_valuation_daily(catalog: Catalog) -> None:
    """Update silver_valuation_daily for all assets (latest trade date)."""
    from datetime import date

    from cquant.datahub.connectors.tushare_connector import TushareConnector
    from cquant.datahub.pipelines.valuation_daily_updater import ValuationDailyUpdater

    asset_ids = _load_asset_ids(catalog)
    if not asset_ids:
        logger.info("DataScheduler: no assets found, skipping valuation daily update")
        return

    connector = TushareConnector()
    updater = ValuationDailyUpdater(catalog, connector)
    trade_date = date.today().isoformat()
    count = updater.update(asset_ids, trade_date)
    logger.info("DataScheduler: valuation daily updated (%d assets)", count)


def _load_asset_ids(catalog: Catalog) -> list[str]:
    """Load all asset IDs from silver_assets."""
    try:
        df = catalog.query("SELECT DISTINCT asset_id FROM silver_assets LIMIT 5000")
        return df["asset_id"].to_list() if not df.is_empty() else []
    except Exception:
        return []


def _job_alerts(catalog: Catalog) -> None:
    """Check for alert conditions (price limits, drawdown, etc.)."""
    logger.info("DataScheduler: alert check started")
    # Placeholder — integrate with riskguard alerts when available
    try:
        # Example: check for any positions exceeding risk thresholds
        df = catalog.query(
            "SELECT COUNT(*) AS cnt FROM gold_portfolio_snapshots "
            "WHERE trade_date = CURRENT_DATE"
        )
        if not df.is_empty():
            logger.info("DataScheduler: alert check completed, %d snapshots today", df["cnt"][0])
        else:
            logger.info("DataScheduler: alert check completed, no snapshots today")
    except Exception:
        logger.info("DataScheduler: alert check completed (no snapshot table)")


def _job_daily_prediction(catalog: Catalog) -> None:
    """Run daily prediction using the production model from the registry."""
    logger.info("DataScheduler: daily prediction started")
    try:
        from cquant.ml_lab.model_registry import ModelRegistry

        registry = ModelRegistry(catalog)

        # Find all production models
        prod_models = registry.list_models(stage="production")
        if not prod_models:
            logger.info("DataScheduler: no production models registered, skipping prediction")
            return

        from cquant.ml_lab.predict_service import run_online_prediction

        for model in prod_models:
            model_id = model["model_id"]
            model_version = model["model_version"]
            logger.info("DataScheduler: running prediction for %s (%s)", model_id, model_version)
            try:
                result = run_online_prediction(
                    catalog=catalog,
                    model_version=model_version,
                    top_n=50,
                )
                logger.info(
                    "DataScheduler: prediction completed for %s — %d assets, date=%s",
                    model_id, result.get("total_assets", 0), result.get("date", "unknown"),
                )
            except Exception as exc:
                logger.error("DataScheduler: prediction failed for %s: %s", model_id, exc)
    except Exception as exc:
        logger.error("DataScheduler: daily prediction job failed: %s", exc)


def _job_health(catalog: Catalog) -> None:
    """Daily health check: verify data freshness and table integrity."""
    logger.info("DataScheduler: health check started")
    checks: dict[str, str] = {}

    # Check silver_prices_1d freshness
    try:
        df = catalog.query("SELECT MAX(trade_date) AS latest FROM silver_prices_1d")
        if not df.is_empty() and df["latest"][0] is not None:
            checks["silver_prices_1d"] = f"latest={df['latest'][0]}"
        else:
            checks["silver_prices_1d"] = "EMPTY"
    except Exception as exc:
        checks["silver_prices_1d"] = f"ERROR: {exc}"

    # Check silver_fundamentals
    try:
        df = catalog.query("SELECT COUNT(*) AS cnt FROM silver_fundamentals")
        checks["silver_fundamentals"] = f"{df['cnt'][0]} rows"
    except Exception:
        checks["silver_fundamentals"] = "table missing"

    for table, status in checks.items():
        logger.info("  %-25s %s", table, status)

    logger.info("DataScheduler: health check completed")


def _job_gold_cleanup(catalog: Catalog) -> None:
    """Daily gold-layer retention cleanup.

    - Cascade-delete run-scoped gold data older than the retention window
      (default 90 days), keyed off ``gold_backtest_runs.completed_at``.
    - Evict the oldest ``feature_set_version`` slices from the shared factor
      cache (gold_factor_values), keeping the N newest.
    """
    from cquant.scheduler.cleanup import GoldTableCleaner

    cleaner = GoldTableCleaner(catalog)

    run_summary = cleaner.cleanup_run_scoped(retention_days=90)
    if run_summary.get("_expired_runs", 0) > 0:
        logger.info(
            "DataScheduler: gold run-scoped cleanup — %s",
            {k: v for k, v in run_summary.items() if not k.startswith("_")},
        )
    else:
        logger.info("DataScheduler: gold run-scoped cleanup — no expired runs")

    cache_summary = cleaner.cleanup_factor_cache(keep_versions=10)
    if cache_summary.get("versions_evicted", 0) > 0:
        logger.info(
            "DataScheduler: gold factor-cache cleanup — evicted %d versions, %d rows",
            cache_summary["versions_evicted"], cache_summary["rows_deleted"],
        )
    else:
        logger.info("DataScheduler: gold factor-cache cleanup — nothing evicted")


def _job_strategy_optimization(catalog: Catalog) -> None:
    """Weekly strategy optimization: run StrategyOptimizationJob for every
    configured strategy and notify via registered channels when a report
    requires human review. Reports are persisted by the job itself; this
    scheduler NEVER applies new parameters automatically.
    """
    import json as _json

    logger.info("DataScheduler: strategy optimization started")
    from cquant.scheduler.strategy_optimizer import (
        STATUS_NEEDS_REVIEW,
        StrategyOptimizationJob,
    )

    df = catalog.query(
        "SELECT strategy_id, parsed_config FROM meta_strategy_configs"
    )
    if df.is_empty():
        logger.info("DataScheduler: no strategies configured, skipping optimization")
        return

    job = StrategyOptimizationJob(catalog)
    needs_review: list[str] = []
    for row in df.to_dicts():
        strategy_id = row["strategy_id"]
        raw = row.get("parsed_config")
        if isinstance(raw, str):
            try:
                config = _json.loads(raw)
            except (TypeError, ValueError):
                config = {}
        elif isinstance(raw, dict):
            config = raw
        else:
            config = {}
        try:
            report = job.run(strategy_id, config)
        except Exception as exc:  # defensive: job.run already catches
            logger.error("Strategy optimization crashed for %s: %s", strategy_id, exc)
            continue
        if report.status == STATUS_NEEDS_REVIEW:
            needs_review.append(strategy_id)

    if needs_review:
        logger.info(
            "DataScheduler: %d strategies need optimization review: %s",
            len(needs_review), ", ".join(needs_review),
        )
        _notify_needs_review(catalog, needs_review)
    else:
        logger.info("DataScheduler: strategy optimization completed — no reviews needed")


def _notify_needs_review(catalog: Catalog, strategy_ids: list[str]) -> None:
    """Send an alert through all enabled notification channels (best-effort)."""
    import json as _json

    from cquant.api_server.notification_channel import get_channel

    try:
        df = catalog.query(
            "SELECT channel_type, config_json FROM meta_notification_channels "
            "WHERE enabled = TRUE"
        )
    except Exception:
        df = None

    channels: list[Any] = []
    if df is not None and not df.is_empty():
        for row in df.to_dicts():
            try:
                ch = get_channel(row["channel_type"], _json.loads(row["config_json"]))
                if ch is not None:
                    channels.append(ch)
            except Exception:
                continue
    if not channels:
        logger.info("DataScheduler: no notification channels configured, log-only alert")
        return

    title = "策略优化建议待审核"
    message = (
        f"以下 {len(strategy_ids)} 个策略的自动寻优报告需要人工审核：\n"
        + "\n".join(f"- {sid}" for sid in strategy_ids)
        + "\n请前往 策略页面 → 优化报告 查看详情并确认是否应用新参数。"
    )
    for ch in channels:
        try:
            ch.send(title, message, severity="warning")
        except Exception as exc:
            logger.warning("Notification via %s failed: %s", ch.channel_type, exc)


def _job_catalog_backup(catalog: Catalog) -> None:
    """Backup the catalog (CHECKPOINT → copy → gzip → rotate). F3."""
    from cquant.scheduler.catalog_backup import run_catalog_backup

    result = run_catalog_backup(catalog)
    if "error" in result:
        raise RuntimeError(result["error"])


def _job_ext_indicator_refresh(catalog: Catalog) -> None:
    """Refresh builtin external indicators via adapters (akshare/tushare)."""
    from cquant.datahub.pipelines.indicator_sources.refresh import (
        run_external_indicator_refresh,
    )

    summary = run_external_indicator_refresh(catalog, trigger="scheduled")
    logger.info(
        "DataScheduler: ext indicator refresh completed — %d ok / %d failed",
        summary.ok_count, summary.error_count,
    )


def _job_minute_ingest(catalog: Catalog) -> None:
    """T1-A: 分钟级增量回灌（iFinD → parquet 湖；锚定 manifest 后追加）。

    就绪前置：``CQUANT_IFIND_REFRESH_TOKEN``（真实）或 ``CQUANT_IFIND_MOCK=1``
    （离线验证）。两者皆无 → 显式 skipped 留痕（不硬失败：凭证到位前该
    job 每天空转报错只会淹没日志；skipped 状态可查 _scheduler_runs）。
    每日增量 ~160 万条（全市场 1m），配额预算默认 1000 万条/日（环境变量
    ``CQUANT_MINUTE_INGEST_BUDGET`` 可调，与回灌任务共享周配额——R5）。
    """
    import os
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    from cquant.datahub.connectors.ifind_http_connector import mock_from_env
    from cquant.datahub.pipelines.minute_ingest import run_minute_ingest

    mock = mock_from_env()
    has_token = bool(os.environ.get("CQUANT_IFIND_REFRESH_TOKEN")
                     or os.environ.get("IFIND_REFRESH_TOKEN"))
    if not (mock or has_token):
        logger.warning(
            "DataScheduler: minute ingest skipped — 无 iFinD 凭证且未开 mock"
            "（设 CQUANT_IFIND_REFRESH_TOKEN 或 CQUANT_IFIND_MOCK=1）"
        )
        try:  # best-effort 留痕（与 _record_run 同构）
            catalog.execute(
                "INSERT INTO _scheduler_runs VALUES (?, ?, ?)",
                ["minute_ingest", datetime.now(tz=UTC),
                 "skipped_no_credentials"],
            )
        except Exception:
            logger.debug("Failed to record minute_ingest skip", exc_info=True)
        return

    budget = os.environ.get("CQUANT_MINUTE_INGEST_BUDGET")
    report = run_minute_ingest(
        catalog,
        start=_date.today() - _timedelta(days=5),  # 湖锚前移后此窗口自动收敛为增量
        end=_date.today(),
        freq="1m",
        mock=mock or None,
        quota_budget=int(budget) if budget else 10_000_000,
    )
    logger.info(
        "DataScheduler: minute ingest %s — %s~%s rows=%s",
        report.get("status"), report.get("start"), report.get("end"),
        report.get("rows_written"),
    )


def _job_fundflow_ingest(catalog: Catalog) -> None:
    """L2-T1: THS_HF 资金流增量回灌（监视池范围 → fundflow 湖 dataset）。

    就绪前置与 minute_ingest 同（``CQUANT_IFIND_REFRESH_TOKEN`` 或
    ``CQUANT_IFIND_MOCK=1``；皆无 → skipped 留痕）。**监视池为空 →
    skipped_watchlist_empty 留痕**（不硬失败：池未配置是该 job 的合法
    前置态；配好池自然恢复，空池硬报错只会淹没日志）。
    每日增量 ~7.2 万行（300 只 × 240 bar），配额预算默认 100 万条/日
    （``CQUANT_FUNDFLOW_INGEST_BUDGET`` 可调）。**dataVol 口径未知（V1）**
    ——若按指标×行计量，实际消耗 ×25，靠响应 dataVol 记账暴露；口径
    实测走 ``run_datavol_probe``（凭证后第一跑）。
    """
    import os
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    from cquant.datahub.connectors.ifind_http_connector import mock_from_env

    def _record_skip(reason: str) -> None:
        logger.warning("DataScheduler: fundflow ingest skipped — %s", reason)
        try:  # best-effort 留痕（与 _record_run 同构）
            catalog.execute(
                "INSERT INTO _scheduler_runs VALUES (?, ?, ?)",
                ["fundflow_ingest", datetime.now(tz=UTC), reason],
            )
        except Exception:
            logger.debug("Failed to record fundflow_ingest skip", exc_info=True)

    mock = mock_from_env()
    has_token = bool(os.environ.get("CQUANT_IFIND_REFRESH_TOKEN")
                     or os.environ.get("IFIND_REFRESH_TOKEN"))
    if not (mock or has_token):
        _record_skip("skipped_no_credentials")
        return

    from cquant.datahub.pipelines.fundflow_ingest import run_fundflow_ingest
    from cquant.datahub.pipelines.watchlist import DEFAULT_WATCHLIST, WatchlistStore

    store = WatchlistStore(catalog)
    store.create(DEFAULT_WATCHLIST, exist_ok=True)  # 幂等确保默认池存在
    if not store.members(DEFAULT_WATCHLIST):
        _record_skip("skipped_watchlist_empty")
        return

    budget = os.environ.get("CQUANT_FUNDFLOW_INGEST_BUDGET")
    report = run_fundflow_ingest(
        catalog,
        start=_date.today() - _timedelta(days=5),  # fundflow 锚前移后自动收敛为增量
        end=_date.today(),
        freq="1m",
        scope="watchlist",
        watchlist_name=DEFAULT_WATCHLIST,
        mock=mock or None,
        quota_budget=int(budget) if budget else 1_000_000,
    )
    logger.info(
        "DataScheduler: fundflow ingest %s — %s~%s rows=%s",
        report.get("status"), report.get("start"), report.get("end"),
        report.get("rows_written"),
    )


def _job_l2_indicator_refresh(catalog: Catalog) -> None:
    """L2-T2: L2 指标刷新（读本地湖 → gold_l2_indicators + D4 日聚合 S2 桥）。

    纯湖内派生——无 API 凭证前置（与 minute/fundflow ingest 不同）。湖内
    无 prices/fundflow 分区 → skipped 留痕（合法前置态）；**对账失败等异常
    显式上抛（G5），由 runner 记 failure**——指标面静默丢行比报错更危险。
    窗口：近 7 天（lookback 由管道内部处理）；湖锚前移后幂等重跑（UPSERT
    后写胜出）。
    """
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh

    report = run_l2_indicator_refresh(
        catalog,
        start=_date.today() - _timedelta(days=7),
        end=_date.today(),
    )
    status = report.get("status")
    if status == "skipped_lake_empty":
        try:  # best-effort 留痕（与 _record_run 同构）
            catalog.execute(
                "INSERT INTO _scheduler_runs VALUES (?, ?, ?)",
                ["l2_indicator_refresh", datetime.now(tz=UTC), "skipped_lake_empty"],
            )
        except Exception:
            logger.debug("Failed to record l2_indicator_refresh skip", exc_info=True)
    for w in report.get("warnings", []):
        logger.warning("DataScheduler: l2 indicator refresh — %s", w)
    logger.info(
        "DataScheduler: l2 indicator refresh %s — %s~%s rows=%s daily=%s",
        status,
        report.get("window", {}).get("start"),
        report.get("window", {}).get("end"),
        report.get("rows_written"),
        report.get("daily_bridge"),
    )


def _job_weekly_retrain(catalog: Catalog) -> None:
    """Weekly retrain: run the full automated ML pipeline."""
    logger.info("DataScheduler: weekly retrain started")
    try:
        from cquant.pipeline.config import PipelineConfig
        from cquant.pipeline.orchestrator import PipelineOrchestrator

        config = PipelineConfig()
        orchestrator = PipelineOrchestrator(catalog, config)
        result = orchestrator.run_full_pipeline()

        logger.info(
            "DataScheduler: weekly retrain completed — run_id=%s, status=%s, duration=%.1fs",
            result.get("run_id", "?"),
            result.get("status", "?"),
            result.get("duration_seconds", 0),
        )
    except Exception as exc:
        logger.error("DataScheduler: weekly retrain failed: %s", exc)
        raise


# ---------------------------------------------------------------------------
# DataScheduler
# ---------------------------------------------------------------------------

class DataScheduler:
    """APScheduler-based scheduler for cQuant data pipelines.

    Parameters
    ----------
    catalog
        An initialised ``Catalog`` (DuckDB) instance.
    timezone
        IANA timezone string (default ``"Asia/Shanghai"``).
    """

    def __init__(self, catalog: Catalog, timezone: str = "Asia/Shanghai") -> None:
        self._catalog = catalog
        self._tz = timezone
        self._scheduler: Any = None
        self._running = False

        # Ensure run-tracking table exists
        try:
            self._catalog.execute(
                "CREATE TABLE IF NOT EXISTS _scheduler_runs "
                "(job_id VARCHAR, last_run TIMESTAMP, status VARCHAR)"
            )
        except Exception as exc:
            logger.warning("Failed to create _scheduler_runs table: %s", exc)

    # ---- public API -------------------------------------------------------

    def start(self) -> None:
        """Start the scheduler (blocking call)."""
        # F3: single-instance lock — yield to the api host if it holds it.
        lock_fd = acquire_scheduler_lock(_SCHEDULER_LOCK_PATH)
        if lock_fd is None:
            logger.warning(
                "Scheduler lock held by another host (%s) — this host will NOT "
                "run scheduled jobs. Jobs on this host that now run NOWHERE: %s. "
                "Full job list not started here: %s.",
                _SCHEDULER_LOCK_PATH,
                ", ".join(_HOST_EXCLUSIVE_JOBS),
                ", ".join(_HOST_JOB_IDS),
            )
            self._record_run("scheduler_lock", "skipped_lock_held")
            return

        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger

        sched = BlockingScheduler(timezone=self._tz)

        # 1. Price ingest — daily at 16:35
        sched.add_job(
            self._run_price_ingest,
            CronTrigger(hour=16, minute=35, timezone=self._tz),
            id="price_ingest",
            name="Price Ingest",
            replace_existing=True,
        )

        # 2. Fundamentals — daily at 17:00
        sched.add_job(
            self._run_fundamentals,
            CronTrigger(hour=17, minute=0, timezone=self._tz),
            id="fundamentals",
            name="Fundamentals Update",
            replace_existing=True,
        )

        # 3. Valuation daily — daily at 17:30 (after fundamentals)
        sched.add_job(
            self._run_valuation_daily,
            CronTrigger(hour=17, minute=30, timezone=self._tz),
            id="valuation_daily",
            name="Valuation Daily Update",
            replace_existing=True,
        )

        # 4. Alerts — daily at 18:00 (placeholder: logging only until riskguard integration)
        sched.add_job(
            self._run_alerts,
            CronTrigger(hour=18, minute=0, timezone=self._tz),
            id="alerts",
            name="Alert Check",
            replace_existing=True,
        )

        # 5. Health — daily at 08:00
        sched.add_job(
            self._run_health,
            CronTrigger(hour=8, minute=0, timezone=self._tz),
            id="health",
            name="Health Check",
            replace_existing=True,
        )

        # 6. Daily Prediction — daily at 18:05 (after market close + data ingest)
        sched.add_job(
            self._run_daily_prediction,
            CronTrigger(hour=18, minute=5, timezone=self._tz),
            id="daily_prediction",
            name="Daily Prediction",
            replace_existing=True,
        )

        # 7. Weekly Retrain — Sunday 20:00 (full ML pipeline)
        sched.add_job(
            self._run_weekly_retrain,
            CronTrigger(day_of_week="sun", hour=20, minute=0, timezone=self._tz),
            id="weekly_retrain",
            name="Weekly Retrain",
            replace_existing=True,
        )

        # 8. Gold-layer cleanup — daily at 03:00 (off-peak retention sweep)
        sched.add_job(
            self._run_gold_cleanup,
            CronTrigger(hour=3, minute=0, timezone=self._tz),
            id="gold_cleanup",
            name="Gold Table Cleanup",
            replace_existing=True,
        )

        # 9. Strategy optimization — Sunday 20:30 (after weekly retrain,
        #    clear of the 18-19h data-pipeline window)
        sched.add_job(
            self._run_strategy_optimization,
            CronTrigger(day_of_week="sun", hour=20, minute=30, timezone=self._tz),
            id="strategy_optimization",
            name="Strategy Optimization",
            replace_existing=True,
        )

        # 12. External indicator refresh — daily at 18:15 (clear of the
        #     16:35-18:05 data-pipeline window, before 18:30 valuation)
        sched.add_job(
            self._run_ext_indicator_refresh,
            CronTrigger(hour=18, minute=15, timezone=self._tz),
            id="ext_indicator_refresh",
            name="External Indicator Refresh",
            replace_existing=True,
        )

        # 13. Catalog backup — daily at 03:40 (off-peak, clear of gold_cleanup 03:00)
        sched.add_job(
            self._run_catalog_backup,
            CronTrigger(hour=3, minute=40, timezone=self._tz),
            id="catalog_backup",
            name="Catalog Backup",
            replace_existing=True,
        )

        # 14. Minute ingest — daily at 18:40 (T1-A：收盘后分钟级增量，锚定
        #     湖 manifest 后追加；频率待用户定，先用每日一档。凭证未配置时
        #     显式 skipped 留痕，见 _job_minute_ingest）
        sched.add_job(
            self._run_minute_ingest,
            CronTrigger(hour=18, minute=40, timezone=self._tz),
            id="minute_ingest",
            name="Minute Bar Ingest",
            replace_existing=True,
        )

        # 17. Fundflow ingest — daily at 18:50 (L2-T1：THS_HF 资金流增量，
        #     排在 minute_ingest 之后保持数据窗口有序；监视池范围。凭证/
        #     池未配置时显式 skipped 留痕，见 _job_fundflow_ingest）
        sched.add_job(
            self._run_fundflow_ingest,
            CronTrigger(hour=18, minute=50, timezone=self._tz),
            id="fundflow_ingest",
            name="Fundflow Ingest (L2)",
            replace_existing=True,
        )

        # 18. L2 indicator refresh — daily at 19:00 (L2-T2：读湖派生分钟指标
        #     + D4 日聚合 S2 桥；排在 fundflow_ingest 18:50 之后。湖空 →
        #     skipped 留痕；对账失败 G5 显式，见 _job_l2_indicator_refresh)
        sched.add_job(
            self._run_l2_indicator_refresh,
            CronTrigger(hour=19, minute=0, timezone=self._tz),
            id="l2_indicator_refresh",
            name="L2 Indicator Refresh",
            replace_existing=True,
        )

        self._scheduler = sched
        self._running = True
        logger.info("DataScheduler started with %d jobs (tz=%s)", len(sched.get_jobs()), self._tz)

        try:
            sched.start()
        except (KeyboardInterrupt, SystemExit):
            self.stop()

    def stop(self) -> None:
        """Shut down the scheduler gracefully."""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._running = False
            logger.info("DataScheduler stopped")

    def status(self) -> dict[str, Any]:
        """Return a snapshot of scheduler state and job info."""
        jobs_info: list[dict[str, Any]] = []
        if self._scheduler is not None:
            for job in self._scheduler.get_jobs():
                jobs_info.append({
                    "id": job.id,
                    "name": job.name,
                    "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                })
        return {
            "running": self._running,
            "timezone": self._tz,
            "jobs": jobs_info,
        }

    def run_task(self, task_name: str) -> None:
        """Manually trigger a single task by name.

        Parameters
        ----------
        task_name
            One of ``price-ingest``, ``fundamentals``, ``alerts``, ``health``.
        """
        dispatch = {
            "price-ingest": self._run_price_ingest,
            "fundamentals": self._run_fundamentals,
            "valuation-daily": self._run_valuation_daily,
            "alerts": self._run_alerts,
            "health": self._run_health,
            "daily-prediction": self._run_daily_prediction,
            "weekly-retrain": self._run_weekly_retrain,
            "gold-cleanup": self._run_gold_cleanup,
            "daily-prices": self._run_daily_prices,
            "daily-valuation": self._run_daily_valuation,
            "quarterly-fundamentals": self._run_quarterly_fundamentals,
            "strategy-optimization": self._run_strategy_optimization,
            "ext-ind-refresh": self._run_ext_indicator_refresh,
            "minute-ingest": self._run_minute_ingest,
            "fundflow-ingest": self._run_fundflow_ingest,
            "l2-indicator-refresh": self._run_l2_indicator_refresh,
        }
        fn = dispatch.get(task_name)
        if fn is None:
            raise ValueError(
                f"Unknown task {task_name!r}. "
                f"Available: {', '.join(dispatch)}"
            )
        fn()

    # ---- internal runners -------------------------------------------------

    def _run_price_ingest(self) -> None:
        logger.info("Running price ingest ...")
        try:
            _with_retry(_job_price_ingest, self._catalog)
            self._record_run("price_ingest")
        except Exception as exc:
            logger.error("Price ingest failed after retries: %s", exc)
            self._record_run("price_ingest", "failure")

    def _run_fundamentals(self) -> None:
        logger.info("Running fundamentals update ...")
        try:
            _with_retry(_job_fundamentals, self._catalog)
            self._record_run("fundamentals")
        except Exception as exc:
            logger.error("Fundamentals update failed after retries: %s", exc)
            self._record_run("fundamentals", "failure")

    def _run_valuation_daily(self) -> None:
        logger.info("Running valuation daily update ...")
        try:
            _with_retry(_job_valuation_daily, self._catalog)
            self._record_run("valuation_daily")
        except Exception as exc:
            logger.error("Valuation daily update failed after retries: %s", exc)
            self._record_run("valuation_daily", "failure")

    def _run_alerts(self) -> None:
        logger.info("Running alert check ...")
        try:
            _with_retry(_job_alerts, self._catalog)
            self._record_run("alerts")
        except Exception as exc:
            logger.error("Alert check failed after retries: %s", exc)
            self._record_run("alerts", "failure")

    def _run_health(self) -> None:
        logger.info("Running health check ...")
        try:
            _with_retry(_job_health, self._catalog)
            self._record_run("health")
        except Exception as exc:
            logger.error("Health check failed after retries: %s", exc)
            self._record_run("health", "failure")

    def _run_daily_prediction(self) -> None:
        logger.info("Running daily prediction ...")
        try:
            _with_retry(_job_daily_prediction, self._catalog)
            self._record_run("daily_prediction")
        except Exception as exc:
            logger.error("Daily prediction failed after retries: %s", exc)
            self._record_run("daily_prediction", "failure")

    def _run_weekly_retrain(self) -> None:
        logger.info("Running weekly retrain ...")
        try:
            _with_retry(_job_weekly_retrain, self._catalog)
            self._record_run("weekly_retrain")
        except Exception as exc:
            logger.error("Weekly retrain failed after retries: %s", exc)
            self._record_run("weekly_retrain", "failure")

    def _run_gold_cleanup(self) -> None:
        logger.info("Running gold-layer cleanup ...")
        try:
            _with_retry(_job_gold_cleanup, self._catalog)
            self._record_run("gold_cleanup")
        except Exception as exc:
            logger.error("Gold cleanup failed after retries: %s", exc)
            self._record_run("gold_cleanup", "failure")

    def _run_daily_prices(self) -> None:
        """Post-close daily price ingest — reuses the price-ingest pipeline."""
        logger.info("Running daily prices ingest ...")
        try:
            _with_retry(_job_price_ingest, self._catalog)
            self._record_run("daily_prices")
        except Exception as exc:
            logger.error("Daily prices ingest failed after retries: %s", exc)
            self._record_run("daily_prices", "failure")

    def _run_daily_valuation(self) -> None:
        """Post-close daily valuation update — reuses the valuation pipeline."""
        logger.info("Running daily valuation update ...")
        try:
            _with_retry(_job_valuation_daily, self._catalog)
            self._record_run("daily_valuation")
        except Exception as exc:
            logger.error("Daily valuation update failed after retries: %s", exc)
            self._record_run("daily_valuation", "failure")

    def _run_quarterly_fundamentals(self) -> None:
        """End-of-day fundamentals refresh — reuses the fundamentals pipeline."""
        logger.info("Running quarterly fundamentals update ...")
        try:
            _with_retry(_job_fundamentals, self._catalog)
            self._record_run("quarterly_fundamentals")
        except Exception as exc:
            logger.error("Quarterly fundamentals update failed after retries: %s", exc)
            self._record_run("quarterly_fundamentals", "failure")

    def _run_strategy_optimization(self) -> None:
        logger.info("Running strategy optimization ...")
        try:
            _with_retry(_job_strategy_optimization, self._catalog)
            self._record_run("strategy_optimization")
        except Exception as exc:
            logger.error("Strategy optimization failed after retries: %s", exc)
            self._record_run("strategy_optimization", "failure")

    def _run_catalog_backup(self) -> None:
        logger.info("Running catalog backup ...")
        try:
            _with_retry(_job_catalog_backup, self._catalog, max_retries=2, base_delay=1.0)
            self._record_run("catalog_backup")
        except Exception as exc:
            logger.error("Catalog backup failed after retries: %s", exc)
            self._record_run("catalog_backup", "failure")

    def _run_ext_indicator_refresh(self) -> None:
        logger.info("Running external indicator refresh ...")
        try:
            _with_retry(_job_ext_indicator_refresh, self._catalog)
            self._record_run("ext_indicator_refresh")
        except Exception as exc:
            logger.error("External indicator refresh failed after retries: %s", exc)
            self._record_run("ext_indicator_refresh", "failure")

    def _run_minute_ingest(self) -> None:
        """T1-A 分钟级增量回灌（_job_minute_ingest 内处理 skipped 留痕）。"""
        logger.info("Running minute ingest ...")
        try:
            _with_retry(_job_minute_ingest, self._catalog, max_retries=2)
            self._record_run("minute_ingest")
        except Exception as exc:
            logger.error("Minute ingest failed after retries: %s", exc)
            self._record_run("minute_ingest", "failure")

    def _run_fundflow_ingest(self) -> None:
        """L2-T1 资金流增量回灌（_job_fundflow_ingest 内处理 skipped 留痕）。"""
        logger.info("Running fundflow ingest ...")
        try:
            _with_retry(_job_fundflow_ingest, self._catalog, max_retries=2)
            self._record_run("fundflow_ingest")
        except Exception as exc:
            logger.error("Fundflow ingest failed after retries: %s", exc)
            self._record_run("fundflow_ingest", "failure")

    def _run_l2_indicator_refresh(self) -> None:
        """L2-T2 指标刷新（_job_l2_indicator_refresh 内处理 skipped 留痕）。"""
        logger.info("Running L2 indicator refresh ...")
        try:
            _with_retry(_job_l2_indicator_refresh, self._catalog, max_retries=2)
            self._record_run("l2_indicator_refresh")
        except Exception as exc:
            logger.error("L2 indicator refresh failed after retries: %s", exc)
            self._record_run("l2_indicator_refresh", "failure")

    def _record_run(self, job_id: str, status: str = "success") -> None:
        """Persist last-run metadata into the catalog (best-effort)."""
        try:
            self._catalog.execute(
                "INSERT INTO _scheduler_runs VALUES (?, ?, ?)",
                [job_id, datetime.now(tz=UTC), status],
            )
        except Exception:
            logger.debug("Failed to record scheduler run for %s", job_id, exc_info=True)
