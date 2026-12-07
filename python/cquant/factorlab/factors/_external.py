"""ExternalIndicatorFactor — identity bridge for per-stock external indicators.

个股级外部指标（``silver_external_indicators`` 中 ``asset_id != '__MARKET__'``
的行）的 identity factor：一个 indicator_key 对应一个 factor，factor 名即
indicator_key（裸名直接进 DSL 白名单 / sort_factor / 打分 / ML 特征面，
任务卡 S2-T1 坑 3 裁决：不做 ``ext.`` 前缀）。

求值语义与 ``ValuationFactor`` 同构：从 ``ctx.extra['external']`` 长表
``(asset_id, trade_date, factor_name, value)`` 中过滤出本指标的行，按
``(asset_id, trade_date)`` 双键 left join 对齐到价格面板。PIT 已由物化侧
加载器保证（``available_date <= spec.end_date`` 截断），本类不做任何时间
过滤 —— join 不到的行自然为 null（该日无值 / 不可见）。
"""

from __future__ import annotations

import polars as pl

from cquant.factorlab.factor import Factor, FactorContext


class ExternalIndicatorFactor(Factor):
    """Identity passthrough factor for one per-stock external indicator.

    Args:
        indicator_key: external indicator identifier, e.g. ``compass_active_cap``.
            Also used as the factor name — the whole point of the identity
            bridge is that the imported key is directly referenceable.
        description: optional human-readable description (falls back to a
            generated one mentioning the source key).
    """

    def __init__(self, indicator_key: str, description: str = "") -> None:
        self._indicator_key = indicator_key
        self._description = description

    @property
    def name(self) -> str:
        return self._indicator_key

    @property
    def description(self) -> str:
        return self._description or f"外部指标（identity）: {self._indicator_key}"

    @property
    def tags(self) -> list[str]:
        return ["external"]

    @property
    def lookback_days(self) -> int:
        """Identity passthrough — no rolling window, no price history needed."""
        return 0

    @staticmethod
    def _align_trade_date(df: pl.DataFrame, ref: pl.DataFrame) -> pl.DataFrame:
        """Coerce indicator trade_date to the same dtype as the price frame's."""
        ref_dtype = ref["trade_date"].dtype
        if df["trade_date"].dtype == ref_dtype:
            return df
        if ref_dtype == pl.Date:
            if df["trade_date"].dtype == pl.Utf8:
                return df.with_columns(pl.col("trade_date").str.to_date())
            return df.with_columns(pl.col("trade_date").cast(pl.Date))
        return df.with_columns(pl.col("trade_date").cast(pl.Utf8))

    def compute(self, frame: pl.DataFrame, ctx: FactorContext) -> pl.Series:
        ext = ctx.extra.get("external")
        if (
            ext is None
            or ext.is_empty()
            or "factor_name" not in ext.columns
            or "value" not in ext.columns
            or "trade_date" not in ext.columns
        ):
            return pl.Series(name=self.name, values=[None] * len(frame))

        mine = ext.filter(pl.col("factor_name") == self._indicator_key).select(
            ["asset_id", "trade_date", "value"]
        )
        if mine.is_empty():
            return pl.Series(name=self.name, values=[None] * len(frame))

        mine = self._align_trade_date(mine, frame).unique(
            subset=["asset_id", "trade_date"], keep="first"
        )
        joined = (
            frame.select(["asset_id", "trade_date"])
            .join(mine, on=["asset_id", "trade_date"], how="left")
            .with_columns(pl.col("value").cast(pl.Float64))
        )
        return joined["value"].alias(self.name)
