"""R2 dev smoke: dual-path comparison on a trivial fixture (not a gate)."""
from datetime import date
import os
import sys

sys.path.insert(0, "python")

import polars as pl

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from tests.unit._r0_gates_helpers import ScriptedSignals, weekdays


def prices_frame(days):
    rows = []
    for d in days:
        for aid, p in (("SSE:600100", 100.0), ("SSE:600200", 50.0)):
            rows.append({"asset_id": aid, "trade_date": d,
                         "open": p, "high": p * 1.005, "low": p * 0.995, "close": p,
                         "volume": 1e8, "amount": p * 1e8, "is_suspended": False})
    return pl.DataFrame(rows)


days = weekdays(date(2025, 1, 6), 10)
prices = prices_frame(days)
spec_kw = dict(
    strategy=ScriptedSignals({}, ["SSE:600100", "SSE:600200"]),
    prices=prices, start_date=days[0], end_date=days[-1],
    initial_cash=1_000_000, cost_model=CostModel.for_cn(),
)
eng = VectorBacktestEngine()
r_py = eng.run(BacktestSpec(**spec_kw))
os.environ["CQUANT_RUST_ENGINE"] = "1"
r_rust = eng.run(BacktestSpec(**spec_kw))
from cquant.backtest_vector.engine_rust import last_dispatch_status
print("status:", last_dispatch_status())
print("positions equal:", r_py.positions.equals(r_rust.positions))
print("fills equal:", r_py.fills.equals(r_rust.fills))
print("port_returns equal:", r_py.portfolio_returns.equals(r_rust.portfolio_returns))
print("nav head:", r_py.portfolio_returns["nav"].head(3).to_list(),
      r_rust.portfolio_returns["nav"].head(3).to_list())
print("metrics equal:", r_py.metrics == r_rust.metrics)
print("total_return:", r_py.metrics.total_return, r_rust.metrics.total_return)
print("rebalance_dates equal:", r_py.rebalance_dates == r_rust.rebalance_dates)
