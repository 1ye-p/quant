"""cquant.ml_lab.datasets — Feature loading and time-aware dataset splitting."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

import polars as pl

from cquant.datahub.catalog import Catalog
from cquant.datahub.universe import INDEX_EXCLUSION_SQL
from cquant.factorlab.pipeline import FeatureSetVersion
from cquant.ml_lab.base import infer_feature_names

logger = logging.getLogger(__name__)


@dataclass
class MLDataset:
    """ML-ready feature matrix with metadata for reproducible training."""

    data: pl.DataFrame
    feature_names: list[str]
    target_name: str = "ret_5d"
    date_column: str = "trade_date"
    asset_id_column: str = "asset_id"
    feature_set_version: str = ""

    @classmethod
    def from_feature_set(
        cls,
        feature_set: FeatureSetVersion,
        target_name: str = "ret_5d",
        feature_names: Sequence[str] | None = None,
        labels: pl.DataFrame | None = None,
        date_column: str = "trade_date",
        asset_id_column: str = "asset_id",
        drop_null_target: bool = True,
    ) -> MLDataset:
        """Build an MLDataset from an in-memory FeatureSetVersion."""
        frame = feature_set.data
        _require_columns(frame, [asset_id_column, date_column])

        if labels is not None:
            _require_columns(labels, [asset_id_column, date_column, target_name])
            if target_name in frame.columns:
                frame = frame.drop(target_name)
            frame = frame.join(
                labels.select([asset_id_column, date_column, target_name]),
                on=[asset_id_column, date_column],
                how="left",
            )

        if target_name not in frame.columns:
            raise ValueError(
                f"Target column '{target_name}' not found in feature_set.data "
                "and no labels DataFrame provided"
            )

        resolved = infer_feature_names(frame, target_name, configured=feature_names)
        selected = frame.select([asset_id_column, date_column, *resolved, target_name])
        if drop_null_target:
            selected = selected.filter(pl.col(target_name).is_not_null())

        return cls(
            data=selected.sort([date_column, asset_id_column]),
            feature_names=resolved,
            target_name=target_name,
            date_column=date_column,
            asset_id_column=asset_id_column,
            feature_set_version=feature_set.version_id,
        )

    @classmethod
    def from_catalog(
        cls,
        catalog: Catalog,
        feature_set_version: str,
        feature_names: Sequence[str],
        target_name: str = "ret_5d",
        date_column: str = "trade_date",
        asset_id_column: str = "asset_id",
        drop_null_target: bool = True,
        labels: pl.DataFrame | None = None,
        asset_ids: Sequence[str] | None = None,
        enforce_tradable: bool = True,
    ) -> MLDataset:
        """Load a persisted feature matrix from gold_factor_values in DuckDB.

        ML-2 universe 对齐硬约束（Lead 裁决②，任务卡现实约束 #1）：

        - ``enforce_tradable=True``（默认，且生产入口不提供关闭途径）：
          装载 SQL 内联 ``datahub.universe.INDEX_EXCLUSION_SQL``——与回测
          ``resolve_universe`` 默认分支的板块指数剔除（880xxx/881xxx）
          **同一常量、同一谓词**，零语义漂移。训练特征面因此不再包含
          「有因子值但不可交易」的板块指数（ML-1 实测 top20 预测 157 资产
          仅 2 只可交易的根因）。
        - ``asset_ids``：显式股票池交集（上游已用 ``resolve_universe`` /
          ``resolve_explicit_assets`` 解析的同源结果）——传入时额外做
          ``asset_id IN (...)`` 交集，缺失资产计数告警（不静默放大）。
        - ``labels``：目标列由调用方集中式标签构造器提供（见
          ``ml_lab.labels``），与 ``from_feature_set`` 的 join 语义一致；
          提供 labels 时 ``target_name`` 不要求存在于因子表。

        G5：过滤后特征面为空必须显式报错（带被剔除资产计数），禁止静默
        返回空数据集训练。

        ML-2H #1（标签列特征面排除硬化）：``labels`` 装配时
        ``feature_names`` 含 ``target_name`` 即 raise——目标列由 labels
        join 进 frame，再出现在特征请求里等于把标签当特征训练（直接
        标签泄漏）。特征列应先经 ``labels.strip_label_columns`` 排除
        已注册标签列（无标签物化进因子表时为 no-op）。
        """
        if not feature_names:
            raise ValueError("feature_names must not be empty when loading from catalog")

        if labels is not None and target_name in feature_names:
            raise ValueError(
                f"from_catalog: feature_names 含目标列 '{target_name}'——labels 装配时"
                "目标列由 labels join 提供，不得同时出现在特征面（ML-2H #1，"
                "标签泄漏；特征列请先经 labels.strip_label_columns 排除标签列）"
            )

        # labels 提供目标列时，因子表只取特征列；否则目标必须来自因子表。
        requested = list(dict.fromkeys(
            [*feature_names] if labels is not None else [*feature_names, target_name]
        ))
        placeholders = ", ".join("?" * len(requested))
        exclusions = f"AND {INDEX_EXCLUSION_SQL} " if enforce_tradable else ""
        scope = ""
        params: list[object] = [feature_set_version, *requested]
        if asset_ids is not None:
            ids = list(dict.fromkeys(asset_ids))
            if not ids:
                raise ValueError("asset_ids provided but empty — refusing unfiltered load")
            scope = f"AND {asset_id_column} IN ({', '.join('?' * len(ids))}) "
            params.extend(ids)
        sql = f"""
            SELECT trade_date, asset_id, factor_name, value
            FROM gold_factor_values
            WHERE feature_set_version = ?
              AND factor_name IN ({placeholders})
              {exclusions}{scope}
            ORDER BY trade_date, asset_id, factor_name
        """
        raw = catalog.query(sql, params)
        if raw.is_empty():
            n_unfiltered = catalog.query(
                "SELECT COUNT(DISTINCT asset_id) AS n FROM gold_factor_values "
                "WHERE feature_set_version = ?",
                [feature_set_version],
            )["n"][0]
            raise ValueError(
                f"gold_factor_values 装载结果为空（feature_set_version="
                f"'{feature_set_version}'，全表资产 {n_unfiltered} 个）——"
                "universe 过滤/资产交集过紧或因子覆盖缺失（G5：显式失败，"
                "禁止空特征面静默进入训练）"
            )

        frame = (
            raw.pivot(
                values="value",
                index=[asset_id_column, date_column],
                on="factor_name",
                aggregate_function="first",
            )
            .sort([date_column, asset_id_column])
        )

        if enforce_tradable:
            contaminated = (
                frame.filter(pl.col(asset_id_column).str.contains(":88"))
                .n_unique(asset_id_column)
                if asset_id_column in frame.columns
                else 0
            )
            if contaminated:  # 理论不可达（SQL 已滤）——防御性断言
                raise ValueError(
                    f"universe 过滤后仍含 {contaminated} 个板块指数类资产——"
                    "INDEX_EXCLUSION_SQL 谓词与数据形态不符，拒绝装载"
                )

        if labels is not None:
            _require_columns(labels, [asset_id_column, date_column, target_name])
            if target_name in frame.columns:
                frame = frame.drop(target_name)
            frame = frame.join(
                labels.select([asset_id_column, date_column, target_name]),
                on=[asset_id_column, date_column],
                how="left",
            )
            missing = frame.filter(pl.col(target_name).is_null()).height
            total = frame.height
            logger.info(
                "from_catalog: labels join 完成，%d/%d 行无标签（标签窗未成熟/价格缺失）",
                missing, total,
            )
        elif target_name not in frame.columns:
            raise ValueError(
                f"Target factor '{target_name}' not present in "
                f"feature_set_version='{feature_set_version}'"
            )

        if drop_null_target:
            frame = frame.filter(pl.col(target_name).is_not_null())
            if frame.is_empty():
                raise ValueError(
                    f"drop_null_target 后特征面为空——标签 '{target_name}' 与因子表"
                    "在 (asset_id, trade_date) 键上无交集（G5）"
                )

        if asset_ids is not None:
            got = set(frame[asset_id_column].unique().to_list())
            wanted = set(asset_ids)
            dropped = wanted - got
            if dropped:
                logger.warning(
                    "from_catalog: 显式资产池 %d 个资产在(过滤后)因子面中无数据",
                    len(dropped),
                )

        return cls(
            data=frame,
            feature_names=list(feature_names),
            target_name=target_name,
            date_column=date_column,
            asset_id_column=asset_id_column,
            feature_set_version=feature_set_version,
        )

    def train_valid_test_split(
        self,
        train_ratio: float = 0.7,
        valid_ratio: float = 0.15,
    ) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
        """Create time-ordered train / valid / test splits by unique trade_date."""
        if not (0 < train_ratio < 1) or not (0 < valid_ratio < 1):
            raise ValueError("train_ratio and valid_ratio must be in (0, 1)")
        if train_ratio + valid_ratio >= 1:
            raise ValueError("train_ratio + valid_ratio must be < 1")

        dates = sorted(self.data.get_column(self.date_column).unique().to_list())
        if len(dates) < 3:
            raise ValueError("At least 3 unique dates are required for train/valid/test splitting")

        train_cut = max(1, int(len(dates) * train_ratio))
        valid_cut = max(train_cut + 1, int(len(dates) * (train_ratio + valid_ratio)))
        valid_cut = min(valid_cut, len(dates) - 1)

        return (
            self._filter_dates(dates[:train_cut]),
            self._filter_dates(dates[train_cut:valid_cut]),
            self._filter_dates(dates[valid_cut:]),
        )

    def _filter_dates(self, dates: Sequence[object]) -> pl.DataFrame:
        return self.data.filter(pl.col(self.date_column).is_in(dates)).sort(
            [self.date_column, self.asset_id_column]
        )


def _require_columns(frame: pl.DataFrame, columns: Sequence[str]) -> None:
    missing = [c for c in columns if c not in frame.columns]
    if missing:
        raise ValueError(f"Required columns not found in DataFrame: {missing}")
