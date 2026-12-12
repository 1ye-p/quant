"""cquant.datahub.lake.writer — Parquet 分区湖写入器（DB 评估路线 B 地基）.

分区布局（hive 风格，DB 评估 §3.3 路线 B + T1 调研 §5.1）::

    {lake_root}/silver/prices/freq=1m/year=2024/month=03/data.parquet

纪律：
- **原子写入**：先写 ``data.parquet.tmp`` 再 rename——中断不留半成品。
- **幂等**：月分区是原子重写单位。同月重跑 = 读旧分区 → 合并去重
  (asset_id, ts) → 整月文件替换；manifest 按分区 upsert。
- **排序 + zstd**：按 (asset_id, ts) 排序写入（谓词下推友好），
  zstd 压缩 + 统计信息（分区裁剪）。
- **manifest 血缘**：每次写入在 DuckDB ``silver_lake_manifest`` 表登记
  file_path / row_count / date_range / content_hash（对齐 bronze_ingestions
  惯例；DDL 见 sql/duckdb/lake.sql，与本模块自带 CREATE IF NOT EXISTS 同源）。
- **视图**：``ensure_lake_views`` 在 DuckDB 建 ``silver_prices_{freq}``
  外部视图（read_parquet + hive_partitioning），列类型对齐
  silver_prices_1d 精度纪律（DECIMAL(18,6)/BIGINT）。

不触碰生产 catalog 是调用者的责任（本模块只写传入的 catalog 与 lake_root）。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import polars as pl

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

#: 分钟线 silver 分区的必需列（对齐 T1 调研 §5.1 schema 建议）
MINUTE_BAR_COLUMNS: tuple[str, ...] = (
    "asset_id", "ts",
    "open", "high", "low", "close",
    "volume", "amount",
    "limit_up", "limit_down",
)

#: 支持的频率档（与 THS_HF Interval 参数对齐；freq 目录名）
SUPPORTED_FREQS: tuple[str, ...] = ("1m", "5m", "15m", "30m", "60m")

#: 每频率的日 bar 数（连续竞价 4h；用于 dry-run 估算与分片）
BARS_PER_DAY: dict[str, int] = {
    "1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4,
}

MANIFEST_DDL = """
CREATE TABLE IF NOT EXISTS silver_lake_manifest (
    partition_key  VARCHAR PRIMARY KEY,  -- '{dataset}/{freq}/year=YYYY/month=MM'
    dataset        VARCHAR NOT NULL,     -- 'prices'
    freq           VARCHAR NOT NULL,     -- '1m' | '5m' | ...
    year           INTEGER NOT NULL,
    month          INTEGER NOT NULL,
    file_path      VARCHAR NOT NULL,     -- parquet 路径（相对 lake_root）
    row_count      BIGINT NOT NULL,
    asset_count    INTEGER,
    min_ts         TIMESTAMP,
    max_ts         TIMESTAMP,
    trade_dates    INTEGER,              -- 分区内交易日数（质量对账用）
    content_hash   VARCHAR(64),          -- parquet 字节 SHA-256
    written_at     TIMESTAMPTZ NOT NULL
)
"""


@dataclass
class PartitionInfo:
    """一次月分区写入的结果（报告/对账用）。"""

    partition_key: str
    file_path: str
    row_count: int
    asset_count: int
    min_ts: datetime | None
    max_ts: datetime | None
    trade_dates: int
    content_hash: str
    written_rows: int  # 本次新并入的行数（重跑去重后可能 < row_count）


def month_iter(start: date, end: date) -> list[tuple[int, int]]:
    """列出 [start, end] 覆盖的 (year, month) 升序去重列表。"""
    out: list[tuple[int, int]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


class LakeWriter:
    """Parquet 分区湖写入器（月分区原子重写 + manifest 血缘）。

    Parameters
    ----------
    catalog:
        DuckDB catalog（manifest 表落此处）。
    lake_root:
        湖根目录，默认 ``data/lake``（相对 cwd——与 catalog 默认路径同一
        解析纪律：调用方负责 cwd 锚定）。
    """

    def __init__(self, catalog: Catalog, lake_root: str | Path = "data/lake") -> None:
        self._catalog = catalog
        self._lake_root = Path(lake_root)
        self._manifest_ensured = False

    # ------------------------------------------------------------------
    # 路径
    # ------------------------------------------------------------------

    def partition_dir(self, freq: str, year: int, month: int) -> Path:
        """月分区目录：``silver/prices/freq={freq}/year=YYYY/month=MM``。"""
        if freq not in SUPPORTED_FREQS:
            raise ValueError(
                f"freq {freq!r} 不在支持列表 {SUPPORTED_FREQS}（THS_HF Interval 对齐）"
            )
        return (self._lake_root / "silver" / "prices" / f"freq={freq}"
                / f"year={year}" / f"month={month:02d}")

    def partition_key(self, freq: str, year: int, month: int) -> str:
        return f"prices/freq={freq}/year={year}/month={month:02d}"

    def freq_glob(self, freq: str) -> str:
        """read_parquet glob（hive 分区裁剪）：``freq=1m/*/*/*.parquet``。"""
        return str(self._lake_root / "silver" / "prices" / f"freq={freq}" / "*" / "*" / "*.parquet")

    # ------------------------------------------------------------------
    # manifest
    # ------------------------------------------------------------------

    def ensure_manifest_table(self) -> None:
        """建 manifest 表（幂等；DDL 与 sql/duckdb/lake.sql 同源）。"""
        if self._manifest_ensured:
            return
        self._catalog.execute(MANIFEST_DDL)
        self._manifest_ensured = True

    def manifest_rows(self, freq: str | None = None) -> list[dict[str, Any]]:
        """读 manifest（可选按 freq 过滤），按 (year, month) 升序。"""
        self.ensure_manifest_table()
        if freq:
            df = self._catalog.query(
                "SELECT * FROM silver_lake_manifest WHERE freq = ? "
                "ORDER BY year, month",
                [freq],
            )
        else:
            df = self._catalog.query(
                "SELECT * FROM silver_lake_manifest ORDER BY dataset, freq, year, month"
            )
        return df.to_dicts() if not df.is_empty() else []

    def max_trade_date(self, freq: str) -> date | None:
        """湖内该频率的最大交易日（增量回灌锚点；manifest 驱动）。

        纪律：锚定数据自身 MAX，不用 CURRENT_DATE（TEAM 教训：universe
        锚定 bug）。manifest 为空 → None（调用方从头回灌）。
        """
        rows = self.manifest_rows(freq)
        if not rows:
            return None
        max_ts = max((r["max_ts"] for r in rows if r["max_ts"] is not None), default=None)
        if max_ts is None:
            return None
        if isinstance(max_ts, str):
            max_ts = datetime.fromisoformat(max_ts)
        return max_ts.date()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def read_partition(self, freq: str, year: int, month: int) -> pl.DataFrame | None:
        """读既有月分区（不存在返回 None）。"""
        pdir = self.partition_dir(freq, year, month)
        dest = pdir / "data.parquet"
        if not dest.exists():
            return None
        return pl.read_parquet(dest)

    def write_month_partition(
        self,
        df: pl.DataFrame,
        freq: str,
        year: int,
        month: int,
    ) -> PartitionInfo:
        """写入/重写一个月分区（幂等原子单位）。

        - 缺列显式报错（G5）：MINUTE_BAR_COLUMNS 全集必须在。
        - 排序 (asset_id, ts) → zstd + statistics → tmp → rename。
        - manifest upsert（按 partition_key DELETE + INSERT）。
        """
        missing = [c for c in MINUTE_BAR_COLUMNS if c not in df.columns]
        if missing:
            raise ValueError(
                f"分钟分区缺必需列 {missing}（schema 纪律：{list(MINUTE_BAR_COLUMNS)}）"
            )
        if df.is_empty():
            raise ValueError(
                f"拒写空分区 {self.partition_key(freq, year, month)}（G5：空数据"
                "应在上游显式跳过并留痕，不落空文件）"
            )

        merged = df.sort(["asset_id", "ts"])
        pdir = self.partition_dir(freq, year, month)
        pdir.mkdir(parents=True, exist_ok=True)
        dest = pdir / "data.parquet"
        tmp = pdir / "data.parquet.tmp"
        merged.write_parquet(tmp, compression="zstd", statistics=True)
        tmp.rename(dest)  # 原子替换（同目录 rename = POSIX 原子）

        content_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
        min_ts = merged["ts"].min()
        max_ts = merged["ts"].max()
        trade_dates = merged.select(pl.col("ts").dt.date().n_unique()).item()
        info = PartitionInfo(
            partition_key=self.partition_key(freq, year, month),
            file_path=str(dest.relative_to(self._lake_root)),
            row_count=merged.height,
            asset_count=merged["asset_id"].n_unique(),
            min_ts=min_ts,  # type: ignore[arg-type]
            max_ts=max_ts,  # type: ignore[arg-type]
            trade_dates=int(trade_dates or 0),
            content_hash=content_hash,
            written_rows=df.height,
        )
        self._upsert_manifest(info, freq, year, month)
        return info

    def merge_write_month_partition(
        self,
        df: pl.DataFrame,
        freq: str,
        year: int,
        month: int,
    ) -> PartitionInfo:
        """幂等重写入：与既有分区合并去重 (asset_id, ts) 后整月重写。

        同月重跑零重复（验收项）；新行覆盖同键旧行（后写胜出，服务增量
        修订语义）。
        """
        # 只保留目标月内的行（防调用方跨月数据写错分区）
        month_start = date(year, month, 1)
        month_end = date(
            year + (month == 12), (month % 12) + 1, 1
        )
        in_month = df.filter(
            (pl.col("ts").dt.date() >= pl.lit(month_start))
            & (pl.col("ts").dt.date() < pl.lit(month_end))
        )
        if in_month.is_empty():
            raise ValueError(
                f"数据全部落在 {year}-{month:02d} 之外（{df.height} 行）——"
                "分片与分区不匹配，拒写（G5）"
            )

        existing = self.read_partition(freq, year, month)
        if existing is not None and not existing.is_empty():
            combined = pl.concat([existing, in_month], how="diagonal")
            # 后写胜出：keep='last'（polars 语义：保留重复组的最后一行）
            combined = combined.unique(
                subset=["asset_id", "ts"], keep="last", maintain_order=True
            )
        else:
            combined = in_month
        dropped = df.height - in_month.height
        if dropped:
            logger.warning(
                "merge_write_month_partition: %d 行落在目标月外被剔除（跨月分片错误）",
                dropped,
            )
        return self.write_month_partition(combined, freq, year, month)

    def _upsert_manifest(
        self, info: PartitionInfo, freq: str, year: int, month: int
    ) -> None:
        self.ensure_manifest_table()
        self._catalog.execute(
            "DELETE FROM silver_lake_manifest WHERE partition_key = ?",
            [info.partition_key],
        )
        written_at = datetime.now(tz=UTC)
        self._catalog.execute(
            """
            INSERT INTO silver_lake_manifest
                (partition_key, dataset, freq, year, month, file_path,
                 row_count, asset_count, min_ts, max_ts, trade_dates,
                 content_hash, written_at)
            VALUES (?, 'prices', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                info.partition_key,
                freq,
                year,
                month,
                info.file_path,
                info.row_count,
                info.asset_count,
                info.min_ts,
                info.max_ts,
                info.trade_dates,
                info.content_hash,
                written_at,
            ],
        )

    # ------------------------------------------------------------------
    # DuckDB 视图（统一查询接口）
    # ------------------------------------------------------------------

    def ensure_lake_views(self, freqs: tuple[str, ...] = ("1m", "5m")) -> dict[str, bool]:
        """建 ``silver_prices_{freq}`` 外部视图（幂等，CREATE OR REPLACE）。

        列类型对齐 silver_prices_1d 精度纪律：价格 DECIMAL(18,6)、
        volume BIGINT、amount DECIMAL(24,2)。hive 分区列 year/month 透出
        （分区裁剪谓词可直接用）。无分区文件的频率跳过并记 False
        （read_parquet 空 glob 会绑定失败——显式跳过优于报错，湖为空是
        合法状态）。
        """
        created: dict[str, bool] = {}
        for freq in freqs:
            glob = self.freq_glob(freq)
            # 空湖检查：glob 字符串里的 * 不是文件系统通配——按 freq 目录实查
            freq_dir = self._lake_root / "silver" / "prices" / f"freq={freq}"
            if not (freq_dir.exists() and any(freq_dir.rglob("*.parquet"))):
                logger.info("lake 视图跳过 freq=%s（无分区文件）", freq)
                created[freq] = False
                continue
            casts = ",\n    ".join(
                [
                    "asset_id",
                    "ts",
                    "CAST(open AS DECIMAL(18,6)) AS open",
                    "CAST(high AS DECIMAL(18,6)) AS high",
                    "CAST(low AS DECIMAL(18,6)) AS low",
                    "CAST(close AS DECIMAL(18,6)) AS close",
                    "CAST(volume AS BIGINT) AS volume",
                    "CAST(amount AS DECIMAL(24,2)) AS amount",
                    "CAST(limit_up AS DECIMAL(18,6)) AS limit_up",
                    "CAST(limit_down AS DECIMAL(18,6)) AS limit_down",
                    "CAST(year AS INTEGER) AS year",
                    "CAST(month AS INTEGER) AS month",
                ]
            )
            # '1m' -> silver_prices_1min（与 DB 评估路线 B 命名一致）
            view_name = f"silver_prices_{freq[:-1]}min"
            sql = (
                f"CREATE OR REPLACE VIEW {view_name} AS\n"
                f"SELECT\n    {casts}\n"
                f"FROM read_parquet('{glob}', hive_partitioning=true)"
            )
            self._catalog.execute(sql)
            created[freq] = True
            logger.info("lake 视图已建：%s <- %s", view_name, glob)
        return created
