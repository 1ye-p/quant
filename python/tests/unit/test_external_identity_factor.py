"""S2-T1 个股级外部指标 → identity factor 桥的端到端测试。

验收对应任务卡 docs/plans/2026-12-07-s2-t1-identity-factor-bridge.md：
1. 导入个股级外部指标 → materialize → gold_factor_values 含该 factor_name
2. sort_factor='compass_active_cap' → 策略产生非零信号
3. PIT 截断：available_date > end_date 的行被排除
4. fingerprint 缓存：外部数据更新后 materialize 重算（非读旧缓存）
5. DSL 表达式：compass_active_cap 裸名可直接引用
6. __MARKET__ 市场级行不进特征面（D1-A：市场级走 regime）
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from cquant.backtest_vector.run import StaticTopNStrategy
from cquant.backtest_vector.strategy import StrategyContext
from cquant.datahub.catalog import Catalog
from cquant.factorlab.external_factor_loader import load_external_indicator_factors
from cquant.factorlab.factor import FactorContext, FactorRegistry
from cquant.factorlab.factors._external import ExternalIndicatorFactor
from cquant.factorlab.materialize import FactorMaterializationSpec, FactorMaterializer

# Resolve repo root relative to this test file (worktree-safe, S0 教训：
# 不断言仓库目录名)：
# python/tests/unit/test_external_identity_factor.py -> parents[3] = repo root
_REPO_ROOT = Path(__file__).resolve().parents[3]

_ASSETS = ["SSE:600036", "SSE:000001", "SZSE:000002"]
# 10 个交易日（2025-01-02 起，跳过周末）
_TRADE_DATES = [
    date(2025, 1, d) for d in (2, 3, 6, 7, 8, 9, 10, 13, 14, 15)
]
_START, _END = _TRADE_DATES[0], _TRADE_DATES[-1]


def _seed_prices(cat: Catalog) -> None:
    """3 股 × 10 交易日 OHLCV（复用 test_fundamentals_pipeline 手法）。"""
    values = ",\n".join(
        f"('{a}', '{d.isoformat()}')" for a in _ASSETS for d in _TRADE_DATES
    )
    cat._get_conn().execute(f"""
        INSERT INTO silver_prices_1d
            (asset_id, trade_date, open, high, low, close, volume, amount,
             adj_factor, adj_close, is_suspended, source)
        SELECT asset_id, trade_date::DATE, 10.0, 11.0, 9.0, 10.5, 1000000, 10500000,
               1.0, 10.5, FALSE, 'test'
        FROM (VALUES {values}) t(asset_id, trade_date)
    """)


def _seed_external(cat: Catalog) -> None:
    """compass_active_cap：3 股 × 10 日。

    - 常规行：available_date = trade_date（rule A 同日可见）
    - PIT 未来行：(SSE:600036, 2025-01-10) 一行 available_date=2025-02-01
      —— trade_date 在物化区间内但 available_date > _END，必须被排除
    - 市场级行：__MARKET__ 哨兵 —— 不进因子面（D1-A）
    """
    rows: list[tuple[str, str, str, float, str]] = []
    for i, asset in enumerate(_ASSETS):
        for j, d in enumerate(_TRADE_DATES):
            if asset == "SSE:600036" and d == date(2025, 1, 10):
                continue  # 该格留给 PIT 未来行
            rows.append((
                "compass", "compass_active_cap", asset, d.isoformat(),
                float(1_000_000_000 * (i + 1) + j * 1_000_000),
                d.isoformat(),
            ))
    # PIT 陷阱行：trade_date 在区间内、available_date 在 end 之后
    rows.append((
        "compass", "compass_active_cap", "SSE:600036",
        date(2025, 1, 10).isoformat(), 9_999_999_999.0,
        date(2025, 2, 1).isoformat(),
    ))
    # 市场级行：不得进因子面
    rows.append((
        "compass", "compass_active_cap", "__MARKET__",
        date(2025, 1, 6).isoformat(), 123.0,
        date(2025, 1, 6).isoformat(),
    ))
    cat._get_conn().executemany(
        """
        INSERT INTO silver_external_indicators
            (source, indicator_key, asset_id, trade_date, value, available_date)
        VALUES (?, ?, ?, ?::DATE, ?, ?::DATE)
        """,
        rows,
    )


@pytest.fixture()
def catalog(tmp_path) -> Catalog:
    db_file = tmp_path / "test_ext_factor.duckdb"
    cat = Catalog(db_path=db_file, repo_root=_REPO_ROOT)
    cat.initialize()
    _seed_prices(cat)
    _seed_external(cat)
    yield cat
    from cquant.api_server.routes import factors as factors_routes
    factors_routes._invalidate_factors_cache()
    factors_routes._custom_factor_table_ensured = False


def _materialize(cat: Catalog, factor_names: list[str] | None = None) -> str:
    reg = FactorRegistry()
    mat = FactorMaterializer(cat, reg)
    spec = FactorMaterializationSpec(
        dataset_version="v1",
        factor_names=factor_names or ["compass_active_cap"],
        start_date=_START,
        end_date=_END,
    )
    return mat.run(spec)


def _gold(cat: Catalog, fsv: str) -> pl.DataFrame:
    return cat.query(
        "SELECT * FROM gold_factor_values WHERE feature_set_version = ?", [fsv]
    )


# ── 1. ExternalIndicatorFactor 单元层 ──────────────────────────────────────


class TestExternalIndicatorFactorUnit:
    def test_compute_joins_on_asset_and_date(self) -> None:
        factor = ExternalIndicatorFactor("compass_active_cap")
        frame = pl.DataFrame({
            "asset_id": ["A", "A", "B"],
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 2)],
        })
        ext = pl.DataFrame({
            "asset_id": ["A", "B"],
            "trade_date": [date(2025, 1, 2), date(2025, 1, 2)],
            "factor_name": ["compass_active_cap", "compass_active_cap"],
            "value": [1.5, 2.5],
        })
        ctx = FactorContext(as_of_date=_END, extra={"external": ext})
        series = factor.compute(frame, ctx)
        assert series.name == "compass_active_cap"
        assert series.to_list() == [1.5, None, 2.5]

    def test_compute_string_dates_aligned(self) -> None:
        """extra trade_date 为字符串时对齐到 frame 的 Date dtype。"""
        factor = ExternalIndicatorFactor("k1")
        frame = pl.DataFrame({
            "asset_id": ["A"],
            "trade_date": [date(2025, 1, 2)],
        })
        ext = pl.DataFrame({
            "asset_id": ["A"],
            "trade_date": ["2025-01-02"],
            "factor_name": ["k1"],
            "value": [7.0],
        })
        ctx = FactorContext(as_of_date=_END, extra={"external": ext})
        assert factor.compute(frame, ctx).to_list() == [7.0]

    def test_compute_null_when_extra_missing(self) -> None:
        factor = ExternalIndicatorFactor("k1")
        frame = pl.DataFrame({
            "asset_id": ["A", "B"],
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
        })
        # 无 external 键 / 空 frame / 其它 factor_name —— 全部退化为 null 列
        for extra in ({}, {"external": pl.DataFrame()}):
            ctx = FactorContext(as_of_date=_END, extra=extra)
            assert factor.compute(frame, ctx).to_list() == [None, None]
        other = pl.DataFrame({
            "asset_id": ["A"], "trade_date": [date(2025, 1, 2)],
            "factor_name": ["other_key"], "value": [1.0],
        })
        ctx = FactorContext(as_of_date=_END, extra={"external": other})
        assert factor.compute(frame, ctx).to_list() == [None, None]

    def test_identity_properties(self) -> None:
        factor = ExternalIndicatorFactor("k1")
        assert factor.name == "k1"
        assert factor.tags == ["external"]
        assert factor.lookback_days == 0
        assert "外部指标" in factor.description


# ── 2. loader：catalog 扫描自动装配 ────────────────────────────────────────


class TestExternalFactorLoader:
    def test_loads_per_stock_keys(self, catalog: Catalog) -> None:
        factors = load_external_indicator_factors(catalog)
        assert [f.name for f in factors] == ["compass_active_cap"]
        assert all(isinstance(f, ExternalIndicatorFactor) for f in factors)

    def test_market_sentinel_only_yields_nothing(self, tmp_path) -> None:
        cat = Catalog(db_path=tmp_path / "mkt.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        cat._get_conn().execute("""
            INSERT INTO silver_external_indicators
                (source, indicator_key, asset_id, trade_date, value, available_date)
            VALUES ('s', 'mkt_key', '__MARKET__', '2025-01-06', 1.0, '2025-01-06')
        """)
        assert load_external_indicator_factors(cat) == []

    def test_missing_table_tolerated(self, tmp_path) -> None:
        cat = Catalog(db_path=tmp_path / "none.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        cat._get_conn().execute("DROP TABLE silver_external_indicators")
        assert load_external_indicator_factors(cat) == []


# ── 3. 物化端到端：导入 → gold_factor_values ───────────────────────────────


class TestMaterializeExternalIndicator:
    def test_gold_contains_external_factor_values(self, catalog: Catalog) -> None:
        fsv = _materialize(catalog)
        gold = _gold(catalog, fsv)
        rows = gold.filter(pl.col("factor_name") == "compass_active_cap")
        assert not rows.is_empty(), "gold_factor_values 应含外部指标因子行"
        # 值与导入值逐行相等（3 股 × 10 日 − PIT 陷阱格 = 29 行）
        assert len(rows) == 29
        got = {
            (r["asset_id"], r["trade_date"]): r["value"] for r in rows.to_dicts()
        }
        for i, asset in enumerate(_ASSETS):
            for j, d in enumerate(_TRADE_DATES):
                if asset == "SSE:600036" and d == date(2025, 1, 10):
                    continue
                expected = float(1_000_000_000 * (i + 1) + j * 1_000_000)
                assert got[(asset, d)] == pytest.approx(expected), (asset, d)

    def test_pit_cutoff_excludes_future_available_rows(
        self, catalog: Catalog
    ) -> None:
        """坑 2：available_date > end_date 的行必须被排除。

        (SSE:600036, 2025-01-10) 的唯一一行 available_date=2025-02-01 > _END，
        虽然 trade_date 在物化区间内，也绝不能进 gold（look-ahead 防线）。
        """
        fsv = _materialize(catalog)
        rows = _gold(catalog, fsv).filter(
            (pl.col("factor_name") == "compass_active_cap")
            & (pl.col("asset_id") == "SSE:600036")
            & (pl.col("trade_date") == date(2025, 1, 10))
        )
        assert rows.is_empty(), "PIT 未来行泄漏进了 gold_factor_values"

    def test_market_sentinel_excluded_from_gold(self, catalog: Catalog) -> None:
        fsv = _materialize(catalog)
        rows = _gold(catalog, fsv)
        assert rows.filter(pl.col("asset_id") == "__MARKET__").is_empty(), (
            "__MARKET__ 行不得进因子面（D1-A：市场级走 regime）"
        )

    def test_external_alongside_builtin_factors(self, catalog: Catalog) -> None:
        """外部指标与内置因子共享同一 feature_set_version。

        ret_1d 而非 ret_20d：fixture 仅 10 个交易日，长窗口因子全 null
        会被 unpivot 的 drop_nulls 丢掉；ret_1d 从第 2 日起有非 null 值
        （close 恒定 → 值为 0.0，非 null 即落盘）。"""
        fsv = _materialize(catalog, ["compass_active_cap", "ret_1d"])
        names = set(
            _gold(catalog, fsv)["factor_name"].unique().to_list()
        )
        assert {"compass_active_cap", "ret_1d"} <= names


# ── 4. 坑 1：fingerprint 缓存失效 ──────────────────────────────────────────


class TestFingerprintCacheInvalidation:
    def test_value_revision_changes_fingerprint_and_recomputes(
        self, catalog: Catalog
    ) -> None:
        fsv1 = _materialize(catalog)

        # UPSERT 修改一个值（available_date 不动 —— MAX(available_date) 挡不住的场景）
        catalog._get_conn().execute("""
            UPDATE silver_external_indicators
            SET value = 4_242_424_242.0
            WHERE asset_id = 'SSE:000001' AND trade_date = '2025-01-06'
        """)

        reg = FactorRegistry()
        mat = FactorMaterializer(catalog, reg)
        spec = FactorMaterializationSpec(
            dataset_version="v1", factor_names=["compass_active_cap"],
            start_date=_START, end_date=_END,
        )
        fp2 = mat._compute_data_fingerprint(spec)
        fsv2 = mat.run(spec)

        assert fsv2 != fsv1, "外部数据修改后 fingerprint 未变 → 会读旧缓存"
        row = _gold(catalog, fsv2).filter(
            (pl.col("asset_id") == "SSE:000001")
            & (pl.col("trade_date") == date(2025, 1, 6))
        )
        assert row["value"][0] == pytest.approx(4_242_424_242.0)
        assert fp2  # fingerprint 非空（计算成功）

    def test_unchanged_external_data_hits_cache(self, catalog: Catalog) -> None:
        fsv1 = _materialize(catalog)
        fsv2 = _materialize(catalog)
        assert fsv1 == fsv2, "输入未变时应命中缓存复用 feature_set_version"

    def test_fingerprint_covers_external_plane(self, catalog: Catalog) -> None:
        """外部指纹与 prices 指纹组合——外部面变化必然改变总 fingerprint。"""
        reg = FactorRegistry()
        mat = FactorMaterializer(catalog, reg)
        spec = FactorMaterializationSpec(
            dataset_version="v1", factor_names=["compass_active_cap"],
            start_date=_START, end_date=_END,
        )
        fp1 = mat._compute_data_fingerprint(spec)
        catalog._get_conn().execute("""
            DELETE FROM silver_external_indicators
            WHERE asset_id = 'SZSE:000002' AND trade_date = '2025-01-02'
        """)
        fp2 = mat._compute_data_fingerprint(spec)
        assert fp1 != fp2


# ── 5. sort_factor 端到端：零信号 → 可用 ──────────────────────────────────


class TestSortFactorEndToEnd:
    def _features_wide(self, catalog: Catalog, fsv: str) -> pl.DataFrame:
        """复刻 _load_features（run.py）的 gold → pivot 宽表手法。"""
        df = catalog.query(
            "SELECT asset_id, trade_date, factor_name, value "
            "FROM gold_factor_values WHERE feature_set_version = ?",
            [fsv],
        )
        return df.pivot(index=["asset_id", "trade_date"], on="factor_name", values="value")

    def test_static_top_n_produces_signals_sorted_by_external_factor(
        self, catalog: Catalog
    ) -> None:
        fsv = _materialize(catalog)
        wide = self._features_wide(catalog, fsv)
        assert "compass_active_cap" in wide.columns, "pivot 宽表应含外部指标列"

        strat = StaticTopNStrategy(
            strategy_id="s2t1", top_n=2, sort_factor="compass_active_cap"
        )
        signals = strat.generate_signals(
            StrategyContext(as_of_date=date(2025, 1, 6), universe_id="cn_all", features=wide)
        )
        assert len(signals) == 2, "sort_factor=外部指标 应产生非零信号"
        # 2025-01-06（j=2）：SZSE:000002(i=2) 3e9+2e6 > SSE:000001(i=1) 2e9+2e6
        # > SSE:600036(i=0) 1e9+2e6 → Top2 = {SZSE:000002, SSE:000001}
        got = set(signals["asset_id"].to_list())
        assert got == {"SZSE:000002", "SSE:000001"}

    def test_pit_leak_would_have_changed_ranking(self, catalog: Catalog) -> None:
        """PIT 防线的行为级证明：若 2025-01-10 的未来行泄漏，SSE:600036 会
        以 9_999_999_999 顶到 Top1；正确行为下该日 Top1 是 SZSE:000002。"""
        fsv = _materialize(catalog)
        wide = self._features_wide(catalog, fsv)
        strat = StaticTopNStrategy(
            strategy_id="s2t1_pit", top_n=1, sort_factor="compass_active_cap"
        )
        signals = strat.generate_signals(
            StrategyContext(as_of_date=date(2025, 1, 10), universe_id="cn_all", features=wide)
        )
        assert len(signals) == 1
        assert signals["asset_id"][0] == "SZSE:000002", "PIT 泄漏会改变 Top1"


# ── 6. DSL 裸名引用（坑 3：无 ext. 前缀） ─────────────────────────────────


class TestDslBareNameReference:
    def test_dsl_whitelist_auto_includes_external_factor(self, catalog: Catalog) -> None:
        from cquant.strategy_dsl.schema import StrategyDSL, ValidationContext

        fsv = _materialize(catalog)
        # _dsl_validation_context（run.py）的 known_factors 来源之一就是
        # gold_factor_values DISTINCT factor_name —— 外部指标物化后自动收录
        known = set(
            catalog.query(
                "SELECT DISTINCT factor_name FROM gold_factor_values "
                "WHERE feature_set_version = ?",
                [fsv],
            )["factor_name"].to_list()
        )
        assert "compass_active_cap" in known

        ctx = ValidationContext(known_factors=known)
        dsl = StrategyDSL.from_dict(
            {"name": "s2t1", "score": [{"factor": "compass_active_cap", "weight": 1.0}]},
            context=ctx,
        )
        assert dsl.score[0].factor == "compass_active_cap"

    def test_dsl_rejects_unknown_factor(self) -> None:
        from cquant.strategy_dsl.schema import StrategyDSL, ValidationContext

        ctx = ValidationContext(known_factors={"ret_20d"})
        with pytest.raises(ValueError, match="不存在"):
            StrategyDSL.from_dict(
                {"name": "s2t1", "score": [{"factor": "no_such_key", "weight": 1.0}]},
                context=ctx,
            )

    def test_dsl_yaml_reference_with_bare_name(self, catalog: Catalog) -> None:
        """用户实际写法：YAML 策略裸名引用外部指标（无 ext. 前缀）。

        注：factorlab 的 Factor DSL（compile_expression，OHLCV 表达式面）
        不收外部指标 —— 那是侦察报告 B5/S2-T4（ExpressionFactor 扩列）
        的边界，本卡不动。
        """
        from cquant.strategy_dsl.schema import StrategyDSL, ValidationContext

        fsv = _materialize(catalog)
        known = set(
            catalog.query(
                "SELECT DISTINCT factor_name FROM gold_factor_values "
                "WHERE feature_set_version = ?",
                [fsv],
            )["factor_name"].to_list()
        )
        dsl = StrategyDSL.from_yaml(
            """
name: compass_top
score:
  - factor: compass_active_cap
    weight: 1.0
""",
            context=ValidationContext(known_factors=known),
        )
        assert dsl.score[0].factor == "compass_active_cap"


# ── 7. /factors/available 可见性 ──────────────────────────────────────────


class TestFactorsAvailableVisibility:
    def test_available_contains_external_factor(self, catalog: Catalog) -> None:
        import asyncio

        from cquant.api_server.routes import factors as factors_routes

        _materialize(catalog)  # 外部指标进 gold_factor_values 后名单自动可见
        result = asyncio.run(factors_routes.list_available_factors(catalog=catalog))
        names = {f["name"] for f in result["factors"]}
        assert "compass_active_cap" in names, (
            "/factors/available 应含物化后的外部指标（名单一致性 3-2 防线）"
        )
        item = next(f for f in result["factors"] if f["name"] == "compass_active_cap")
        # S2-T2 起外部指标统一标注 status='external'（徽标语义），物化状态
        # 另由 item['materialized'] 报告
        assert item["status"] == "external"
        assert item["is_external"] is True
        assert item["materialized"] is True
# ── 8. L2-T2 l2_derived 源共存（D4 日聚合桥侧扩展断言）────────────────────


class TestL2DerivedSourceCohabitation:
    """L2 指标引擎 D4 写入 ``source='l2_derived'`` 行后与 CSV 源共存：
    identity factor 装配 / 徽标信息 / 可见性与 csv 源同权——桥侧零新代码
    （L2-T2 任务卡 §3 的零改动通路验证）。
    """

    def _seed_l2_derived(self, cat: Catalog) -> None:
        from cquant.datahub.pipelines.indicator_catalog import (
            CatalogEntryInput,
            upsert_catalog_entry,
        )

        rows = [
            # (source, indicator_key, asset_id, trade_date, value, available_date)
            (
                "l2_derived",
                "l2_main_net_inflow_1d",
                "SSE:600036",
                date(2025, 1, 6),
                1_234.0,
                date(2025, 1, 7),
            ),
            (
                "l2_derived",
                "l2_main_net_inflow_1d",
                "SZSE:000002",
                date(2025, 1, 6),
                4_321.0,
                date(2025, 1, 7),
            ),
            # 市场级日聚合：__MARKET__ 哨兵——不得装配 identity factor
            ("l2_derived", "l2_ad_ratio_1d", "__MARKET__", date(2025, 1, 6), 1.5, date(2025, 1, 7)),
        ]
        cat._get_conn().executemany(
            """
            INSERT INTO silver_external_indicators
                (source, indicator_key, asset_id, trade_date, value, available_date)
            VALUES (?, ?, ?, ?::DATE, ?, ?::DATE)
            """,
            rows,
        )
        for key in ("l2_main_net_inflow_1d", "l2_ad_ratio_1d"):
            upsert_catalog_entry(
                cat,
                CatalogEntryInput(
                    indicator_key=key,
                    source_type="l2_derived",
                    source_name="l2_indicators",
                    available_date_rule="B",
                    frequency="daily",
                ),
            )

    def test_l2_derived_key_assembles_alongside_csv(self, catalog: Catalog) -> None:
        self._seed_l2_derived(catalog)
        names = {f.name for f in load_external_indicator_factors(catalog)}
        assert {"compass_active_cap", "l2_main_net_inflow_1d"} <= names
        assert "l2_ad_ratio_1d" not in names, (
            "__MARKET__ 市场级 L2 日聚合不得装配 identity factor（D1-A）"
        )

    def test_external_info_carries_l2_source_type(self, catalog: Catalog) -> None:
        import asyncio

        from cquant.api_server.routes import factors as factors_routes

        self._seed_l2_derived(catalog)
        info = factors_routes._get_external_factor_info(catalog)
        assert info["l2_main_net_inflow_1d"]["source_type"] == "l2_derived"
        assert info["l2_main_net_inflow_1d"]["source_name"] == "l2_indicators"
        # 可见性与 csv 源同权（status='external' 徽标语义不变）
        result = asyncio.run(factors_routes.list_available_factors(catalog=catalog))
        item = next(f for f in result["factors"] if f["name"] == "l2_main_net_inflow_1d")
        assert item["status"] == "external"
        assert item["is_external"] is True
        assert item["source_type"] == "l2_derived"
        assert "l2_ad_ratio_1d" not in {f["name"] for f in result["factors"]}

    def test_l2_derived_daily_rows_are_pit_gated_like_csv(self, catalog: Catalog) -> None:
        """available_date 闸门对 l2_derived 行同样生效（规则 B：T+1 可见）。"""
        from cquant.datahub.external_loader import load_external_series

        self._seed_l2_derived(catalog)
        visible = load_external_series(
            catalog,
            "l2_main_net_inflow_1d",
            as_of_date=date(2025, 1, 7),
            asset_id="SSE:600036",
        )
        assert visible.height == 1
        future = load_external_series(
            catalog,
            "l2_main_net_inflow_1d",
            as_of_date=date(2025, 1, 6),
            asset_id="SSE:600036",
        )
        assert future.is_empty(), "available_date > as_of 的 l2_derived 行泄漏"
