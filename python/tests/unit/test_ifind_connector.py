"""Tests for IFindHTTPConnector — 认证/限流/配额/退避（T1-A，mock 注入）.

不触网：``_post`` 传输层由 ScriptedClient 脚本化注入；时钟/睡眠虚拟化
（零真实等待）。G5 纪律：token 过期/配额耗尽/锁号全部显式可断言。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from cquant.core.enums import Frequency, Market
from cquant.datahub.connectors.base import DataSpec
from cquant.datahub.connectors.ifind_http_connector import (
    DAILY_REQUEST_HARD_CAP,
    IFindAccountLockedError,
    IFindApiError,
    IFindAuthError,
    IFindHTTPClient,
    IFindMockClient,
    IFindQuotaExhaustedError,
    IFindTransportError,
    QuotaTracker,
    TokenBucket,
    asset_id_to_ifind_code,
    create_ifind_client,
    ifind_code_to_asset_id,
)

# ---------------------------------------------------------------------------
# 代码映射
# ---------------------------------------------------------------------------

class TestCodeMapping:
    def test_ifind_to_asset_id(self):
        assert ifind_code_to_asset_id("600519.SH") == "SSE:600519"
        assert ifind_code_to_asset_id("000001.SZ") == "SZSE:000001"

    def test_asset_id_to_ifind(self):
        assert asset_id_to_ifind_code("SSE:600519") == "600519.SH"
        assert asset_id_to_ifind_code("SZSE:000001") == "000001.SZ"

    def test_roundtrip(self):
        assert ifind_code_to_asset_id(asset_id_to_ifind_code("SZSE:300001")) == "SZSE:300001"

    def test_unsupported_suffix_explicit(self):
        with pytest.raises(ValueError, match="北交所"):
            ifind_code_to_asset_id("830001.BJ")

    def test_malformed_code_explicit(self):
        with pytest.raises(ValueError, match="格式非法"):
            ifind_code_to_asset_id("600519")

    def test_bad_asset_id_explicit(self):
        with pytest.raises(ValueError, match="无法映射"):
            asset_id_to_ifind_code("HKEX:00700")


# ---------------------------------------------------------------------------
# 令牌桶（600 req/min）
# ---------------------------------------------------------------------------

class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestTokenBucket:
    def test_burst_within_capacity_no_wait(self):
        clock = _FakeClock()
        waits: list[float] = []
        bucket = TokenBucket(rate_per_minute=600, capacity=5, clock=clock,
                             sleeper=lambda s: waits.append(s) or clock.advance(s))
        for _ in range(5):  # 容量内零等待
            bucket.acquire()
        assert waits == []

    def test_over_capacity_waits(self):
        clock = _FakeClock()
        waits: list[float] = []
        bucket = TokenBucket(rate_per_minute=600, capacity=2, clock=clock,
                             sleeper=lambda s: waits.append(s) or clock.advance(s))
        for _ in range(4):
            bucket.acquire()
        # 第 3、4 个令牌各需等 ~0.1s（600/min → 10/s）
        assert len(waits) == 2
        assert all(0 < w < 0.2 for w in waits)

    def test_average_rate_respects_limit(self):
        """60 个请求（容量 10、10 token/s）总虚拟耗时 ≥ 5s = 60/600*60s/10...

        桶容量 10 + 补充 10/s：60 个请求至少等 (60-10)/10 = 5s。
        """
        clock = _FakeClock()
        bucket = TokenBucket(rate_per_minute=600, capacity=10, clock=clock,
                             sleeper=clock.advance)
        for _ in range(60):
            bucket.acquire()
        assert clock.t >= 4.9  # 虚拟时钟推进 ≥ (60-10)/10s


# ---------------------------------------------------------------------------
# 配额追踪
# ---------------------------------------------------------------------------

class TestQuotaTracker:
    def test_record_and_remaining(self):
        q = QuotaTracker(weekly_budget=1000)
        q.record(300)
        q.record(200)
        assert q.spent == 500
        assert q.remaining == 500

    def test_check_budget_gate_raises(self):
        q = QuotaTracker(weekly_budget=1000)
        q.record(900)
        with pytest.raises(IFindQuotaExhaustedError, match="配额预算闸门"):
            q.check_budget(200)
        q.check_budget(100)  # 900+100 <= 1000 通过

    def test_zero_datavol_ignored(self):
        q = QuotaTracker()
        q.record(0)
        assert q.spent == 0


# ---------------------------------------------------------------------------
# HTTP 客户端（脚本化传输层）
# ---------------------------------------------------------------------------

def _ok_hf_response(data_vol: int = 240) -> dict:
    return {
        "errorcode": 0,
        "errmsg": "",
        "dataVol": data_vol,
        "tables": [
            {
                "thscode": "600519.SH",
                "table": {
                    "time": ["2024-03-04 09:31:00", "2024-03-04 09:32:00"],
                    "open": [1700.0, 1701.0],
                    "high": [1702.0, 1703.0],
                    "low": [1699.0, 1700.0],
                    "close": [1701.0, 1702.0],
                    "volume": [12300.0, 14500.0],
                    "amount": [20_900_000.0, 24_700_000.0],
                },
            }
        ],
    }


class ScriptedClient(IFindHTTPClient):
    """传输层脚本化：按调用序返回预设响应/异常。"""

    def __init__(self, script: list, **kw) -> None:
        super().__init__(refresh_token="rt-test", **kw)
        self.script = list(script)
        self.calls: list[str] = []

    def _post(self, path, payload, headers):
        self.calls.append(path)
        if path == "/get_access_token":
            return {"access_token": "tok-v1"}
        if path == "/update_access_token":
            return {"access_token": "tok-v2"}
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _client(script: list, **kw) -> ScriptedClient:
    clock = _FakeClock()
    defaults = dict(clock=clock, sleeper=clock.advance, token_cache_path="/tmp/nope")
    defaults.update(kw)
    return ScriptedClient(script=script, **defaults)


class TestIFindHTTPClient:
    def test_fetch_minute_bars_happy_path(self):
        c = _client([_ok_hf_response(data_vol=2)])
        df = c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert df.columns == [
            "asset_id", "ts", "open", "high", "low", "close", "volume", "amount"
        ]
        assert df.height == 2
        assert df["asset_id"][0] == "SSE:600519"
        assert df["ts"].dtype == pl.Datetime("us")
        assert df["close"].to_list() == [1701.0, 1702.0]
        assert c.quota.spent == 2  # dataVol 对账

    def test_quota_exhausted_explicit(self):
        c = _client([{"errorcode": -4302, "errmsg": "周配额耗尽", "dataVol": 0}])
        with pytest.raises(IFindQuotaExhaustedError) as ei:
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert ei.value.errorcode == -4302

    def test_account_locked_explicit_no_retry(self):
        c = _client([{"errorcode": -4103, "errmsg": "账号锁定", "dataVol": 0}])
        with pytest.raises(IFindAccountLockedError):
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        data_calls = [p for p in c.calls if p == "/high_frequency"]
        assert len(data_calls) == 1  # 锁号不重试（重试只会更糟）

    def test_other_api_error_explicit(self):
        c = _client([{"errorcode": -4304, "errmsg": "单命令超 200 万条", "dataVol": 0}])
        with pytest.raises(IFindApiError) as ei:
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert ei.value.errorcode == -4304

    def test_token_expired_refreshes_once(self):
        """-1010 → 换新 token 重试一次成功（access_token 缓存纪律）。"""
        c = _client([
            {"errorcode": -1010, "errmsg": "token 失效", "dataVol": 0},
            _ok_hf_response(),
        ])
        df = c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert df.height == 2
        assert "/update_access_token" in c.calls
        assert c.calls.count("/high_frequency") == 2

    def test_transport_error_backoff_then_fail(self):
        """传输错误指数退避重试，耗尽后显式抛（G5）。"""
        c = _client([IFindTransportError("timeout")] * 4, max_retries=4)
        with pytest.raises(IFindTransportError, match="4 次重试后仍传输失败"):
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))

    def test_transport_error_backoff_then_success(self):
        c = _client([IFindTransportError("timeout"), _ok_hf_response()], max_retries=3)
        df = c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert df.height == 2

    def test_daily_request_hard_cap(self):
        script = [_ok_hf_response() for _ in range(3)]
        c = _client(script, max_retries=2)
        c._requests_today = DAILY_REQUEST_HARD_CAP  # 模拟已到帽
        with pytest.raises(IFindAccountLockedError, match="每日请求硬帽"):
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))

    def test_token_daily_fetch_limit_explicit(self, tmp_path):
        # 独立缓存路径：避免命中其它测试写入的 token 缓存短路 _post
        c = _client([], token_cache_path=tmp_path / "tok.cache")

        def _post(path, payload, headers):
            if path == "/get_access_token":
                return {"errorcode": -1305, "errmsg": "日获取超限"}
            raise AssertionError(path)

        c._post = _post  # type: ignore[method-assign]
        with pytest.raises(IFindAuthError, match="-1305"):
            c.get_access_token()

    def test_unsupported_freq(self):
        c = _client([])
        with pytest.raises(ValueError, match="Interval 档位"):
            c.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4), freq="2m")


# ---------------------------------------------------------------------------
# mock 客户端
# ---------------------------------------------------------------------------

class TestIFindMockClient:
    def test_one_day_one_minute_240_bars(self):
        m = IFindMockClient(trading_days=[date(2024, 3, 4)])
        df = m.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert df.height == 240  # A 股连续竞价 4h = 240 根 1min bar
        assert set(df.columns) == {
            "asset_id", "ts", "open", "high", "low", "close", "volume", "amount"
        }

    def test_deterministic(self):
        m1 = IFindMockClient(trading_days=[date(2024, 3, 4)])
        m2 = IFindMockClient(trading_days=[date(2024, 3, 4)])
        df1 = m1.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        df2 = m2.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert df1.equals(df2)

    def test_skips_non_trading_days(self):
        m = IFindMockClient(trading_days=[date(2024, 3, 4)])  # 3-09/3-10 是周末
        df = m.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 10))
        days = df.select(pl.col("ts").dt.date().unique()).to_series().to_list()
        assert days == [date(2024, 3, 4)]

    def test_quota_accounting(self):
        m = IFindMockClient(trading_days=[date(2024, 3, 4)])
        m.fetch_minute_bars(["SSE:600519"], date(2024, 3, 4), date(2024, 3, 4))
        assert m.quota.spent == 240
        vol = m.get_data_volume()
        assert vol["errorcode"] == 0 and vol["spent"] == 240


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------

class TestFactory:
    def test_mock_param(self):
        assert isinstance(create_ifind_client(mock=True), IFindMockClient)

    def test_mock_env(self, monkeypatch):
        monkeypatch.setenv("CQUANT_IFIND_MOCK", "1")
        assert isinstance(create_ifind_client(), IFindMockClient)

    def test_no_credentials_explicit_error(self, monkeypatch):
        monkeypatch.delenv("CQUANT_IFIND_REFRESH_TOKEN", raising=False)
        monkeypatch.delenv("IFIND_REFRESH_TOKEN", raising=False)
        monkeypatch.delenv("CQUANT_IFIND_MOCK", raising=False)
        with pytest.raises(RuntimeError, match="CQUANT_IFIND_REFRESH_TOKEN"):
            create_ifind_client(mock=False)

    def test_real_client_from_env_token(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CQUANT_IFIND_REFRESH_TOKEN", "rt-xyz")
        c = create_ifind_client(mock=False, token_cache_path=tmp_path / "tok.cache")
        assert isinstance(c, IFindHTTPClient)


# ---------------------------------------------------------------------------
# DataConnector 适配器
# ---------------------------------------------------------------------------

class TestIFindConnector:
    def test_fetch_yields_raw_batch(self):
        from cquant.datahub.connectors.ifind_http_connector import IFindConnector

        conn = IFindConnector(IFindMockClient(trading_days=[date(2024, 3, 4)]))
        assert conn.source_name == "ifind_http"
        assert Market.CN in conn.supported_markets
        assert Frequency.M1 in conn.supported_frequencies

        spec = DataSpec(
            symbols=["SSE:600519"],
            start_date=date(2024, 3, 4),
            end_date=date(2024, 3, 4),
            frequency=Frequency.M1,
            market=Market.CN,
        )
        batches = list(conn.fetch(spec))
        assert len(batches) == 1
        assert batches[0].source == "ifind_http"
        assert batches[0].dataset == "minute_bar"
        assert batches[0].data.height == 240

    def test_fetch_requires_symbols(self):
        from cquant.datahub.connectors.ifind_http_connector import IFindConnector

        conn = IFindConnector(IFindMockClient())
        spec = DataSpec(
            symbols=[], start_date=date(2024, 3, 4), end_date=date(2024, 3, 4),
            frequency=Frequency.M1, market=Market.CN,
        )
        with pytest.raises(ValueError, match="spec.symbols 非空"):
            list(conn.fetch(spec))
