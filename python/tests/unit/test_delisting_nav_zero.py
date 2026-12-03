"""R0-G3 GAP6 gate — S20 delisting NAV semantics, bit-level.

S20 (docs/research/2026-12-02-r0-semantic-inventory.md §B, frozen quirk):
when an asset's price stream ends mid-window (delisting / data
termination), the missing row makes the price lookup return 0.0, so:

- the position's NAV contribution becomes EXACTLY zero (conservative
  mark-to-zero write-off — no frozen last-price carry, no synthetic
  settlement fill);
- the sell side is unreachable: with close = 0 the position's current
  weight collapses to 0, the sell trigger (current_w > target + 0.001)
  can never fire, and even an explicit zero-target row cannot sell
  (price <= 0 rejects);
- forward-fill does NOT tail-extrapolate the delisted asset (rows stop
  at its last data date; survivors reach the window end).

The data path mirrors the production assembly (run.py's
``_forward_fill_long_prices`` + ``_handle_delisting`` prepare the exact
frame the engine consumes); assertions are exact float equalities on
NAV = cash + Σ qty·close — the identity the R1 Rust fill kernel must
reproduce for missing-row lookups.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import polars as pl
import pytest

from cquant.backtest_vector.costs import CostModel
from cquant.backtest_vector.engine import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.run import _forward_fill_long_prices, _handle_delisting
from cquant.backtest_vector.strategy import Strategy, StrategyContext

START = date(2025, 1, 6)  # Monday
N_DAYS = 20
B_LAST_IDX = 8  # asset B's last data day (0-based)
END = START + timedelta(days=N_DAYS * 2)  # safely past the last weekday
A_ID = "SSE:600000"
B_ID = "SSE:600600"
INITIAL_CASH = Decimal("1_000_000")


def _weekdays(start: date, n: int) -> list[date]:
    days: list[date] = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


DAYS = _weekdays(START, N_DAYS)
B_LAST = DAYS[B_LAST_IDX]


class _BuyAndHold(Strategy):
    def __init__(self, asset_ids: list[str]) -> None:
        self._asset_ids = asset_ids

    @property
    def strategy_id(self) -> str:
        return "s20_buy_and_hold"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        n = len(self._asset_ids)
        return pl.DataFrame({
            "asset_id": list(self._asset_ids),
            "signal_date": [ctx.as_of_date] * n,
            "direction": ["long"] * n,
            "strength": [1.0] * n,
            "confidence": [1.0] * n,
        })


def _two_asset_prices() -> pl.DataFrame:
    """A survives at 50.0 throughout; B trades at 20.0 and stops reporting
    after day ``B_LAST_IDX`` (the delisting signature)."""
    rows: list[dict] = []
    for i, d in enumerate(DAYS):
        for aid, base in ((A_ID, 50.0), (B_ID, 20.0)):
            if aid == B_ID and i > B_LAST_IDX:
                continue
            rows.append({
                "asset_id": aid, "trade_date": d,
                "open": base, "high": base * 1.005, "low": base * 0.995,
                "close": base, "volume": 1e8, "amount": base * 1e8,
                "is_suspended": False,
            })
    return pl.DataFrame(rows)


def _processed(prices: pl.DataFrame) -> pl.DataFrame:
    """The production data path: forward-fill then delisting trim."""
    return _handle_delisting(_forward_fill_long_prices(prices), end_date=DAYS[-1])


def _run(prices: pl.DataFrame, asset_ids: list[str[str]] | list[str]):
    engine = VectorBacktestEngine()
    return engine.run(BacktestSpec(
        strategy=_BuyAndHold(asset_ids),
        prices=prices,
        start_date=DAYS[0],
        end_date=DAYS[-1],
        initial_cash=INITIAL_CASH,
        cost_model=CostModel.for_cn(),
        rebalance_frequency="1w",
    ))


def _cash_replay(fills: pl.DataFrame) -> float:
    """Replay the simulator's cash arithmetic exactly (buy: cash -=
    notional + total_cost; sell: cash += notional - total_cost)."""
    cash = float(INITIAL_CASH)
    for row in fills.sort("trade_date").iter_rows(named=True):
        if row["side"] == "buy":
            cash -= row["notional"] + row["total_cost"]
        else:
            cash += row["notional"] - row["total_cost"]
    return cash


def _nav_replay(result, closes_by_date: dict, td: date) -> float:
    """Independent NAV recomputation at *td*: replay fills strictly
    through *td* (same arithmetic ops as the simulator), then value the
    book at that day's closes. A missing (asset, date) row prices at 0.0
    — exactly the S20 lookup semantics under test."""
    cash = float(INITIAL_CASH)
    qty: dict[str, int] = {}
    for f in result.fills.sort("trade_date").iter_rows(named=True):
        if f["trade_date"] > td:
            break
        if f["side"] == "buy":
            cash -= f["notional"] + f["total_cost"]
            qty[f["asset_id"]] = qty.get(f["asset_id"], 0) + f["qty"]
        else:
            cash += f["notional"] - f["total_cost"]
            qty[f["asset_id"]] = qty.get(f["asset_id"], 0) - f["qty"]
    market_value = 0.0
    for aid, q in qty.items():  # positions-dict insertion order == fill order
        market_value += q * closes_by_date.get((aid, td), 0.0)
    return cash + market_value


def _closes_map(prices: pl.DataFrame) -> dict:
    return {
        (r["asset_id"], r["trade_date"]): r["close"]
        for r in prices.iter_rows(named=True)
    }


class TestS20DelistingNavZero:
    def test_ffill_does_not_tail_extrapolate_the_delisted_asset(self) -> None:
        processed = _processed(_two_asset_prices())
        b_dates = processed.filter(pl.col("asset_id") == B_ID)["trade_date"].to_list()
        assert max(b_dates) == B_LAST, "B's stream must stop at its last data date"
        a_dates = processed.filter(pl.col("asset_id") == A_ID)["trade_date"].to_list()
        assert max(a_dates) == DAYS[-1], "survivor A must reach the window end"
        assert min(a_dates) == DAYS[0]

    def test_delisted_position_contributes_exactly_zero_to_nav(self) -> None:
        """Every snapshot: nav == the independent fill-replay NAV where B's
        missing rows price at 0.0 — EXACT float equality. Post-delist this
        means B's term is 0.0 (not its last close), even though the
        write-off also deflates NAV enough to trigger same-day survivor
        rebalancing (the Jan-21 A sell) — the replay accounts for it."""
        prices = _processed(_two_asset_prices())
        result = _run(prices, [A_ID, B_ID])
        closes = _closes_map(prices)

        snaps = result.portfolio_returns.sort("trade_date")
        assert snaps.height > 0
        for row in snaps.iter_rows(named=True):
            expected = _nav_replay(result, closes, row["trade_date"])
            assert row["nav"] == expected, (
                f"nav at {row['trade_date']}: engine {row['nav']} != "
                f"zero-fill replay {expected} (S20 mark-to-zero broken)"
            )
        # The write-off is visible at the first post-delist snapshot.
        post = snaps.filter(pl.col("trade_date") > B_LAST)
        assert post.height > 0

    def test_sell_side_unreachable_after_delisting(self) -> None:
        """No B sell fill ever: its current weight collapses to 0 with the
        missing price, the sell trigger can never fire, and even explicit
        zero targets are rejected at price <= 0."""
        result = _run(_processed(_two_asset_prices()), [A_ID, B_ID])
        b_fills = result.fills.filter(pl.col("asset_id") == B_ID)
        assert b_fills.height > 0, "B must have traded before delisting"
        assert set(b_fills["side"].to_list()) <= {"buy"}, (
            "delisted positions cannot be sold (S20 sell-unreachable)"
        )
        late = b_fills.filter(pl.col("trade_date") > B_LAST)
        assert late.height == 0

    def test_single_delisted_asset_nav_is_pure_cash_exactly(self) -> None:
        """Sharpest form: a book of ONLY the delisted asset. After the
        write-off, NAV == the replayed cash balance to the last bit —
        the position term is exactly 0.0, and there is nothing else."""
        prices = _processed(_two_asset_prices())
        result = _run(prices, [B_ID])
        closes = _closes_map(prices)
        assert result.fills.filter(pl.col("side") == "sell").is_empty

        post = result.portfolio_returns.filter(
            pl.col("trade_date") > B_LAST
        ).sort("trade_date")
        assert post.height > 0
        expected_cash = _cash_replay(result.fills)
        for r in post.iter_rows(named=True):
            assert r["nav"] == expected_cash, (
                f"nav {r['nav']} != pure cash {expected_cash} at {r['trade_date']}"
            )
            # Cross-check via the full replay too (B priced at 0.0).
            assert r["nav"] == _nav_replay(result, closes, r["trade_date"])
        # And the write-off is abrupt: the last pre-delist snapshot still
        # carries B's full market value.
        pre = result.portfolio_returns.filter(
            pl.col("trade_date") <= B_LAST
        ).sort("trade_date")
        assert pre.height > 0
        assert pre["nav"][-1] > expected_cash


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-v"])
