"""Universe resolver: maps universe IDs to asset_id lists."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from cquant.datahub.universe import INDEX_EXCLUSION_SQL

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

# Anchor to the data's latest trade_date (not CURRENT_DATE) so presets still
# resolve on stale data. Same pattern as api_server/routes/datasets.py.
_DATA_ANCHOR_SQL = (
    "(SELECT MAX(trade_date) FROM silver_prices_1d) - INTERVAL '30 days'"
)


UNIVERSE_PRESETS: dict[str, dict] = {
    "all": {"type": "none"},
    "sse": {"type": "prefix", "prefix": "SSE:"},
    "szse": {"type": "prefix", "prefix": "SZSE:"},
    "cyb": {"type": "like", "pattern": "SZSE:3%"},
    "kcb": {"type": "like", "pattern": "SSE:688%"},
    "bse": {"type": "like", "pattern": "BSE:%"},
    "idx_sse": {"type": "index", "index_code": "000001"},
    "idx_szse": {"type": "index", "index_code": "399001"},
    "idx_hs300": {"type": "index", "index_code": "000300"},
    "idx_zz500": {"type": "index", "index_code": "000905"},
    "idx_zz1000": {"type": "index", "index_code": "000852"},
    "idx_cyb": {"type": "index", "index_code": "399006"},
    "idx_kcb50": {"type": "index", "index_code": "000688"},
}

INDEX_CONSTITUENTS_DDL = """
CREATE TABLE IF NOT EXISTS meta_index_constituents (
    index_code  VARCHAR NOT NULL,
    asset_id    VARCHAR NOT NULL,
    entry_date  DATE,
    is_current  BOOLEAN DEFAULT TRUE,
    PRIMARY KEY (index_code, asset_id)
);
"""


def resolve_explicit_assets(
    catalog: "Catalog", asset_ids: list[str]
) -> list[str]:
    """S0-T4: resolve an explicit, user-provided asset list (临时池主路径).

    Skips preset filtering but keeps the existing cleaning steps: sector/block
    indices (880xxx/881xxx) are excluded and assets without recent price data
    are dropped (warned, not silently). Raises ValueError when the input or
    the cleaned result is empty — an empty universe must fail explicitly
    (G5), never silently run an empty backtest.
    """
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in asset_ids:
        aid = str(raw).strip()
        if aid and aid not in seen:
            seen.add(aid)
            normalized.append(aid)
    if not normalized:
        raise ValueError(
            "custom_asset_ids 解析后为空（无有效代码）——请提供至少一个股票代码"
        )

    placeholders = ",".join(["?"] * len(normalized))
    df = catalog.query(
        "SELECT DISTINCT asset_id FROM silver_prices_1d "
        f"WHERE asset_id IN ({placeholders}) AND {INDEX_EXCLUSION_SQL} "
        f"AND trade_date >= {_DATA_ANCHOR_SQL}",
        normalized,
    )
    available = set(df["asset_id"].to_list()) if not df.is_empty() else set()
    resolved = [a for a in normalized if a in available]
    dropped = [a for a in normalized if a not in available]
    if dropped:
        logging.getLogger(__name__).warning(
            "custom_asset_ids: dropped %d asset(s) with no recent price data "
            "or excluded as sector indices: %s",
            len(dropped), ", ".join(dropped),
        )
    if not resolved:
        raise ValueError(
            "custom_asset_ids 清洗后为空——以下资产均无近期行情数据或属板块"
            f"指数（880/881 剔除）: {', '.join(dropped)}"
        )
    return resolved


def resolve_universe(
    catalog: "Catalog", universe_id: str
) -> list[str] | None:
    """Resolve a universe ID to a list of asset_ids.

    Default universe ('all' / unknown preset): all assets in the last 30 days
    of data, excluding sector/block indices (880xxx/881xxx) — the default
    universe never contains indices. Explicit index inclusion is opt-in via
    the idx_* presets ("index" type below). Returns an empty list for no
    matches.

    S0-T4: ``custom_*`` IDs are looked up in ``meta_custom_universes`` (保存池
    激活——此前只写不读)。A missing row raises ValueError instead of silently
    falling back to the full market (the resolve_universe unknown-name path
    returns None = unfiltered, which is exactly the silent amplification this
    closure must prevent).
    """
    if universe_id.startswith("custom_"):
        try:
            df = catalog.query(
                "SELECT asset_ids FROM meta_custom_universes "
                "WHERE universe_id = ?",
                [universe_id],
            )
        except Exception as exc:  # table missing / catalog error → explicit
            raise ValueError(
                f"读取自定义股票池 '{universe_id}' 失败: {exc}"
            ) from exc
        if df.is_empty():
            raise ValueError(
                f"自定义股票池 '{universe_id}' 不存在——已拒绝执行，"
                f"不会静默回退全市场"
            )
        stored = df["asset_ids"][0]
        try:
            ids = json.loads(stored) if isinstance(stored, str) else list(stored)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"自定义股票池 '{universe_id}' 的 asset_ids 不是合法 JSON 列表: {exc}"
            ) from exc
        return resolve_explicit_assets(catalog, ids)

    preset = UNIVERSE_PRESETS.get(universe_id)
    if not preset or preset["type"] == "none":
        df = catalog.query(
            "SELECT DISTINCT asset_id FROM silver_prices_1d "
            f"WHERE {INDEX_EXCLUSION_SQL} AND trade_date >= {_DATA_ANCHOR_SQL}"
        )
        return df["asset_id"].to_list() if not df.is_empty() else []

    if preset["type"] == "prefix":
        df = catalog.query(
            "SELECT DISTINCT asset_id FROM silver_prices_1d "
            f"WHERE asset_id LIKE ? AND {INDEX_EXCLUSION_SQL} "
            f"AND trade_date >= {_DATA_ANCHOR_SQL}",
            [f"{preset['prefix']}%"],
        )
        return df["asset_id"].to_list() if not df.is_empty() else []

    if preset["type"] == "like":
        df = catalog.query(
            "SELECT DISTINCT asset_id FROM silver_prices_1d "
            f"WHERE asset_id LIKE ? AND {INDEX_EXCLUSION_SQL} "
            f"AND trade_date >= {_DATA_ANCHOR_SQL}",
            [preset["pattern"]],
        )
        return df["asset_id"].to_list() if not df.is_empty() else []

    if preset["type"] == "index":
        # S1-T5/G5: the historical ``except Exception: return None`` silently
        # fell back to the full market when the constituents table was missing
        # or unreadable — an idx_* request then backtested the wrong universe
        # with no trace. Both conditions now fail explicitly (the API layer
        # translates the ValueError into a 422 with the import guidance).
        try:
            df = catalog.query(
                "SELECT asset_id FROM meta_index_constituents "
                "WHERE index_code = ? AND is_current = TRUE",
                [preset["index_code"]],
            )
        except Exception as exc:
            raise ValueError(
                f"指数 {preset['index_code']} 成分股数据未导入——请先执行成分股导入"
                f"或改用 all/sse/szse（读取 meta_index_constituents 失败: {exc}）"
            ) from exc
        if df.is_empty():
            raise ValueError(
                f"指数 {preset['index_code']} 成分股数据未导入——请先执行成分股导入"
                "或改用 all/sse/szse（meta_index_constituents 中该指数 0 行）"
            )
        return df["asset_id"].to_list()

    return None
