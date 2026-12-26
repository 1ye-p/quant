#!/usr/bin/env python3
"""C1 正确性悬案判别探针（docs/plans/2026-12-23-c1-correctness-investigations.md）。

悬案一：gold_bt_signal_details python↔rust 跨引擎「同值集分布在不同资产」
悬案二：snapshot 级表 run-to-run 浮点漂移

方法：真实 BacktestRunner.run 装配（非代理路径；数据生成器与 det harness
同源同种子 42/43+k）→ 临时 catalog → 落盘后按 run 过滤 + 全键 ORDER BY
dump 可比内容（浮点 float.hex 全精度 + 每表 sha256 digest）。进程环境
（引擎 / PYTHONHASHSEED / POLARS_MAX_THREADS）由调用方控制——本脚本只做
「跑一次 + dump 一次」，判别力来自矩阵设计。

用法（判别矩阵示例见任务卡「结果」节）::

    # 今日代码，双引擎对照（固定环境）
    PYTHONHASHSEED=0 POLARS_MAX_THREADS=12 python scripts/c1_cross_engine_probe.py \\
        run --out-dir /tmp/c1/rust_a --engine rust --strategy MultiFactor
    PYTHONHASHSEED=0 POLARS_MAX_THREADS=12 python scripts/c1_cross_engine_probe.py \\
        run --out-dir /tmp/c1/py_a --engine python --strategy MultiFactor
    python scripts/c1_cross_engine_probe.py compare --a /tmp/c1/py_a/run0.json \\
        --b /tmp/c1/rust_a/run0.json

    # era 复现（悬案一决定性实验）：旧 Python 代码 + 旧内核 wheel
    git archive b3633bf | tar -x -C /tmp/c1_era && mkdir -p /tmp/c1_era/scripts \\
        && cp scripts/c1_cross_engine_probe.py /tmp/c1_era/scripts/
    git -C rust checkout 7a9686e && conda run -n cQuanty maturin build --release \\
        --manifest-path rust/crates/cquant-py/Cargo.toml
    <cQuanty python> -m venv --system-site-packages /tmp/c1_eraenv \\
        && /tmp/c1_eraenv/bin/pip install rust/target/wheels/cquant_py-*.whl
    cd /tmp/c1_era && PYTHONHASHSEED=0 POLARS_MAX_THREADS=12 \\
        /tmp/c1_eraenv/bin/python scripts/c1_cross_engine_probe.py run \\
        --out-dir /tmp/c1/era_mf20_rust --engine rust --strategy MultiFactor \\
        --dims 20x60
    # 完成后恢复子模块指针：git -C rust checkout 0b6cc42

结论存档：era（b3633bf + 内核 7a9686e）× MF 20×60（负强度）下 rust vs
python 的 signal_details 分解为纯 prev_weight/new_weight 数值差（S64 特征）；
今日代码全矩阵位级一致。回归钉见
python/tests/unit/test_c1_persisted_table_parity.py。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "python"))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

# det harness 同源数据生成器（种子 42/43+k，形状一致）。
# import-not-found：mypy_path=python 不含 scripts/（CI mypy 范围=python/cquant，
# 与 benchmark_backtest_rust 自身的 bench_common 导入同款环境性误报）。
from benchmark_backtest_rust import (  # type: ignore[import-not-found]  # noqa: E402
    FEATURE_SET_VERSION,
    TOP_N,
    _build_synthetic_prices,
    _make_catalog,
)

try:  # era harness（b3633bf）无 MF 生成器——DSL 口径不需要
    from benchmark_backtest_rust import (  # noqa: E402
        _build_synthetic_factors,
        _build_synthetic_mf_factors,
    )
except ImportError:  # pragma: no cover
    import numpy as _np

    def _build_synthetic_factors(prices: pl.DataFrame) -> pl.DataFrame:
        rng = _np.random.default_rng(43)
        wide = prices.select(
            "asset_id",
            "trade_date",
            pl.Series("ret_20d", rng.normal(0.02, 0.05, prices.height)),
        )
        return wide.unpivot(
            index=["asset_id", "trade_date"],
            on=["ret_20d"],
            variable_name="factor_name",
            value_name="value",
        )

    def _build_synthetic_mf_factors(
        prices: pl.DataFrame,
        n_factors: int,
    ) -> pl.DataFrame:
        parts = []
        for k in range(n_factors):
            rng = _np.random.default_rng(43 + k)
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


from cquant.backtest_vector.run import BacktestRunner, BacktestRunSpec  # noqa: E402

if TYPE_CHECKING:
    from cquant.datahub.catalog import Catalog

DSL_CFG = {
    "name": "c1_probe_dsl",
    "universe": "all",
    "frequency": "daily",
    "score": [{"factor": "ret_20d", "weight": 1.0}],
    "position": {"method": "equal_weight", "params": {}, "constraints": {}},
    "risk": [],
}


# ── dump：按 run 过滤 + 全键 ORDER BY + float.hex 全精度 ────────────────────


def _hexify(v: object) -> object:
    if v is None:
        return None
    if isinstance(v, float):
        return v.hex()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    return v


def _dump_table(cat: Catalog, sql: str) -> list[list]:
    frame = cat.query(sql)
    return [[_hexify(v) for v in row] for row in frame.iter_rows()]


_TABLES: dict[str, str] = {
    "signal_details": (
        "SELECT trade_date, asset_id, score, rank, action, prev_weight, "
        "new_weight, factor_scores_json FROM gold_bt_signal_details "
        "ORDER BY trade_date, asset_id"
    ),
    "positions": (
        "SELECT trade_date, asset_id, weight FROM gold_positions ORDER BY trade_date, asset_id"
    ),
    "signals": (
        "SELECT trade_date, asset_id, signal, direction, target_weight "
        "FROM gold_signals ORDER BY trade_date, asset_id"
    ),
    "fills": (
        "SELECT trade_date, asset_id, side, qty, price, notional, commission, "
        "stamp_duty, slippage, total_cost, raw_close FROM gold_fills "
        "ORDER BY trade_date, asset_id, side"
    ),
    "portfolio_snapshots": (
        "SELECT trade_date, cash, nav, portfolio_return, positions_count, "
        "gross_exposure, net_exposure FROM gold_portfolio_snapshots "
        "ORDER BY trade_date"
    ),
    "risk_snapshots": (
        "SELECT snapshot_ts, gross_leverage, net_leverage, beta, drawdown, "
        "var_95, cvar_95 FROM gold_risk_snapshots ORDER BY snapshot_ts"
    ),
    "risk_rolling": (
        'SELECT trade_date, "window", rolling_var, rolling_cvar, rolling_vol, '
        "rolling_sharpe, rolling_beta FROM gold_risk_rolling "
        'ORDER BY trade_date, "window"'
    ),
    "drawdown_periods": (
        "SELECT start_date, trough_date, recovery_date, underwater_days, "
        "max_drawdown FROM gold_drawdown_periods "
        "ORDER BY start_date, trough_date"
    ),
}


def _dump_run(cat: Catalog, run_id: str) -> dict:
    """每个 run 独立临时库，dump 不需 run 过滤；digest 供矩阵快速对照。"""
    out: dict = {"run_id": run_id, "tables": {}, "digests": {}}
    for name, sql in _TABLES.items():
        try:
            rows = _dump_table(cat, sql)
        except Exception as exc:  # G5：dump 失败显式留痕，不静默吞
            out["tables"][name] = {"__error__": str(exc)}
            out["digests"][name] = "ERROR"
            continue
        out["tables"][name] = rows
        canon = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
        out["digests"][name] = hashlib.sha256(canon.encode()).hexdigest()[:16]
    try:
        metrics = cat.query(
            "SELECT aggregated_metrics_json FROM gold_backtest_runs WHERE run_id = $1",
            [run_id],
        )
        mj = metrics["aggregated_metrics_json"][0] if metrics.height else None
        if isinstance(mj, str):
            # 规范化 JSON 键序（DuckDB JSON 列往返可能变序）
            mj = json.dumps(json.loads(mj), sort_keys=True)
    except Exception as exc:  # 同表级错误记录模式（安全审查加固）
        mj = {"__error__": str(exc)}
    out["aggregated_metrics_json"] = mj
    return out


# ── run：真实装配 N 次（同进程 run-to-run 判别用 --runs>1）────────────────


def do_run(args: argparse.Namespace) -> None:
    from cquant.backtest_vector.engine_rust import last_dispatch_status

    n_assets, n_days = (int(x) for x in args.dims.split("x"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    # 安全审查加固：清理陈旧 run*.json——防崩溃残留旧 dump 被后续 compare 误用
    for stale in out_dir.glob("run*.json"):
        stale.unlink()

    for run_idx in range(args.runs):
        prices = _build_synthetic_prices(n_assets, n_days)
        if args.strategy == "MultiFactor":
            factors = _build_synthetic_mf_factors(prices, args.mf_factors)
            factor_weights = {
                f"factor_{k}": round(0.1 + 0.15 * k, 2) for k in range(args.mf_factors)
            }
            strategy_id = f"c1_mf{args.mf_factors}_top{TOP_N}"
            strategy_type = "MultiFactor"
        else:
            factors = _build_synthetic_factors(prices)
            factor_weights = None
            strategy_id = "c1_probe_dsl"
            strategy_type = "DSL"
        with tempfile.TemporaryDirectory(dir=out_dir, prefix="cat_") as td:
            cat = _make_catalog(Path(td), n_assets, n_days, prices, factors)
            runner = BacktestRunner(cat)
            risk_policies = []
            if args.risk:
                from cquant.riskguard.policies.drawdown_breaker import (
                    DrawdownBreakerPolicy,
                )
                from cquant.riskguard.policies.stop_loss import FixedStopLossPolicy

                risk_policies = [
                    DrawdownBreakerPolicy(max_drawdown=0.45),
                    FixedStopLossPolicy(stop_pct=0.40),
                ]
            spec = BacktestRunSpec(
                dataset_version="v1",
                strategy_id=strategy_id,
                strategy_type=strategy_type,
                dsl_spec=dict(DSL_CFG) if strategy_type == "DSL" else {},
                feature_set_version=FEATURE_SET_VERSION,
                sort_factor="ret_20d",
                top_n=TOP_N,
                factor_weights=factor_weights,
                start_date=prices["trade_date"].min(),
                end_date=prices["trade_date"].max(),
                initial_cash=Decimal("10_000_000"),
                rebalance_frequency="1w",
                risk_policies=risk_policies,
                random_seed=42,
            )
            run_id = runner.run(spec)
            try:
                dump = _dump_run(cat, run_id)
                dump["dispatch"] = last_dispatch_status()
                dump["engine_arg"] = args.engine
                dump["pid"] = os.getpid()
                path = out_dir / f"run{run_idx}.json"
                path.write_text(json.dumps(dump, indent=1, sort_keys=True))
                print(
                    f"[run{run_idx}] engine={dump['dispatch']} pid={dump['pid']} "
                    f"run_id={run_id} "
                    f"rows(sd)={len(dump['tables'].get('signal_details', []))}"
                )
                print(f"  digests: {json.dumps(dump['digests'], sort_keys=True)}")
            finally:
                cat.close()


# ── compare：digest + 逐键/逐列分类 ────────────────────────────────────────


def _load(path: str) -> dict:
    return json.loads(Path(path).read_text())


def _rows(dump: dict, table: str) -> tuple[list, str | None]:
    """Fail-closed（CWE-636 加固）：错误 dump 显式上报，不映射为空表——
    否则双侧皆错时 []==[] 会误判 IDENTICAL（假绿），恰是校验工具最不可
    接受的失败模式。表键缺失同样视为错误（残缺 dump 不得静默通过）。"""
    t = dump["tables"].get(table)
    if t is None:
        return [], f"table {table!r} missing from dump"
    if isinstance(t, dict):
        return [], str(t.get("__error__", "unknown dump error"))
    return t, None


def _cell_diff(a: object, b: object) -> str | None:
    """两单元格差异描述；浮点给出相对距离。"""
    if a == b:
        return None
    if isinstance(a, str) and isinstance(b, str) and a.startswith("0x") and b.startswith("0x"):
        fa, fb = float.fromhex(a), float.fromhex(b)
        if fa == fb:
            return None
        rel = abs(fa - fb) / max(abs(fa), abs(fb), 1e-300)
        return f"float rel={rel:.3e} ({a} vs {b})"
    return f"{a} vs {b}"


def _compare_table(name: str, cols: list[str], ra: list[list], rb: list[list]) -> dict:
    rep: dict = {"table": name, "rows_a": len(ra), "rows_b": len(rb)}
    if ra == rb:
        rep["verdict"] = "IDENTICAL"
        return rep
    rep["verdict"] = "DIFF"
    ka = [tuple(r[:2]) for r in ra]
    kb = [tuple(r[:2]) for r in rb]
    rep["key_multiset_equal"] = sorted(ka) == sorted(kb)
    rep["row_order_equal"] = ka == kb
    da = {k: r for k, r in zip(ka, ra, strict=False)}
    db = {k: r for k, r in zip(kb, rb, strict=False)}
    rep["only_in_a"] = len(set(da) - set(db))
    rep["only_in_b"] = len(set(db) - set(da))
    field_diffs: dict[str, int] = {c: 0 for c in cols}
    examples: list[str] = []
    for k in sorted(set(da) & set(db)):
        for j, c in enumerate(cols):
            d = _cell_diff(da[k][j], db[k][j])
            if d:
                field_diffs[c] += 1
                if len(examples) < 12:
                    examples.append(f"{k}.{c}: {d}")
    rep["field_diff_counts"] = {c: n for c, n in field_diffs.items() if n}
    rep["examples"] = examples
    if name == "signal_details":
        # 悬案一专属分类：值集 vs 资产归属
        idx = {c: i for i, c in enumerate(cols)}
        rep["score_multiset_equal"] = sorted(r[idx["score"]] for r in ra) == sorted(
            r[idx["score"]] for r in rb
        )
        rep["action_multiset_equal"] = sorted(r[idx["action"]] for r in ra) == sorted(
            r[idx["action"]] for r in rb
        )
        rep["asset_score_pairs_equal"] = sorted(
            (r[idx["asset_id"]], r[idx["score"]]) for r in ra
        ) == sorted((r[idx["asset_id"]], r[idx["score"]]) for r in rb)
        by_day_a: dict[str, list[tuple[str, str]]] = {}
        by_day_b: dict[str, list[tuple[str, str]]] = {}
        for r in ra:
            by_day_a.setdefault(r[0], []).append((r[idx["asset_id"]], r[idx["action"]]))
        for r in rb:
            by_day_b.setdefault(r[0], []).append((r[idx["asset_id"]], r[idx["action"]]))
        displaced = [
            d
            for d in sorted(set(by_day_a) & set(by_day_b))
            if sorted(by_day_a[d]) != sorted(by_day_b[d])
        ]
        rep["days_with_action_displacement"] = len(displaced)
        rep["displaced_days_sample"] = displaced[:8]
    return rep


_COLS: dict[str, list[str]] = {
    "signal_details": [
        "trade_date",
        "asset_id",
        "score",
        "rank",
        "action",
        "prev_weight",
        "new_weight",
        "factor_scores_json",
    ],
    "positions": ["trade_date", "asset_id", "weight"],
    "signals": ["trade_date", "asset_id", "signal", "direction", "target_weight"],
    "fills": [
        "trade_date",
        "asset_id",
        "side",
        "qty",
        "price",
        "notional",
        "commission",
        "stamp_duty",
        "slippage",
        "total_cost",
        "raw_close",
    ],
    "portfolio_snapshots": [
        "trade_date",
        "cash",
        "nav",
        "portfolio_return",
        "positions_count",
        "gross_exposure",
        "net_exposure",
    ],
    "risk_snapshots": [
        "snapshot_ts",
        "gross_leverage",
        "net_leverage",
        "beta",
        "drawdown",
        "var_95",
        "cvar_95",
    ],
    "risk_rolling": [
        "trade_date",
        "window",
        "rolling_var",
        "rolling_cvar",
        "rolling_vol",
        "rolling_sharpe",
        "rolling_beta",
    ],
    "drawdown_periods": [
        "start_date",
        "trough_date",
        "recovery_date",
        "underwater_days",
        "max_drawdown",
    ],
}


def do_compare(args: argparse.Namespace) -> None:
    a, b = _load(args.a), _load(args.b)
    print(f"A: engine={a.get('dispatch')} pid={a.get('pid')} file={args.a}")
    print(f"B: engine={b.get('dispatch')} pid={b.get('pid')} file={args.b}")
    reports = []
    for name, cs in _COLS.items():
        ra, ea = _rows(a, name)
        rb, eb = _rows(b, name)
        if ea or eb:  # fail-closed：任一侧 dump 错误即 ERROR，绝不判 IDENTICAL
            reports.append({"table": name, "verdict": "ERROR", "error_a": ea, "error_b": eb})
            continue
        if a["digests"].get(name) == b["digests"].get(name) and ra == rb:
            reports.append({"table": name, "verdict": "IDENTICAL", "rows": len(ra)})
            continue
        reports.append(_compare_table(name, cs, ra, rb))
    if a.get("aggregated_metrics_json") != b.get("aggregated_metrics_json"):
        reports.append({"table": "aggregated_metrics_json", "verdict": "DIFF"})
    print(json.dumps(reports, indent=1, ensure_ascii=False))
    bad = [r for r in reports if r["verdict"] != "IDENTICAL"]
    print("OVERALL:", "IDENTICAL" if not bad else "DIFF/ERROR")
    sys.exit(0 if not bad else 1)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run")
    pr.add_argument("--out-dir", required=True)
    pr.add_argument("--engine", choices=("python", "rust"), default="python")
    pr.add_argument("--dims", default="500x250")
    pr.add_argument("--strategy", default="MultiFactor", choices=("MultiFactor", "DSL"))
    pr.add_argument("--mf-factors", type=int, default=5)
    pr.add_argument("--risk", action="store_true", help="加 DrawdownBreaker+FixedStopLoss 风控链")
    pr.add_argument("--runs", type=int, default=1, help="同进程连跑次数（进程内 run-to-run 判别）")
    pr.set_defaults(func=do_run)
    pc = sub.add_parser("compare")
    pc.add_argument("--a", required=True)
    pc.add_argument("--b", required=True)
    pc.set_defaults(func=do_compare)
    args = p.parse_args()
    if args.cmd == "run":
        # 引擎选择在此显式固定（防 dotenv 上扫侧漏——R3-P2H 教训）；
        # 空串 = dotenv override=False 不覆写 + rust 判否，双效。
        os.environ["CQUANT_RUST_ENGINE"] = "1" if args.engine == "rust" else ""
    args.func(args)


if __name__ == "__main__":
    main()
