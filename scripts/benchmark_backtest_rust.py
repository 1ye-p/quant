#!/usr/bin/env python3
"""Rust 引擎路径确定性基准（R3-P4）——真实装配分段计时 + det 基线门禁。

背景（docs/research/2026-12-10-r3-migration-assessment.md §5）：R2 之后
rust 路径无 canonical det 基线——r1/r2 bench 是双引擎对照型 harness，
不是冻结参照。本脚本把 rust 路径的分段（数据载入 / 信号预计算 /
rust kernel / 持久化）以**真实 BacktestRunner.run 装配**（非代理路径）
固定下来，作为防回归锚点：

- 合成数据（固定种子）→ 临时 DuckDB catalog（silver_prices_1d +
  gold_factor_values，Arrow 批量载入）；
- ``CQUANT_RUST_ENGINE=1`` 强制 rust 路径，跑完整 ``BacktestRunner.run``
  （StaticTopN top50 周频——确定性因子排序信号形状）；
- 分段计时（基准侧 monkeypatch，引擎本体零改动）：
  load_prices / signal_ctx（_generate_day_signals）/ rust_kernel
  （cquant_py.engine_loop）/ persist（逐 _persist_* 方法，含 R3-P0 批量写）；
- dispatch 非 rust 即 exit 1（G5：不许 python 静默回退污染 rust 基线）；
- 门禁：对照 canonical 基线 ``configs/benchmarks/baseline/
  backtest_rust_det.json``（发现顺序见 bench_common.py），run wall 与
  各分段 wall 回归 > 30% → exit 1。

用法::

    python scripts/benchmark_backtest_rust.py                 # 默认 500x250 + 5000x500
    python scripts/benchmark_backtest_rust.py --dims 500x250 --no-gate
    python scripts/benchmark_backtest_rust.py --tag r3p4_refresh   # 刷新基线候选
    python scripts/benchmark_backtest_rust.py --strategy MultiFactor --mf-factors 5

R3-P2：``--strategy MultiFactor`` 增设 MF 专项口径（canonical 门禁仍以
StaticTopN 为准，MF 模式只测量不判定）。分段增补 ``strategy_pure``
（MultiFactorStrategy.generate_signals 全调用累计——报告 §2.2「策略纯
计算」列口径）与 ``features_precompute``（R3-P2 预计算段，存在时）。

刷新锚点：全量跑后把 JSON 覆盖 canonical 文件并提交（同 backtest_det）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import date
from decimal import Decimal
from pathlib import Path

import numpy as np
import polars as pl

# 当作为仓库脚本运行时，确保可导入 cquant 包。
if __package__ in (None, ""):
    _repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(_repo_root / "python"))

from cquant.backtest_vector.engine import VectorBacktestEngine  # noqa: E402
from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_common import (  # noqa: E402
    DEFAULT_THRESHOLD_PCT,
    evaluate_wall_gate,
    find_baseline,
    load_baseline,
    print_gate_report,
)

logger = logging.getLogger("benchmark_backtest_rust")

DEFAULT_DIMS: list[tuple[int, int]] = [(500, 250), (5000, 500)]

TOP_N = 50
INITIAL_CASH = Decimal("10_000_000")
FEATURE_SET_VERSION = "bench_rust_det"

_PERSIST_METHODS = (
    "_persist_run", "_persist_signals", "_persist_fills", "_persist_positions",
    "_persist_signal_details", "_persist_rolling_risk_metrics",
    "_persist_drawdown_periods", "_persist_portfolio_snapshots",
    "_persist_risk_snapshots", "_persist_regime_scale_history",
    "_persist_risk_policy_states", "_persist_pretrade_decisions",
)


def _build_synthetic_prices(n_assets: int, n_days: int) -> pl.DataFrame:
    """合成 OHLCV 长表（种子 42，与 r2_engine_bench 同一生成器形状）。"""
    rng = np.random.default_rng(42)
    epoch = (date(2025, 1, 1) - date(1970, 1, 1)).days
    day_ords = np.arange(epoch, epoch + n_days, dtype=np.int64)
    close = 5.0 + rng.random((n_days, n_assets)).cumsum(axis=0) * 0.05
    open_ = close * (1.0 + rng.random((n_days, n_assets)) * 0.002)
    high = np.maximum(open_, close) * 1.001
    low = np.minimum(open_, close) * 0.999
    volume = 1.0e6 + rng.random((n_days, n_assets)) * 1.0e6
    assets = np.array([f"SSE:{i:06d}" for i in range(n_assets)])
    return pl.DataFrame({
        "trade_date": pl.Series(np.repeat(day_ords, n_assets)).cast(pl.Date),
        "asset_id": np.tile(assets, n_days),
        "open": open_.ravel(),
        "high": high.ravel(),
        "low": low.ravel(),
        "close": close.ravel(),
        "volume": volume.ravel(),
        "amount": (volume * close).ravel(),
        "adj_factor": np.ones(n_days * n_assets, dtype=np.float64),
        "is_suspended": np.zeros(n_days * n_assets, dtype=bool),
    })


def _build_synthetic_factors(prices: pl.DataFrame) -> pl.DataFrame:
    """单因子长表（种子 43）——StaticTopN 排序信号面。"""
    rng = np.random.default_rng(43)
    wide = prices.select(
        "asset_id", "trade_date",
        pl.Series("ret_20d", rng.normal(0.02, 0.05, prices.height)),
    )
    return wide.unpivot(
        index=["asset_id", "trade_date"], on=["ret_20d"],
        variable_name="factor_name", value_name="value",
    )


def _build_synthetic_mf_factors(prices: pl.DataFrame, n_factors: int) -> pl.DataFrame:
    """多因子长表（种子 43+k）——MultiFactor 打分信号面（R3-P2 专项口径）。

    因子列 ``factor_0..factor_{n-1}`` 各自独立种子，保证确定性。与
    StaticTopN 生成器互不影响（canonical 基线数据面零改动）。
    """
    parts = []
    for k in range(n_factors):
        rng = np.random.default_rng(43 + k)
        wide = prices.select(
            "asset_id", "trade_date",
            pl.Series(f"factor_{k}", rng.normal(0.0, 1.0, prices.height)),
        )
        parts.append(
            wide.unpivot(
                index=["asset_id", "trade_date"], on=[f"factor_{k}"],
                variable_name="factor_name", value_name="value",
            )
        )
    return pl.concat(parts)


def _make_catalog(tmp_dir: Path, n_assets: int, n_days: int,
                  prices: pl.DataFrame, factors: pl.DataFrame) -> object:
    """临时 on-disk catalog：DDL + Arrow 批量载入价格与因子（每维度独立库）。"""
    from cquant.datahub.catalog import Catalog

    repo_root = Path(__file__).resolve().parents[1]
    cat = Catalog(
        db_path=tmp_dir / f"bench_rust_det_{n_assets}x{n_days}.duckdb",
        repo_root=repo_root,
    )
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
        factors.with_columns(
            pl.lit(FEATURE_SET_VERSION).alias("feature_set_version")
        ).to_arrow(),
    )
    conn.execute(
        "INSERT INTO gold_factor_values "
        "(feature_set_version, factor_name, trade_date, asset_id, value) "
        "SELECT feature_set_version, factor_name, trade_date, asset_id, value FROM _f"
    )
    conn.unregister("_f")
    return cat


class _StageClock:
    """基准侧计时包装（进程内 monkeypatch，生产代码零改动）。"""

    def __init__(self) -> None:
        self.totals: dict[str, float] = {}

    def wrap(self, obj: object, attr: str, stage: str) -> None:
        import inspect

        orig = getattr(obj, attr)
        is_static = isinstance(inspect.getattr_static(obj, attr), staticmethod)
        clock = self

        def wrapper(*a: object, **kw: object) -> object:
            t0 = time.perf_counter()
            try:
                return orig(*a, **kw)
            finally:
                clock.totals[stage] = clock.totals.get(stage, 0.0) + time.perf_counter() - t0

        # staticmethod 经类访问得到裸函数；setattr 普通函数会被实例绑定
        # 多传一个 self —— 用 staticmethod 包装保持调用形状（R3-P2：
        # _precompute_features_ctx 是 staticmethod）。
        setattr(obj, attr, staticmethod(wrapper) if is_static else wrapper)


def benchmark_dim(
    n_assets: int, n_days: int, tmp_dir: Path,
    strategy: str = "StaticTopN", mf_factors: int = 5,
) -> dict:
    """真实装配跑一维：rust 强制，分段计时，返回指标字典。"""
    from cquant.backtest_vector.engine_rust import last_dispatch_status

    prices = _build_synthetic_prices(n_assets, n_days)
    if strategy == "MultiFactor":
        factors = _build_synthetic_mf_factors(prices, mf_factors)
        factor_weights = {f"factor_{k}": round(0.1 + 0.15 * k, 2) for k in range(mf_factors)}
        strategy_id = f"bench_rust_det_mf{mf_factors}_top{TOP_N}"
    else:
        factors = _build_synthetic_factors(prices)
        factor_weights = None
        strategy_id = f"bench_rust_det_top{TOP_N}"
    cat = _make_catalog(tmp_dir, n_assets, n_days, prices, factors)
    runner = BacktestRunner(cat)

    clock = _StageClock()
    clock.wrap(runner, "_load_prices", "load_prices")
    for m in _PERSIST_METHODS:
        clock.wrap(runner, m, f"persist::{m}")
    import cquant_py

    orig_loop = cquant_py.engine_loop
    orig_sig = VectorBacktestEngine._generate_day_signals
    clock.wrap(cquant_py, "engine_loop", "rust_kernel")
    clock.wrap(VectorBacktestEngine, "_generate_day_signals", "signal_ctx")
    # R3-P2 MF 专项分段：策略纯计算（generate_signals 全调用累计）与
    # features 预计算段（方法存在时——改造前后同一脚本可跑）。
    orig_pure = None
    if strategy == "MultiFactor":
        from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy

        orig_pure = MultiFactorStrategy.generate_signals
        clock.wrap(MultiFactorStrategy, "generate_signals", "strategy_pure")
    orig_fpre = getattr_static_fpre = None
    import inspect as _inspect

    if hasattr(VectorBacktestEngine, "_precompute_features_ctx"):
        orig_fpre = VectorBacktestEngine._precompute_features_ctx
        getattr_static_fpre = _inspect.getattr_static(
            VectorBacktestEngine, "_precompute_features_ctx")
        clock.wrap(
            VectorBacktestEngine, "_precompute_features_ctx", "features_precompute")

    spec = BacktestRunSpec(
        dataset_version="v1",
        strategy_id=strategy_id,
        strategy_type=strategy,
        feature_set_version=FEATURE_SET_VERSION,
        sort_factor="ret_20d",
        top_n=TOP_N,
        factor_weights=factor_weights,
        start_date=prices["trade_date"].min(),
        end_date=prices["trade_date"].max(),
        initial_cash=INITIAL_CASH,
        rebalance_frequency="1w",
    )
    try:
        t0 = time.perf_counter()
        run_id = runner.run(spec)
        wall = time.perf_counter() - t0
    finally:
        cquant_py.engine_loop = orig_loop
        VectorBacktestEngine._generate_day_signals = orig_sig
        if orig_pure is not None:
            from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy

            MultiFactorStrategy.generate_signals = orig_pure
        if orig_fpre is not None:
            # staticmethod 还原：getattr 得到的是裸函数，直接 setattr 会
            # 变成实例方法（多绑一个 self）——按原描述符类型还原。
            VectorBacktestEngine._precompute_features_ctx = getattr_static_fpre

    dispatch = last_dispatch_status()
    if dispatch != "rust":  # G5：rust 基线不许被 python 静默回退污染
        raise RuntimeError(
            f"rust dispatch expected but got '{dispatch}' — rust det 基线失效"
        )

    counts = {
        t: cat.query(f"SELECT COUNT(*) AS n FROM {t}").item(0, "n")
        for t in ("gold_signals", "gold_fills", "gold_positions",
                  "gold_portfolio_snapshots", "gold_risk_snapshots")
    }
    cat.close()

    persist_total = sum(v for k, v in clock.totals.items() if k.startswith("persist::"))
    stages = {
        "load_prices": round(clock.totals.get("load_prices", 0.0), 4),
        "signal_ctx": round(clock.totals.get("signal_ctx", 0.0), 4),
        "rust_kernel": round(clock.totals.get("rust_kernel", 0.0), 4),
        "persist_total": round(persist_total, 4),
    }
    if strategy == "MultiFactor":
        stages["strategy_pure"] = round(clock.totals.get("strategy_pure", 0.0), 4)
    if orig_fpre is not None:
        stages["features_precompute"] = round(
            clock.totals.get("features_precompute", 0.0), 4)
    return {
        "universe_size": n_assets,
        "n_days": n_days,
        "strategy": strategy,
        "mf_factors": mf_factors if strategy == "MultiFactor" else None,
        "run_id": run_id,
        "wall_s": round(wall, 4),
        "dispatch": dispatch,
        "stages_s": stages,
        "persist_breakdown_s": {
            k.split("::")[1]: round(v, 4)
            for k, v in sorted(clock.totals.items()) if k.startswith("persist::")
        },
        "row_counts": counts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dims", nargs="+", metavar="UxD",
        help=f"测量维度（默认：{' '.join(f'{u}x{d}' for u, d in DEFAULT_DIMS)}）。",
    )
    parser.add_argument("--out", metavar="PATH", help="完整 JSON 报告路径。")
    parser.add_argument(
        "--tag", default="rust_det",
        help="默认输出文件名标签：artifacts/benchmarks/{date}_{tag}.json。",
    )
    parser.add_argument(
        "--baseline", metavar="PATH",
        help="显式基线 JSON（默认 canonical backtest_rust_det.json）。",
    )
    parser.add_argument(
        "--threshold", type=float, default=DEFAULT_THRESHOLD_PCT,
        help=f"wall 回归拦截阈值百分比（默认 {DEFAULT_THRESHOLD_PCT:.0f}%）。",
    )
    parser.add_argument("--no-gate", action="store_true", help="只测量不判定。")
    parser.add_argument(
        "--strategy", default="StaticTopN", choices=["StaticTopN", "MultiFactor"],
        help="基准策略（默认 StaticTopN=canonical 门禁口径；MultiFactor=R3-P2 "
             "专项测量，不判定）。",
    )
    parser.add_argument(
        "--mf-factors", type=int, default=5,
        help="MultiFactor 合成因子数（默认 5，仅 --strategy MultiFactor 生效）。",
    )
    args = parser.parse_args(argv)
    if args.strategy != "StaticTopN" and args.tag == "rust_det":
        args.tag = f"rust_det_mf{args.mf_factors}"

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    dims = DEFAULT_DIMS
    if args.dims:
        parsed = []
        for tok in args.dims:
            u, d = tok.lower().split("x", 1)
            parsed.append((int(u), int(d)))
        dims = parsed

    if args.strategy != "StaticTopN" and not args.no_gate:
        print("[GATE] 非 canonical 策略模式（%s）——只测量，跳过基线判定。"
              % args.strategy)
        args.no_gate = True

    baseline_path = None
    if not args.no_gate:
        try:
            baseline_path = find_baseline("backtest_rust", args.baseline)
        except FileNotFoundError as exc:
            print(f"[GATE] {exc}")
            return 1

    os.environ["CQUANT_RUST_ENGINE"] = "1"
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="cquant_rust_det_") as td:
        tmp_dir = Path(td)
        for n_assets, n_days in dims:
            print(f"  → {n_assets}x{n_days} ...", flush=True)
            res = benchmark_dim(
                n_assets, n_days, tmp_dir,
                strategy=args.strategy, mf_factors=args.mf_factors,
            )
            results.append(res)
            s = res["stages_s"]
            extra = ""
            if "strategy_pure" in s:
                extra += f" pure={s['strategy_pure']:.3f}s"
            if "features_precompute" in s:
                extra += f" fpre={s['features_precompute']:.3f}s"
            print(
                f"      wall={res['wall_s']:.3f}s load={s['load_prices']:.3f}s "
                f"signal_ctx={s['signal_ctx']:.3f}s kernel={s['rust_kernel']:.3f}s "
                f"persist={s['persist_total']:.3f}s{extra} "
                f"(fills={res['row_counts']['gold_fills']} "
                f"signals={res['row_counts']['gold_signals']})"
            )

    from datetime import date as _date

    out_path = Path(args.out) if args.out else (
        Path("artifacts/benchmarks") / f"{_date.today().isoformat()}_{args.tag}.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "description": "rust 引擎路径 det 基准（真实装配分段计时，R3-P4）",
                "top_n": TOP_N,
                "seed": 42,
                "strategy": args.strategy,
                "mf_factors": args.mf_factors if args.strategy == "MultiFactor" else None,
                "results": results,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"JSON 报告已写入：{out_path}")

    if args.no_gate:
        print("[GATE] --no-gate：跳过回归判定。")
        return 0
    if baseline_path is None:
        print_gate_report(True, [], None, args.threshold)
        return 0

    baseline = load_baseline(baseline_path)
    baseline_results = baseline.get("results", [])

    def _dim_key(e: dict) -> tuple:
        return (e["universe_size"], e["n_days"])

    gates: list[tuple[str, bool, list[str]]] = [
        ("run wall", *evaluate_wall_gate(
            results, baseline_results, _dim_key, lambda e: e["wall_s"], args.threshold)),
        # 分段门禁带 0.3s 下限：亚秒级分段在共享 runner 上抖动 ±20-30%，
        # 低于下限只记录不拦截（500x250 的 kernel/signal_ctx 段以此豁免，
        # 5000x500 各段均在门禁内）。
        ("signal_ctx wall", *evaluate_wall_gate(
            results, baseline_results, _dim_key,
            lambda e: e["stages_s"]["signal_ctx"], args.threshold,
            min_gate_value=0.3)),
        ("rust_kernel wall", *evaluate_wall_gate(
            results, baseline_results, _dim_key,
            lambda e: e["stages_s"]["rust_kernel"], args.threshold,
            min_gate_value=0.3)),
        ("persist wall", *evaluate_wall_gate(
            results, baseline_results, _dim_key,
            lambda e: e["stages_s"]["persist_total"], args.threshold,
            min_gate_value=0.3)),
    ]
    passed = True
    for label, ok, msgs in gates:
        print(f"\n[{label} 门禁]")
        print_gate_report(ok, msgs, baseline_path, args.threshold)
        passed = passed and ok
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
