"""L2 监控看板端点（L2-T3b）——情绪总览 / 资金榜 / 个股三联.

读 ``gold_l2_indicators``（PIT：``available_at <= now`` 闸门）+
``meta_watchlists``，契约对表设计规范 ``docs/design/2026-12-14-l2-monitor-page.md``
§5（字段级契约）与 §5.4（契约红线）：

1. ``value`` 一律 number 原始值（元/比例/z）——亿/万/百分数格式化全在前端。
2. ``as_of``（最新已计算 bar 的 ts，进 UI 文案）与 ``available_at``（引擎批次
   完成时刻，stale 判定）语义分离，键永在（无数据时为 null）。
3. ``market_status`` 由后端 calendar 推导（open/closed/lunch_break）。
4. 空数据 = 空数组 + 完整外层，HTTP 200——空态原因判定靠字段组合。
5. stale 判定下沉服务端（设计 §11-2 推荐）：``is_stale`` = 盘中且
   ``now − available_at > 5 分钟``（60s 节律 × 5 容差）；服务端自比消除
   客户端时钟偏移，收盘/非交易日永不假警报。

口径语义锁（设计 §11-1，单测 test_l2_routes.py 有对应断言）：

- ``main_net_inflow_1m`` 是 **vendor 累计** 口径（large_amt_timeline 1:1
  透传，日内单调不减）——M1 图直接画 value 即累计线；
- ``main_net_ratio_1m`` 是 **bar 级** 口径（分时差分/当 bar 成交额，可为
  负、逐 bar 波动）——误当累计画会得出错误结论；
- ``rank_lookback`` / ``divergence_window_bars`` 是端点侧现算/常量透出
  （gold 表无现成列）——排名对齐工作量在本模块（设计 §11-3：在 SQL/查询
  层，不在 UI）。

限幅纪律：三端点均限定单一交易日（``CAST(ts AS DATE)`` / 日界窗口，走
idx_gold_l2_indicators_key_ts 索引）+ PIT 闸门，防全表扫。截面聚合在
Python 侧完成（监视池 ≤300 只 × ≤240 bar × 4 键，量级小且名次对齐逻辑
可直读可测）。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query

from cquant.api_server.deps import CatalogDep
from cquant.datahub.catalog import Catalog
from cquant.datahub.pipelines.l2_indicators import (
    MARKET_SENTINEL,
    SOURCE_IFIND_VENDOR,
    ensure_l2_tables,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cquant.market_calendar.service import MarketCalendarService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/l2", tags=["l2"])

_CN_TZ = ZoneInfo("Asia/Shanghai")

#: 市场级 5 键（S1-S4 + D3），overview 硬编码枚举，不做通配
_MARKET_KEYS = (
    "ad_ratio",
    "limit_bust_rate",
    "amt_hhi",
    "vol_percentile",
    "sentiment_flow_composite_1m",
)

#: 资金榜截面 4 键（M1/M2/M3/M4）
_RANKING_KEYS = (
    "flow_zscore_1m",
    "main_net_inflow_1m",
    "main_net_ratio_1m",
    "main_price_divergence_1m",
)

#: 个股 6 键（M1-M5 + D1），flows/{asset_id} 恒定返回（缺数据 = 空数组，不省略键）
_STOCK_KEYS = (
    "main_net_inflow_1m",
    "main_net_ratio_1m",
    "main_buy_amt_share_1m",
    "active_buy_sell_ratio_1m",
    "flow_zscore_1m",
    "main_price_divergence_1m",
)

#: 服务端口径常量（透出给前端，前端不硬编码——设计 §5.1）
VOL_PERCENTILE_THRESHOLD = 0.80  # S4 P80 告警口径（侦察 §2.1）
COMPOSITE_ALERT_Z = 2.0  # D3 |z| 告警口径（设计 §2.4）
DIVERGENCE_WINDOW_BARS = 30  # M4 引擎默认窗口（l2_indicator_refresh m4_window=30）

#: stale 容差：60s 节律 × 5（设计 §4.0）
_STALE_TOLERANCE = timedelta(minutes=5)

_l2_tables_ensured = False


def _ensure(catalog: Catalog) -> None:
    """幂等建表（进程级 flag，同 alert_checker 先例）。"""
    global _l2_tables_ensured
    if _l2_tables_ensured:
        return
    ensure_l2_tables(catalog)
    _l2_tables_ensured = True


# ---------------------------------------------------------------------------
# 时间/日历助手
# ---------------------------------------------------------------------------

_calendar: MarketCalendarService | None = None  # 懒加载单例
_calendar_failed = False  # 加载失败哨兵（退化工作日判定，不阻端点）


def _is_trading_day_cn(d: date) -> bool:
    """CN 交易日判定；calendar 不可用时退化为工作日（不阻端点）。"""
    global _calendar, _calendar_failed
    if _calendar is None and not _calendar_failed:
        try:
            from cquant.market_calendar.service import MarketCalendarService

            _calendar = MarketCalendarService()
        except Exception as exc:  # pragma: no cover - 环境依赖
            logger.warning("L2 路由 MarketCalendar 不可用，退化为工作日判定：%s", exc)
            _calendar_failed = True
    if _calendar is None:
        return d.weekday() < 5
    try:
        from cquant.core.enums import Exchange

        return _calendar.is_trading_day(d, Exchange.SSE)
    except Exception:
        return d.weekday() < 5


def _market_status(now_cn: datetime) -> str:
    """盘中状态（SSE/SZSE 同节律）：open / lunch_break / closed。"""
    if not _is_trading_day_cn(now_cn.date()):
        return "closed"
    t = now_cn.time()
    if (dtime(9, 30) <= t < dtime(11, 30)) or (dtime(13, 0) <= t < dtime(15, 0)):
        return "open"
    if dtime(11, 30) <= t < dtime(13, 0):
        return "lunch_break"
    return "closed"


def _iso_cn(naive: datetime | None) -> str | None:
    """湖内 naive CN 时间 → ISO 8601 +08:00。"""
    if naive is None:
        return None
    return naive.replace(tzinfo=_CN_TZ).isoformat()


def _iso_from_utc(aware: datetime | None) -> str | None:
    """available_at（UTC aware）→ CN 时区 ISO 8601。"""
    if aware is None:
        return None
    return aware.astimezone(_CN_TZ).isoformat()


def _parse_date(raw: str | None) -> date:
    if raw is None:
        return datetime.now(tz=_CN_TZ).date()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"date 非法（YYYY-MM-DD）：{raw}") from exc


def _day_bounds(d: date) -> tuple[datetime, datetime]:
    return (
        datetime(d.year, d.month, d.day, 0, 0, 0),
        datetime(d.year, d.month, d.day, 23, 59, 59),
    )


def _asset_names(catalog: Catalog, asset_ids: list[str]) -> dict[str, str]:
    """silver_assets 名称映射；表缺失/空 → {}（name=null 合法）。"""
    if not asset_ids:
        return {}
    try:
        ph = ", ".join("?" * len(asset_ids))
        df = catalog.query(
            f"SELECT asset_id, name FROM silver_assets WHERE asset_id IN ({ph})",
            asset_ids,
        )
        if df.is_empty():
            return {}
        return {r["asset_id"]: r["name"] for r in df.to_dicts() if r["name"]}
    except Exception as exc:
        logger.debug("L2 名称关联退化（silver_assets 不可用）：%s", exc)
        return {}


# ---------------------------------------------------------------------------
# GET /l2/sentiment/overview
# ---------------------------------------------------------------------------


@router.get("/sentiment/overview")
async def sentiment_overview(
    catalog: CatalogDep,
    date: str | None = Query(
        None, description="YYYY-MM-DD，默认今日", pattern=r"^\d{4}-\d{2}-\d{2}$"
    ),
) -> dict:
    """市场级情绪总览（S1-S4 + D3），五键全量 series（≤240 点/日/键）。"""
    _ensure(catalog)
    trade_date = _parse_date(date)
    now_utc = datetime.now(tz=UTC)
    now_cn = now_utc.astimezone(_CN_TZ)

    df = catalog.query(
        "SELECT indicator_key, ts, value, available_at FROM gold_l2_indicators "
        "WHERE asset_id = ? AND indicator_key IN (?, ?, ?, ?, ?) "
        "  AND CAST(ts AS DATE) = ? AND available_at <= ? "
        "ORDER BY ts",
        [MARKET_SENTINEL, *_MARKET_KEYS, trade_date, now_utc],
    )
    rows = df.to_dicts() if not df.is_empty() else []
    available_at = max((r["available_at"] for r in rows), default=None)
    as_of = max((r["ts"] for r in rows), default=None)

    indicators: dict[str, dict] = {
        "ad_ratio": {"latest": None, "series": []},
        "limit_bust_rate": {"latest": None, "series": []},
        "amt_hhi": {"latest": None, "series": []},
        "vol_percentile": {"latest": None, "threshold": VOL_PERCENTILE_THRESHOLD, "series": []},
        "sentiment_flow_composite_1m": {"latest": None, "alert_z": COMPOSITE_ALERT_Z, "series": []},
    }
    by_key: dict[str, list[dict]] = {}
    for r in rows:
        by_key.setdefault(r["indicator_key"], []).append(
            {"ts": _iso_cn(r["ts"]), "value": float(r["value"])}
        )
    for key, series in by_key.items():
        indicators[key]["series"] = series
        indicators[key]["latest"] = series[-1]["value"]

    status = _market_status(now_cn)
    is_stale = (
        status == "open"
        and trade_date == now_cn.date()
        and available_at is not None
        and (now_utc - available_at) > _STALE_TOLERANCE
    )
    return {
        "trade_date": trade_date.isoformat(),
        "as_of": _iso_cn(as_of),
        "available_at": _iso_from_utc(available_at),
        "market_status": status,
        "is_stale": is_stale,
        "indicators": indicators,
    }


# ---------------------------------------------------------------------------
# GET /l2/flows/ranking
# ---------------------------------------------------------------------------


@router.get("/flows/ranking")
async def flows_ranking(
    catalog: CatalogDep,
    watchlist: str = Query("default", description="监视池名"),
    limit: int = Query(20, ge=1, le=100),
    lookback_bars: int = Query(30, ge=1, le=240, description="排名变动回看窗口（分钟）"),
    date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
) -> dict:
    """资金榜截面：监视池成员当日最新值 + 当前/回看名次（rank 现算，§11-3）。

    ``main_net_inflow_1m`` = vendor 累计口径；``main_net_ratio_1m`` = bar 级
    口径（契约红线，勿混）。异动/排名两模式为前端排序，端点无 mode 参数。
    """
    from cquant.datahub.pipelines.watchlist import WatchlistStore

    _ensure(catalog)
    trade_date = _parse_date(date)
    now_utc = datetime.now(tz=UTC)
    day_lo, day_hi = _day_bounds(trade_date)

    store = WatchlistStore(catalog)
    try:
        members = store.members(watchlist)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    rows_out: list[dict] = []
    as_of = available_at = None
    if members:
        key_ph = ", ".join("?" * len(_RANKING_KEYS))
        mem_ph = ", ".join("?" * len(members))
        df = catalog.query(
            f"SELECT indicator_key, asset_id, ts, value, available_at "
            f"FROM gold_l2_indicators "
            f"WHERE indicator_key IN ({key_ph}) AND asset_id IN ({mem_ph}) "
            f"  AND ts >= ? AND ts <= ? AND available_at <= ? "
            f"ORDER BY ts",
            [*_RANKING_KEYS, *members, day_lo, day_hi, now_utc],
        )
        recs = df.to_dicts() if not df.is_empty() else []
        if recs:
            as_of = max(r["ts"] for r in recs)
            available_at = max(r["available_at"] for r in recs)
            cutoff = as_of - timedelta(minutes=lookback_bars)

            # 每 (key, asset) 的当日最新值与 cutoff 前最新值（名次对齐核心）
            latest: dict[tuple[str, str], tuple[datetime, float]] = {}
            at_cutoff: dict[tuple[str, str], tuple[datetime, float]] = {}
            for r in recs:
                k = (r["indicator_key"], r["asset_id"])
                v = float(r["value"])
                if k not in latest or r["ts"] > latest[k][0]:
                    latest[k] = (r["ts"], v)
                if r["ts"] <= cutoff and (k not in at_cutoff or r["ts"] > at_cutoff[k][0]):
                    at_cutoff[k] = (r["ts"], v)

            assets = sorted({a for _, a in latest})
            names = _asset_names(catalog, assets)

            def _rank(values: dict[tuple[str, str], tuple[datetime, float]]) -> dict[str, int]:
                """按 main_net_inflow_1m 降序排名（1 = 净流入最大）。"""
                vals = {a: v[1] for (key, a), v in values.items() if key == "main_net_inflow_1m"}
                order = sorted(vals, key=lambda a: vals[a], reverse=True)
                return {a: i + 1 for i, a in enumerate(order)}

            rank_now_map = _rank(latest)
            rank_lb_map = _rank(at_cutoff)

            for a in assets:
                m1 = latest.get(("main_net_inflow_1m", a))
                if m1 is None:
                    continue  # 无 M1 截面值的资产不进榜（资金榜以净流入为轴）
                z = latest.get(("flow_zscore_1m", a))
                ratio = latest.get(("main_net_ratio_1m", a))
                div = latest.get(("main_price_divergence_1m", a))
                rows_out.append(
                    {
                        "asset_id": a,
                        "name": names.get(a),
                        "flow_zscore_1m": z[1] if z else None,
                        "main_net_inflow_1m": m1[1],
                        "main_net_ratio_1m": ratio[1] if ratio else None,
                        "divergence": div[1] if div else None,
                        "rank_now": rank_now_map[a],
                        "rank_lookback": rank_lb_map.get(a),
                    }
                )
            rows_out.sort(key=lambda r: r["rank_now"])
            rows_out = rows_out[:limit]

    return {
        "watchlist": watchlist,
        "as_of": _iso_cn(as_of),
        "available_at": _iso_from_utc(available_at),
        "lookback_bars": lookback_bars,
        "rows": rows_out,
        "source": SOURCE_IFIND_VENDOR,
    }


# ---------------------------------------------------------------------------
# GET /l2/flows/{asset_id}
# ---------------------------------------------------------------------------


@router.get("/flows/{asset_id}")
async def stock_flow_series(
    catalog: CatalogDep,
    asset_id: str,
    date: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
) -> dict:
    """个股当日 L2 序列（6 键恒在，缺数据 = 空数组）+ 分时价格（昨收基准）。

    price[].pct_chg 昨收缺失时 price 返回空数组（不造 0——设计 §11-4）；
    ``main_price_divergence_1m`` warmup 期无行（偏离声明 4）。
    """
    _ensure(catalog)
    trade_date = _parse_date(date)
    now_utc = datetime.now(tz=UTC)
    day_lo, day_hi = _day_bounds(trade_date)

    df = catalog.query(
        "SELECT indicator_key, ts, value, available_at FROM gold_l2_indicators "
        "WHERE asset_id = ? AND indicator_key IN (?, ?, ?, ?, ?, ?) "
        "  AND ts >= ? AND ts <= ? AND available_at <= ? "
        "ORDER BY ts",
        [asset_id, *_STOCK_KEYS, day_lo, day_hi, now_utc],
    )
    recs = df.to_dicts() if not df.is_empty() else []
    available_at = max((r["available_at"] for r in recs), default=None)
    as_of = max((r["ts"] for r in recs), default=None)

    series: dict[str, list[dict]] = {k: [] for k in _STOCK_KEYS}  # 键不省略
    for r in recs:
        series[r["indicator_key"]].append({"ts": _iso_cn(r["ts"]), "value": float(r["value"])})

    price = _minute_price_with_pct(catalog, asset_id, trade_date)

    return {
        "asset_id": asset_id,
        "trade_date": trade_date.isoformat(),
        "as_of": _iso_cn(as_of),
        "available_at": _iso_from_utc(available_at),
        "source": SOURCE_IFIND_VENDOR,
        "price": price,
        "series": series,
        "divergence_window_bars": DIVERGENCE_WINDOW_BARS,
    }


def _minute_price_with_pct(catalog: Catalog, asset_id: str, trade_date: date) -> list[dict]:
    """分时价格 + 昨收基准 pct_chg；任一依赖缺失 → []（前端走空态文案）。

    昨收优先级：silver_prices_1d 前一交易日 → 分钟湖前一日最后 close。
    """
    day_lo, day_hi = _day_bounds(trade_date)
    try:
        px = catalog.query(
            "SELECT ts, close FROM silver_prices_1min "
            "WHERE asset_id = ? AND ts >= ? AND ts <= ? ORDER BY ts",
            [asset_id, day_lo, day_hi],
        )
    except Exception as exc:
        logger.debug("L2 分时价格不可用（视图缺失）：%s", exc)
        return []
    if px.is_empty():
        return []
    prev_close = _prev_close(catalog, asset_id, trade_date)
    if prev_close is None:
        # miss 前收：不造 0，整段 price 走空（设计 §11-4）
        return []
    out = []
    for r in px.to_dicts():
        close = float(r["close"])
        out.append(
            {
                "ts": _iso_cn(r["ts"]),
                "close": close,
                "pct_chg": close / prev_close - 1.0,
            }
        )
    return out


def _prev_close(catalog: Catalog, asset_id: str, trade_date: date) -> float | None:
    """昨收：1d 表优先，分钟湖兜底。"""
    try:
        df = catalog.query(
            "SELECT close FROM silver_prices_1d WHERE asset_id = ? "
            "AND trade_date < ? ORDER BY trade_date DESC LIMIT 1",
            [asset_id, trade_date],
        )
        if not df.is_empty() and df["close"][0] is not None:
            return float(df["close"][0])
    except Exception as exc:
        logger.debug("L2 昨收 1d 查询退化：%s", exc)
    try:
        df = catalog.query(
            "SELECT close FROM silver_prices_1min WHERE asset_id = ? "
            "AND CAST(ts AS DATE) = ("
            "  SELECT MAX(CAST(ts AS DATE)) FROM silver_prices_1min "
            "  WHERE asset_id = ? AND CAST(ts AS DATE) < ?"
            ") ORDER BY ts DESC LIMIT 1",
            [asset_id, asset_id, trade_date],
        )
        if not df.is_empty() and df["close"][0] is not None:
            return float(df["close"][0])
    except Exception as exc:
        logger.debug("L2 昨收分钟兜底退化：%s", exc)
    return None
