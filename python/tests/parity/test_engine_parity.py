"""Vector-engine ↔ pure-Python event-engine parity tests (S1-T4).

**真 parity 对象**：``cquant.backtest_event.event_engine.EventDrivenEngine``
（纯 Python 事件引擎，bar→signal→risk→fill→portfolio 全链路）↔
``cquant.backtest_vector.engine.VectorBacktestEngine``（向量化引擎 +
AShareFillSimulator）。Rust wheel 存在时的 py↔rust cost parity 见
``test_cost_parity.py``（维持 skip 语义）。

**已核实的结构性分歧（2026-11-21，探针证据见任务卡变更报告）**——以下
分歧是两引擎生产语义层面的差异，本卡禁止修改引擎语义，故涉及全量
fills/NAV 一致性的断言以 ``pytest.xfail`` 显式标注（分歧消除后自动转
绿，作为回归信号），绝不放宽数值容差：

- **D1 执行时点**：vector 为 next-bar（T 日信号 → T+1 日成交，见
  engine.py "NEXT-BAR EXECUTION"）；event 为 same-day（T 日信号 →
  T 日成交）。同参数下两引擎 fills 的 trade_date 必然错位一根 bar。
- **D2 撮合/ sizing 基准**：vector 经 AShareFillSimulator（NAV 基准
  sizing、0.98 现金缓冲、成交量参与率约束 + 成交量滑点、market_calendar
  规则层）；event 直接以剩余现金 sizing（无缓冲、无参与率约束）。
- **D3 调仓频率**：event 引擎不读 ``rebalance_frequency``，有信号即逐日
  调仓；vector 支持 1d/1w/1mo。
- **D4 风控/止损路径**：event 引擎无 ForcedExitPolicy/check_exits 通路，
  仅以 ``evaluate`` 作事前闸门，且其风控 sizing 以剩余现金为基（满仓后
  数量取整为 0 → 资产被当作"非目标持仓"次日全卖，形成买卖churn）；
  vector 自 S1-T1 起 stop 类策略双继承 ForcedExitPolicy，由引擎逐日
  ``check_exits`` 触发 forced-exit 卖出。

**可精确断言的部分（exact，容差 0）**：

- 费用路径：给定相同 (qty, price, side)，两引擎的费用成分逐位一致
  （同一 CostModel Decimal 路径），含最低佣金 5 元边界 → 见
  ``test_cost_parity.py::EngineCostMatrix``。
- 一字板拦截：涨停一字板当日买入被拒 / 跌停一字板当日卖出被拒，
  两引擎各自拦截路径行为一致（零成交）→ 本文件。
- fallback 恒等式：EventBacktestEngine 在 rust 不可用时委托 vector，
  属同构自比——已改名标注为「非 parity，仅回退冒烟」（本文件）。
"""

from __future__ import annotations

import importlib.util
from datetime import date
from decimal import Decimal
from pathlib import Path

import polars as pl
import pytest

from cquant.backtest_event import BacktestEventSpec, EventBacktestEngine
from cquant.backtest_event.event_engine import EventDrivenEngine
from cquant.backtest_vector import BacktestSpec, VectorBacktestEngine
from cquant.backtest_vector.strategy import Strategy, StrategyContext
from cquant.core.enums import EngineType, SignalDirection

# ── fixture 管线复用（perf_equiv 一字板场景，S1-T4 新增） ────────────────────
_FIXTURE_GEN = Path(__file__).resolve().parents[1] / "fixtures" / "perf_equiv" / "generate_fixtures.py"
_spec = importlib.util.spec_from_file_location("_perf_equiv_fixtures", _FIXTURE_GEN)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
build_limit_board_prices = _mod.build_limit_board_prices
PARITY_ASSET_A = _mod.PARITY_ASSET_A
PARITY_ASSET_B = _mod.PARITY_ASSET_B

_SIGNAL_SCHEMA = {
    "asset_id": pl.Utf8, "signal_date": pl.Date, "direction": pl.Utf8,
    "strength": pl.Float64, "confidence": pl.Float64, "strategy_id": pl.Utf8,
}


class SignalOnDays(Strategy):
    """Deterministic strategy: emit long signals per ``{date: [asset_ids]}`` plan."""

    def __init__(self, plan: dict[date, list[str]]) -> None:
        self._plan = plan

    @property
    def strategy_id(self) -> str:
        return "parity-signal-on-days"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        assets = self._plan.get(ctx.as_of_date)
        if not assets:
            return pl.DataFrame(schema=_SIGNAL_SCHEMA)
        return pl.DataFrame([
            {"asset_id": a, "signal_date": ctx.as_of_date,
             "direction": SignalDirection.LONG.value, "strength": 1.0,
             "confidence": 1.0, "strategy_id": self.strategy_id}
            for a in assets
        ])


class StaticTopNByConstRank(Strategy):
    """StaticTopN 替身：按固定评分表取 top_n（无随机、无 lookback 依赖）。"""

    def __init__(self, scores: dict[str, float], top_n: int = 2) -> None:
        self._scores = scores
        self._top_n = top_n

    @property
    def strategy_id(self) -> str:
        return "parity-static-top-n"

    def generate_signals(self, ctx: StrategyContext) -> pl.DataFrame:
        if ctx.prices is None or ctx.prices.is_empty():
            return pl.DataFrame(schema=_SIGNAL_SCHEMA)
        ranked = sorted(self._scores, key=lambda a: -self._scores[a])[: self._top_n]
        return pl.DataFrame([
            {"asset_id": a, "signal_date": ctx.as_of_date,
             "direction": SignalDirection.LONG.value, "strength": 1.0,
             "confidence": 1.0, "strategy_id": self.strategy_id}
            for a in ranked
        ])


def _run_vector(prices: pl.DataFrame, strategy: Strategy, **kw) -> object:
    return VectorBacktestEngine().run(BacktestSpec(
        strategy=strategy, prices=prices,
        start_date=prices["trade_date"].min(), end_date=prices["trade_date"].max(),
        initial_cash=Decimal("1000000"), **kw))


def _run_event(prices: pl.DataFrame, strategy: Strategy, **kw) -> object:
    return EventDrivenEngine().run(BacktestEventSpec(
        strategy=strategy, prices=prices,
        start_date=prices["trade_date"].min(), end_date=prices["trade_date"].max(),
        initial_cash=Decimal("1000000"), **kw))


def _buy_fills(result, asset_id: str) -> pl.DataFrame:
    return (result.fills.filter((pl.col("asset_id") == asset_id) & (pl.col("side") == "buy"))
            if not result.fills.is_empty() else result.fills)


def _sell_fills(result, asset_id: str) -> pl.DataFrame:
    return (result.fills.filter((pl.col("asset_id") == asset_id) & (pl.col("side") == "sell"))
            if not result.fills.is_empty() else result.fills)


def _xfill_on_divergence(exc_assertion: AssertionError, divergence: str) -> None:
    """把已核实的结构性分歧转成显式 xfail（分歧消除后断言通过 → XPASS 转绿）。"""
    pytest.xfail(f"已核实的引擎语义分歧 {divergence}（见模块 docstring）；"
                 f"不一致点: {exc_assertion}")


# ── 场景 5：fallback 恒等式 → 显式「非 parity，仅回退冒烟」 ──────────────────

def test_event_engine_fallback_smoke_not_parity(sample_prices: pl.DataFrame) -> None:
    """非 parity，仅回退冒烟（原 test_event_engine_fallback_parity 改名）。

    EventBacktestEngine 在 rust wheel 不可用时委托 VectorBacktestEngine，
    两者同构自比恒等——这不是跨引擎 parity。真 parity 断言指向
    event_engine.EventDrivenEngine（见下方各场景测试）。
    """
    strategy = SignalOnDays({sample_prices["trade_date"].unique().sort().to_list()[0]:
                             [sample_prices["asset_id"][0]]})
    start = sample_prices["trade_date"].min()
    end = sample_prices["trade_date"].max()

    v_result = VectorBacktestEngine().run(BacktestSpec(
        strategy=strategy, prices=sample_prices, start_date=start, end_date=end,
        initial_cash=Decimal("1000000")))
    e_result = EventBacktestEngine().run(BacktestEventSpec(
        strategy=strategy, prices=sample_prices, start_date=start, end_date=end,
        initial_cash=Decimal("1000000")))

    assert v_result.error is None, f"Vector engine error: {v_result.error}"
    assert e_result.error is None, f"Event engine error: {e_result.error}"

    # fallback 模式标记：委托路径在 tags 里显式标注 vector_fallback
    assert e_result.spec.tags.get("event_engine_mode") == "vector_fallback", (
        "fallback 委托必须带 event_engine_mode=vector_fallback 标记，"
        "供下游区分 fallback 与真实事件引擎结果。"
    )

    # 同构自比恒等（冒烟：委托确实落到同一实现）
    v_sorted = v_result.portfolio_returns.sort("trade_date")
    e_sorted = e_result.portfolio_returns.sort("trade_date")
    assert v_sorted.equals(e_sorted), (
        "fallback 委托结果应与 vector 引擎逐位一致（同构自比冒烟）。"
    )


def test_pure_python_event_engine_is_distinct_from_fallback() -> None:
    """真 parity 对象 EventDrivenEngine 独立于 fallback：engine=EVENT 且无 fallback 标记。"""
    prices, days = build_limit_board_prices(board_day_idx=99, kind="limit_up")
    result = _run_event(prices, SignalOnDays({days[0]: [PARITY_ASSET_A]}))

    assert result.error is None, f"pure-python event engine error: {result.error}"
    assert result.engine == EngineType.EVENT
    assert result.spec.tags.get("event_engine_mode") != "vector_fallback"


# ── 场景 2：一字板拦截（exact，容差 0） ────────────────────────────────────
#
# 两引擎执行日历不同（D1：vector T+1 成交 / event T 当日成交），因此对
# 每个引擎把信号日安排成"该引擎自己的成交日 = 一字板日"，断言当日该资产
# 零成交（买入遇一字涨停 / 卖出遇一字跌停）。两引擎拦截阈值在 MAIN 板
# ±10% 下等价（event 硬编码 1.095/0.905 == vector 的 1.10-0.005 band）。

def test_limit_up_one_word_board_blocks_buy_both_engines_exact() -> None:
    board_idx = 2
    prices, days = build_limit_board_prices(board_day_idx=board_idx, kind="limit_up")

    # event：信号日 = 板日（same-day 成交 → 板日买入应被拒）
    e = _run_event(prices, SignalOnDays({days[board_idx]: [PARITY_ASSET_A]}))
    assert e.error is None
    assert _buy_fills(e, PARITY_ASSET_A).is_empty(), (
        "一字涨停当日买入必须被纯 Python 事件引擎拒绝（_is_at_limit_up）"
    )

    # vector：信号日 = 板日前一交易日（next-bar 成交日 = 板日 → 应被拒）
    v = _run_vector(prices, SignalOnDays({days[board_idx - 1]: [PARITY_ASSET_A]}))
    assert v.error is None
    assert _buy_fills(v, PARITY_ASSET_A).is_empty(), (
        "一字涨停当日买入必须被 AShareFillSimulator 拒绝（limit_up 拦截）"
    )


def test_limit_down_one_word_board_blocks_sell_both_engines_exact() -> None:
    board_idx = 2
    prices, days = build_limit_board_prices(board_day_idx=board_idx, kind="limit_down")

    # event：day0 买入 A；day1 信号只留 B（drop A → day1 卖 A），板日设在 day1
    prices_e, days_e = build_limit_board_prices(board_day_idx=1, kind="limit_down")
    e = _run_event(prices_e, SignalOnDays({
        days_e[0]: [PARITY_ASSET_A], days_e[1]: [PARITY_ASSET_B]}))
    assert e.error is None
    assert not _buy_fills(e, PARITY_ASSET_A).is_empty(), "前置：A 已买入"
    assert _sell_fills(e, PARITY_ASSET_A).is_empty(), (
        "一字跌停当日卖出必须被纯 Python 事件引擎拒绝（_is_at_limit_down）"
    )

    # vector：day0 信号 A（day1 成交买入）；day1 信号 drop A（day2 卖出），
    # 板日设在 day2（vector 的卖出成交日）
    v = _run_vector(prices, SignalOnDays({
        days[0]: [PARITY_ASSET_A], days[1]: [PARITY_ASSET_B]}))
    assert v.error is None
    assert not _buy_fills(v, PARITY_ASSET_A).is_empty(), "前置：A 已买入"
    assert _sell_fills(v, PARITY_ASSET_A).is_empty(), (
        "一字跌停当日卖出必须被 AShareFillSimulator 拒绝（limit_down 拦截）"
    )


def test_limit_board_same_schedule_full_fill_parity() -> None:
    """同信号计划下两引擎 fills 集合逐位一致 —— 当前 xfail（D1+D2）。

    任务卡原期望"同为 AShareFillSimulator 应 exact"，经核实 event_engine
    并未走 AShareFillSimulator（自行 _execute_fill），且存在 D1/D2 分歧。
    保留断言（容差 0，不放宽）：引擎语义统一后自动转绿。
    """
    prices, days = build_limit_board_prices(board_day_idx=2, kind="limit_up")
    plan = {days[0]: [PARITY_ASSET_A], days[1]: [PARITY_ASSET_B]}

    v = _run_vector(prices, SignalOnDays(plan))
    e = _run_event(prices, SignalOnDays(plan))
    assert v.error is None and e.error is None

    try:
        assert v.fills.sort(["trade_date", "asset_id"]).equals(
            e.fills.sort(["trade_date", "asset_id"]))
    except AssertionError as exc:
        _xfill_on_divergence(exc, "D1(执行时点 T+1 vs T) + D2(撮合/sizing 基准)")


# ── 场景 3：调仓频率 × 策略类型（2×2） ─────────────────────────────────────

def _matrix_prices(n_days: int = 30) -> pl.DataFrame:
    prices, _ = build_limit_board_prices(board_day_idx=99, kind="limit_up", n_days=n_days)
    return prices


def _static_top_n(prices: pl.DataFrame) -> Strategy:
    # 只对有价格的资产排名（无价格资产进 top-n 会因 price=0 零成交）
    return StaticTopNByConstRank(
        {PARITY_ASSET_A: 2.0, PARITY_ASSET_B: 1.0},
        top_n=2)


def _multi_factor(prices: pl.DataFrame) -> tuple[Strategy, pl.DataFrame]:
    from cquant.backtest_vector.strategies.multi_factor import MultiFactorStrategy

    days = prices["trade_date"].unique().sort().to_list()
    assets = [PARITY_ASSET_A, PARITY_ASSET_B]
    rows = []
    for d in days:
        for i, a in enumerate(assets):
            rows.append({"trade_date": d, "asset_id": a,
                         "mom": 0.5 - i * 0.1, "vol": -(i * 0.05)})
    features = pl.DataFrame(rows)
    return MultiFactorStrategy(
        strategy_id="parity-multi-factor",
        factor_weights={"mom": 0.7, "vol": 0.3},
        top_n=2,
    ), features


@pytest.mark.parametrize("frequency", ["1w", "1mo"])
@pytest.mark.parametrize("strategy_kind", ["static_top_n", "multi_factor"])
def test_rebalance_frequency_x_strategy_matrix(frequency: str, strategy_kind: str) -> None:
    """weekly/monthly × StaticTopN/MultiFactor：两引擎均须无错产出 fills（真断言）。

    期末 NAV 与 fills 集合一致（≤1e-9）当前 xfail（D3+D1+D2）：event 引擎
    不支持 rebalance_frequency，且执行时点/sizing 基准分歧。容差不放宽。
    """
    prices = _matrix_prices()
    features = None
    if strategy_kind == "static_top_n":
        strategy = _static_top_n(prices)
    else:
        strategy, features = _multi_factor(prices)

    v = _run_vector(prices, strategy, rebalance_frequency=frequency, features=features)
    e = _run_event(prices, strategy, rebalance_frequency=frequency, features=features)

    # 真断言：两引擎都能跑完且产出成交（频率/策略维度冒烟）
    assert v.error is None, f"vector error ({frequency}/{strategy_kind}): {v.error}"
    assert e.error is None, f"event error ({frequency}/{strategy_kind}): {e.error}"
    assert not v.fills.is_empty()
    assert not e.fills.is_empty()

    # parity 断言（≤1e-9）：当前结构性分歧 → 显式 xfail
    try:
        v_nav = v.portfolio_returns["nav"][-1]
        e_nav = e.portfolio_returns["nav"][-1]
        assert abs(v_nav - e_nav) <= 1e-9, f"final NAV {v_nav} != {e_nav}"
        assert v.fills.sort(["trade_date", "asset_id", "side"]).equals(
            e.fills.sort(["trade_date", "asset_id", "side"]))
    except AssertionError as exc:
        _xfill_on_divergence(
            exc, f"D3(频率不被 event 引擎读取)+D1(执行时点)+D2(sizing) "
                 f"[{frequency}/{strategy_kind}]")


# ── 场景 4：风控挂载（fixed stop 触发日 forced-exit，S1-T1 语义） ───────────

def test_fixed_stop_forced_exit_semantics() -> None:
    """fixed stop 触发日行为：vector 侧断言 S1-T1 forced-exit 语义（真断言）。

    事件引擎无 ForcedExitPolicy 通路（D4）：挂 FixedStopLossPolicy 后行为
    完全不同（无 forced-exit 记录；且其风控 sizing 以剩余现金为基导致买卖
    churn）。跨引擎一致性断言当前 xfail，待专门修复卡统一。
    """
    from cquant.riskguard.policies.stop_loss import FixedStopLossPolicy

    # day0 买入 A（entry≈50.5）；day1 一字跌停 -10% → 触发 -5% fixed stop
    prices, days = build_limit_board_prices(board_day_idx=1, kind="limit_down")
    plan = {days[0]: [PARITY_ASSET_A]}
    policy = FixedStopLossPolicy(stop_pct=-0.05)

    v = _run_vector(prices, SignalOnDays(plan), risk_policies=[policy])
    e = _run_event(prices, SignalOnDays(plan), risk_policies=[policy])

    # 真断言（vector，S1-T1 语义）：触发日 forced-exit 记录 + 跌停阻断卖出
    assert v.error is None, f"vector error: {v.error}"
    assert len(v.forced_exits) == 1, (
        f"fixed stop 触发日应产生 1 条 forced-exit 记录，got {v.forced_exits}"
    )
    fe = v.forced_exits[0]
    assert fe["asset_id"] == PARITY_ASSET_A
    assert fe["date"] == days[1], "forced-exit 必须在触发日（跌停日）记录"
    assert "fixed_stop_loss" in fe["reason"]
    # 跌停日卖不出：无卖出成交（T+1 重试语义，期末持仓仍在）
    assert _sell_fills(v, PARITY_ASSET_A).is_empty()

    # 跨引擎断言：当前 xfail（D4）
    assert e.error is None, f"event error: {e.error}"
    try:
        assert len(e.fills) == len(v.fills)
        assert (not e.fills.is_empty() and not v.fills.is_empty() and
                e.fills.sort(["trade_date", "asset_id", "side"]).equals(
                    v.fills.sort(["trade_date", "asset_id", "side"])))
    except AssertionError as exc:
        _xfill_on_divergence(
            exc, "D4(event 无 ForcedExitPolicy/check_exits 通路；"
                 "风控 sizing 以剩余现金为基 → 满仓后 qty 取整 0 → 次日全卖 churn)")


def test_event_engine_available_attribute() -> None:
    """EventBacktestEngine.available reflects whether Rust wheel is loaded."""
    engine = EventBacktestEngine()
    assert isinstance(engine.available, bool)
