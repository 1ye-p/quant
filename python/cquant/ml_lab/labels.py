"""cquant.ml_lab.labels — ML label construction from price data.

Provides utilities to build supervised-learning target labels:
- Forward return labels (simple look-ahead returns)
- Triple barrier labels (barrier-based classification)
- Cross-sectional excess-return rank labels (ML-1 baseline default)
"""

from __future__ import annotations

import polars as pl

# ── ML-1 基线标签（集中定义，唯一权威处，用户可整体推翻）──────────────────
# 语义：未来 ``DEFAULT_LABEL_HORIZON_DAYS`` 个交易日的收益率减去当日截面均值
# （超额收益），再取截面升序百分位排名并中心化到 [-0.5, +0.5]
# （最优 = +0.5 侧；均值 = 1/(2n)，n 为当日截面数——近似零均值）。
# 所有 ML-1 接线（训练管道 / 测试 / 冒烟脚本）一律引用本处常量与构造器，
# 换标签只改这里。
DEFAULT_LABEL_HORIZON_DAYS = 5
DEFAULT_LABEL_NAME = "xsec_excess_rank_5d"


def cross_sectional_excess_rank_labels(
    prices: pl.DataFrame,
    periods: int = DEFAULT_LABEL_HORIZON_DAYS,
    price_col: str = "close",
    output_col: str | None = None,
) -> pl.DataFrame:
    """Compute cross-sectional excess-return rank labels (ML-1 baseline).

    For each ``(asset_id, trade_date)`` row:

    1. ``fwd``   = close[t + periods] / close[t] - 1  (per asset)
    2. ``excess``= fwd - mean(fwd over the same trade_date cross-section)
    3. ``label`` = rank_pct_asc(excess over the trade_date) - 0.5

    The result lives in ``[-0.5, +0.5]`` with +0.5 assigned to the best
    forward excess return of the day (per-date mean = ``1/(2n)``,
    ``n`` = cross-section size — approximately zero-mean for the
    regressor).  Subtracting the per-date cross-sectional mean does not
    change the within-date ranking (a per-date constant shift); it is
    kept explicit because the label is documented as *excess* return
    ranking.

    Rows with insufficient future data (last ``periods`` rows per asset)
    have null labels.

    Parameters
    ----------
    prices
        DataFrame with at least ``asset_id``, ``trade_date`` and ``price_col``.
    periods
        Forward horizon in trading periods (default 5 — the ML-1 default).
    price_col
        Column name containing prices (default ``"close"``).
    output_col
        Name of the output label column.  Defaults to
        ``"xsec_excess_rank_{periods}d"``.

    Returns
    -------
    pl.DataFrame
        Columns: ``[asset_id, trade_date, <output_col>]``.
    """
    if output_col is None:
        output_col = f"xsec_excess_rank_{periods}d"

    return (
        prices.sort("asset_id", "trade_date")
        .with_columns(
            (pl.col(price_col).shift(-periods).over("asset_id") / pl.col(price_col) - 1.0)
            .alias("__fwd")
        )
        .with_columns(
            (pl.col("__fwd") - pl.col("__fwd").mean().over("trade_date"))
            .alias("__excess")
        )
        .with_columns(
            (
                pl.col("__excess")
                .rank(method="average")  # 升序：最优超额收益 = 最高排名
                .over("trade_date")
                / pl.col("__excess").count().over("trade_date")
                - 0.5
            ).alias(output_col)
        )
        .select("asset_id", "trade_date", output_col)
    )


def forward_return_labels(
    prices: pl.DataFrame,
    periods: int = 5,
    price_col: str = "close",
    output_col: str | None = None,
) -> pl.DataFrame:
    """Compute forward-period return labels.

    For each row: label = close[t + periods] / close[t] - 1.
    Last ``periods`` rows per asset will have null labels.

    Parameters
    ----------
    prices
        DataFrame with at least ``asset_id``, ``trade_date``, and ``price_col``.
    periods
        Number of forward periods for the return horizon.
    price_col
        Column name containing prices (default ``"close"``).
    output_col
        Name of the output label column.  Defaults to ``"ret_{periods}d"``.

    Returns
    -------
    pl.DataFrame
        Columns: ``[asset_id, trade_date, <output_col>]``.
    """
    if output_col is None:
        output_col = f"ret_{periods}d"

    return (
        prices.sort("asset_id", "trade_date")
        .with_columns(
            pl.col(price_col)
            .shift(-periods)
            .over("asset_id")
            .alias("__future_close"),
        )
        .with_columns(
            ((pl.col("__future_close") / pl.col(price_col)) - 1.0)
            .clip(lower_bound=-0.5, upper_bound=0.5)
            .alias(output_col)
        )
        .select("asset_id", "trade_date", output_col)
    )


def triple_barrier_labels(
    prices: pl.DataFrame,
    upper_pct: float = 0.05,
    lower_pct: float = -0.05,
    max_periods: int = 10,
    price_col: str = "close",
) -> pl.DataFrame:
    """Compute Triple Barrier labels.

    For each row, look forward up to ``max_periods`` future prices:

    - If the price hits the upper barrier first: label = ``1.0``
    - If the price hits the lower barrier first: label = ``-1.0``
    - If neither barrier is hit within ``max_periods``: label = ``0.0``

    Parameters
    ----------
    prices
        DataFrame with at least ``asset_id``, ``trade_date``, and ``price_col``.
        Must be sorted or will be sorted internally by (``asset_id``, ``trade_date``).
    upper_pct
        Upper barrier as a fraction of entry price (e.g. 0.05 = +5 %).
    lower_pct
        Lower barrier as a fraction of entry price (e.g. -0.05 = -5 %).
    max_periods
        Maximum number of forward periods to look.
    price_col
        Column name containing prices (default ``"close"``).

    Returns
    -------
    pl.DataFrame
        Columns: ``[asset_id, trade_date, tb_label]``.
        Rows with insufficient future data have ``tb_label`` as null.
    """
    sorted_prices = prices.sort("asset_id", "trade_date")

    # Collect per-asset results
    results: list[pl.DataFrame] = []

    for asset_id, group in sorted_prices.group_by("asset_id", maintain_order=True):
        close_prices = group[price_col].to_list()
        dates = group["trade_date"].to_list()
        n = len(close_prices)
        labels: list[float | None] = []

        for i in range(n):
            entry = close_prices[i]
            upper = entry * (1.0 + upper_pct)
            lower = entry * (1.0 + lower_pct)
            end = i + 1 + max_periods

            # Not enough future data to fill the observation window
            if end > n:
                labels.append(None)
                continue

            label: float = 0.0
            for j in range(i + 1, end):
                price = close_prices[j]
                if price >= upper:
                    label = 1.0
                    break
                if price <= lower:
                    label = -1.0
                    break

            labels.append(label)

        asset_df = pl.DataFrame({
            "asset_id": [asset_id] * n,
            "trade_date": dates,
            "tb_label": labels,
        })
        results.append(asset_df)

    return pl.concat(results) if results else pl.DataFrame(
        schema={"asset_id": pl.Utf8, "trade_date": pl.Int64, "tb_label": pl.Float64}
    )
