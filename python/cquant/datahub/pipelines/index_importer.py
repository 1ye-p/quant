"""D1: 宽基指数行情回填 + 成分股导入（akshare）。

两个写入目标：

1. 指数日线 → ``silver_prices_1d`` 兼容行（asset_id=``SSE:000300`` 形态、
   ``adj_factor=1.0``、``is_suspended=FALSE``、复权/涨跌停列 NULL、
   ``source='akshare_index'``）。幂等 upsert：``ON CONFLICT (asset_id,
   trade_date) DO UPDATE`` —— 与既有 tdx 行并存，重复日以 akshare 新数据
   为准（覆盖式）。sina 源无成交额列 → ``amount=0``（报告中显式 warning，
   非静默零）。
2. 成分股 → ``meta_index_constituents``（``index_code`` 无前缀形态如
   ``000300``、asset_id 规范化 ``SSE:/SZSE:``、``is_current=TRUE``）。
   全量替换式导入（DELETE + INSERT，per index_code）——历史批次不保留，
   当前无 PIT 需求。

**时间锚纪律（防 universe 中毒）**：缺省 ``end`` 不取今天，而是
``min(today, MAX(trade_date) of 既有非指数行)``。理由：universe/数据质量
的锚一律是 ``silver_prices_1d`` 的全局 ``MAX(trade_date)``
（backtest_vector/universe.py ``_DATA_ANCHOR_SQL``、api_server/routes/
datasets.py）——若指数行延伸到股票数据尽头之后，全局 MAX 被指数尾巴推高，
``all`` 股票池会坍缩成 7 条指数行。显式传 ``end`` 可越过该上限（调用方
自负其责，dry-run 报告可见日期范围）。

**G5**：任一指数抓取失败（重试耗尽）→ 抛 :class:`IngestError` 显式报错，
绝不静默跳过；已完成指数的提交保留（幂等重跑自愈）。
"""

from __future__ import annotations

import logging
import time
from datetime import date

import polars as pl

from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors.akshare_connector import (
    fetch_index_constituents,
    fetch_index_daily,
)

logger = logging.getLogger(__name__)

#: (index_code 无前缀, canonical asset_id) —— 覆盖 UNIVERSE_PRESETS 全部 idx_*
#: + benchmark 默认（SSE:000300）
INDEX_DAILY_TARGETS: list[tuple[str, str]] = [
    ("000001", "SSE:000001"),   # 上证指数 (idx_sse)
    ("000300", "SSE:000300"),   # 沪深300 (idx_hs300, benchmark 默认)
    ("000905", "SSE:000905"),   # 中证500 (idx_zz500)
    ("000852", "SSE:000852"),   # 中证1000 (idx_zz1000)
    ("000688", "SSE:000688"),   # 科创50 (idx_kcb50)
    ("399001", "SZSE:399001"),  # 深证成指 (idx_szse)
    ("399006", "SZSE:399006"),  # 创业板指 (idx_cyb)
]

#: D1 写入的指数 asset_id 集合（end-date 锚定时要从"既有数据"里排除自己）
_INDEX_ASSET_IDS = frozenset(aid for _, aid in INDEX_DAILY_TARGETS)

_INDEX_PRICE_SOURCE = "akshare_index"

_PRICE_UPSERT_SQL = """
INSERT INTO silver_prices_1d
    (asset_id, trade_date, open, high, low, close, volume, amount,
     adj_factor, adj_close, is_suspended, limit_up, limit_down,
     source, ingestion_id)
VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1.0, NULL, FALSE, NULL, NULL, ?, NULL)
ON CONFLICT (asset_id, trade_date) DO UPDATE SET
    open        = excluded.open,
    high        = excluded.high,
    low         = excluded.low,
    close       = excluded.close,
    volume      = excluded.volume,
    amount      = excluded.amount,
    adj_factor  = excluded.adj_factor,
    adj_close   = excluded.adj_close,
    is_suspended = excluded.is_suspended,
    limit_up    = excluded.limit_up,
    limit_down  = excluded.limit_down,
    source      = excluded.source,
    ingestion_id = excluded.ingestion_id
"""

_CONSTITUENTS_INSERT_SQL = (
    "INSERT INTO meta_index_constituents "
    "(index_code, asset_id, entry_date, is_current) VALUES (?, ?, ?, TRUE)"
)


def resolve_import_end_date(
    catalog: Catalog, explicit_end: date | None
) -> tuple[date, str]:
    """Resolve the import window end (see module docstring 锚纪律).

    Returns ``(end_date, rationale)`` where rationale is one of:

    - ``explicit`` — caller-provided end wins;
    - ``empty-catalog`` — no pre-existing non-index rows → today;
    - ``data-anchor`` — ``min(today, MAX(trade_date) of non-index rows)``.
    """
    if explicit_end is not None:
        return explicit_end, "explicit"
    today = date.today()
    placeholders = ",".join("?" * len(_INDEX_ASSET_IDS))
    df = catalog.query(
        "SELECT MAX(trade_date) AS mx FROM silver_prices_1d "
        f"WHERE asset_id NOT IN ({placeholders})",
        sorted(_INDEX_ASSET_IDS),
    )
    if df.is_empty() or df["mx"][0] is None:
        return today, "empty-catalog"
    anchor = df["mx"][0]
    if isinstance(anchor, str):  # defensive: DATE columns come back as date
        anchor = date.fromisoformat(str(anchor)[:10])
    return min(today, anchor), "data-anchor"


def _price_rows(asset_id: str, daily: pl.DataFrame) -> tuple[list[tuple], int]:
    """Build upsert tuples from the normalized daily frame, dropping NULL OHLC."""
    rows: list[tuple] = []
    skipped = 0
    for rec in daily.iter_rows(named=True):
        if any(rec[c] is None for c in ("open", "high", "low", "close")):
            skipped += 1
            continue
        rows.append(
            (
                asset_id,
                rec["trade_date"],
                float(rec["open"]),
                float(rec["high"]),
                float(rec["low"]),
                float(rec["close"]),
                float(rec["volume"] or 0.0),
                _INDEX_PRICE_SOURCE,
            )
        )
    return rows, skipped


def _ensure_constituents_table(catalog: Catalog) -> None:
    """Create ``meta_index_constituents`` if absent.

    DDL 导入自 backtest_vector/universe.py（单一事实源，防止双份漂移）——
    读侧 resolve_universe 与 API /universes 依赖同一定义。datahub→
    backtest_vector 的反向依赖是权衡结果：复制 DDL 的漂移风险更糟。
    """
    from cquant.backtest_vector.universe import INDEX_CONSTITUENTS_DDL

    catalog.execute(INDEX_CONSTITUENTS_DDL)


def run_index_import(
    catalog: Catalog,
    start: date = date(2024, 1, 1),
    end: date | None = None,
    dry_run: bool = False,
    fetch_sleep: float = 1.0,
) -> dict:
    """Backfill broad-index daily bars + import current constituents.

    Parameters
    ----------
    start / end:
        Import window. ``end=None`` resolves to the data anchor (module
        docstring 锚纪律); an explicit ``end`` overrides it.
    dry_run:
        Fetch everything, write nothing — the report IS the deliverable
        (Lead 先核对数据量，用户知情后才执行生产导入).
    fetch_sleep:
        Polite pacing between successive akshare network calls (>= 1s).

    Returns
    -------
    dict report: per-index rows fetched / date range / rows written (None in
    dry-run), per-index constituent counts + samples, warnings.

    Raises
    ------
    IngestError
        Any fetch fails after retries (G5 — no silent skips).
    """
    resolved_end, end_rationale = resolve_import_end_date(catalog, end)
    if resolved_end < start:
        raise ValueError(
            f"导入窗口非法：end={resolved_end} < start={start}（既有数据锚早于 "
            f"回填起点——请显式传 end）"
        )

    report: dict = {
        "dry_run": dry_run,
        "start": start.isoformat(),
        "end": resolved_end.isoformat(),
        "end_resolution": end_rationale,
        "prices": {},
        "constituents": {},
        "warnings": [
            "sina 源（stock_zh_index_daily）无成交额列，amount 写 0",
        ],
    }

    first_call = True
    for index_code, asset_id in INDEX_DAILY_TARGETS:
        if not first_call:
            time.sleep(fetch_sleep)
        first_call = False

        daily = fetch_index_daily(index_code, start, resolved_end)
        rows, skipped_null = _price_rows(asset_id, daily)
        if skipped_null:
            report["warnings"].append(
                f"{asset_id}: 跳过 {skipped_null} 行 NULL OHLC 行"
            )
        entry = {
            "asset_id": asset_id,
            "rows_fetched": len(rows),
            "date_min": str(daily["trade_date"].min()) if len(rows) else None,
            "date_max": str(daily["trade_date"].max()) if len(rows) else None,
            "rows_written": None if dry_run else len(rows),
        }
        if not dry_run and rows:
            catalog.executemany(_PRICE_UPSERT_SQL, rows)
        report["prices"][index_code] = entry

    if not dry_run:
        _ensure_constituents_table(catalog)

    for index_code, _asset_id in INDEX_DAILY_TARGETS:
        if not first_call:
            time.sleep(fetch_sleep)
        first_call = False

        cons = fetch_index_constituents(index_code)
        rows: list[tuple] = []  # type: ignore[no-redef]
        seen: set[str] = set()
        dupes = 0
        for rec in cons.iter_rows(named=True):
            if rec["asset_id"] in seen:
                dupes += 1
                continue
            seen.add(rec["asset_id"])
            rows.append((index_code, rec["asset_id"], rec["entry_date"]))
        if dupes:
            report["warnings"].append(
                f"指数 {index_code} 成分股批内重复 {dupes} 行（已去重）"
            )
        if not dry_run:
            catalog.execute(
                "DELETE FROM meta_index_constituents WHERE index_code = ?",
                [index_code],
            )
            catalog.executemany(_CONSTITUENTS_INSERT_SQL, rows)
        report["constituents"][index_code] = {
            "count": len(rows),
            "sample": [r[1] for r in rows[:5]],
            "written": None if dry_run else len(rows),
        }

    logger.info(
        "index_import%s complete: %d price series, %d constituent sets "
        "(end=%s via %s)",
        " (dry-run)" if dry_run else "",
        len(report["prices"]),
        len(report["constituents"]),
        resolved_end,
        end_rationale,
    )
    return report
