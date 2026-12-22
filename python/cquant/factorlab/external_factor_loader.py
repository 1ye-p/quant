"""external_factor_loader — silver_external_indicators → ExternalIndicatorFactor 装配侧。

设计（2026-09-16 spec §3.4.1）：「导入后自动注册 identity factor（个股级），
自动获得全套因子设施」。本模块把 ``silver_external_indicators`` 中个股级
（``asset_id != '__MARKET__'``）的 DISTINCT indicator_key 装配为
``ExternalIndicatorFactor`` 实例，供 ``FactorMaterializer`` 在装配 registry
时注册 —— 与 ``custom_factor_loader``（meta_custom_factors →
ExpressionFactor）同层同模式。

市场级行（``__MARKET__`` 哨兵）不在此路径：D1-A 裁决市场级走 regime
（MarketSeriesContext），不进因子面。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cquant.datahub.external_loader import MARKET_SENTINEL
from cquant.factorlab.factors._external import ExternalIndicatorFactor

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)


# Per-stock keys only — market-level rows (__MARKET__ sentinel) are consumed
# by the regime path (decision D1-A), never by the factor plane.
_KEYS_SQL = f"""
SELECT DISTINCT indicator_key
FROM silver_external_indicators
WHERE asset_id != '{MARKET_SENTINEL}'
ORDER BY indicator_key
"""


def load_external_indicator_factors(catalog: Catalog) -> list[ExternalIndicatorFactor]:
    """扫描 silver_external_indicators，返回个股级 identity factor 实例列表。

    表不存在或查询失败时返回空列表（不阻塞物化流程——外部指标是可选数据面）。
    """
    try:
        df = catalog.query(_KEYS_SQL)
    except Exception as exc:
        logger.warning(
            "load_external_indicator_factors: could not read "
            "silver_external_indicators: %s",
            exc,
        )
        return []

    if df.is_empty():
        return []

    return [
        ExternalIndicatorFactor(key)
        for key in df["indicator_key"].to_list()
    ]
