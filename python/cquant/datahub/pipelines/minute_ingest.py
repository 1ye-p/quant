"""cquant.datahub.pipelines.minute_ingest — 全市场分钟级回灌管道（T1-A）.

iFinD THS_HF → LakeWriter 月分区 parquet 湖 → DuckDB 视图。分片纪律：
- **按月分批**：月分区是湖的原子重写单位（幂等）。
- **按股票分片**：THS_HF 单命令 ≤200 万条（-4304）；1m 全月单股 ≈5280 行
  → ``codes_per_command``（默认 200）远低于上限，同时控制响应体积。
- **增量**：锚定 manifest ``max_trade_date``（数据自身 MAX，禁 CURRENT_DATE）
  +1 日；显式 ``start`` 早于锚时以锚为准（报告留痕）。
- **dry-run**：纯估算（日历 × 股票数 × bar 数），零 API 调用零配额消耗。
- **limit_up/limit_down 预计算**：rules 层（market_calendar）是唯一语义源
  （R0-G1）；prev_close 取前一交易日分钟收盘，窗口自带 1 交易日 lookback。
- **配额闸门**：QuotaTracker.check_budget 在每命令前拦截（-4302 客户端
  预防）；周预算默认全额，回灌应显式收缩（R5：与日常增量共享配额）。

G5：抓取失败/配额耗尽/锁号全部显式抛出——不静默跳过任何 (月, 股票分片)。
月分片中途失败时，已写分区幂等可重入（重跑 = 整月合并去重重写）。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import polars as pl

from cquant.core.enums import AssetClass, AssetStatus, Currency, Exchange
from cquant.core.types import Asset
from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors.ifind_http_connector import (
    IFindClient,
    IFindMockClient,
    create_ifind_client,
    mock_from_env,
)
from cquant.datahub.lake.writer import BARS_PER_DAY, LakeWriter, month_iter
from cquant.market_calendar.service import MarketCalendarService

logger = logging.getLogger(__name__)

#: 单命令股数（-4304 安全边际：1m 全月单股 ~5280 行 × 200 股 ≈ 106 万 < 200 万）
DEFAULT_CODES_PER_COMMAND = 200

_CENT = Decimal("0.01")


def round_limit_price(price: Decimal) -> Decimal:
    """A 股限价取整：四舍五入到分（ROUND_HALF_UP，非银行家舍入）。

    交易所规则：涨跌幅价格 = 前收盘 × (1 ± 幅度)，**四舍五入**至 0.01 元。
    prev_close 末位为 5 美分时乘积恰落 ``.xx5`` 精确半分边界——
    ``Decimal.quantize`` 默认 HALF_EVEN 会向下取偶（15.785→15.78），
    float ``round()`` 受二进制表示扰动，均与交易所语义不符（D1 flake 根因）。
    管道与测试共用本函数（同源）；乘数必须走 rules 层精确 ``Decimal``
    （禁止 float 字面量经 ``2 - x`` 之类浮点运算构造——0.8999999999999999 毒化）。
    """
    return price.quantize(_CENT, rounding=ROUND_HALF_UP)


def _resolve_symbols(
    catalog: Catalog, symbols: list[str] | None, start: date, end: date
) -> list[str]:
    """解析回灌股票清单。

    显式 ``symbols`` 优先；缺省 = 窗口内有日线数据的全部资产（PIT 友好，
    幸存者偏差防线：退市股只要窗口内有行情就在列）。无日线可用时回退
    ``silver_assets`` 全表。空清单显式报错（G5）。
    """
    if symbols:
        return symbols
    try:
        df = catalog.query(
            "SELECT DISTINCT asset_id FROM silver_prices_1d "
            "WHERE trade_date BETWEEN ? AND ? ORDER BY asset_id",
            [start, end],
        )
        if not df.is_empty():
            return df["asset_id"].to_list()
    except Exception as exc:
        logger.warning("按窗口查 silver_prices_1d 失败（%s），回退 silver_assets", exc)
    try:
        df = catalog.query("SELECT DISTINCT asset_id FROM silver_assets ORDER BY asset_id")
        if not df.is_empty():
            return df["asset_id"].to_list()
    except Exception as exc:
        logger.warning("silver_assets 也查不到（%s）", exc)
    raise ValueError(
        "无法解析回灌股票清单：显式传 --symbols，或先导入日线/资产元数据"
    )


def _derive_limit_columns(
    bars: pl.DataFrame, svc: MarketCalendarService
) -> pl.DataFrame:
    """预计算 limit_up/limit_down 派生列（rules 层唯一语义源，R0-G1）。

    - 每资产按日取 **前一交易日的最后一根 bar 收盘** 为 prev_close
      （窗口自带 lookback，见 run_minute_ingest 的 lookback_start）。
    - 涨跌停幅度走 ``MarketCalendarService.price_limit``（主板 ±10%、
      创业板/科创板 ±20%、ST ±5%……规则演进只改 rules 层，本函数不动）。
    - 价格按 0.01 tick **四舍五入**（``round_limit_price``，A 股报价纪律）；
      首日无 prev_close → NULL（显式缺失，G5 可见，撮合层自行决定拒绝或放行）。
    """
    empty_limit = bars.with_columns(
        pl.lit(None, dtype=pl.Float64).alias("limit_up"),
        pl.lit(None, dtype=pl.Float64).alias("limit_down"),
    )
    if bars.is_empty():
        return empty_limit

    daily = (
        bars.with_columns(pl.col("ts").dt.date().alias("_d"))
        .sort(["asset_id", "ts"])
        .group_by(["asset_id", "_d"], maintain_order=True)
        .agg(pl.col("close").last().alias("_day_close"))
        .sort(["asset_id", "_d"])
        .with_columns(
            # 同资产前一交易日的日收盘（lookback 保证首个交易日也有值）
            pl.col("_day_close").shift(1).over("asset_id").alias("_prev_close"),
        )
    )

    asset_cache: dict[str, Asset] = {}

    def _asset(asset_id: str) -> Asset:
        if asset_id not in asset_cache:
            exchange, _, symbol = asset_id.partition(":")
            asset_cache[asset_id] = Asset(
                asset_id=asset_id,
                symbol=symbol,
                exchange=Exchange(exchange),
                asset_class=AssetClass.EQUITY,
                currency=Currency.CNY,
                status=AssetStatus.ACTIVE,
            )
        return asset_cache[asset_id]

    up: list[float | None] = []
    down: list[float | None] = []
    limit_cache: dict[tuple[str, date], tuple[Decimal, Decimal]] = {}
    for row in daily.iter_rows(named=True):
        pc = row["_prev_close"]
        if pc is None:
            up.append(None)
            down.append(None)
            continue
        key = (row["asset_id"], row["_d"])
        if key not in limit_cache:
            limit_cache[key] = svc.price_limit(_asset(row["asset_id"]), row["_d"])
        lower, upper = limit_cache[key]
        pc_dec = Decimal(str(pc))
        up.append(float(round_limit_price(pc_dec * upper)))
        down.append(float(round_limit_price(pc_dec * lower)))

    daily = daily.with_columns(
        pl.Series("limit_up", up, dtype=pl.Float64),
        pl.Series("limit_down", down, dtype=pl.Float64),
    )
    out = bars.with_columns(pl.col("ts").dt.date().alias("_d")).join(
        daily.select(["asset_id", "_d", "limit_up", "limit_down"]),
        on=["asset_id", "_d"],
        how="left",
    )
    return out.drop("_d")


def run_minute_ingest(
    catalog: Catalog,
    start: date,
    end: date,
    freq: str = "1m",
    symbols: list[str] | None = None,
    dry_run: bool = False,
    mock: bool | None = None,
    quota_budget: int | None = None,
    lake_root: str = "data/lake",
    codes_per_command: int = DEFAULT_CODES_PER_COMMAND,
    client: IFindClient | None = None,
) -> dict[str, Any]:
    """全市场分钟级回灌（iFinD → parquet 湖 → 视图）。

    Parameters
    ----------
    start / end:
        回灌窗口。增量锚：manifest 有数据时 start 取 max(显式 start,
        锚日+1)，报告 ``anchor`` 留痕。
    freq:
        ``1m``/``5m``/``15m``/``30m``/``60m``（THS_HF Interval 档）。
    symbols:
        显式股票清单（cQuant asset_id）；缺省从日线窗口解析全市场。
    dry_run:
        只出估算报告（零 API 调用、零写盘、零配额消耗）。
    mock:
        强制 mock 模式；None 时按 ``CQUANT_IFIND_MOCK`` 环境变量。
    quota_budget:
        本次任务的周配额预算（None = 客户端默认全额 1.5 亿；回灌建议
        显式收缩，与日常增量共享配额——调研风险 R5）。
    client:
        注入客户端（测试用）；缺省 ``create_ifind_client`` 分派。

    Returns
    -------
    dict 报告：mode / 窗口 / 月分片明细 / 行数对账 / 配额消耗 / 视图状态。

    Raises
    ------
    IFindQuotaExhaustedError / IFindAccountLockedError / IFindApiError / IFindTransportError
        显式上抛（G5）。
    """
    if start > end:
        raise ValueError(f"回灌窗口非法：start={start} > end={end}")
    if freq not in BARS_PER_DAY:
        raise ValueError(f"freq {freq!r} 不支持（{sorted(BARS_PER_DAY)}）")

    svc = MarketCalendarService()
    writer = LakeWriter(catalog, lake_root=lake_root)

    # 增量锚（数据自身 MAX；禁 CURRENT_DATE）
    anchor = writer.max_trade_date(freq)
    eff_start = start
    anchor_note: str | None = None
    if anchor is not None and anchor + timedelta(days=1) > start:
        eff_start = anchor + timedelta(days=1)
        anchor_note = f"湖内锚 {anchor}，start 前移至 {eff_start}"
        if eff_start > end:
            return {
                "status": "up_to_date",
                "mode": "mock" if (mock if mock is not None else mock_from_env()) else "real",
                "freq": freq,
                "anchor": str(anchor),
                "start": str(start),
                "end": str(end),
                "months": [],
                "rows_written": 0,
            }

    codes = _resolve_symbols(catalog, symbols, eff_start, end)
    trading_days = svc.trading_days(eff_start, end, Exchange.SSE)
    if not trading_days:
        raise ValueError(
            f"回灌窗口 {eff_start}~{end} 内无交易日（日历判定）——"
            "检查日期或节假日窗口"
        )
    months = month_iter(eff_start, end)
    # 各月 lookback 日（limit 派生需要 prev_close；一并交给 mock 日历）
    lookback_days = [svc.prev_trading_day(date(y, m, 1), Exchange.SSE) for y, m in months]
    known_days = sorted(set(trading_days) | set(lookback_days))
    month_reports: list[dict[str, Any]] = []

    # ---- dry-run：纯估算报告（零 API、零写盘）----
    if dry_run:
        total_est = 0
        total_cmds = 0
        for y, m in months:
            days = sum(1 for d in trading_days if d.year == y and d.month == m)
            est = len(codes) * days * BARS_PER_DAY[freq]
            cmds = -(-len(codes) // codes_per_command)
            total_est += est
            total_cmds += cmds
            month_reports.append({
                "year": y, "month": m,
                "trading_days": days,
                "assets": len(codes),
                "estimated_rows": est,
                "commands": cmds,
            })
        return {
            "status": "dry_run",
            "mode": "mock" if (mock if mock is not None else mock_from_env()) else "real",
            "freq": freq,
            "start": str(eff_start),
            "end": str(end),
            "anchor": str(anchor) if anchor else None,
            "anchor_note": anchor_note,
            "symbols": len(codes),
            "sample_symbols": codes[:5],
            "months": month_reports,
            "estimated_rows_total": total_est,
            "estimated_commands": total_cmds,
            "estimated_quota_weeks": round(total_est / 150_000_000, 2),
            "rows_written": 0,
        }

    # ---- 实跑 ----
    if client is None:
        client = create_ifind_client(
            mock=mock,
            quota_budget=quota_budget if quota_budget is not None else 150_000_000,
            trading_days=known_days,
        )

    quota_before = client.quota.as_dict()
    rows_total = 0

    for y, m in months:
        month_start = date(y, m, 1)
        next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
        month_end = date(next_y, next_m, 1) - timedelta(days=1)
        # lookback：前一交易日的 close 用于 limit 派生（不落盘）
        lookback_start = svc.prev_trading_day(month_start, Exchange.SSE)
        days_in_month = sum(1 for d in trading_days if d.year == y and d.month == m)

        month_rows_written = 0
        assets_seen: set[str] = set()
        # fetch 窗口右端 = min(月末, 回灌 end)：窗口中途截止时不多拉
        fetch_end = min(month_end, end)
        for i in range(0, len(codes), codes_per_command):
            chunk = codes[i:i + codes_per_command]
            est = len(chunk) * days_in_month * BARS_PER_DAY[freq]
            client.quota.check_budget(est)  # -4302 客户端预防闸门
            df = client.fetch_minute_bars(chunk, lookback_start, fetch_end, freq=freq)
            if df.is_empty():
                raise RuntimeError(
                    f"THS_HF 返回空数据（{len(chunk)} 股 × {lookback_start}~{month_end} "
                    f"freq={freq}）——空结果显式报错（G5：静默空会掩盖配额/参数问题）"
                )
            df = _derive_limit_columns(df, svc)
            # 剔除 lookback 日：只写目标月
            df = df.filter(pl.col("ts").dt.date() >= pl.lit(month_start))
            if df.is_empty():
                raise RuntimeError(
                    f"过滤 lookback 后月分片为空（{y}-{m:02d}，{len(chunk)} 股）——"
                    "日历与数据源不一致，需排查"
                )
            info = writer.merge_write_month_partition(df, freq, y, m)
            month_rows_written += info.written_rows
            rows_total += info.written_rows
            assets_seen.update(df["asset_id"].unique().to_list())

        month_reports.append({
            "year": y, "month": m,
            "assets": len(assets_seen),
            "rows_written": month_rows_written,
            "partition": writer.partition_key(freq, y, m),
        })

    views = writer.ensure_lake_views(freqs=(freq,))
    report: dict[str, Any] = {
        "status": "completed",
        "mode": "mock" if isinstance(client, IFindMockClient) else "real",
        "freq": freq,
        "start": str(eff_start),
        "end": str(end),
        "anchor": str(anchor) if anchor else None,
        "anchor_note": anchor_note,
        "symbols": len(codes),
        "months": month_reports,
        "rows_written": rows_total,
        "quota_before": quota_before,
        "quota_after": client.quota.as_dict(),
        "views": views,
    }
    logger.info(
        "minute_ingest 完成：freq=%s %s~%s，%d 股，%d 月分片，%d 行",
        freq, eff_start, end, len(codes), len(months), rows_total,
    )
    return report
