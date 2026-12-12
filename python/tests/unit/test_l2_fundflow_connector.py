"""Tests for L2-T1 connector 扩展 — fetch_fundflow（THS_HF 25 资金流指标列）.

覆盖：指标清单结构（25 列）/ mock 合成 schema 与语义恒等式（主力净流入
分时 = 特大+大单主动净买额日内累计）/ 确定性 / indicators 子集（dataVol
口径探针的实验面）/ 计量倍率 / 真实客户端 payload 与响应解析（ScriptedClient
不触网）/ 非法参数显式报错（G5）。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from cquant.datahub.connectors.ifind_http_connector import (
    FUNDFLOW_BAR_COLUMNS,
    FUNDFLOW_INDICATORS,
    IFindHTTPClient,
    IFindMockClient,
)

_TRADING_DAY = date(2024, 3, 4)  # 周一


# ---------------------------------------------------------------------------
# 指标清单结构（侦察报告 §2.2 为准）
# ---------------------------------------------------------------------------

class TestIndicatorCatalog:
    def test_exactly_25_indicators(self):
        assert len(FUNDFLOW_INDICATORS) == 25
        assert len(FUNDFLOW_BAR_COLUMNS) == 27  # + asset_id, ts

    def test_large_amt_timeline_present(self):
        assert "large_amt_timeline" in FUNDFLOW_INDICATORS

    def test_structure_active_passive_x_tiers_x_sides_x_kinds(self):
        """1 分时 + 主动/被动 × 特大/大/中 × 买/卖 × 量/额 = 25。"""
        expected = {"large_amt_timeline"}
        for bias in ("active", "possitive"):
            for side in ("buy", "sell"):
                for tier in ("large", "main", "middle"):
                    for kind in ("volume", "amount"):
                        expected.add(f"{bias}_{side}_{tier}_{kind}")
        assert set(FUNDFLOW_INDICATORS) == expected

    def test_possitive_vendor_spelling_preserved(self):
        """vendor 文档笔误 1:1 保留（湖列 = API 指标名，审计零映射）。"""
        assert sum(c.startswith("possitive_") for c in FUNDFLOW_INDICATORS) == 12
        assert not any(c.startswith("passive_") for c in FUNDFLOW_INDICATORS)


# ---------------------------------------------------------------------------
# mock 客户端：schema / 语义恒等式 / 确定性 / 子集 / 计量
# ---------------------------------------------------------------------------

class TestMockFetchFundFlow:
    def test_schema_and_rows(self):
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        df = c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)
        assert tuple(df.columns) == FUNDFLOW_BAR_COLUMNS
        assert df.height == 240  # 1 交易日 × 240 根 1m bar
        assert df["asset_id"].unique().to_list() == ["SSE:600519"]
        assert df["ts"].dtype == pl.Datetime("us")

    def test_large_amt_timeline_is_intraday_cumsum(self):
        """M1 语义：large_amt_timeline = (特大+大单主动买额 − 卖额) 日内累计。"""
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        df = c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)
        per_bar_net = (
            df["active_buy_large_amount"] + df["active_buy_main_amount"]
            - df["active_sell_large_amount"] - df["active_sell_main_amount"]
        )
        expected = per_bar_net.cum_sum()
        assert df["large_amt_timeline"].to_list() == pytest.approx(
            expected.to_list(), abs=0.5
        )

    def test_volume_buckets_non_negative_integral(self):
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        df = c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)
        vol_cols = [c for c in FUNDFLOW_INDICATORS if c.endswith("_volume")]
        assert len(vol_cols) == 12
        for col in vol_cols:
            assert df[col].min() >= 0
            assert (df[col] % 1.0 == 0).all()

    def test_deterministic_across_instances(self):
        """跨实例（=跨进程语义）可复现：blake2b 稳定种子。"""
        d1 = IFindMockClient(trading_days=[_TRADING_DAY]).fetch_fundflow(
            ["SSE:600519"], _TRADING_DAY, _TRADING_DAY
        )
        d2 = IFindMockClient(trading_days=[_TRADING_DAY]).fetch_fundflow(
            ["SSE:600519"], _TRADING_DAY, _TRADING_DAY
        )
        assert d1.equals(d2)

    def test_multi_day_window_trading_days_only(self):
        days = [date(2024, 3, 4), date(2024, 3, 5)]  # 一、周二
        c = IFindMockClient(trading_days=days)
        df = c.fetch_fundflow(
            ["SSE:600519"], date(2024, 3, 4), date(2024, 3, 10)
        )
        assert df.height == 2 * 240

    def test_indicators_subset_returns_subset_columns(self):
        """indicators 子集（V1 口径实验面：先 1 指标再 25 指标）。"""
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        df = c.fetch_fundflow(
            ["SSE:600519"], _TRADING_DAY, _TRADING_DAY,
            indicators=["large_amt_timeline"],
        )
        assert tuple(df.columns) == ("asset_id", "ts", "large_amt_timeline")
        assert df.height == 240

    def test_unknown_indicator_rejected(self):
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        with pytest.raises(ValueError, match="indicators 非法"):
            c.fetch_fundflow(
                ["SSE:600519"], _TRADING_DAY, _TRADING_DAY,
                indicators=["not_an_indicator"],
            )

    def test_quota_accounting_by_rows_default(self):
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)
        assert c.quota.spent == 240  # 按行口径（当前已知）

    def test_quota_accounting_multiplier_simulates_indicator_basis(self):
        """倍率 25 = 模拟按指标×行口径（探针偏差检测的测试面）。"""
        c = IFindMockClient(trading_days=[_TRADING_DAY], datavol_multiplier=25)
        c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)
        assert c.quota.spent == 240 * 25

    def test_invalid_freq_rejected(self):
        c = IFindMockClient(trading_days=[_TRADING_DAY])
        with pytest.raises(ValueError, match="不支持"):
            c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY, freq="2m")


# ---------------------------------------------------------------------------
# 真实客户端：payload 构造 + 响应解析（ScriptedClient，不触网）
# ---------------------------------------------------------------------------

def _ok_ff_response(data_vol: int) -> dict:
    return {
        "errorcode": 0,
        "errmsg": "",
        "dataVol": data_vol,
        "tables": [
            {
                "thscode": "600519.SH",
                "table": {
                    "time": ["2024-03-04 09:31:00", "2024-03-04 09:32:00"],
                    "large_amt_timeline": [-1.2e6, 3.4e5],
                    "active_buy_large_volume": [1200.0, 800.0],
                    "active_buy_large_amount": [2.1e7, 1.4e7],
                    "possitive_sell_middle_volume": [300.0, 200.0],
                    "possitive_sell_middle_amount": [5.2e6, 3.5e6],
                },
            }
        ],
    }


class _ScriptedFFClient(IFindHTTPClient):
    """传输层脚本化（同 test_ifind_connector 模式）。"""

    def __init__(self, resp: dict) -> None:
        super().__init__(
            refresh_token="rt-test",
            token_cache_path="/tmp/ff-nope",
        )
        self._resp = resp
        self.payloads: list[dict] = []

    def _post(self, path, payload, headers):  # type: ignore[override]
        if path == "/get_access_token":
            return {"access_token": "tok-v1"}
        self.payloads.append(payload)
        return self._resp


class TestHTTPFetchFundFlow:
    def test_payload_contains_all_25_indicators_and_parsing(self):
        c = _ScriptedFFClient(_ok_ff_response(data_vol=2))
        df = c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY)

        payload = c.payloads[0]
        requested = payload["indicators"].split(",")
        assert requested == list(FUNDFLOW_INDICATORS)
        assert payload["functionpara"] == {"Interval": "1"}
        assert payload["codes"] == "600519.SH"

        # 未在响应 table 里给的指标列 → None 填充（宽表对齐）
        assert tuple(df.columns) == FUNDFLOW_BAR_COLUMNS
        assert df.height == 2
        assert df["large_amt_timeline"].to_list() == [-1.2e6, 3.4e5]
        assert df["active_buy_large_volume"].to_list() == [1200.0, 800.0]
        assert df["possitive_buy_main_volume"].to_list() == [None, None]
        assert c.quota.spent == 2  # dataVol 对账

    def test_indicators_subset_payload(self):
        c = _ScriptedFFClient(_ok_ff_response(data_vol=2))
        c.fetch_fundflow(
            ["SSE:600519"], _TRADING_DAY, _TRADING_DAY,
            indicators=["large_amt_timeline"],
        )
        assert c.payloads[0]["indicators"] == "large_amt_timeline"
        # 子集响应解析：只保留请求列
        df = c.fetch_fundflow(
            ["SSE:600519"], _TRADING_DAY, _TRADING_DAY,
            indicators=["large_amt_timeline"],
        )
        assert tuple(df.columns) == ("asset_id", "ts", "large_amt_timeline")

    def test_unknown_indicator_rejected_before_request(self):
        c = _ScriptedFFClient(_ok_ff_response(data_vol=0))
        with pytest.raises(ValueError, match="未知资金流指标"):
            c.fetch_fundflow(
                ["SSE:600519"], _TRADING_DAY, _TRADING_DAY,
                indicators=["close"],  # 分钟线指标混入
            )
        assert c.payloads == []  # 零请求发出

    def test_empty_indicators_rejected(self):
        c = _ScriptedFFClient(_ok_ff_response(data_vol=0))
        with pytest.raises(ValueError, match="indicators 为空"):
            c.fetch_fundflow(["SSE:600519"], _TRADING_DAY, _TRADING_DAY, indicators=[])
        assert c.payloads == []
