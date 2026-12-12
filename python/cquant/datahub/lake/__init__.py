"""cquant.datahub.lake — Parquet 分区湖（DB 评估 2026-12-03 路线 B）.

月分区 parquet 湖 + DuckDB 外部视图统一查询接口。分钟级数据的
主存储形态；1d 链路不动（仍在 DuckDB 表）。
"""

from cquant.datahub.lake.writer import (
    BARS_PER_DAY,
    DATASET_REQUIRED_COLUMNS,
    FUNDFLOW_BAR_COLUMNS,
    MINUTE_BAR_COLUMNS,
    SUPPORTED_FREQS,
    LakeWriter,
    PartitionInfo,
    month_iter,
)

__all__ = [
    "BARS_PER_DAY",
    "DATASET_REQUIRED_COLUMNS",
    "FUNDFLOW_BAR_COLUMNS",
    "MINUTE_BAR_COLUMNS",
    "SUPPORTED_FREQS",
    "LakeWriter",
    "PartitionInfo",
    "month_iter",
]
