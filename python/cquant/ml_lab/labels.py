"""cquant.ml_lab.labels — ML label construction from price data.

Provides utilities to build supervised-learning target labels:
- Forward return labels (simple look-ahead returns)
- Cross-sectional excess-return rank labels (ML-1/ML-2 baseline default)
- Cross-sectional excess-return labels (ML-2 label-comparison experiment)
- Triple barrier labels (barrier-based classification; loop reference +
  vectorized fast path with parity guarantee)

ML-2H 新增**标签注册表**（安全审查 #1/#6 的落点）：

- 标签列名 → 成熟期（交易日）的集中登记，供特征面排除
  （:func:`strip_label_columns`）与 horizon fail-closed 接线
  （:func:`require_label_horizon`；API 边界消费 seam =
  ``KNOWN_LABEL_HORIZONS`` 活字典，P1 卡 `59d9b7c` getattr 探测）；
- :func:`label_maturity_dates`——per-asset 实际标签成熟日映射，
  供 ``selection.verify_split_isolation`` 的成熟度校验（#6）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

import polars as pl

logger = logging.getLogger(__name__)

# ── ML-1 基线标签（集中定义，唯一权威处，用户可整体推翻）──────────────────
# 语义：未来 ``DEFAULT_LABEL_HORIZON_DAYS`` 个交易日的收益率减去当日截面均值
# （超额收益），再取截面升序百分位排名并中心化到 [-0.5, +0.5]
# （最优 = +0.5 侧；均值 = 1/(2n)，n 为当日截面数——近似零均值）。
# 所有 ML-1 接线（训练管道 / 测试 / 冒烟脚本）一律引用本处常量与构造器，
# 换标签只改这里。
DEFAULT_LABEL_HORIZON_DAYS = 5
DEFAULT_LABEL_NAME = "xsec_excess_rank_5d"

# ML-2 标签对比实验用的第二标签（原始截面超额收益，未取排名）。与
# rank 标签共享同一构造器语义（未来 periods 个交易日收益 − 当日截面均值），
# 区别仅在不做 rank 变换——回归目标为连续超额收益本身。
DEFAULT_EXCESS_RETURN_LABEL_NAME = "xsec_excess_ret_5d"

# ── 标签注册表（ML-2H #1/#6）────────────────────────────────────────────
#
# 集中登记「ml_lab 标签构造器产出、可能混入特征面」的标签列名 → 标签成熟期
# （交易日）。消费方：
#
# - 特征装载（ml2_baseline / 生产入口）：``factor_names`` 过
#   :func:`strip_label_columns` 排除集——标签列是前向-looking，入特征面即
#   标签泄漏（安全审查 #1）；
# - selection / pipeline 入口：``ensure_no_label_leakage`` 断言
#   ``target_col not in feature_names`` 且特征面无任何已注册标签列；
# - P1 horizon fail-closed 接线（跨域卡）：``require_label_horizon`` 对
#   未知标签名显式拒绝——禁止未知 horizon 静默放行切分。
#
# 命名碰撞豁免：``ret_{n}d``（``forward_return_labels`` 输出）与动量因子
# 命名（gold_factor_values 的 ret_1d/ret_5d/ret_20d/...）同形——注册表
# **不**按该模式吸收，避免把真实因子当标签剔除（ML-2 20 因子面含 ret_5d）。
# 该构造器的标签列由调用方显式传 ``target_name`` 排除
# （``infer_feature_names`` 已排除目标列本身）。

_TRIPLE_BARRIER_LABEL = "tb_label"
_TRIPLE_BARRIER_HORIZON_DAYS = 10  # triple_barrier_labels 默认 max_periods

_XSEC_PARAMETRIC_PREFIXES = ("xsec_excess_rank_", "xsec_excess_ret_")

_LABEL_REGISTRY: dict[str, int] = {
    DEFAULT_LABEL_NAME: DEFAULT_LABEL_HORIZON_DAYS,
    DEFAULT_EXCESS_RETURN_LABEL_NAME: DEFAULT_LABEL_HORIZON_DAYS,
    _TRIPLE_BARRIER_LABEL: _TRIPLE_BARRIER_HORIZON_DAYS,
}


def _parse_xsec_horizon(name: str, prefix: str) -> int | None:
    """``{prefix}{n}d`` 参数族标签名 → n（非正/畸形返回 None）。"""
    if not name.startswith(prefix):
        return None
    suffix = name[len(prefix):]
    if not suffix.endswith("d"):
        return None
    digits = suffix[:-1]
    if not digits.isdigit():
        return None
    n = int(digits)
    return n if n >= 1 else None


def register_label(column_name: str, horizon_trading_days: int) -> None:
    """显式注册一个标签列（自定义标签构造器的接入点）。

    注册后该列名参与特征面排除（:func:`strip_label_columns`）与
    horizon 解析（:func:`label_horizon_of`）。研究侧换自定义标签时，
    请在此注册（或调用处注册）而非绕过排除集。
    """
    if horizon_trading_days < 1:
        raise ValueError("horizon_trading_days must be >= 1")
    _LABEL_REGISTRY[column_name] = horizon_trading_days


def label_horizon_of(column_name: str) -> int | None:
    """标签列名 → 成熟期（交易日）；未知返回 None。

    精确注册命中优先；``xsec_excess_rank_{n}d`` / ``xsec_excess_ret_{n}d``
    参数族解析 ``n``（与集中构造器的 ``periods`` 参数同名同义）。
    """
    if column_name in _LABEL_REGISTRY:
        return _LABEL_REGISTRY[column_name]
    for prefix in _XSEC_PARAMETRIC_PREFIXES:
        horizon = _parse_xsec_horizon(column_name, prefix)
        if horizon is not None:
            return horizon
    return None


def is_label_column(column_name: str) -> bool:
    """该列名是否为已注册（含参数族）标签列。"""
    return label_horizon_of(column_name) is not None


# 精确名快照（展示/断言用；参数族检测请用 is_label_column——
# register_label 之后的动态注册不反映在本快照里）。
LABEL_COLS: frozenset[str] = frozenset(_LABEL_REGISTRY)

# P1（horizon fail-closed 接线，main `59d9b7c`）的消费 seam：
# ``getattr(cquant.ml_lab.labels, "KNOWN_LABEL_HORIZONS")`` —— dict[str, int]，
# 精确注册名 → 成熟期。**活字典**（与 _LABEL_REGISTRY 同对象，
# register_label 动态生效）。参数族（xsec_excess_rank_{n}d 等）不在本 dict
# 枚举面内——P1 侧回退 ``*_{N}d`` 命名约定解析；``tb_label``（无 d 后缀）
# 只能经本 dict 解析，这正是注册表作为权威源的存在价值。
KNOWN_LABEL_HORIZONS: dict[str, int] = _LABEL_REGISTRY


def strip_label_columns(names: Iterable[str]) -> list[str]:
    """从特征列名序列中剔除标签列（保序；剔除项告警留痕）。

    ML-2H #1：``factor_names`` 从 DB 拉取后过本排除集——标签未入
    gold_factor_values 时为 no-op（Lead triage：ML-2 读数不受影响），
    未来标签物化进因子表时此过滤即生效。
    """
    kept = [n for n in names if not is_label_column(n)]
    dropped = sorted({n for n in names if is_label_column(n)})
    if dropped:
        logger.warning(
            "特征面剔除已注册标签列 %s（前向-looking 标签不得入特征，ML-2H #1）",
            dropped,
        )
    return kept


def require_label_horizon(column_name: str) -> int:
    """fail-closed horizon 解析：未知标签名显式拒绝（P1 接线消费）。

    切分 gap 与标签成熟期的关系必须显式（TEAM_DESIGN 防泄漏红线）——
    未知 horizon 的标签无法论证 gap ≥ horizon，一律拒绝。
    """
    horizon = label_horizon_of(column_name)
    if horizon is None:
        raise ValueError(
            f"未知标签列 '{column_name}'：未注册成熟期——请经 labels.register_label "
            "注册或改用集中构造器（fail-closed：禁止未知 horizon 静默进入切分）"
        )
    return horizon


def ensure_no_label_leakage(
    feature_names: list[str] | None,
    target_col: str,
    *,
    context: str,
) -> None:
    """selection/pipeline 入口断言：标签列不得入特征面（ML-2H #1）。

    - ``target_col in feature_names`` → 拒绝（目标列自身入特征=直接泄漏）；
    - 特征面含任何**已注册**标签列（含其他实验的标签）→ 拒绝；
    - ``feature_names=None``（省缺推断）不适用——推断本身排除目标列，
      但多标签 frame 必须显式传 feature_names（见 run_model_selection）。
    """
    if feature_names is None:
        return
    if target_col in feature_names:
        raise ValueError(
            f"{context}: 标签列 '{target_col}' 在 feature_names 内——"
            "目标列不得入特征面（ML-2H #1，标签泄漏）"
        )
    leaked = sorted(c for c in feature_names if is_label_column(c))
    if leaked:
        raise ValueError(
            f"{context}: feature_names 含已注册标签列 {leaked}——标签列"
            "（前向-looking）不得入特征面，先经 labels.strip_label_columns "
            "排除（ML-2H #1）"
        )


def label_maturity_dates(
    frame: pl.DataFrame,
    horizon_rows: int,
    asset_column: str = "asset_id",
    date_column: str = "trade_date",
    output_col: str = "label_matures_at",
) -> pl.DataFrame:
    """(asset_id, trade_date) → per-asset 实际标签成熟日（ML-2H #6）。

    与集中标签构造器的 ``shift(-periods).over(asset_id)`` 同轴同语义：
    标签所用的未来价格就是该资产**自身行轴**上第 ``horizon_rows`` 行后的
    那行——停牌/缺数据资产的成熟日因此可能远超全局日历 horizon。这正是
    per-asset 成熟度校验要抓的泄漏面：训练标签的成熟日越入验证窗
    （全局交易日轴的 gap 检查对此不敏感）。

    参数
    ----
    frame:
        **标签源轴**（构造标签所用的价格帧），而非训练特征 frame——
        特征面可能比价格面缺行，行轴 shift 会错位。
    horizon_rows:
        标签前向窗行数。triple-barrier 标签实际成熟 ≤ max_periods 行
        （触障即止），用 ``max_periods`` 是成熟日的保守上界。

    返回 ``[asset_id, trade_date, label_matures_at]``；每资产末
    ``horizon_rows`` 行无未来行 → null（标签未成熟，训练前 drop_nulls
    剔除，校验时跳过）。
    """
    if horizon_rows < 1:
        raise ValueError("horizon_rows must be >= 1")
    return (
        frame.sort(asset_column, date_column)
        .select(
            asset_column,
            date_column,
            pl.col(date_column)
            .shift(-horizon_rows)
            .over(asset_column)
            .alias(output_col),
        )
    )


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


def cross_sectional_excess_return_labels(
    prices: pl.DataFrame,
    periods: int = DEFAULT_LABEL_HORIZON_DAYS,
    price_col: str = "close",
    output_col: str | None = None,
) -> pl.DataFrame:
    """Compute cross-sectional excess-return labels (ML-2 comparison label).

    Same DGP as :func:`cross_sectional_excess_rank_labels` minus the rank
    transform: ``label = fwd - mean(fwd over trade_date)``.  Continuous
    regression target, heavy-tailed (raw returns) — kept unclipped so the
    label-comparison experiment measures the *definition's* effect, not a
    clipping artifact.

    Returns a DataFrame with columns ``[asset_id, trade_date, <output_col>]``;
    rows with insufficient future data (last ``periods`` rows per asset) are
    null.
    """
    if output_col is None:
        output_col = f"xsec_excess_ret_{periods}d"

    return (
        prices.sort("asset_id", "trade_date")
        .with_columns(
            (pl.col(price_col).shift(-periods).over("asset_id") / pl.col(price_col) - 1.0)
            .alias(output_col)
        )
        .with_columns(
            (pl.col(output_col) - pl.col(output_col).mean().over("trade_date"))
            .alias(output_col)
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

    for group_key, group in sorted_prices.group_by("asset_id", maintain_order=True):
        # polars group_by 迭代产出 tuple 键（单键也是 (v,)）——历史版本直接
        # 产出标量，且旧实现 [asset_id]*n 会把 tuple 传播成 list[str] 列
        # （ML-2 parity 测试发现）。此处显式解包，保证输出 asset_id: str。
        asset_id = group_key[0] if isinstance(group_key, tuple) else group_key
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


def triple_barrier_labels_fast(
    prices: pl.DataFrame,
    upper_pct: float = 0.05,
    lower_pct: float = -0.05,
    max_periods: int = 10,
    price_col: str = "close",
    output_col: str = "tb_label",
) -> pl.DataFrame:
    """Vectorized triple-barrier labels — parity with :func:`triple_barrier_labels`.

    Same semantics as the loop reference implementation (unit-tested for
    parity): earliest barrier touch wins, upper barrier wins ties within the
    same bar, and rows whose **full** forward window (``max_periods`` future
    rows) is unavailable get null labels — even if a barrier was touched
    inside the partial window.  ``max_periods`` sequential passes over the
    frame (polars-native, per-asset shifts) instead of a Python row loop —
    ML-2 needs tb labels on ~2.7M rows where the loop version is infeasible.
    """
    frame = prices.sort("asset_id", "trade_date").with_columns(
        (pl.col(price_col) * (1.0 + upper_pct)).alias("__up"),
        (pl.col(price_col) * (1.0 + lower_pct)).alias("__dn"),
        pl.lit(None).cast(pl.Float64).alias("__decided_label"),
        pl.lit(False).alias("__decided"),
    )

    for k in range(1, max_periods + 1):
        future = pl.col(price_col).shift(-k).over("asset_id")
        hit_up = (future >= pl.col("__up")) & ~pl.col("__decided")
        hit_dn = (
            (future <= pl.col("__dn"))
            & ~pl.col("__decided")
            & ~((future >= pl.col("__up")) & ~pl.col("__decided"))
        )
        frame = frame.with_columns(
            pl.when(hit_up)
            .then(pl.lit(1.0))
            .when(hit_dn)
            .then(pl.lit(-1.0))
            .otherwise(pl.col("__decided_label"))
            .alias("__decided_label"),
            (pl.col("__decided") | hit_up.fill_null(False) | hit_dn.fill_null(False))
            .alias("__decided"),
        )

    # 完整窗口不可用（每资产末 max_periods 行）→ null（复刻循环版语义：
    # end = i + 1 + max_periods > n ⇒ None，即使部分窗口内已触障）。
    has_full_window = pl.col(price_col).shift(-max_periods).over("asset_id").is_not_null()
    frame = frame.with_columns(
        pl.when(has_full_window)
        .then(pl.col("__decided_label"))
        .otherwise(pl.lit(None, dtype=pl.Float64))
        .alias(output_col)
    )
    return frame.select("asset_id", "trade_date", output_col)
