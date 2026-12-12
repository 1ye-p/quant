"""cquant.datahub.connectors.akshare_connector — AKShare data connector.

Fetches CN A-share OHLCV bars and basic market data via AKShare.
Requires: akshare>=1.14 installed in the cQuanty conda environment.

D1 (2026-12-04) 接口探测结论（akshare 1.18.55，本机网络实测）：

- ``index_zh_a_hist``（东财宿主）持续 ``RemoteDisconnected`` —— 东财通路在本
  网络不可用，不作为指数行情源；
- ``stock_zh_index_daily``（新浪宿主）可用：列 ``[date, open, high, low,
  close, volume]``，全历史（无 amount 列 → 导入侧 amount 写 0），symbol 形态
  ``sh000300`` / ``sz399001``；
- ``index_stock_cons_csindex``（中证官网宿主）可用：覆盖 000001/000300/
  000905/000852/000688（列含 ``日期``/``指数代码``/``成分券代码``/
  ``成分券名称``/``交易所``）；
- ``index_stock_cons``（新浪宿主）可用：兜底深市系 399001/399006（列
  ``品种代码/品种名称/纳入日期``，无交易所列 → 按代码首位推断）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime

import polars as pl

from cquant.core.enums import Frequency, Market
from cquant.core.errors import IngestError
from cquant.datahub.connectors.base import DataConnector, DataSpec, RawBatch

logger = logging.getLogger(__name__)


class AKShareConnector(DataConnector):
    """Connector for AKShare (CN market, daily and intraday bars)."""

    @property
    def source_name(self) -> str:
        return "akshare"

    @property
    def supported_markets(self) -> list[Market]:
        return [Market.CN]

    @property
    def supported_frequencies(self) -> list[Frequency]:
        return [Frequency.D1, Frequency.M1, Frequency.M5, Frequency.M15, Frequency.M30, Frequency.H1]

    def fetch(self, spec: DataSpec) -> Iterable[RawBatch]:
        try:
            import akshare as ak
        except ImportError as exc:
            raise IngestError("akshare is not installed. Run: pip install akshare") from exc

        fetched_at = datetime.now(tz=UTC).isoformat()
        start_str = spec.start_date.strftime("%Y%m%d")
        end_str = spec.end_date.strftime("%Y%m%d")

        for symbol in spec.symbols:
            try:
                df_pd = ak.stock_zh_a_hist(
                    symbol=symbol,
                    period="daily",
                    start_date=start_str,
                    end_date=end_str,
                    adjust="",  # Raw unadjusted; normalization handles adjustment
                )
                df = pl.from_pandas(df_pd)
                df = df.with_columns(pl.lit(symbol).alias("symbol"))

                yield RawBatch(
                    source=self.source_name,
                    dataset="daily_bar",
                    data=df,
                    fetched_at=fetched_at,
                    spec=spec,
                )
            except Exception as exc:
                logger.error("AKShare fetch failed for %s: %s", symbol, exc)
                raise IngestError(f"AKShare fetch failed for {symbol}: {exc}") from exc


# ── Index sources (D1: 宽基指数行情 + 成分股) ────────────────────────────────

#: 礼貌重试缺省参数：3 次尝试，间隔 ≥1s 递增（1.5s/3.0s/4.5s）
_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY_SEC = 1.5

#: csindex（中证官网）发布的指数——上证系 + 中证系；深市系走新浪兜底
CSI_INDEX_CODES = frozenset({"000001", "000300", "000905", "000852", "000688"})

#: csindex ``交易所`` 列（中文全称）→ asset_id 交易所前缀
_EXCHANGE_NAME_PREFIX = {
    "上海证券交易所": "SSE",
    "深圳证券交易所": "SZSE",
    "北京证券交易所": "BSE",
}


def _akshare_with_retry(label: str, fn: Callable[[], pl.DataFrame]) -> pl.DataFrame:
    """Run one akshare call with polite retries (sleep >= 1s between attempts).

    Raises :class:`IngestError` naming the failing interface after all attempts
    are exhausted — network failures must surface explicitly (G5), never be
    swallowed into an empty frame.
    """
    last_exc: Exception | None = None
    for attempt in range(1, _RETRY_ATTEMPTS + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — surface any transport error
            last_exc = exc
            if attempt < _RETRY_ATTEMPTS:
                delay = _RETRY_BASE_DELAY_SEC * attempt
                logger.warning(
                    "%s attempt %d/%d failed (%s: %s) — retrying in %.1fs",
                    label, attempt, _RETRY_ATTEMPTS,
                    type(exc).__name__, str(exc)[:160], delay,
                )
                time.sleep(delay)
    raise IngestError(
        f"{label}: {_RETRY_ATTEMPTS} 次尝试均失败 "
        f"(最后错误 {type(last_exc).__name__}: {last_exc})"
    ) from last_exc


def _sina_symbol(index_code: str) -> str:
    """Map a bare index code to the sina symbol form (``sh000300``/``sz399001``)."""
    prefix = "sz" if index_code.startswith("39") else "sh"
    return f"{prefix}{index_code}"


def fetch_index_daily(index_code: str, start: date, end: date) -> pl.DataFrame:
    """Fetch index daily OHLCV via sina (``stock_zh_index_daily``).

    Returns a normalized frame ``[trade_date, open, high, low, close, volume]``
    filtered to ``[start, end]``. The sina source carries no turnover column —
    the importer writes ``amount = 0`` (recorded as a report warning, not a
    silent zero).
    """
    try:
        import akshare as ak
    except ImportError as exc:
        raise IngestError(
            "akshare is not installed. Run: pip install akshare"
        ) from exc

    symbol = _sina_symbol(index_code)
    df = _akshare_with_retry(
        f"ak.stock_zh_index_daily(symbol={symbol!r})",
        lambda: ak.stock_zh_index_daily(symbol=symbol),
    )
    if df is None or df.empty:  # type: ignore[attr-defined]
        raise IngestError(
            f"指数 {index_code} 行情返回空（sina symbol={symbol}）——拒绝写入空数据"
        )
    out = pl.from_pandas(df)  # type: ignore[call-overload]
    if out["date"].dtype == pl.Utf8:
        out = out.with_columns(pl.col("date").str.to_date())
    out = (
        out.select(
            pl.col("date").alias("trade_date"),
            pl.col("open").cast(pl.Float64),
            pl.col("high").cast(pl.Float64),
            pl.col("low").cast(pl.Float64),
            pl.col("close").cast(pl.Float64),
            pl.col("volume").cast(pl.Float64),
        )
        .filter(
            (pl.col("trade_date") >= start) & (pl.col("trade_date") <= end)
        )
        .sort("trade_date")
    )
    return out


def _parse_date_or_none(v: object) -> date | None:
    if v is None or str(v).strip() == "":
        return None
    s = str(v).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def fetch_index_constituents(index_code: str) -> pl.DataFrame:
    """Fetch current index constituents — csindex first, sina fallback.

    Returns a normalized frame ``[asset_id, entry_date, name]`` with asset_id in
    canonical ``SSE:600000`` form. csindex rows carry an authoritative
    ``交易所`` column (Chinese full name → prefix); the sina fallback has no
    exchange column, so the prefix is inferred from the leading digit
    (6→SSE, 0/3→SZSE, else→BSE) via :func:`normalize_asset_id`.
    """
    try:
        import akshare as ak
    except ImportError as exc:
        raise IngestError(
            "akshare is not installed. Run: pip install akshare"
        ) from exc

    from cquant.datahub.pipelines.external_indicator_importer import normalize_asset_id

    if index_code in CSI_INDEX_CODES:
        df = _akshare_with_retry(
            f"ak.index_stock_cons_csindex(symbol={index_code!r})",
            lambda: ak.index_stock_cons_csindex(symbol=index_code),
        )
        if df is None or df.empty:  # type: ignore[attr-defined]
            raise IngestError(
                f"指数 {index_code} 成分股返回空（csindex）——拒绝写入空数据"
            )
        rows = []
        for rec in pl.from_pandas(df).iter_rows(named=True):  # type: ignore[call-overload]
            code = str(rec.get("成分券代码", "")).strip().zfill(6)
            exchange = _EXCHANGE_NAME_PREFIX.get(
                str(rec.get("交易所", "")).strip(), ""
            )
            asset_id = (
                f"{exchange}:{code}" if exchange else normalize_asset_id(code)
            )
            rows.append(
                {
                    "asset_id": asset_id,
                    "entry_date": _parse_date_or_none(rec.get("日期")),
                    "name": str(rec.get("成分券名称", "") or ""),
                }
            )
        return pl.DataFrame(
            rows,
            schema={"asset_id": pl.Utf8, "entry_date": pl.Date, "name": pl.Utf8},
        )

    df = _akshare_with_retry(
        f"ak.index_stock_cons(symbol={index_code!r})",
        lambda: ak.index_stock_cons(symbol=index_code),
    )
    if df is None or df.empty:  # type: ignore[attr-defined]
        raise IngestError(
            f"指数 {index_code} 成分股返回空（sina index_stock_cons）——拒绝写入空数据"
        )
    rows = []
    for rec in pl.from_pandas(df).iter_rows(named=True):  # type: ignore[call-overload]
        code = str(rec.get("品种代码", "")).strip().zfill(6)
        rows.append(
            {
                "asset_id": normalize_asset_id(code),
                "entry_date": _parse_date_or_none(rec.get("纳入日期")),
                "name": str(rec.get("品种名称", "") or ""),
            }
        )
    return pl.DataFrame(rows, schema={"asset_id": pl.Utf8, "entry_date": pl.Date, "name": pl.Utf8})
