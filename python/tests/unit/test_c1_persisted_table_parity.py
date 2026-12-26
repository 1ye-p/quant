"""C1 正确性悬案回归钉（docs/plans/2026-12-23-c1-correctness-investigations.md）。

两案收口后的不变式锁定——均为真实 BacktestRunner.run 装配（G3：非引擎级
代理路径），断言**落盘表**内容：

1. `test_signal_details_cross_engine_bit_identical`
   悬案一（python↔rust「同值集分布在不同资产」）根因 = R0 S64 时代 rust
   Default1N sizing 分歧（R4 @0b6cc42 修复）。本钉在 **S64 暴露面**（小资产
   数 × top_n≥资产数 → 全截面发出含负强度——R4 闸门矩阵当时的缺口正是
   「fixtures 全用等权正强度信号」）上断言：双引擎的 gold_bt_signal_details
   /positions/fills/snapshot 表 ORDER BY 全键后逐行逐值一致。若 rust 侧
   sizing/提交态语义再漂移（或 detail 捕获点错位），本钉即红。

2. `test_snapshot_run_to_run_bit_identical`
   悬案二（snapshot 表 run-to-run 浮点漂移）实证边界：受控环境（同代码×
   同引擎×同进程）下不存在可复现漂移——历史观察归因于 era 引擎翻转
   （.env 注入链，A2 @24560f2 收敛）× S64。本钉把「同配置 run-to-run
   位级可复现」钉为期望不变式：同进程双跑，快照/明细表逐位一致。

先决条件自证（防空洞通过）：负强度暴露由「首个调仓日持仓资产数 < 资产
总数」锁定——default sizing 剔负后只持正强度资产；若未来 fixture 数据
漂移导致全正强度，该断言红，提示暴露面丢失而非静默退化。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.engine_rust import last_dispatch_status
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

N_ASSETS = 20
N_DAYS = 30
TOP_N = 50  # ≥ N_ASSETS：全截面发出，负强度必然进入 sizing
FEATURE_SET_VERSION = "c1_parity_pin"
INITIAL_CASH = Decimal("1_000_000")


def _synthetic_prices() -> pl.DataFrame:
    """与 det harness 同源的合成 OHLCV（种子 42；无停牌/无涨跌停击穿）。"""
    rng = np.random.default_rng(42)
    epoch = (date(2025, 1, 1) - date(1970, 1, 1)).days
    day_ords = np.arange(epoch, epoch + N_DAYS, dtype=np.int64)
    close = 5.0 + rng.random((N_DAYS, N_ASSETS)).cumsum(axis=0) * 0.05
    open_ = close * (1.0 + rng.random((N_DAYS, N_ASSETS)) * 0.002)
    high = np.maximum(open_, close) * 1.001
    low = np.minimum(open_, close) * 0.999
    volume = 1.0e6 + rng.random((N_DAYS, N_ASSETS)) * 1.0e6
    assets = np.array([f"SSE:{i:06d}" for i in range(N_ASSETS)])
    return pl.DataFrame(
        {
            "trade_date": pl.Series(np.repeat(day_ords, N_ASSETS)).cast(pl.Date),
            "asset_id": np.tile(assets, N_DAYS),
            "open": open_.ravel(),
            "high": high.ravel(),
            "low": low.ravel(),
            "close": close.ravel(),
            "volume": volume.ravel(),
            "amount": (volume * close).ravel(),
            "adj_factor": np.ones(N_DAYS * N_ASSETS, dtype=np.float64),
            "is_suspended": np.zeros(N_DAYS * N_ASSETS, dtype=bool),
        }
    )


def _synthetic_mf_factors(prices: pl.DataFrame, n_factors: int = 3) -> pl.DataFrame:
    """MF 因子长表（种子 43+k，与 det harness 同形）。"""
    parts = []
    for k in range(n_factors):
        rng = np.random.default_rng(43 + k)
        wide = prices.select(
            "asset_id",
            "trade_date",
            pl.Series(f"factor_{k}", rng.normal(0.0, 1.0, prices.height)),
        )
        parts.append(
            wide.unpivot(
                index=["asset_id", "trade_date"],
                on=[f"factor_{k}"],
                variable_name="factor_name",
                value_name="value",
            )
        )
    return pl.concat(parts)


def _make_catalog(tmp_path: Path, prices: pl.DataFrame, factors: pl.DataFrame, tag: str) -> Catalog:
    cat = Catalog(db_path=tmp_path / f"c1_pin_{tag}.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    conn = cat._get_conn()
    conn.register("_p", prices.with_columns(pl.lit("bench").alias("source")).to_arrow())
    conn.execute(
        "INSERT INTO silver_prices_1d "
        "(asset_id, trade_date, open, high, low, close, volume, amount, "
        "is_suspended, source) "
        "SELECT asset_id, trade_date, open, high, low, close, volume, amount, "
        "is_suspended, source FROM _p"
    )
    conn.unregister("_p")
    conn.register(
        "_f",
        factors.with_columns(pl.lit(FEATURE_SET_VERSION).alias("feature_set_version")).to_arrow(),
    )
    conn.execute(
        "INSERT INTO gold_factor_values "
        "(feature_set_version, factor_name, trade_date, asset_id, value) "
        "SELECT feature_set_version, factor_name, trade_date, asset_id, value FROM _f"
    )
    conn.unregister("_f")
    return cat


def _run_spec(prices: pl.DataFrame) -> BacktestRunSpec:
    start = prices["trade_date"].min()
    end = prices["trade_date"].max()
    assert isinstance(start, date) and isinstance(end, date)
    return BacktestRunSpec(
        dataset_version="v1",
        strategy_id="c1_pin_mf",
        strategy_type="MultiFactor",
        feature_set_version=FEATURE_SET_VERSION,
        sort_factor="factor_0",
        top_n=TOP_N,
        factor_weights={f"factor_{k}": round(0.2 + 0.1 * k, 2) for k in range(3)},
        start_date=start,
        end_date=end,
        initial_cash=INITIAL_CASH,
        rebalance_frequency="1w",
        random_seed=42,
    )


# 悬案一/二共同的可比面：落盘表 → 按 run 过滤 → ORDER BY 全键 → 逐行
# （浮点转 hex，位级比对意图显式化）。run_id/snapshot_id/fill_id 等
# 按 run 随机的列不选入可比列集。
def _hexified(frame: pl.DataFrame) -> list[list]:
    out = []
    for row in frame.iter_rows():
        out.append([v.hex() if isinstance(v, float) else v for v in row])
    return out


def _dump_run(cat: Catalog, run_id: str) -> dict[str, list[list]]:
    views = {
        "signal_details": (
            "SELECT trade_date, asset_id, score, rank, action, prev_weight, "
            "new_weight, factor_scores_json FROM gold_bt_signal_details "
            "WHERE run_id = $1 ORDER BY trade_date, asset_id"
        ),
        "positions": (
            "SELECT trade_date, asset_id, weight FROM gold_positions "
            "WHERE run_id = $1 ORDER BY trade_date, asset_id"
        ),
        "fills": (
            "SELECT trade_date, asset_id, side, qty, price, notional, "
            "commission, stamp_duty, slippage, total_cost FROM gold_fills "
            "WHERE run_id = $1 ORDER BY trade_date, asset_id, side"
        ),
        "portfolio_snapshots": (
            "SELECT trade_date, cash, nav, portfolio_return, positions_count, "
            "gross_exposure, net_exposure FROM gold_portfolio_snapshots "
            "WHERE run_id = $1 ORDER BY trade_date"
        ),
        "risk_snapshots": (
            "SELECT snapshot_ts, gross_leverage, net_leverage, beta, "
            "drawdown, var_95, cvar_95 FROM gold_risk_snapshots "
            "WHERE run_id = $1 ORDER BY snapshot_ts"
        ),
        "risk_rolling": (
            'SELECT trade_date, "window", rolling_var, rolling_cvar, '
            "rolling_vol, rolling_sharpe, rolling_beta FROM gold_risk_rolling "
            'WHERE run_id = $1 ORDER BY trade_date, "window"'
        ),
    }
    out: dict[str, list[list]] = {}
    for name, sql in views.items():
        out[name] = _hexified(cat.query(sql, [run_id]))
    return out


@pytest.fixture()
def c1_catalog(tmp_path: Path) -> Catalog:
    prices = _synthetic_prices()
    factors = _synthetic_mf_factors(prices)
    return _make_catalog(tmp_path, prices, factors, "shared")


def _assert_negative_strength_exposure(cat: Catalog, run_id: str) -> None:
    """S64 暴露面先决条件：default sizing 剔负 → 首个有持仓日的持仓资产数
    < 资产总数（若全正强度则 =N_ASSETS，本钉退化为无暴露面 → 显式红）。"""
    first_held = cat.query(
        "SELECT trade_date, COUNT(DISTINCT asset_id) AS n FROM gold_positions "
        "WHERE run_id = $1 GROUP BY trade_date ORDER BY trade_date LIMIT 1",
        [run_id],
    )
    assert first_held.height >= 1, "fixture 未产生任何持仓——暴露面自证失败"
    n_held = int(first_held["n"][0])
    assert n_held < N_ASSETS, (
        f"首个持仓日持有了全部 {N_ASSETS} 个资产——负强度暴露面丢失"
        "（fixture 数据漂移？），本 parity 钉对 S64 类分歧失去鉴别力"
    )


class TestCrossEngineSignalDetailsParity:
    """悬案一回归钉：S64 暴露面上的双引擎落盘表位级一致。"""

    def test_signal_details_cross_engine_bit_identical(
        self,
        c1_catalog: Catalog,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pytest.importorskip(
            "cquant_py",
            reason="rust 扩展未构建——双引擎 parity 钉需要 cquant_py",
        )
        prices = _synthetic_prices()

        monkeypatch.setenv("CQUANT_RUST_ENGINE", "")  # 空串双效：dotenv 不覆写 + 判否
        run_py = self._run(c1_catalog, prices)
        assert last_dispatch_status() == "off", "python 路径被静默路由到 rust"

        monkeypatch.setenv("CQUANT_RUST_ENGINE", "1")
        run_rust = self._run(c1_catalog, prices)
        assert last_dispatch_status() == "rust", "rust 路径静默回退 python——本钉将空洞通过（G5）"
        assert run_py != run_rust

        _assert_negative_strength_exposure(c1_catalog, run_py)

        dump_py = _dump_run(c1_catalog, run_py)
        dump_rust = _dump_run(c1_catalog, run_rust)
        for name in dump_py:
            assert dump_py[name] == dump_rust[name], (
                f"跨引擎落盘表 {name} 不一致（悬案一回归：S64 sizing/提交态/"
                "detail 捕获语义分歧）——逐行 hex 对照见 dump"
            )

    @staticmethod
    def _run(cat: Catalog, prices: pl.DataFrame) -> str:
        return BacktestRunner(cat).run(_run_spec(prices))


class TestRunToRunDeterminism:
    """悬案二回归钉：同配置 run-to-run 落盘表位级可复现。"""

    def test_snapshot_run_to_run_bit_identical(
        self,
        c1_catalog: Catalog,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CQUANT_RUST_ENGINE", "")
        prices = _synthetic_prices()
        run_a = BacktestRunner(c1_catalog).run(_run_spec(prices))
        assert last_dispatch_status() == "off"
        run_b = BacktestRunner(c1_catalog).run(_run_spec(prices))
        assert last_dispatch_status() == "off"
        assert run_a != run_b, "两次 run 必须是独立 run_id"

        dump_a = _dump_run(c1_catalog, run_a)
        dump_b = _dump_run(c1_catalog, run_b)
        for name in dump_a:
            assert dump_a[name] == dump_b[name], (
                f"同配置双跑落盘表 {name} 漂移（悬案二不变式破坏：run-to-run 必须位级可复现）"
            )
