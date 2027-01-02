"""C2（2026-12-29）：fill 拒单可见性——G5 先红后绿测试。

ML-1 真数据根因：universe 不对齐时模型 top20 里 155/157 不可交易，fill 层
全拒且拒因不可见（引擎构造 ``AShareFillSimulator`` 不传 catalog →
``meta_alert_history`` 无记录 → 零成交 completed 无痕）。研究者会把「全拒」
误读为「策略无效」。

本文件经**真实装配路径**（Catalog + BacktestRunner + StaticTopN + 真实
FillSimulator 日循环）断言：

1. 含不可交易标的（一字涨停）的 run 正常 completed，但拒单必须在
   ``meta_alert_history`` 留痕（既有通道，C2H 后 rule_id=fill_* /
   rule_type=fill_rejection，消息含资产/run）；
2. 去重口径：同 run 同资产同因只留一条（62 日 × 20 资产 × 每日拒单不得
   刷屏）——20 日 × 1 资产 × 每日拒单 → 恰 1 行；
3. run tags 汇总：``fill_rejections``（按因计数）+ ``fill_rejection_assets``
   （按因去重资产数）。

修前（红）：引擎不传 catalog → 三条断言全空/缺失。
修后（绿）：留痕 + 去重 + 汇总全通过。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl

from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

_N_ASSETS = 6
_N_DAYS = 20
_BAD_ASSET = "SSE:600000"  # 每日一字涨停 → fill 层 YIZI_LIMIT 拒单


def _synthetic_prices(n_assets: int = _N_ASSETS, n_days: int = _N_DAYS) -> pl.DataFrame:
    """6 资产 × 20 日合成行情；首个资产每日一字涨停（+10% 整）。

    一字涨停构造：open=high=low=close=prev_close*1.10 → detect_limit 判
    YIZI_UP（change_pct=0.10 ≥ 0.10×0.99 且四价合一）→ rules 层返回
    YIZI_LIMIT 不可交易 → FillSimulator 买侧拒单（连续 20 日）。
    """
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
    """momentum 因子（StaticTopN 排序用）；全部资产有值 → top_n=6 全入选。"""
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


def _make_catalog(tmp_path: Path) -> tuple[Catalog, pl.DataFrame]:
    cat = Catalog(db_path=tmp_path / "fill_reject_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    prices = _synthetic_prices()
    features = _synthetic_features(prices)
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
    ).with_columns(pl.lit("fsv_c2").alias("feature_set_version"))
    conn.register("_f", long_feats.to_arrow())
    conn.execute(
        "INSERT OR REPLACE INTO gold_factor_values "
        "(feature_set_version, factor_name, trade_date, asset_id, value) "
        "SELECT feature_set_version, factor_name, trade_date, asset_id, value FROM _f"
    )
    conn.unregister("_f")
    return cat, prices


def _run(cat: Catalog, prices: pl.DataFrame) -> str:
    """真实装配：StaticTopN top_n=6（全部资产入组合 → 涨停资产每日被拒）。"""
    return BacktestRunner(cat).run(
        BacktestRunSpec(
            dataset_version="v1",
            strategy_id="c2_fill_rejection_static_topn",
            strategy_type="StaticTopN",
            top_n=_N_ASSETS,
            sort_factor="momentum_60d",
            feature_set_version="fsv_c2",
            start_date=prices["trade_date"].min(),
            end_date=prices["trade_date"].max(),
            initial_cash=Decimal("1_000_000"),
        )
    )


def _run_tags(cat: Catalog, run_id: str) -> dict:
    raw = cat.query("SELECT tags FROM gold_backtest_runs WHERE run_id = ?", [run_id])["tags"][0]
    return json.loads(raw) if isinstance(raw, str) else dict(raw or {})


def _pin_python_fill_path(monkeypatch) -> None:
    """把本用例钉死在 Python 撮合 oracle 路径（拒单留痕的唯一实现侧）。

    已知测试基建隐患（A2/R3-P2H「.env 注入链引擎翻转」的 app-import 变体）：
    ``import cquant.api_server.app`` → ``ensure_env_loaded()`` 经 dotenv
    调用点发现加载**主检出**的未跟踪 ``.env``——开发机该文件含
    ``CQUANT_RUST_ENGINE=1`` / ``CQUANT_RUST_FILL=1`` 时，任何 import 过
    app 的测试文件都会把整个 pytest 进程翻转成 Rust 引擎/撮合内核路径
    （两处 gate 均逐次读环境变量，进程内持续生效）。Rust 路径无 Python
    拒单回调（纯函数内核，C2 任务卡明示的边界），本文件的可见性断言仅对
    Python oracle 路径成立——用例内显式摘除双标志以钉死路径、
    消除对进程环境的顺序依赖。
    """
    monkeypatch.delenv("CQUANT_RUST_ENGINE", raising=False)
    monkeypatch.delenv("CQUANT_RUST_FILL", raising=False)


class TestFillRejectionVisibility:
    def test_completed_run_leaves_rejection_trace(self, tmp_path, monkeypatch) -> None:
        """核心 G5 断言：completed 的全拒/部分拒 run 必须留痕（表 + tags）。"""
        _pin_python_fill_path(monkeypatch)
        cat, prices = _make_catalog(tmp_path)
        run_id = _run(cat, prices)

        # 前置 0：run 正常完成（拒单可见性不是把 run 变 failed）
        status = cat.query("SELECT status FROM gold_backtest_runs WHERE run_id = ?", [run_id])[
            "status"
        ][0]
        assert status == "completed"

        # 前置 1：涨停资产确实被 fill 层拒绝（无成交记录）
        bad_fills = cat.query(
            "SELECT * FROM gold_fills WHERE run_id = ? AND asset_id = ?",
            [run_id, _BAD_ASSET],
        )
        assert bad_fills.is_empty(), "前置：一字涨停资产应被 fill 层全拒"

        # 断言 1：meta_alert_history 留痕（既有通道，含资产 + run 可追溯）
        alerts = cat.query(
            "SELECT alert_id, rule_id, rule_type, severity, message FROM meta_alert_history "
            "WHERE message LIKE ?",
            [f"%{run_id}%"],
        )
        assert not alerts.is_empty(), (
            "G5 违例：fill 层拒单无痕——零成交 completed run 必须在 "
            "meta_alert_history 留下拒因（含资产与 run 追溯信息）"
        )
        # C2H（通道分离）: 拒单走 fill_rejection 专用通道（不再冒用
        # risk_breach），REJECTED 用 warning（不再冒用 critical）。
        assert set(alerts["rule_type"].to_list()) == {"fill_rejection"}
        assert set(alerts["severity"].to_list()) <= {"warning", "info"}
        tradability_rows = alerts.filter(alerts["rule_id"] == "fill_tradability")
        assert not tradability_rows.is_empty()
        assert any(_BAD_ASSET in m for m in tradability_rows["message"].to_list())

        # 断言 2：去重——20 日 × 每日拒单，同 run 同资产同因恰 1 行
        bad_rows = tradability_rows.filter(tradability_rows["message"].str.contains(_BAD_ASSET))
        assert bad_rows.height == 1, (
            f"同 run 同资产同因应去重为 1 行（防日频刷屏），实际 {bad_rows.height}"
        )

        # 断言 3：run tags 汇总计数
        tags = _run_tags(cat, run_id)
        rejections = tags.get("fill_rejections")
        assert isinstance(rejections, dict) and rejections.get("untradable", 0) >= 1, (
            "tags.fill_rejections 必须按因汇总拒单次数（如 untradable: N）"
        )
        assets = tags.get("fill_rejection_assets")
        assert isinstance(assets, dict) and assets.get("untradable", 0) >= 1, (
            "tags.fill_rejection_assets 必须按因汇总去重资产数"
        )

    def test_clean_run_no_rejection_noise(self, tmp_path, monkeypatch) -> None:
        """干净 run（无拒单）不产生拒单噪音：无 alert 行、无拒单 tags。"""
        _pin_python_fill_path(monkeypatch)
        cat, _ = _make_catalog(tmp_path)
        # 把涨停资产改造成正常行情（重写 silver_prices_1d 该资产行）
        rng = np.random.default_rng(3)
        d = date(2025, 1, 2)
        p = 50.0
        rows = []
        for _ in range(_N_DAYS):
            while d.weekday() >= 5:
                d += timedelta(days=1)
            p *= 1 + rng.normal(0.0008, 0.012)
            rows.append(
                {
                    "asset_id": _BAD_ASSET,
                    "trade_date": d,
                    "open": p,
                    "high": p * 1.01,
                    "low": p * 0.99,
                    "close": p,
                    "volume": 1e6,
                    "amount": p * 1e6,
                    "is_suspended": False,
                    "source": "test",
                }
            )
            d += timedelta(days=1)
        conn = cat._get_conn()
        conn.register("_fix", pl.DataFrame(rows).to_arrow())
        conn.execute(
            "INSERT OR REPLACE INTO silver_prices_1d "
            "(asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source) "
            "SELECT asset_id, trade_date, open, high, low, close, volume, amount, is_suspended, source FROM _fix"
        )
        conn.unregister("_fix")

        prices = cat.query(
            "SELECT asset_id, trade_date FROM silver_prices_1d ORDER BY trade_date, asset_id"
        )
        run_id = _run(cat, prices)
        tags = _run_tags(cat, run_id)
        assert "fill_rejections" not in tags, "干净 run 不应盖拒单汇总戳"
        # 无拒单 → flush 早退：表可能根本未建（零噪音的最强形式）。
        # 两种情形都断言「本 run 零 alert 行」。
        table_exists = not cat.query(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_name = 'meta_alert_history'"
        ).is_empty()
        if table_exists:
            alerts = cat.query(
                "SELECT * FROM meta_alert_history WHERE message LIKE ?",
                [f"%{run_id}%"],
            )
            assert alerts.is_empty(), "干净 run 不应写拒单 alert 行"


class TestFillSimulatorRejectionRecording:
    """模拟器层单元断言（不经 runner）：记录、去重、无 catalog 不炸。"""

    def test_simulator_records_and_dedupes(self, tmp_path) -> None:
        from cquant.backtest_vector.fill_simulator import AShareFillSimulator

        cat = Catalog(db_path=tmp_path / "sim_reject.duckdb", repo_root=_REPO_ROOT)
        cat.initialize()
        cat.execute("""
            CREATE TABLE IF NOT EXISTS meta_alert_history (
                alert_id     VARCHAR PRIMARY KEY,
                rule_id      VARCHAR NOT NULL,
                rule_type    VARCHAR NOT NULL,
                severity     VARCHAR DEFAULT 'warning',
                message      VARCHAR NOT NULL,
                triggered_at TIMESTAMP NOT NULL,
                read         BOOLEAN DEFAULT FALSE
            )
        """)
        sim = AShareFillSimulator(catalog=cat, run_id="run_sim_test")
        for td in (date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)):
            sim._emit_risk_alert(
                "tradability",
                "REJECTED",
                "不可交易: yizi_limit",
                "SSE:600000",
                td,
            )
        sim._emit_risk_alert(
            "T+1",
            "REJECTED",
            "T+1 限制，当日买入不可卖出",
            "SSE:600001",
            date(2025, 1, 3),
        )
        sim._flush_rejection_alerts()

        rows = cat.query("SELECT * FROM meta_alert_history")
        assert rows.height == 2, "同资产同因 3 日拒单应聚合为 1 行 + T+1 1 行"
        # C2H（通道分离）: 拒单行 rule_id=fill_*、rule_type=fill_rejection
        assert set(rows["rule_type"].to_list()) == {"fill_rejection"}
        trad = rows.filter(rows["rule_id"] == "fill_tradability")
        assert trad.height == 1
        assert "3" in trad["message"][0], "聚合行应携带发生次数"

        summary = sim.rejection_summary
        assert summary["events"].get("untradable") == 3
        assert summary["events"].get("t_plus_1") == 1
        assert summary["assets"].get("untradable") == 1

    def test_simulator_without_catalog_noop(self) -> None:
        """无 catalog（standalone/parity 用法）：记录仍聚合，flush 无 DB 副作用。"""
        from cquant.backtest_vector.fill_simulator import AShareFillSimulator

        sim = AShareFillSimulator()
        sim._emit_risk_alert(
            "tradability",
            "REJECTED",
            "不可交易: suspended",
            "SSE:600000",
            date(2025, 1, 2),
        )
        sim._flush_rejection_alerts()  # 不得抛错
        assert sim.rejection_summary["events"].get("untradable") == 1
