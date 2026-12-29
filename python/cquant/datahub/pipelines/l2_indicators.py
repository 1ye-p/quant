"""cquant.datahub.pipelines.l2_indicators — L2 指标引擎 v1（L2-T2）.

读 parquet 湖（prices + fundflow，经 ``silver_prices_1min`` /
``silver_fundflow_1min`` 视图）→ 计算分钟级指标 → UPSERT ``gold_l2_indicators``
→ 日聚合（D4）UPSERT ``silver_external_indicators(source='l2_derived')``
→ S2 桥自动注册 identity factor（零桥侧新代码，任务卡 §3）。

指标语义以侦察报告 §2 公式草案为准（2026-12-11-l2-indicator-platform-recon）：

- **情绪族 S1-S4**（市场级 ``__MARKET__``，纯派生自 prices 湖，零配额）：
  ``ad_ratio`` 涨跌家数比 / ``limit_bust_rate`` 涨停开板率 / ``amt_hhi``
  成交额集中度 / ``vol_percentile`` 量能分位。
- **天眼族 M1-M5**（个股级，fundflow 湖 vendor 口径，元数据
  ``source='ifind_vendor'``——特大/大/中单阈值是同花顺内部口径，侦察 V4）：
  ``main_net_inflow_1m``（vendor 分时 passthrough）/ ``main_net_ratio_1m``
  / ``flow_zscore_1m`` / ``main_price_divergence_1m`` /
  ``active_buy_sell_ratio_1m``。
- **衍生 D1/D3**：``main_buy_amt_share_1m``（主力买入额占比）/
  ``sentiment_flow_composite_1m``（情绪-资金复合温度计，市场级）。

**公式偏离侦察草案的声明**（vendor 口径纪律，逐条同步进指标元数据）：
1. S1 分母无下跌家数时取 ``max(down, 1)``（DOUBLE 存不了 inf；纯涨日
   退化为上涨家数量级）。
2. M5 主动买卖比 = Σ 主动买量(特大+大+中) / Σ 主动卖量(特大+大+中)——
   侦察草案写「THS_HF 原生两列」，湖 schema（25 列契约）只有分档列，
   跨档加总即总量：口径等价、实现必须自加。
3. D3 权重取等权 1/3，z 用日内 expanding（截至当前 bar 的均值/样本方差，
   首 bar 与零方差置 0）——草案只说「加权 z-score」未给权重与窗口；
   expanding 保证分钟面无日内未来泄漏。
4. M4 背离输出 0/1 序列（corr<0 且 |净流入|>k·σ 同时成立），窗口未满
   W bar 不产出（warmup skip，对账可解释）。

**PIT 硬约束**（侦察 §7.4）：``available_at`` = 计算完成时刻（整批同一值；
回补历史时 = 回补时刻而非数据 ts），消费面必须走
:func:`load_l2_indicator_series` 的 ``available_at <= as_of`` 闸门。

**行数对账（G5）**：每指标 ``expected（输入覆盖面恒等式） ==
written + skipped_structural + skipped_null``；不符抛
:class:`L2IndicatorReconciliationError`——任何一行消失都必须落在显式
skip 桶里，否则整批失败。计算函数统一返回 ``(输出帧, 被跳过键帧)``，
被跳过键帧在管道侧过滤到输出窗口后计数（warmup 日产出不计入 skip）。

市场级行（``__MARKET__``）永不进个股特征面：S 族与 D3 只落
``gold_l2_indicators``；D4 日聚合中 ``l2_ad_ratio_1d`` 写
``silver_external_indicators`` 的 ``__MARKET__`` 行——外部指标桥
（external_factor_loader）按 D1-A 裁决排除之（测试断言锁定）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import polars as pl

from cquant.core.enums import Exchange
from cquant.datahub.lake.writer import LakeWriter
from cquant.market_calendar.service import MarketCalendarService

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

MARKET_SENTINEL = "__MARKET__"

#: D4 日聚合写入 silver_external_indicators 的 source 标识
L2_DERIVED_SOURCE = "l2_derived"

#: 指标元数据 source 取值（vendor 口径纪律）
SOURCE_DERIVED = "derived"
SOURCE_IFIND_VENDOR = "ifind_vendor"
SOURCE_MIXED = "derived+ifind_vendor"

# ---------------------------------------------------------------------------
# 指标注册表（侦察 §3.2：一处定义，三处消费——计算/元数据/审计）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class L2IndicatorSpec:
    """单个分钟级指标的声明（key/族/口径来源/依赖/行数恒等式说明）。"""

    key: str
    family: str  # 'S' 情绪 | 'M' 天眼 | 'D' 衍生
    source: str  # SOURCE_DERIVED | SOURCE_IFIND_VENDOR | SOURCE_MIXED
    description: str
    requires: tuple[str, ...]  # 依赖 dataset：('prices',) / ('fundflow', 'prices')
    identity: str  # 行数恒等式（人读；执法在 run_l2_indicator_refresh）


_L2_SPECS = (
    L2IndicatorSpec(
        key="ad_ratio",
        family="S",
        source=SOURCE_DERIVED,
        description=(
            "涨跌家数比（侦察 S1）：上涨家数/下跌家数，分钟市场宽度；"
            "下跌=0 时分母取 1（偏离声明 1）"
        ),
        requires=("prices",),
        identity="distinct 分钟数(prices, 窗口) = written + 无前收日分钟",
    ),
    L2IndicatorSpec(
        key="limit_bust_rate",
        family="S",
        source=SOURCE_DERIVED,
        description=(
            "涨停开板率（侦察 S2）：当日触板后当前价 < 涨停价的股数 / 触板股数，逐分钟滚动"
        ),
        requires=("prices",),
        identity="distinct 分钟数(prices) = written + 触板数为 0 的分钟",
    ),
    L2IndicatorSpec(
        key="amt_hhi",
        family="S",
        source=SOURCE_DERIVED,
        description="成交额集中度（侦察 S3）：分钟截面个股成交额占比的 HHI",
        requires=("prices",),
        identity="distinct 分钟数(prices) = written + 总成交额<=0 的分钟",
    ),
    L2IndicatorSpec(
        key="vol_percentile",
        family="S",
        source=SOURCE_DERIVED,
        description=(
            "量能分位（侦察 S4）：全市场当日累计成交额在近 N 日同时刻分布中的平均秩分位（0~1）"
        ),
        requires=("prices",),
        identity="distinct 分钟数(prices) = written + 无前史日的分钟",
    ),
    L2IndicatorSpec(
        key="main_net_inflow_1m",
        family="M",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "主力净流入分时（侦察 M1，vendor 口径）：THS_HF "
            "large_amt_timeline 1:1 透传——特大+大单主动净买额日内累计"
        ),
        requires=("fundflow",),
        identity="fundflow 行数(窗口) = written",
    ),
    L2IndicatorSpec(
        key="main_net_ratio_1m",
        family="M",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "大单净额占比（侦察 M2，vendor 口径）：bar 级主力净流入（分时差分）/ 当 bar 成交额"
        ),
        requires=("fundflow", "prices"),
        identity="fundflow⋈prices 行数 = written + 零成交额行",
    ),
    L2IndicatorSpec(
        key="flow_zscore_1m",
        family="M",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "资金流向 z-score（侦察 M3，vendor 口径）：bar 净流入强度"
            "（净额/成交额）的池内截面 z-score；截面退化（单股/零方差）置 0"
        ),
        requires=("fundflow", "prices"),
        identity="fundflow⋈prices 行数 = written",
    ),
    L2IndicatorSpec(
        key="main_price_divergence_1m",
        family="M",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "主力-价格背离告警（侦察 M4，vendor 口径）：滚动 W bar "
            "corr(累计净流入, close) < 0 且 |累计净流入| > k·σ → 1 否则 0；"
            "窗口未满不产出（偏离声明 4）"
        ),
        requires=("fundflow", "prices"),
        identity="fundflow⋈prices 行数 = written + bar_idx<W 的 warmup 行",
    ),
    L2IndicatorSpec(
        key="active_buy_sell_ratio_1m",
        family="M",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "主动买卖比（侦察 M5，vendor 口径）：Σ主动买量(特大+大+中)"
            " / Σ主动卖量(特大+大+中)；分母 0 不产出（偏离声明 2）"
        ),
        requires=("fundflow",),
        identity="fundflow 行数(窗口) = written + 主动卖量=0 行",
    ),
    L2IndicatorSpec(
        key="main_buy_amt_share_1m",
        family="D",
        source=SOURCE_IFIND_VENDOR,
        description=(
            "主力买入额占比（侦察 D1，vendor 口径）：(主动买特大额+主动买大额) / 当 bar 成交额"
        ),
        requires=("fundflow", "prices"),
        identity="fundflow⋈prices 行数 = written + 零成交额行",
    ),
    L2IndicatorSpec(
        key="sentiment_flow_composite_1m",
        family="D",
        source=SOURCE_MIXED,
        description=(
            "情绪-资金复合温度计（侦察 D3）：ad_ratio / vol_percentile / "
            "全市场 bar 净流入合计三分量的日内 expanding z 等权平均"
            "（偏离声明 3）"
        ),
        requires=("prices", "fundflow"),
        identity="S1∩S4∩市场净流入 的分钟交集数 = written",
    ),
)

L2_INDICATOR_REGISTRY: dict[str, L2IndicatorSpec] = {s.key: s for s in _L2_SPECS}

#: D4 日聚合 → S2 桥的日频 key（写 silver_external_indicators，不落 gold 分钟表）
DAILY_BRIDGE_KEYS: dict[str, dict[str, str]] = {
    "l2_main_net_inflow_1d": {
        "asset": "per_stock",
        "description": "L2 日主力净流入（vendor 分时 large_amt_timeline 日终值）",
    },
    "l2_main_buy_share_1d": {
        "asset": "per_stock",
        "description": "L2 日主力买入额占比（侦察 D1 日聚合）",
    },
    "l2_ad_ratio_1d": {
        "asset": "market",
        "description": "L2 日涨跌家数比（日终值；市场级，不进因子面）",
    },
}


class L2IndicatorReconciliationError(RuntimeError):
    """行数对账失败（G5）：输出行数与输入覆盖面恒等式不符。"""


# ---------------------------------------------------------------------------
# DDL（与 sql/duckdb/gold.sql 同源——存量库初始化早于 DDL 时防御性补建，
# S2-T3 tags 迁移教训：新表必须在写路径上有 _ensure 通道）
# ---------------------------------------------------------------------------

_GOLD_L2_DDL = """
CREATE TABLE IF NOT EXISTS gold_l2_indicators (
    indicator_key VARCHAR NOT NULL,
    asset_id      VARCHAR NOT NULL,
    ts            TIMESTAMP NOT NULL,
    value         DOUBLE NOT NULL,
    available_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (indicator_key, asset_id, ts)
)
"""

_GOLD_L2_CATALOG_DDL = """
CREATE TABLE IF NOT EXISTS gold_l2_indicator_catalog (
    indicator_key VARCHAR PRIMARY KEY,
    family        VARCHAR NOT NULL,
    source        VARCHAR NOT NULL,
    description   VARCHAR,
    requires      VARCHAR,
    refresh_mode  VARCHAR NOT NULL DEFAULT 'minute_refresh',
    unit          VARCHAR,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def ensure_l2_tables(catalog: Catalog) -> None:
    """幂等建 L2 指标两张表（新库由 initialize() 的 gold.sql 建，这里覆盖存量库）。"""
    catalog.execute(_GOLD_L2_DDL)
    catalog.execute(_GOLD_L2_CATALOG_DDL)


def register_l2_indicator_catalog(catalog: Catalog) -> int:
    """注册表元数据落 ``gold_l2_indicator_catalog``（幂等 upsert）。

    vendor 口径纪律的落点：M 族/D1 的 ``source='ifind_vendor'`` 使审计链
    可追溯「同花顺口径」（侦察 §7.3 缓解 ②）。
    """
    ensure_l2_tables(catalog)
    now = datetime.now(tz=UTC)
    frame = pl.DataFrame(
        {
            "indicator_key": [s.key for s in _L2_SPECS],
            "family": [s.family for s in _L2_SPECS],
            "source": [s.source for s in _L2_SPECS],
            "description": [s.description for s in _L2_SPECS],
            "requires": [",".join(s.requires) for s in _L2_SPECS],
            "refresh_mode": ["minute_refresh"] * len(_L2_SPECS),
            "unit": [None] * len(_L2_SPECS),
            "updated_at": [now] * len(_L2_SPECS),
        }
    )
    catalog.upsert(
        "gold_l2_indicator_catalog",
        list(frame.columns),
        frame,
        conflict_columns=["indicator_key"],
    )
    return frame.height


# ---------------------------------------------------------------------------
# 计算助手
# ---------------------------------------------------------------------------


def _market_out(key: str, df: pl.DataFrame) -> pl.DataFrame:
    """市场级输出帧：asset_id 置 ``__MARKET__`` 哨兵（不进个股特征面，D1-A）。"""
    return df.select(
        pl.lit(key).alias("indicator_key"),
        pl.lit(MARKET_SENTINEL).alias("asset_id"),
        pl.col("ts").cast(pl.Datetime("us")),
        pl.col("value").cast(pl.Float64),
    )


def _asset_out(key: str, df: pl.DataFrame) -> pl.DataFrame:
    """个股级输出帧。"""
    return df.select(
        pl.lit(key).alias("indicator_key"),
        pl.col("asset_id"),
        pl.col("ts").cast(pl.Datetime("us")),
        pl.col("value").cast(pl.Float64),
    )


def _win_filter(df: pl.DataFrame, lo: datetime, hi: datetime) -> pl.DataFrame:
    return df.filter((pl.col("ts") >= lo) & (pl.col("ts") <= hi))


def _prep_prices(px: pl.DataFrame) -> pl.DataFrame:
    """prices 视图读入后的规范化：数值列 float、trade_date/tod、排序。"""
    num = ["high", "low", "close", "volume", "amount", "limit_up", "limit_down"]
    px = px.with_columns([pl.col(c).cast(pl.Float64) for c in num if c in px.columns])
    px = px.with_columns(
        pl.col("ts").cast(pl.Datetime("us")).dt.date().alias("trade_date"),
        pl.col("ts").cast(pl.Datetime("us")).dt.time().alias("tod"),
    )
    return px.sort(["asset_id", "ts"])


def _prep_fundflow(ff: pl.DataFrame) -> pl.DataFrame:
    """fundflow 规范化：25 指标列 float、trade_date、排序、bar 净流入差分。"""
    cols = [c for c in ff.columns if c not in ("asset_id", "ts", "year", "month")]
    ff = ff.with_columns(
        *[pl.col(c).cast(pl.Float64) for c in cols],
        pl.col("ts").cast(pl.Datetime("us")).dt.date().alias("trade_date"),
    )
    ff = ff.sort(["asset_id", "ts"])
    # bar 级主力净流入 = vendor 分时累计的差分（首 bar = 累计值本身）
    return ff.with_columns(
        pl.col("large_amt_timeline")
        .diff()
        .over(["asset_id", "trade_date"])
        .fill_null(pl.col("large_amt_timeline"))
        .alias("_bar_net")
    )


def _expanding_z(df: pl.DataFrame, col: str, within: str) -> pl.DataFrame:
    """组内 expanding z-score（截至当前行；n<2 或零方差置 0——偏离声明 3）。

    样本方差（ddof=1）经 cum_sum 算术式：var = (E[x²]−E[x]²)·n/(n−1)，
    浮点负方差钳 0。要求帧已按组内时间序排好。
    """
    n = pl.col(col).cum_count().over(within)
    s1 = pl.col(col).cum_sum().over(within)
    s2 = (pl.col(col) * pl.col(col)).cum_sum().over(within)
    mean = s1 / n
    var = ((s2 / n - mean * mean) * n / (n - 1)).clip(lower_bound=0.0)
    z = (pl.col(col) - mean) / var.sqrt()
    return df.with_columns(pl.when((n >= 2) & (var > 0)).then(z).otherwise(0.0).alias(f"_z_{col}"))


# ---------------------------------------------------------------------------
# 情绪族 S1-S4（市场级，纯 prices 派生；输入=含 warmup 的全读入帧）
# ---------------------------------------------------------------------------


def _compute_ad_ratio(px: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """S1 涨跌家数比：昨收=湖内前一交易日收盘（warmup 日提供）。"""
    daily_close = (
        px.group_by(["asset_id", "trade_date"])
        .agg(pl.col("close").last().alias("_day_close"))
        .sort(["asset_id", "trade_date"])
        .with_columns(pl.col("_day_close").shift(1).over("asset_id").alias("_prev_close"))
    )
    px = px.join(
        daily_close.select(["asset_id", "trade_date", "_prev_close"]),
        on=["asset_id", "trade_date"],
        how="left",
    )
    per_min = (
        px.with_columns(
            (pl.col("close") > pl.col("_prev_close")).fill_null(False).alias("_up"),
            (pl.col("close") < pl.col("_prev_close")).fill_null(False).alias("_down"),
        )
        .group_by("ts")
        .agg(
            pl.col("_up").sum().alias("_adv"),
            pl.col("_down").sum().alias("_dec"),
            pl.col("_prev_close").is_not_null().any().alias("_has_prev"),
        )
        .sort("ts")
    )
    skipped = per_min.filter(~pl.col("_has_prev")).select("ts")  # 无任何前收的分钟
    out = (
        per_min.filter(pl.col("_has_prev"))
        .with_columns((pl.col("_adv") / pl.col("_dec").clip(lower_bound=1)).alias("value"))
        .select(["ts", "value"])
    )
    return _market_out("ad_ratio", out), skipped


def _compute_limit_bust_rate(px: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """S2 涨停开板率：触板(日内至今 high≥涨停价)且当前 close<涨停价 / 触板数。"""
    px = px.with_columns(
        (pl.col("high") >= pl.col("limit_up"))
        .cast(pl.Int32)
        .cum_max()
        .over(["asset_id", "trade_date"])
        .alias("_touched")
    )
    per_min = (
        px.with_columns(
            ((pl.col("_touched") == 1) & (pl.col("close") < pl.col("limit_up"))).alias("_busted")
        )
        .group_by("ts")
        .agg(
            pl.col("_touched").sum().alias("_touch"),
            pl.col("_busted").sum().alias("_bust"),
        )
        .sort("ts")
    )
    skipped = per_min.filter(pl.col("_touch") == 0).select("ts")  # 无触板分钟：比率无定义
    out = (
        per_min.filter(pl.col("_touch") > 0)
        .with_columns((pl.col("_bust") / pl.col("_touch")).alias("value"))
        .select(["ts", "value"])
    )
    return _market_out("limit_bust_rate", out), skipped


def _compute_amt_hhi(px: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """S3 成交额集中度：HHI = Σ_i (amt_i/Σamt)²。"""
    per_min = (
        px.group_by("ts")
        .agg(
            pl.col("amount").sum().alias("_total"),
            (pl.col("amount") * pl.col("amount")).sum().alias("_sq"),
        )
        .sort("ts")
    )
    skipped = per_min.filter(pl.col("_total") <= 0).select("ts")
    out = (
        per_min.filter(pl.col("_total") > 0)
        .with_columns((pl.col("_sq") / (pl.col("_total") * pl.col("_total"))).alias("value"))
        .select(["ts", "value"])
    )
    return _market_out("amt_hhi", out), skipped


def _compute_vol_percentile(px: pl.DataFrame, window: int) -> tuple[pl.DataFrame, pl.DataFrame]:
    """S4 量能分位：当日累计成交额在近 N 日同时刻分布的平均秩分位（V1 向量化）。

    实现：市场分钟总额 → 日内累计 → 透视成 (交易日 × 时刻) 宽矩阵 →
    每时刻列做 K=window 次 ``shift`` 逐位比较，平均秩
    ``(#less + 0.5·#eq) / n``。取代 v1 的 (日, 时刻) 长表自 join——其中间
    产物 O(分钟数 × 历史日数) 随天数**二次**膨胀（250 日 × 240 bar 已是
    ~7.5M 行、2 年 ~30M 行，且全部物化后才过滤窗口），生产量级不可行；
    宽矩阵路径全程元素级运算，O(天数 × 时刻数 × window)，无 join 放大。

    位级等价锚（测试锁定：黄金值 [0.0, 0.0, 0.75, 0.5] + 随机对照
    ``.equals()``，见 test_l2_indicators 的 join 参照实现）：

    - 比较用与旧实现相同的 Polars ``<`` / ``==`` 内核（含 NaN==NaN →
      true 的 Polars 语义、null 参与比较 → null → 计 0）；整数计数后
      一次浮点除法——无跨块浮点规约，位级确定（R3-P2D 教训的免疫面）。
    - 宽矩阵 null 单元格 ⟺ 该 (日, 时刻) 不在长表（``_amt`` 经 group_by
      sum 恒非 null → ``_cum`` 恒非 null），既不进 n 也不产出行/_skip，
      与旧 join-on-tod 的键存在性语义一致。
    - 宽矩阵行序（unique trade_date 升序）= 旧 day_rank 的 row_index，
      ``shift(k)`` 即日秩距离 k，恰为旧 ``_idx - _idx_h ∈ [1, window]``。
    - 无任何前史的 (日, 时刻)（n=0）不产出（skip 计数）。
    """
    mkt = (
        px.group_by("ts")
        .agg(pl.col("amount").sum().alias("_amt"))
        .sort("ts")
        .with_columns(
            pl.col("_amt").cum_sum().over(pl.col("ts").dt.date()).alias("_cum"),
            pl.col("ts").dt.date().alias("trade_date"),
            pl.col("ts").dt.time().alias("tod"),
        )
    )
    long = mkt.select(["trade_date", "tod", "ts", "_cum"]).with_columns(
        # Time → Int64(ns)：注入且可逆的 pivot 列键（避免 Time→str 往返）
        pl.col("tod").to_physical().alias("_tod")
    )
    empty_out = pl.DataFrame(schema={"ts": pl.Datetime("us"), "value": pl.Float64})
    if long.height == 0:
        return _market_out("vol_percentile", empty_out), pl.DataFrame(
            schema={"ts": pl.Datetime("us")}
        )
    wide = long.pivot(on="_tod", index="trade_date", values="_cum").sort("trade_date")
    keys = long.select(["trade_date", "_tod", "ts"])
    # 空宽矩阵防御：pivot 在无 on 值时只剩 index 列（空 long 已在上方拦截，
    # 这里覆盖「有行但 _tod 全 null」的退化输入——保持与旧实现同形的空产出）
    tod_cols = [c for c in wide.columns if c != "trade_date"]
    if not tod_cols:
        return _market_out("vol_percentile", empty_out), pl.DataFrame(
            schema={"ts": pl.Datetime("us")}
        )

    def _value_expr(c: str) -> pl.Expr:
        col = pl.col(c)
        hist = [col.shift(k) for k in range(1, window + 1)]
        zero = pl.lit(0, pl.UInt32)
        less = zero
        eq = zero
        n = zero
        for h in hist:
            less = less + (h < col).fill_null(False).cast(pl.UInt32)
            eq = eq + (h == col).fill_null(False).cast(pl.UInt32)
            n = n + h.is_not_null().cast(pl.UInt32)
        num = less.cast(pl.Float64) + 0.5 * eq.cast(pl.Float64)
        # 今日缺格（null）或无前史（n=0）→ null：前者连 long 行都没有，
        # 后者进 skipped 桶（与旧 anti-join 语义一致）
        return pl.when(col.is_not_null() & (n > 0)).then(num / n.cast(pl.Float64)).otherwise(None)

    value_wide = wide.select([pl.col("trade_date")] + [_value_expr(c).alias(c) for c in tod_cols])
    vl = value_wide.unpivot(
        index="trade_date", variable_name="_tod", value_name="value"
    ).with_columns(pl.col("_tod").cast(pl.Int64))
    out = (
        vl.filter(pl.col("value").is_not_null())
        .join(keys, on=["trade_date", "_tod"], how="inner")
        .select(["ts", "value"])
        .sort("ts")
    )
    skipped = (
        vl.filter(pl.col("value").is_null())
        .join(keys, on=["trade_date", "_tod"], how="inner")
        .select("ts")
        .sort("ts")
    )
    return _market_out("vol_percentile", out), skipped


# ---------------------------------------------------------------------------
# 天眼族 M1-M5 + D1（输入=已过滤到输出窗口的帧）
# ---------------------------------------------------------------------------


def _compute_m1_main_net_inflow(ff: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """M1 主力净流入分时：vendor large_amt_timeline 1:1 透传。"""
    out = ff.select(["asset_id", "ts", pl.col("large_amt_timeline").alias("value")])
    return _asset_out("main_net_inflow_1m", out), pl.DataFrame(schema={"ts": pl.Datetime("us")})


def _compute_m2_main_net_ratio(j: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """M2 大单净额占比：bar 净流入 / 当 bar 成交额（零额行 skip）。"""
    bad = j.filter(pl.col("amount").is_null() | (pl.col("amount") <= 0))
    out = j.filter(pl.col("amount") > 0).select(
        ["asset_id", "ts", (pl.col("_bar_net") / pl.col("amount")).alias("value")]
    )
    return _asset_out("main_net_ratio_1m", out), bad.select(["asset_id", "ts"])


def _compute_m3_flow_zscore(j: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """M3 资金流向 z-score：bar 净流入强度的截面 z（截面退化置 0）。"""
    j = j.with_columns(
        pl.when(pl.col("amount") > 0)
        .then(pl.col("_bar_net") / pl.col("amount"))
        .otherwise(None)
        .alias("_intensity")
    )
    mean = pl.col("_intensity").mean().over("ts")
    std = pl.col("_intensity").std().over("ts")  # 样本（ddof=1）
    n = pl.col("_intensity").count().over("ts")
    out = j.with_columns(
        pl.when((n >= 2) & (std > 0))
        .then((pl.col("_intensity") - mean) / std)
        .otherwise(0.0)
        .alias("value")
    ).select(["asset_id", "ts", "value"])
    return _asset_out("flow_zscore_1m", out), pl.DataFrame(
        schema={"asset_id": pl.Utf8, "ts": pl.Datetime("us")}
    )


def _compute_m4_divergence(
    j: pl.DataFrame, window: int, k: float
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """M4 主力-价格背离：滚动 W bar corr(累计净流入, close)<0 且 |净|>k·σ → 1。

    corr 用窗口统计量恒等式展开（全部 rolling_mean 于行 t 取值 = 窗口内
    Pearson 严格相等）；σ 为累计净流入的窗口（总体）标准差。
    """
    j = j.sort(["asset_id", "ts"]).with_columns(
        pl.col("ts").cum_count().over(["asset_id", "trade_date"]).alias("bar_idx")
    )
    tl, cl, w = pl.col("large_amt_timeline"), pl.col("close"), window
    grp = ["asset_id", "trade_date"]
    m_x = tl.rolling_mean(w, min_samples=w).over(grp)
    m_y = cl.rolling_mean(w, min_samples=w).over(grp)
    ex2 = (tl * tl).rolling_mean(w, min_samples=w).over(grp)
    ey2 = (cl * cl).rolling_mean(w, min_samples=w).over(grp)
    exy = (tl * cl).rolling_mean(w, min_samples=w).over(grp)
    var_x = (ex2 - m_x * m_x).clip(lower_bound=0.0)
    var_y = (ey2 - m_y * m_y).clip(lower_bound=0.0)
    corr = (exy - m_x * m_y) / (var_x * var_y).sqrt()
    sigma = var_x.sqrt()
    # 滚窗/over 表达式必须在完整帧上求值——先算 flag 再过滤 warmup（过滤后
    # 组内只剩 <W 行，over 会让窗口永远填不满 → corr 全 null 的教训）
    j = j.with_columns(
        pl.when((corr < 0) & (tl.abs() > k * sigma)).then(1.0).otherwise(0.0).alias("value")
    )
    skipped = j.filter(pl.col("bar_idx") < w).select(["asset_id", "ts"])
    out = j.filter(pl.col("bar_idx") >= w).select(["asset_id", "ts", "value"])
    return _asset_out("main_price_divergence_1m", out), skipped


def _compute_m5_buy_sell_ratio(ff: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """M5 主动买卖比：Σ主动买量 / Σ主动卖量（跨 特大+大+中 档，偏离声明 2）。"""
    buy = (
        pl.col("active_buy_large_volume")
        + pl.col("active_buy_main_volume")
        + pl.col("active_buy_middle_volume")
    )
    sell = (
        pl.col("active_sell_large_volume")
        + pl.col("active_sell_main_volume")
        + pl.col("active_sell_middle_volume")
    )
    ff = ff.with_columns(buy.alias("_buy"), sell.alias("_sell"))
    skipped = ff.filter(pl.col("_sell") <= 0).select(["asset_id", "ts"])
    out = ff.filter(pl.col("_sell") > 0).select(
        ["asset_id", "ts", (pl.col("_buy") / pl.col("_sell")).alias("value")]
    )
    return _asset_out("active_buy_sell_ratio_1m", out), skipped


def _compute_d1_buy_share(j: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """D1 主力买入额占比：(主动买特大额+主动买大额) / 当 bar 成交额。"""
    bad = j.filter(pl.col("amount").is_null() | (pl.col("amount") <= 0))
    buy_amt = pl.col("active_buy_large_amount") + pl.col("active_buy_main_amount")
    out = j.filter(pl.col("amount") > 0).select(
        ["asset_id", "ts", (buy_amt / pl.col("amount")).alias("value")]
    )
    return _asset_out("main_buy_amt_share_1m", out), bad.select(["asset_id", "ts"])


def _compute_market_bar_net(ff: pl.DataFrame) -> pl.DataFrame:
    """市场级 bar 净流入合计（D3 第三分量）：Σ个股 bar 净流入 / 分钟。"""
    return (
        ff.group_by("ts")
        .agg(pl.col("_bar_net").sum().alias("value"))
        .sort("ts")
        .with_columns(pl.col("ts").dt.date().alias("trade_date"))
    )


def _compute_d3_composite(
    s1: pl.DataFrame, s4: pl.DataFrame, mkt_net: pl.DataFrame
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """D3 情绪-资金复合温度计：三分量日内 expanding z 等权平均（声明 3）。"""
    a = _expanding_z(
        s1.with_columns(pl.col("ts").dt.date().alias("trade_date")).sort("ts"),
        "value",
        "trade_date",
    ).rename({"_z_value": "_z_a"})
    b = _expanding_z(
        s4.with_columns(pl.col("ts").dt.date().alias("trade_date")).sort("ts"),
        "value",
        "trade_date",
    ).rename({"_z_value": "_z_b"})
    c = _expanding_z(mkt_net.sort("ts"), "value", "trade_date").rename({"_z_value": "_z_c"})
    merged = (
        a.select(["ts", "_z_a"])
        .join(b.select(["ts", "_z_b"]), on="ts", how="inner")
        .join(c.select(["ts", "_z_c"]), on="ts", how="inner")
        .sort("ts")
    )
    out = merged.select(
        "ts",
        ((pl.col("_z_a") + pl.col("_z_b") + pl.col("_z_c")) / 3.0).alias("value"),
    )
    return (
        _market_out("sentiment_flow_composite_1m", out),
        pl.DataFrame(schema={"ts": pl.Datetime("us")}),
    )


# ---------------------------------------------------------------------------
# D4 日聚合 → S2 外部指标桥
# ---------------------------------------------------------------------------


def _daily_bridge_frames(
    ff_win: pl.DataFrame, j_win: pl.DataFrame, s1_win: pl.DataFrame
) -> dict[str, pl.DataFrame]:
    """三个日频 key 的 (asset_id, trade_date, value) 帧（窗口内）。"""
    inflow = (
        ff_win.sort(["asset_id", "ts"])
        .group_by(["asset_id", "trade_date"])
        .agg(pl.col("large_amt_timeline").last().alias("value"))
        .select(["asset_id", "trade_date", "value"])
    )
    buy_amt = pl.col("active_buy_large_amount") + pl.col("active_buy_main_amount")
    day_agg = (
        j_win.with_columns(buy_amt.alias("_buy_amt"))
        .group_by(["asset_id", "trade_date"])
        .agg(
            pl.col("_buy_amt").sum().alias("_buy_sum"),
            pl.col("amount").filter(pl.col("amount") > 0).sum().alias("_amt_sum"),
        )
    )
    share = day_agg.filter(pl.col("_amt_sum") > 0).select(
        "asset_id", "trade_date", (pl.col("_buy_sum") / pl.col("_amt_sum")).alias("value")
    )
    ad = (
        s1_win.with_columns(pl.col("ts").dt.date().alias("trade_date"))
        .sort("ts")
        .group_by("trade_date")
        .agg(pl.col("value").last().alias("value"))
        .with_columns(pl.lit(MARKET_SENTINEL).alias("asset_id"))
        .select(["asset_id", "trade_date", "value"])
    )
    return {
        "l2_main_net_inflow_1d": inflow,
        "l2_main_buy_share_1d": share,
        "l2_ad_ratio_1d": ad,
    }


def _write_daily_bridge(
    catalog: Catalog, frames: dict[str, pl.DataFrame], calendar: MarketCalendarService | None
) -> dict[str, dict[str, int]]:
    """D4 帧落 ``silver_external_indicators(source='l2_derived')`` + catalog 注册。

    available_date 规则 B（次交易日可查，保守默认——刷新在收盘后 ~19:00
    完成）。UPSERT 走 R3-P0 Arrow 快路径；桥侧零新代码（S2-T1 identity
    factor 自动装配 → /factors/available → sort_factor/IC 全链）。
    """
    from cquant.datahub.pipelines.indicator_catalog import (
        CatalogEntryInput,
        mark_refresh_result,
        upsert_catalog_entry,
    )

    def _avail(d: date) -> date:
        if calendar is None:
            return d + timedelta(days=1)
        try:
            return calendar.next_trading_day(d, Exchange.SSE, 1)
        except Exception:
            return d + timedelta(days=1)

    report: dict[str, dict[str, int]] = {}
    for key, frame in frames.items():
        upsert_catalog_entry(
            catalog,
            CatalogEntryInput(
                indicator_key=key,
                source_type=L2_DERIVED_SOURCE,
                source_name="l2_indicators",
                available_date_rule="B",
                frequency="daily",
                description=DAILY_BRIDGE_KEYS[key]["description"],
            ),
        )
        if frame.is_empty():
            mark_refresh_result(catalog, key, status="ok")
            report[key] = {"expected": 0, "written": 0}
            continue
        avail_map = {d: _avail(d) for d in frame["trade_date"].unique().to_list()}
        rows = frame.with_columns(
            pl.lit(L2_DERIVED_SOURCE).alias("source"),
            pl.lit(key).alias("indicator_key"),
            pl.col("trade_date").replace_strict(avail_map).alias("available_date"),
            pl.lit(datetime.now(tz=UTC)).alias("updated_at"),
        ).select(
            [
                "source",
                "indicator_key",
                "asset_id",
                "trade_date",
                "value",
                "available_date",
                "updated_at",
            ]
        )
        catalog.upsert(
            "silver_external_indicators",
            list(rows.columns),
            rows,
            conflict_columns=["source", "indicator_key", "asset_id", "trade_date"],
        )
        mark_refresh_result(catalog, key, status="ok")
        report[key] = {"expected": frame.height, "written": rows.height}
    return report


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def run_l2_indicator_refresh(
    catalog: Catalog,
    start: date,
    end: date,
    *,
    freq: str = "1m",
    lake_root: str = "data/lake",
    lookback_days: int = 7,
    s4_window: int = 5,
    m4_window: int = 30,
    m4_k: float = 1.0,
    write_daily_bridge: bool = True,
    available_at: datetime | None = None,
) -> dict[str, Any]:
    """L2 指标刷新：读湖 → 算 S/M/D 族 → gold_l2_indicators + D4 桥。

    Parameters
    ----------
    start / end:
        输出窗口（含端点）。``lookback_days`` 天的数据作 warmup 读入但不
        产出行（S1 昨收 / S4 前史 / M4 滚窗的左侧历史）。
    available_at:
        PIT 时刻（默认 now(UTC)）。回补历史时显式传回补时刻——消费面按
        ``available_at <= as_of`` 截断（侦察 §7.4 纪律）。

    Returns
    -------
    报告 dict：``status``（completed / partial / skipped_lake_empty）、
    ``families``、``indicators``（每指标 expected/written/skipped 对账）、
    ``daily_bridge``、``available_at`` 等。

    Raises
    ------
    L2IndicatorReconciliationError
        任一指标 ``expected != written + skipped_structural + skipped_null``
        （G5：对账失败显式报错，绝不静默吞行）。
    ValueError
        窗口/参数非法；fundflow 湖出现非规范 asset_id（缺交易所前缀——
        会静默错过因子面资产对齐，必须在写入前拦截）。
    """
    if start > end:
        raise ValueError(f"刷新窗口非法：start={start} > end={end}")
    if freq != "1m":
        raise ValueError(f"v1 仅支持 freq='1m'（收到 {freq!r}）——5m+ 档是后续卡")
    if lookback_days < 0:
        raise ValueError(f"lookback_days 非法：{lookback_days}")

    ensure_l2_tables(catalog)
    register_l2_indicator_catalog(catalog)
    writer = LakeWriter(catalog, lake_root=lake_root)
    writer.ensure_manifest_table()

    read_start = start - timedelta(days=lookback_days)
    win_lo = datetime(start.year, start.month, start.day)
    win_hi = datetime(end.year, end.month, end.day, 23, 59, 59)
    read_floor = datetime(read_start.year, read_start.month, read_start.day)

    px_parts = writer.manifest_rows(freq, dataset="prices")
    ff_parts = writer.manifest_rows(freq, dataset="fundflow")

    def _covers(rows: list[dict[str, Any]]) -> bool:
        return any(r.get("max_ts") is not None and r["max_ts"] >= read_floor for r in rows)

    has_px, has_ff = _covers(px_parts), _covers(ff_parts)
    if not has_px and not has_ff:
        report: dict[str, Any] = {
            "status": "skipped_lake_empty",
            "window": {"start": str(start), "end": str(end)},
            "families": {
                "S": "skipped_no_prices",
                "M": "skipped_no_fundflow",
                "D": "skipped_no_input",
            },
            "indicators": {},
            "daily_bridge": {},
            "warnings": [f"湖内无 prices/fundflow 分区覆盖读入窗口（{lake_root}）"],
            "rows_written": 0,
        }
        logger.warning("L2 指标刷新 skipped：湖内无 prices/fundflow 分区")
        return report

    calendar: MarketCalendarService | None
    try:
        calendar = MarketCalendarService()
    except Exception as exc:
        calendar = None
        logger.warning("MarketCalendar 不可用，available_date 退化为 T+1 自然日：%s", exc)

    warnings: list[str] = []
    outputs: dict[str, pl.DataFrame] = {}
    recon: dict[str, dict[str, Any]] = {}
    families: dict[str, str] = {}

    def _register(key: str, out: pl.DataFrame, skipped: pl.DataFrame, expected: int) -> None:
        """统一登记：skip 帧过滤到输出窗口后计数（warmup 日 skip 不计入）。"""
        outputs[key] = out
        recon[key] = {
            "expected": expected,
            "skipped_structural": _win_filter(skipped, win_lo, win_hi).height,
            "identity": L2_INDICATOR_REGISTRY[key].identity,
        }

    # ---- prices → S 族（全帧算，输出/skip 双双过滤到窗口）------------------
    px: pl.DataFrame = pl.DataFrame()
    if has_px:
        writer.ensure_lake_views(freqs=(freq,), dataset="prices")
        px = _prep_prices(
            catalog.query(
                f"SELECT asset_id, ts, high, low, close, volume, amount, "
                f"limit_up, limit_down FROM silver_prices_{freq[:-1]}min "
                f"WHERE ts >= ? AND ts <= ?",
                [read_start, win_hi],
            )
        )
        px_win = _win_filter(px, win_lo, win_hi)
        if px_win.is_empty():
            families["S"] = "skipped_no_window_data"
            warnings.append("prices 湖在输出窗口内无数据")
        else:
            families["S"] = "computed"
            n_minutes = px_win["ts"].n_unique()
            for key, fn in (
                ("ad_ratio", _compute_ad_ratio),
                ("limit_bust_rate", _compute_limit_bust_rate),
                ("amt_hhi", _compute_amt_hhi),
                ("vol_percentile", lambda p: _compute_vol_percentile(p, s4_window)),
            ):
                out, skipped = fn(px)
                _register(key, _win_filter(out, win_lo, win_hi), skipped, n_minutes)
    else:
        families["S"] = "skipped_no_prices"
        warnings.append("prices 湖无分区：S 族与 D3 跳过（显式留痕，非静默）")

    # ---- fundflow (+prices join) → M 族 / D1 --------------------------------
    ff: pl.DataFrame = pl.DataFrame()
    ff_win: pl.DataFrame = pl.DataFrame()
    if has_ff:
        writer.ensure_lake_views(freqs=(freq,), dataset="fundflow")
        ff = _prep_fundflow(
            catalog.query(
                f"SELECT * FROM silver_fundflow_{freq[:-1]}min WHERE ts >= ? AND ts <= ?",
                [read_start, win_hi],
            )
        )
        bad_ids = [a for a in ff["asset_id"].unique().to_list() if ":" not in str(a)]
        if bad_ids:
            raise ValueError(
                f"fundflow 湖存在非规范 asset_id（缺交易所前缀）：{bad_ids[:5]}——"
                "写入因子面会静默错过资产对齐，拒绝继续（G5）"
            )
        ff_win = _win_filter(ff, win_lo, win_hi)
        if ff_win.is_empty():
            families["M"] = "skipped_no_window_data"
            warnings.append("fundflow 湖在输出窗口内无数据")
        else:
            out, skipped = _compute_m1_main_net_inflow(ff_win)
            _register("main_net_inflow_1m", out, skipped, ff_win.height)
            out, skipped = _compute_m5_buy_sell_ratio(ff_win)
            _register("active_buy_sell_ratio_1m", out, skipped, ff_win.height)

            j_win = ff_win.join(
                _win_filter(px.select(["asset_id", "ts", "close", "amount"]), win_lo, win_hi),
                on=["asset_id", "ts"],
                how="inner",
            ).sort(["asset_id", "ts"])
            orphan = ff_win.height - j_win.height
            if orphan:
                warnings.append(
                    f"fundflow 有 {orphan} 行在 prices 无对应 (asset_id, ts)——"
                    "joined 族（M2/M3/M4/D1）覆盖面按内连接计，孤儿行已显式计数"
                )
            families["M"] = "computed"
            if j_win.is_empty():
                for key in (
                    "main_net_ratio_1m",
                    "flow_zscore_1m",
                    "main_price_divergence_1m",
                    "main_buy_amt_share_1m",
                ):
                    warnings.append(f"{key} 跳过：fundflow 与 prices 键无交集")
            else:
                for key, fn in (
                    ("main_net_ratio_1m", _compute_m2_main_net_ratio),
                    ("flow_zscore_1m", _compute_m3_flow_zscore),
                    (
                        "main_price_divergence_1m",
                        lambda j: _compute_m4_divergence(j, m4_window, m4_k),
                    ),
                    ("main_buy_amt_share_1m", _compute_d1_buy_share),
                ):
                    out, skipped = fn(j_win)
                    _register(key, out, skipped, j_win.height)
    else:
        families["M"] = "skipped_no_fundflow"
        warnings.append("fundflow 湖无分区：M 族与 D1 跳过（显式留痕，非静默）")

    # ---- D3（需 S1+S4+市场净流入三分量齐备）--------------------------------
    if "ad_ratio" in outputs and "vol_percentile" in outputs and not ff_win.is_empty():
        mkt_net = _compute_market_bar_net(ff_win)
        expected_d3 = len(
            set(outputs["ad_ratio"]["ts"].to_list())
            & set(outputs["vol_percentile"]["ts"].to_list())
            & set(mkt_net["ts"].to_list())
        )
        out, skipped = _compute_d3_composite(
            outputs["ad_ratio"], outputs["vol_percentile"], mkt_net
        )
        _register("sentiment_flow_composite_1m", out, skipped, expected_d3)
        families["D"] = "computed"
    else:
        families.setdefault(
            "D", "computed" if "main_buy_amt_share_1m" in outputs else "skipped_missing_inputs"
        )

    # ---- null 值清点（value NOT NULL；null 必须显式计数，G5）----------------
    null_dropped: dict[str, int] = {}
    for key in list(outputs):
        n_null = outputs[key].filter(pl.col("value").is_null()).height
        if n_null:
            null_dropped[key] = n_null
            outputs[key] = outputs[key].filter(pl.col("value").is_not_null())

    # ---- 对账执法（G5）------------------------------------------------------
    for key, out in outputs.items():
        r = recon.get(key)
        if r is None:
            raise L2IndicatorReconciliationError(
                f"{key} 无对账基线（expected 未登记）——管道装配缺陷"
            )
        r["written"] = out.height
        r["skipped_null"] = null_dropped.get(key, 0)
        if r["expected"] != r["written"] + r["skipped_structural"] + r["skipped_null"]:
            raise L2IndicatorReconciliationError(
                f"指标 {key} 行数对账失败：expected={r['expected']} != "
                f"written={r['written']} + structural={r['skipped_structural']} "
                f"+ null={r['skipped_null']}（identity: {r['identity']}）——"
                "有行未落在任何显式 skip 桶（G5）"
            )

    # ---- 写 gold_l2_indicators（R3-P0 Arrow 快路径 UPSERT）------------------
    avail = available_at or datetime.now(tz=UTC)
    rows_written = 0
    if outputs:
        merged = pl.concat(
            [
                out.with_columns(
                    pl.lit(avail).cast(pl.Datetime("us", "UTC")).alias("available_at")
                ).select(["indicator_key", "asset_id", "ts", "value", "available_at"])
                for out in outputs.values()
            ]
        )
        catalog.upsert(
            "gold_l2_indicators",
            ["indicator_key", "asset_id", "ts", "value", "available_at"],
            merged,
            conflict_columns=["indicator_key", "asset_id", "ts"],
        )
        rows_written = merged.height

    # ---- D4 日聚合 → S2 桥 ---------------------------------------------------
    daily_report: dict[str, dict[str, int]] = {}
    if write_daily_bridge and not ff_win.is_empty():
        j_all = ff_win.join(
            px.select(["asset_id", "ts", "amount"]), on=["asset_id", "ts"], how="inner"
        )
        empty_s1 = pl.DataFrame(schema={"ts": pl.Datetime("us"), "value": pl.Float64})
        frames = _daily_bridge_frames(ff_win, j_all, outputs.get("ad_ratio", empty_s1))
        daily_report = _write_daily_bridge(catalog, frames, calendar)

    status = "completed" if not warnings else "partial"
    report = {
        "status": status,
        "window": {
            "start": str(start),
            "end": str(end),
            "read_start": str(read_start),
            "lookback_days": lookback_days,
        },
        "families": families,
        "indicators": recon,
        "daily_bridge": daily_report,
        "null_dropped": null_dropped,
        "warnings": warnings,
        "available_at": avail.isoformat(),
        "params": {"s4_window": s4_window, "m4_window": m4_window, "m4_k": m4_k},
        "rows_written": rows_written,
    }
    logger.info(
        "L2 指标刷新 %s：%s~%s，%d 指标，%d 行，警告 %d 条",
        status,
        start,
        end,
        len(outputs),
        rows_written,
        len(warnings),
    )
    return report


# ---------------------------------------------------------------------------
# PIT 读取（消费面唯一入口——防未来函数闸门）
# ---------------------------------------------------------------------------


def load_l2_indicator_series(
    catalog: Catalog,
    indicator_key: str,
    as_of: datetime,
    asset_id: str = MARKET_SENTINEL,
) -> pl.DataFrame:
    """PIT-safe 读取：只返回 ``available_at <= as_of`` 的行。

    回测/特征面消费 L2 分钟指标必须走本函数（同 external_loader 的硬约束
    模式）——``ts`` 是数据时刻、``available_at`` 是可见时刻，二者不可混用。
    """
    ensure_l2_tables(catalog)
    return catalog.query(
        """
        SELECT ts, value FROM gold_l2_indicators
        WHERE indicator_key = ? AND asset_id = ? AND available_at <= ?
        ORDER BY ts
        """,
        [indicator_key, asset_id, as_of],
    )
