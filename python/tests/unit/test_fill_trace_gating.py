"""C2H（2027-01-02）：fill 拒单留痕的门控与通道分离——先红后绿测试。

C2 安全审查 MEDIUM：引擎装配处 ``spec.extra['catalog']`` 让 WF refit 折 /
敏感性 grid 等**内部 run**（永不落 gold_backtest_runs）也向
meta_alert_history 灌 ``rule_type='risk_breach'`` + ``severity='critical'``
的行——未落盘 run 的 critical 行污染运维告警通道与 alert_status LLM 工具。

本文件经**真实装配路径**（Catalog + BacktestRunner / VectorBacktestEngine /
WalkForwardRefit / GridSearchSensitivity + 真实 FillSimulator 日循环）断言：

1. 门控：``extra={'catalog': ...}`` 单独出现（内部 run 形态）**零写库**；
   只有 runner 侧「将持久化的 run」注入的 ``persist_fill_trace`` 标志才
   接通 flush；内存聚合（``fill_rejection_summary``）不受门控影响；
2. 结构性不变量：即使调用方给 WalkForwardRefit / GridSearchSensitivity
   传了带标志的 base_spec，内部 run 也不写（标志在内部 run 诞生处被摘除）；
3. 父聚合：WF 内部折的拒单汇总进**父 run** tags（``fill_rejections``），
   且 meta_alert_history 中不再出现任何「未落盘 run」的行（无幽灵 run）；
4. 通道分离：留痕行 ``rule_type='fill_rejection'``（专用通道，进
   RULE_TYPES 注册）、``rule_id='fill_*'``、REJECTED→warning（不再冒用
   critical）、非 REJECTED→info；``risk_breach`` 通道归还给真风控。

修前（红）：门控缺失（catalog 即写）/ 父 run 无拒单汇总 / 幽灵 run 行 /
risk_breach+critical 冒用 / RULE_TYPES 无 fill_rejection。
修后（绿）：全部通过。
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl

from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec, StaticTopNStrategy
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

_N_ASSETS = 6
_N_DAYS = 20
_N_DAYS_WF = 150  # 2 折 × (train≥20 + test≥20) 交易日，min_fold_days=20
_BAD_ASSET = "SSE:600000"  # 每日一字涨停 → fill 层 YIZI_LIMIT 拒单
_RUN_ID_IN_MESSAGE = re.compile(r"run: ([0-9a-f-]{36})")


# ── 合成数据（与 test_fill_rejection_visibility 同构）─────────────────────────

def _synthetic_prices(n_assets: int = _N_ASSETS, n_days: int = _N_DAYS) -> pl.DataFrame:
    """n_assets × n_days 合成行情；首个资产每日一字涨停（+10% 整）。"""
    rng = np.random.default_rng(7)
    assets = [f"SSE:{600000 + i}" for i in range(n_assets)]
    rows = []
    p = {a: 50.0 for a in assets}
    d = date(2025, 1, 2)
    for _ in range(n_days):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        for a in assets:
            if a == _BAD_ASSET:
                p[a] *= 1.10
                rows.append(
                    {
                        "asset_id": a,
                        "trade_date": d,
                        "open": p[a],
                        "high": p[a],
                        "low": p[a],
                        "close": p[a],
                        "volume": 1e6,
                        "amount": p[a] * 1e6,
                        "is_suspended": False,
                    }
                )
            else:
                p[a] *= 1 + rng.normal(0.0008, 0.012)
                rows.append(
                    {
                        "asset_id": a,
                        "trade_date": d,
                        "open": p[a],
                        "high": p[a] * 1.01,
                        "low": p[a] * 0.99,
                        "close": p[a],
                        "volume": 1e6,
                        "amount": p[a] * 1e6,
                        "is_suspended": False,
                    }
                )
        d += timedelta(days=1)
    return pl.DataFrame(rows).sort("trade_date", "asset_id")


def _synthetic_features(prices: pl.DataFrame) -> pl.DataFrame:
    """momentum 因子（StaticTopN 排序用）；全部资产有值 → top_n 全入选。"""
    rng = np.random.default_rng(11)
    rows = []
    for dt in prices["trade_date"].unique().to_list():
        for a in prices["asset_id"].unique().to_list():
            rows.append(
                {
                    "asset_id": a,
                    "trade_date": dt,
                    "momentum_60d": rng.normal(0.02, 0.05),
                }
            )
    return pl.DataFrame(rows).sort("trade_date", "asset_id")


def _seed_catalog(cat: Catalog, prices: pl.DataFrame, features: pl.DataFrame) -> None:
    conn = cat._get_conn()
    conn.register("_p", prices.with_columns(pl.lit("test").alias("source")).to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source FROM _p"
    )
    conn.unregister("_p")
    long_feats = features.unpivot(
        index=["asset_id", "trade_date"],
        on=["momentum_60d"],
        variable_name="factor_name",
        value_name="value",
    ).with_columns(pl.lit("fsv_c2h").alias("feature_set_version"))
    conn.register("_f", long_feats.to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO gold_factor_values "
        "(feature_set_version, factor_name, trade_date, asset_id, value) "
        "SELECT feature_set_version, factor_name, trade_date, asset_id, value FROM _f"
    )
    conn.unregister("_f")


def _make_catalog(tmp_path: Path, n_days: int = _N_DAYS) -> tuple[Catalog, pl.DataFrame, pl.DataFrame]:
    cat = Catalog(db_path=tmp_path / "fill_trace_gating.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _synthetic_prices(n_days=n_days)
    features = _synthetic_features(prices)
    _seed_catalog(cat, prices, features)
    return cat, prices, features


def _pin_python_fill_path(monkeypatch) -> None:
    """钉死 Python 撮合 oracle 路径（拒单留痕的唯一实现侧）。

    同 test_fill_rejection_visibility._pin_python_fill_path：主检出 .env 的
    CQUANT_RUST_ENGINE/FILL=1 会翻转测试进程引擎路径，Rust 内核无 Python
    拒单回调——本文件的留痕断言仅对 Python oracle 路径成立。
    """
    monkeypatch.delenv("CQUANT_RUST_ENGINE", raising=False)
    monkeypatch.delenv("CQUANT_RUST_FILL", raising=False)


def _alert_rows(cat: Catalog) -> pl.DataFrame:
    """读 meta_alert_history（表可能因零写入根本未建 → 空 DataFrame）。"""
    exists = not cat.query(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_name = 'meta_alert_history'"
    ).is_empty()
    if not exists:
        return pl.DataFrame()
    return cat.query("SELECT * FROM meta_alert_history")


def _run_tags(cat: Catalog, run_id: str) -> dict:
    raw = cat.query("SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id])["tags"][0]
    return json.loads(raw) if isinstance(raw, str) else dict(raw or {})


def _engine_spec(prices, features, extra: dict) -> BacktestSpec:
    return BacktestSpec(
        strategy=StaticTopNStrategy(
            "c2h_gate_static_topn", top_n=_N_ASSETS, sort_factor="momentum_60d"
        ),
        prices=prices,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=Decimal("1_000_000"),
        features=features,
        extra=extra,
    )


# ── 1. 留痕门控：catalog 单独出现（内部 run 形态）零写库 ─────────────────────

class TestPersistGate:
    def test_extra_catalog_alone_writes_nothing(self, tmp_path, monkeypatch) -> None:
        """内部 run 形态（extra 带 catalog、无 persist_fill_trace）零写库。

        修前（红）：C2 接线把 extra['catalog'] 直连 flush → 任何引擎 run
        都写 meta_alert_history（WF 折/敏感性 grid 的幽灵 run 行来源）。
        """
        _pin_python_fill_path(monkeypatch)
        cat, prices, features = _make_catalog(tmp_path)
        result = VectorBacktestEngine().run(_engine_spec(prices, features, {"catalog": cat}))

        # 前置：拒单确实发生且内存聚合完好（门控只关 DB flush，不丢可见性）
        assert result.fill_rejection_summary.get("events", {}).get("untradable", 0) >= 1, (
            "前置失败：合成一字涨停资产未触发拒单，测试无效"
        )
        rows = _alert_rows(cat)
        assert rows.is_empty(), (
            "C2H 违例：extra 仅带 catalog（无 persist_fill_trace）的引擎 run "
            f"写入了 {rows.height} 行 meta_alert_history——留痕必须显式 opt-in"
        )

    def test_persist_flag_opens_channel(self, tmp_path, monkeypatch) -> None:
        """persist_fill_trace 标志（runner 持久化路径注入）接通 flush。"""
        _pin_python_fill_path(monkeypatch)
        cat, prices, features = _make_catalog(tmp_path)
        result = VectorBacktestEngine().run(
            _engine_spec(prices, features, {"catalog": cat, "persist_fill_trace": True})
        )
        rows = _alert_rows(cat)
        assert not rows.is_empty(), "持久化 run 的拒单留痕通道必须打开"
        assert any(result.run_id in m for m in rows["message"].to_list())


# ── 2. 结构性不变量：内部 run 诞生处摘除标志（调用方带标志也不写）──────────

class TestInternalRunInvariant:
    def test_walk_forward_folds_strip_flag(self, tmp_path, monkeypatch) -> None:
        """WalkForwardRefit 内部折 run：即使 base_spec 带标志也不写库。"""
        _pin_python_fill_path(monkeypatch)
        from cquant.bt_analyzer.walk_forward_refit import WalkForwardRefit

        cat, prices, features = _make_catalog(tmp_path, n_days=_N_DAYS_WF)
        refit = WalkForwardRefit(
            base_spec=_engine_spec(
                prices, features, {"catalog": cat, "persist_fill_trace": True}
            ),
            n_folds=2,
            train_ratio=0.7,
            gap_days=0,
        )
        wf_result = refit.run()
        assert wf_result.successful_folds > 0, "前置失败：合成数据 WF 折未成功"
        rows = _alert_rows(cat)
        assert rows.is_empty(), (
            "C2H 违例：WalkForwardRefit 内部折 run 写入了 "
            f"{rows.height} 行 meta_alert_history——标志必须在折 spec 构建处被摘除"
        )

    def test_sensitivity_variants_strip_flag(self, tmp_path, monkeypatch) -> None:
        """GridSearchSensitivity 变体 run：即使 base_spec 带标志也不写库。"""
        _pin_python_fill_path(monkeypatch)
        from cquant.backtest_vector.sensitivity import GridSearchSensitivity, ParameterGrid

        cat, prices, features = _make_catalog(tmp_path)
        analyzer = GridSearchSensitivity(
            base_spec=_engine_spec(
                prices, features, {"catalog": cat, "persist_fill_trace": True}
            ),
            param_grid=ParameterGrid({"top_n": [_N_ASSETS, _N_ASSETS - 1]}),
        )
        sens = analyzer.run(catalog=cat)
        assert sens.results_df.height == 2, "前置失败：敏感性变体未运行"
        # 变体拒单的可见性出口：聚合进 SensitivityResult（随 summary()
        # 流入工件 JSON），而不是告警表
        assert sens.fill_rejection_summary.get("events", {}).get("untradable", 0) >= 1, (
            "敏感性变体的拒单应聚合进 SensitivityResult.fill_rejection_summary"
        )
        assert sens.summary()["fill_rejections"].get("untradable", 0) >= 1, (
            "拒单聚合应经 summary() 流入敏感性工件 JSON"
        )
        rows = _alert_rows(cat)
        assert rows.is_empty(), (
            "C2H 违例：敏感性 grid 变体 run 写入了 "
            f"{rows.height} 行 meta_alert_history——标志必须在变体 spec 构建处被摘除"
        )


# ── 3. WF 父聚合 + 无幽灵 run（真实 runner 装配）──────────────────────────────

class TestWalkForwardParentAggregation:
    def test_no_phantom_alerts_and_parent_tags_aggregate(self, tmp_path, monkeypatch) -> None:
        """runner WF 主路径：内部折不写库；拒单聚合进父 run tags。

        - (a) meta_alert_history 每行引用的 run_id 都必须是已落盘 run
          （无「未落盘 run」的幽灵行）；
        - (b) 父 run tags 带 fill_rejections / fill_rejection_assets
          （闭合 C2 风险②「WF 折内不汇总」）；
        - (c) 各折的持久化 run 行保留自己的拒单 tags（折级可见性不回退）。
        """
        _pin_python_fill_path(monkeypatch)
        from cquant.api_server.schemas.common import WalkForwardConfig

        cat, prices, _ = _make_catalog(tmp_path, n_days=_N_DAYS_WF)
        parent_run_id = BacktestRunner(cat).run(
            BacktestRunSpec(
                dataset_version="v1",
                strategy_id="c2h_wf_static_topn",
                strategy_type="StaticTopN",
                top_n=_N_ASSETS,
                sort_factor="momentum_60d",
                feature_set_version="fsv_c2h",
                start_date=prices["trade_date"].min(),
                end_date=prices["trade_date"].max(),
                initial_cash=Decimal("1_000_000"),
                walk_forward=WalkForwardConfig(n_splits=2, gap_days=0, window_type="sliding"),
            )
        )

        # (a) 无幽灵 run：每条拒单留痕行引用的 run_id ∈ gold_backtest_runs
        rows = _alert_rows(cat)
        persisted = set(
            cat.query("SELECT run_id FROM gold_backtest_runs")["run_id"].to_list()
        )
        referenced = set()
        for m in rows["message"].to_list():
            referenced.update(_RUN_ID_IN_MESSAGE.findall(m or ""))
        phantom = referenced - persisted
        assert not phantom, (
            f"C2H 违例：{len(phantom)} 个未落盘 run 的拒单行混入运维告警通道: "
            f"{sorted(phantom)[:3]}"
        )

        # (b) 父 run tags 聚合（内部折拒单汇总到父）
        tags = _run_tags(cat, parent_run_id)
        rejections = tags.get("fill_rejections")
        assert isinstance(rejections, dict) and rejections.get("untradable", 0) >= 1, (
            "C2H 违例：WF 父 run tags 缺 fill_rejections 聚合（C2 风险②未闭合）"
        )
        assets = tags.get("fill_rejection_assets")
        assert isinstance(assets, dict) and assets.get("untradable", 0) >= 1, (
            "WF 父 run tags 缺 fill_rejection_assets 聚合"
        )

        # (c) 折级持久化 run 保留自身拒单 tags（可见性不回退）
        fold_runs = cat.query(
            "SELECT fold_run_id FROM gold_wf_folds WHERE run_id = ? AND fold_run_id IS NOT NULL",
            [parent_run_id],
        )["fold_run_id"].to_list()
        assert fold_runs, "前置失败：WF 折持久化 run 行缺失"
        stamped = [
            r for r in fold_runs
            if (_run_tags(cat, r).get("fill_rejections") or {}).get("untradable", 0) >= 1
        ]
        assert stamped, "折持久化 run 应保留自身 fill_rejections tags（C2 既有可见性）"


# ── 4. 通道分离：fill_rejection 专用通道 + severity 对齐 + RULE_TYPES 注册 ────

class TestChannelSeparation:
    def test_flush_uses_dedicated_channel(self, tmp_path) -> None:
        """留痕行：rule_type='fill_rejection'、rule_id='fill_*'、
        REJECTED→warning、非 REJECTED→info；risk_breach/critical 不再冒用。"""
        from cquant.backtest_vector.fill_simulator import AShareFillSimulator

        cat = Catalog(db_path=tmp_path / "sim_channel.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        sim = AShareFillSimulator(catalog=cat, run_id="run_channel_test")
        sim._emit_risk_alert(
            "tradability", "REJECTED", "不可交易: yizi_limit", "SSE:600000", date(2025, 1, 2)
        )
        sim._emit_risk_alert(
            "T+1", "REJECTED", "T+1 限制，当日买入不可卖出", "SSE:600001", date(2025, 1, 3)
        )
        sim._emit_risk_alert(
            "max_position", "CLIPPED", "仓位削减", "SSE:600002", date(2025, 1, 3)
        )
        sim._flush_rejection_alerts()

        rows = cat.query(
            "SELECT rule_id, rule_type, severity FROM meta_alert_history"
        )
        assert rows.height == 3
        by_rule = {r["rule_id"]: r for r in rows.to_dicts()}
        trad = by_rule["fill_tradability"]
        assert trad["rule_type"] == "fill_rejection", (
            "拒单留痕必须用 fill_rejection 专用通道（不再冒用 risk_breach）"
        )
        assert trad["severity"] == "warning", "REJECTED 不得冒用 critical"
        assert by_rule["fill_T+1"]["severity"] == "warning"
        assert by_rule["fill_max_position"]["severity"] == "info", (
            "非 REJECTED 决策（如 CLIPPED）应为 info 分级"
        )
        assert all(r["rule_type"] == "fill_rejection" for r in by_rule.values())

    def test_fill_rejection_registered_in_rule_types(self) -> None:
        """通道值进 RULE_TYPES 注册（api/UI 侧过滤与分桶的锚点）。"""
        from cquant.api_server.alert_checker import RULE_TYPES

        assert "fill_rejection" in RULE_TYPES, (
            "rule_type='fill_rejection' 必须注册进 RULE_TYPES（告警 UI 分桶锚点）"
        )
        assert "risk_breach" in RULE_TYPES, "真风控通道保留不变"
