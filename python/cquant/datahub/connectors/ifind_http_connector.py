"""cquant.datahub.connectors.ifind_http_connector — 同花顺 iFinD HTTP API 连接器.

T1-A 交付（任务卡 docs/plans/2026-12-07-t1a-ifind-connector.md）。基于 T1
调研原型（scripts/spike/ths_ifind_l2_spike.py）重构为生产 connector。
L2-T1 扩展：``fetch_fundflow``（THS_HF 25 分档资金流指标列，手册 p10-11，
侦察报告 §2.2）+ mock ``datavol_multiplier``（dataVol 口径探针模拟）。

接口面（官方 HTTP 手册 v2.1，调研报告 docs/research/2026-12-04-ths-l2-research.md）：
- 认证：refresh_token → access_token（7 天有效；**每日获取次数有限制
  -1305 → 磁盘缓存复用**；过期码 -1010/-1003/-1300/-1302 自动换新重试一次）
- 限流：600 请求/分钟（-4400）→ 令牌桶（可注入时钟，测试零等待）
- 配额：行情类 1.5 亿条/周（-4302）→ QuotaTracker 前后对账 + 预算闸门
- 退避：-4103 超时锁号风险 → 传输层错误指数退避 + 每日请求硬帽
- G5：一切错误显式抛（token 过期/配额耗尽/接口异常），不静默

凭证：``CQUANT_IFIND_REFRESH_TOKEN`` 环境变量（兼容旧 spike 的
``IFIND_REFRESH_TOKEN``）。无凭证时 mock 模式可选：``CQUANT_IFIND_MOCK=1``
或工厂参数 ``mock=True``；两者皆无 → RuntimeError（显式，G5）。

代码格式映射：iFinD ``600519.SH`` ↔ cQuant ``SSE:600519``。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import polars as pl

from cquant.core.enums import Frequency, Market
from cquant.datahub.connectors.base import DataConnector, DataSpec, RawBatch

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://quantapi.51ifind.com/api/v1"

# 官方 HTTP 手册错误码表确认的硬约束（调研 §1.4）
REQUESTS_PER_MINUTE = 600          # -4400
WEEKLY_QUOTE_QUOTA = 150_000_000   # -4302：1.5 亿条/周
PER_COMMAND_ROW_LIMIT = 2_000_000  # -4304(THS_HF)/-4306(THS_SS)
DAILY_REQUEST_HARD_CAP = 50_000    # -4103 缓解：每日请求硬帽（远低于锁号阈值）

# token 失效类错误码（自动换新重试一次）
_TOKEN_EXPIRED_CODES = (-1010, -1003, -1300, -1302)
# 配额类错误码（显式失败，不重试）
_QUOTA_CODES = (-4301, -4302, -4303)
# 单命令上限类（调用方分片责任，不重试）
_PER_COMMAND_CODES = (-4304, -4305, -4306, -4319, -4321, -4322)

#: THS_HF 输出的标准分钟线列（连接器规范化后的契约）
MINUTE_BAR_COLUMNS: tuple[str, ...] = (
    "asset_id", "ts", "open", "high", "low", "close", "volume", "amount",
)

# ---------------------------------------------------------------------------
# THS_HF 分档资金流指标（L2-T1；手册 v2.1 p10-11，侦察报告 §2.2）
# ---------------------------------------------------------------------------

#: 主力净流入金额(分时)——特大+大单主动净买额的日内累计（vendor 口径）
#: + 主动/被动 × 特大(large)/大(main)/中(middle)单 × 买/卖 × 量/额 共 24 列 = **25 列**。
#: 注意 ``possitive_*`` 是同花顺文档原始拼写（vendor 笔误），此处 1:1 保留——
#: 湖列名与 API 指标名一致使配额对账/审计零映射成本；真实名核对是凭证后
#: 验收项（见任务卡「凭证后补验收」）。
_TIER_ORDER = ("large", "main", "middle")
_SIDE_ORDER = ("buy", "sell")
_BIAS_ORDER = ("active", "possitive")

FUNDFLOW_INDICATORS: tuple[str, ...] = (
    "large_amt_timeline",
    *(
        f"{bias}_{side}_{tier}_{kind}"
        for bias in _BIAS_ORDER
        for side in _SIDE_ORDER
        for tier in _TIER_ORDER
        for kind in ("volume", "amount")
    ),
)
assert len(FUNDFLOW_INDICATORS) == 25, "手册口径：1 分时 + 2×2×3×2 = 25 列"

#: THS_HF 资金流输出的规范列（湖 fundflow dataset 契约，与真实 schema 一致）
FUNDFLOW_BAR_COLUMNS: tuple[str, ...] = ("asset_id", "ts", *FUNDFLOW_INDICATORS)

_FREQ_TO_INTERVAL: dict[str, int] = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60,
}


# ---------------------------------------------------------------------------
# 错误体系（G5：一切显式）
# ---------------------------------------------------------------------------

class IFindError(RuntimeError):
    """iFinD 连接器错误基类。"""


class IFindTransportError(IFindError):
    """网络/协议层错误（超时、HTTP 非 200、响应不可解析）。"""


class IFindApiError(IFindError):
    """API 显式错误（errorcode != 0）。

    Attributes:
        errorcode: iFinD 错误码（负数）。
        errmsg: 服务端错误消息。
        context: 调用上下文（接口 + 参数摘要），用于排障。
    """

    def __init__(self, errorcode: int, errmsg: str, context: str) -> None:
        super().__init__(f"[{context}] errorcode={errorcode} errmsg={errmsg}")
        self.errorcode = errorcode
        self.errmsg = errmsg
        self.context = context


class IFindAuthError(IFindApiError):
    """认证失败（refresh_token 无效 / token 获取超日限 -1305）。"""


class IFindQuotaExhaustedError(IFindApiError):
    """周配额耗尽（-4302 等）——回灌任务必须停止，不重试。"""


class IFindAccountLockedError(IFindApiError):
    """账号被锁（-4103，超时过多）——需联系销售解锁，立即停止。"""


# ---------------------------------------------------------------------------
# 限流 / 配额
# ---------------------------------------------------------------------------

class TokenBucket:
    """连续补充令牌桶（600 req/min → 10 token/s）。

    capacity=60 允许短突发但分钟均值不超限。``clock``/``sleeper`` 可注入，
    测试零真实等待。
    """

    def __init__(
        self,
        rate_per_minute: int = REQUESTS_PER_MINUTE,
        capacity: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self._rate = rate_per_minute / 60.0
        self._capacity = float(capacity if capacity is not None else min(rate_per_minute, 60))
        self._tokens = self._capacity
        self._clock = clock
        self._sleep = sleeper
        self._last = self._clock()

    def acquire(self) -> None:
        """取一个令牌；不足则睡到够（-4400 的客户端预防）。

        睡眠量 = 缺口 + 半个令牌：浮点再填充 (dt×rate) 可能差一个 ULP
        到不了 1.0，只睡精确缺口会在虚拟时钟下自旋（实测教训）——多补
        半个令牌保证一次睡眠必然跨过阈值，真实时钟下代价 ≤5% 间隔。
        """
        while True:
            now = self._clock()
            self._tokens = min(
                self._capacity, self._tokens + (now - self._last) * self._rate
            )
            self._last = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            wait = (1.5 - self._tokens) / self._rate
            logger.debug("token bucket wait %.3fs", wait)
            self._sleep(wait)


class QuotaTracker:
    """周配额追踪（-4302 前后对账 + 预算闸门）。

    回灌与日常增量共享同一账号配额（调研风险 R5）——回灌任务显式带
    ``weekly_budget``（默认全额 1.5 亿，调用方可收缩预留日常用量）。
    """

    def __init__(self, weekly_budget: int = WEEKLY_QUOTE_QUOTA) -> None:
        self.weekly_budget = weekly_budget
        self.spent = 0

    def record(self, data_vol: int) -> None:
        """记录一次命令的消耗（响应 dataVol 字段）。"""
        if data_vol:
            self.spent += int(data_vol)

    @property
    def remaining(self) -> int:
        return max(0, self.weekly_budget - self.spent)

    def check_budget(self, planned_rows: int) -> None:
        """执行前闸门：预估消耗将超预算 → 显式拒绝（G5，不硬撞 -4302）。"""
        if self.spent + planned_rows > self.weekly_budget:
            raise IFindQuotaExhaustedError(
                -4302,
                f"本地配额预算闸门：已耗 {self.spent} + 预估 {planned_rows} "
                f"> 周预算 {self.weekly_budget}",
                "quota_budget_gate",
            )

    def as_dict(self) -> dict[str, int]:
        return {
            "weekly_budget": self.weekly_budget,
            "spent": self.spent,
            "remaining": self.remaining,
        }


# ---------------------------------------------------------------------------
# 代码映射
# ---------------------------------------------------------------------------

_IFIND_SUFFIX_TO_EXCHANGE = {".SH": "SSE", ".SZ": "SZSE"}
_EXCHANGE_TO_IFIND_SUFFIX = {"SSE": ".SH", "SZSE": ".SZ"}


def ifind_code_to_asset_id(code: str) -> str:
    """``600519.SH`` → ``SSE:600519``。未知后缀显式报错（G5）。"""
    symbol, sep, suffix = code.rpartition(".")
    if not sep or symbol == "":
        raise ValueError(f"iFinD 代码格式非法：{code!r}（期望 '600519.SH' 形式）")
    exchange = _IFIND_SUFFIX_TO_EXCHANGE.get(f".{suffix.upper()}")
    if exchange is None:
        raise ValueError(
            f"iFinD 代码后缀 {suffix!r} 不支持（当前支持 {sorted(_IFIND_SUFFIX_TO_EXCHANGE)}；"
            "北交所 .BJ 暂未接入——需要请扩展 Exchange 枚举）"
        )
    return f"{exchange}:{symbol}"


def asset_id_to_ifind_code(asset_id: str) -> str:
    """``SSE:600519`` → ``600519.SH``。"""
    exchange, _, symbol = asset_id.partition(":")
    suffix = _EXCHANGE_TO_IFIND_SUFFIX.get(exchange)
    if suffix is None or not symbol:
        raise ValueError(
            f"asset_id {asset_id!r} 无法映射到 iFinD 代码"
            f"（支持 {sorted(_EXCHANGE_TO_IFIND_SUFFIX)}）"
        )
    return f"{symbol}{suffix}"


# ---------------------------------------------------------------------------
# 客户端（真实 / mock 同一契约）
# ---------------------------------------------------------------------------

class IFindClient(Protocol):
    """分钟线数据源契约（真实 HTTP 与 mock 共用，管道无感切换）。"""

    def fetch_minute_bars(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
    ) -> pl.DataFrame:
        """拉取 THS_HF 分钟线，返回规范列 ``MINUTE_BAR_COLUMNS``。

        codes 为 cQuant asset_id 形式（SSE:600519）。空结果显式返回
        空 DataFrame（调用方决定是否报错）。
        """

    def fetch_fundflow(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
        indicators: Iterable[str] | None = None,
    ) -> pl.DataFrame:
        """拉取 THS_HF 分档资金流，返回规范列 ``FUNDFLOW_BAR_COLUMNS``。

        ``indicators`` 支持子集（dataVol 口径探针：凭证后先 1 指标再
        25 指标两次调用对比 dataVol，侦察 V1）。空结果显式返回空
        DataFrame（调用方决定是否报错）。
        """

    def get_data_volume(self) -> dict[str, Any]:
        """配额余量（real: /get_data_volume；mock: 本地追踪）。"""

    @property
    def quota(self) -> QuotaTracker: ...


def _tables_to_frames(
    resp: dict[str, Any],
    value_columns: tuple[str, ...],
) -> pl.DataFrame:
    """把 iFinD ``tables`` 结构压平为规范 DataFrame。

    每 table 一个 code：``table.time`` 是时间轴，其余 key 是指标列
    （请求的 ``value_columns`` 缺失时 None 填充，宽表对齐）。值列统一
    Float64（分钟线与资金流指标同构）；空结果 schema 与非空路径一致
    （按 ``value_columns`` 派生，indicators 子集探针调用不漂移）。
    """
    frames: list[pl.DataFrame] = []
    for table in resp.get("tables", []):
        code = table.get("thscode", "")
        tid = table.get("table", {})
        times: list[Any] = tid.get("time", [])
        cols = {k: v for k, v in tid.items() if k != "time"}
        n = len(times)
        if n == 0:
            continue
        data: dict[str, list[Any]] = {
            "asset_id": [ifind_code_to_asset_id(code)] * n,
            "ts": times,
        }
        for k in value_columns:
            data[k] = cols.get(k, [None] * n)
        frames.append(pl.DataFrame(data))
    empty_schema: dict[str, Any] = {
        "asset_id": pl.Utf8,
        "ts": pl.Datetime("us"),
        **{c: pl.Float64 for c in value_columns},
    }
    if not frames:
        return pl.DataFrame(schema=empty_schema)
    out = pl.concat(frames, how="diagonal")
    # strict（默认）：时间串不可解析 → 显式抛错（G5，不产 NULL ts）
    return out.with_columns(pl.col("ts").str.to_datetime(time_unit="us"))


def _canonical_schema() -> dict[str, Any]:
    # (Q1: polars schema 混用 dtype 类（pl.Utf8）与实例（pl.Datetime("us")）——
    # 两者在 DataFrame 构造时均合法，联合类型以 Any 表达。)
    return {
        "asset_id": pl.Utf8,
        "ts": pl.Datetime("us"),
        "open": pl.Float64,
        "high": pl.Float64,
        "low": pl.Float64,
        "close": pl.Float64,
        "volume": pl.Float64,  # 上游可能带小数（手数），管道层再取整
        "amount": pl.Float64,
    }


class IFindHTTPClient:
    """iFinD HTTP API 客户端（stdlib only，不给项目引新依赖）。

    Parameters
    ----------
    refresh_token:
        长期凭证（与账号到期日一致）。
    base_url:
        API 基址（默认正式环境）。
    token_cache_path:
        access_token 磁盘缓存（**必缓存**：每日获取次数有限制 -1305）。
    quota_budget:
        周配额预算（默认全额；回灌任务应显式收缩，见 QuotaTracker）。
    clock / sleeper:
        可注入时钟与睡眠（测试零等待模拟限流/退避）。
    """

    def __init__(
        self,
        refresh_token: str,
        base_url: str = DEFAULT_BASE_URL,
        token_cache_path: str | Path = "data/ifind/access_token.cache",
        quota_budget: int = WEEKLY_QUOTE_QUOTA,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        max_retries: int = 4,
    ) -> None:
        self._refresh_token = refresh_token
        self._base_url = base_url.rstrip("/")
        self._token_cache = Path(token_cache_path)
        self._access_token: str | None = None
        self.quota = QuotaTracker(weekly_budget=quota_budget)
        self._bucket = TokenBucket(clock=clock, sleeper=sleeper)
        self._clock = clock
        self._sleep = sleeper
        self._max_retries = max_retries
        self._requests_today = 0
        self._day_anchor = date.today()

    # -- transport -------------------------------------------------------

    def _post(
        self, path: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> dict[str, Any]:
        """单次 POST（子类/测试可覆写注入假传输层）。"""
        url = f"{self._base_url}{path}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise IFindTransportError(
                f"HTTP {e.code} on {path}: {e.read()[:200]!r}"
            ) from e
        except urllib.error.URLError as e:
            raise IFindTransportError(f"network error on {path}: {e.reason}") from e
        except (json.JSONDecodeError, OSError) as e:
            raise IFindTransportError(f"transport/parse error on {path}: {e}") from e

    # -- token ------------------------------------------------------------

    def get_access_token(self, refresh: bool = False) -> str:
        """access_token 两级管理：内存 → 磁盘缓存 → /get_access_token。

        ``refresh=True`` 走 /update_access_token（旧 token 全失效）。
        -1305（日获取超限）显式抛 IFindAuthError。
        """
        if not refresh and self._access_token:
            return self._access_token
        if not refresh and self._token_cache.exists():
            cached = self._token_cache.read_text(encoding="utf-8").strip()
            if cached:
                self._access_token = cached
                return cached
        path = "/update_access_token" if refresh else "/get_access_token"
        out = self._post(path, {}, {"refresh_token": self._refresh_token})
        if int(out.get("errorcode", -1)) == -1305:
            raise IFindAuthError(
                -1305, str(out.get("errmsg", "")), "token 日获取次数超限（缓存未生效？）"
            )
        token = out.get("access_token") or out.get("data", {}).get("access_token")
        if not token:
            raise IFindAuthError(
                int(out.get("errorcode", -1)),
                str(out.get("errmsg", "")),
                f"token 响应缺 access_token（keys={list(out)[:5]}）",
            )
        self._access_token = token
        self._token_cache.parent.mkdir(parents=True, exist_ok=True)
        self._token_cache.write_text(token, encoding="utf-8")
        logger.info("iFinD access_token 已获取并缓存 -> %s", self._token_cache)
        return token

    # -- request plumbing --------------------------------------------------

    def _bump_daily_cap(self) -> None:
        today = date.today()
        if today != self._day_anchor:
            self._day_anchor = today
            self._requests_today = 0
        self._requests_today += 1
        if self._requests_today > DAILY_REQUEST_HARD_CAP:
            raise IFindAccountLockedError(
                -4103,
                f"本地每日请求硬帽 {DAILY_REQUEST_HARD_CAP} 已触发（防锁号）",
                "daily_request_cap",
            )

    def _data_call(self, path: str, payload: dict[str, Any], context: str) -> dict[str, Any]:
        """数据调用公共管道：令牌桶 → POST → 错误码分派。

        - token 失效（-1010/-1003/-1300/-1302）→ 换新重试一次
        - 传输错误 → 指数退避重试（-4103 缓解）
        - 配额（-4301/-4302/-4303）→ 显式抛，不重试
        - 锁号（-4103）→ 立即抛（重试只会更糟）
        - dataVol → quota.record（前后对账）
        """
        token_refreshed = False
        last_exc: Exception | None = None
        for attempt in range(1, self._max_retries + 1):
            self._bucket.acquire()
            self._bump_daily_cap()
            try:
                token = self.get_access_token(refresh=token_refreshed)
                out = self._post(path, payload, {"access_token": token})
            except IFindTransportError as e:
                last_exc = e
                delay = min(60.0, 2.0 ** attempt)
                logger.warning(
                    "iFinD 传输错误（attempt %d/%d）%s，%.1fs 后退避重试",
                    attempt, self._max_retries, e, delay,
                )
                self._sleep(delay)
                continue
            code = int(out.get("errorcode", -1))
            if code == 0:
                self.quota.record(int(out.get("dataVol") or 0))
                return out
            if code in _TOKEN_EXPIRED_CODES and not token_refreshed:
                logger.warning("iFinD token 失效（%d），换新重试一次", code)
                token_refreshed = True
                continue
            if code == -4103:
                raise IFindAccountLockedError(
                    code, str(out.get("errmsg", "")),
                    f"{context}（超时过多被锁，需联系销售解锁）",
                )
            if code in _QUOTA_CODES:
                raise IFindQuotaExhaustedError(code, str(out.get("errmsg", "")), context)
            raise IFindApiError(code, str(out.get("errmsg", "")), context)
        raise IFindTransportError(
            f"{context}: {self._max_retries} 次重试后仍传输失败（{last_exc}）"
        )

    # -- data APIs ----------------------------------------------------------

    def fetch_minute_bars(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
    ) -> pl.DataFrame:
        """THS_HF 高频序列（/high_frequency），Interval 由 freq 映射。

        单命令行数由调用方分片控制（-4304 ≤200 万条）。
        """
        interval = _FREQ_TO_INTERVAL.get(freq)
        if interval is None:
            raise ValueError(
                f"freq {freq!r} 不支持（THS_HF Interval 档位 {sorted(_FREQ_TO_INTERVAL)}）"
            )
        ifind_codes = [asset_id_to_ifind_code(c) for c in codes]
        resp = self._data_call(
            "/high_frequency",
            {
                "codes": ",".join(ifind_codes),
                "indicators": "open,high,low,close,volume,amount",
                "starttime": f"{start.isoformat()} 00:00:00",
                "endtime": f"{end.isoformat()} 23:59:59",
                "functionpara": {"Interval": str(interval)},
            },
            f"THS_HF({ifind_codes[0]}..×{len(ifind_codes)} {start}~{end} I{interval})",
        )
        return _tables_to_frames(
            resp, ("open", "high", "low", "close", "volume", "amount"),
        )

    def fetch_fundflow(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
        indicators: Iterable[str] | None = None,
    ) -> pl.DataFrame:
        """THS_HF 分档资金流（L2-T1）：25 个资金流指标列随分钟 bar 返回。

        ``indicators`` 缺省全 25 列；子集供 dataVol 口径探针用（先 1 列
        再 25 列两次调用对比 dataVol，侦察 V1）。单命令行数约束与分钟线
        同（-4304 ≤200 万条，行数=bar 数与指标数无关——**但 dataVol 计量
        口径未知**，配额闸门按行估、实际计量由响应 dataVol 记账）。
        """
        interval = _FREQ_TO_INTERVAL.get(freq)
        if interval is None:
            raise ValueError(
                f"freq {freq!r} 不支持（THS_HF Interval 档位 {sorted(_FREQ_TO_INTERVAL)}）"
            )
        cols = tuple(indicators) if indicators is not None else FUNDFLOW_INDICATORS
        unknown = [c for c in cols if c not in FUNDFLOW_INDICATORS]
        if unknown:
            raise ValueError(
                f"未知资金流指标 {unknown}（支持清单见 FUNDFLOW_INDICATORS，"
                f"共 {len(FUNDFLOW_INDICATORS)} 列）"
            )
        if not cols:
            raise ValueError("indicators 为空——至少请求一列（G5：空请求无意义）")
        ifind_codes = [asset_id_to_ifind_code(c) for c in codes]
        resp = self._data_call(
            "/high_frequency",
            {
                "codes": ",".join(ifind_codes),
                "indicators": ",".join(cols),
                "starttime": f"{start.isoformat()} 00:00:00",
                "endtime": f"{end.isoformat()} 23:59:59",
                "functionpara": {"Interval": str(interval)},
            },
            f"THS_HF_FF({ifind_codes[0]}..×{len(ifind_codes)} {start}~{end} "
            f"I{interval} ×{len(cols)}ind)",
        )
        return _tables_to_frames(resp, cols)

    def get_data_volume(self) -> dict[str, Any]:
        """/get_data_volume 配额余量（回灌调度依据）。"""
        self._bucket.acquire()
        return self._post(
            "/get_data_volume", {}, {"access_token": self.get_access_token()}
        )


# ---------------------------------------------------------------------------
# mock 客户端（离线合成，覆盖全部管道代码路径）
# ---------------------------------------------------------------------------

def _session_minutes(d: date, freq: str) -> list[datetime]:
    """A 股连续竞价 bar 时间轴：09:30-11:29 + 13:00-14:59（不含集合竞价）。"""
    step = _FREQ_TO_INTERVAL[freq]
    out: list[datetime] = []
    for h0, m0, h1, m1 in ((9, 30, 11, 30), (13, 0, 15, 0)):
        t = datetime(d.year, d.month, d.day, h0, m0)
        end = datetime(d.year, d.month, d.day, h1, m1)
        while t < end:
            out.append(t)
            t += timedelta(minutes=step)
    return out


def _mock_price(code: str, d: date, i: int) -> float:
    """确定性伪随机价格（同 code+date+i 可复现）。"""
    seed = (hash((code, d.isoformat())) % 9973) + i * 37
    return round(10.0 + (seed % 2000) / 100.0, 2)


def _stable_seed(*parts: object) -> int:
    """跨进程稳定的确定性种子（blake2b 摘要取整）。

    注意与 ``_mock_price`` 的 ``hash()`` 区分：str 哈希按进程加盐，
    分钟线 mock 沿用历史实现（进程内确定即可）；资金流 mock 是 L2-T1
    新增，从第一天起就用稳定种子（对账测试需要跨调用可复现）。
    """
    digest = hashlib.blake2b("|".join(str(p) for p in parts).encode(), digest_size=8)
    return int.from_bytes(digest.digest(), "big")


def _split_total(total: int, n: int, seed: int) -> list[int]:
    """把 ``total`` 确定性拆成 ``n`` 份非负整数（和恰为 total）。

    LCG 权重 → 归一 → 取整 → 余数补给末位。资金流 13 档拆分用
    （12 个量桶 + 1 个小单残余档，侦察 V4 六档加总 ≤ 总量校验的设计基础）。
    """
    state = seed or 1
    weights: list[float] = []
    for _ in range(n):
        state = (state * 6364136223846793005 + 1442695040888963407) % (1 << 63)
        weights.append((state >> 11) / float(1 << 52) + 0.05)  # 避免零权重
    s = sum(weights)
    parts = [int(total * w / s) for w in weights]
    parts[-1] += total - sum(parts)
    return parts


#: 资金流量桶拆分顺序（与 FUNDFLOW_INDICATORS 中 *_volume 列同序）
_VOLUME_BUCKET_COLUMNS: tuple[str, ...] = tuple(
    c[: -len("_volume")]
    for c in FUNDFLOW_INDICATORS
    if c.endswith("_volume")
)


def _mock_fundflow_bars(code: str, d: date, freq: str) -> dict[str, list[Any]]:
    """单 code 单日的资金流行（全部 25 列，日内顺序）。

    合成纪律（侦察 §2.2 口径审计的 mock 内化）：
    - ``large_amt_timeline`` = 特大+大单主动净买额的**日内累计**（vendor
      分时语义，M1 公式逐 bar cumsum）；
    - 六档量加总 ≤ 该 bar 总量（差额即小单档，V4 抽验恒等式在 mock 成立）；
    - 量列整数（手）、额列 = 量 × 当 bar 价格（稳定种子定价，跨进程可复现）。
    """
    out: dict[str, list[Any]] = {c: [] for c in FUNDFLOW_BAR_COLUMNS}
    cum_main_net = 0.0
    for i, t in enumerate(_session_minutes(d, freq)):
        seed = _stable_seed(code, d.isoformat(), i)
        px = 10.0 + (seed % 200_000) / 100.0 / 100.0  # 10.00 ~ 30.00
        total_vol = 1_000 + seed % 50_000
        # 13 份 = 12 个量桶 + 1 个小单残余档（残余不落列——THS_HF 无小单列，
        # 差额即小单，侦察 V4 的六档加总 < 总量恒等式在 mock 成立）
        buckets = _split_total(
            total_vol, len(_VOLUME_BUCKET_COLUMNS) + 1, seed >> 7,
        )[: len(_VOLUME_BUCKET_COLUMNS)]
        row: dict[str, Any] = {"asset_id": code, "ts": t}
        for name, vol in zip(_VOLUME_BUCKET_COLUMNS, buckets):
            row[f"{name}_volume"] = float(vol)
            row[f"{name}_amount"] = round(vol * px, 2)
        cum_main_net += (
            row["active_buy_large_amount"] + row["active_buy_main_amount"]
            - row["active_sell_large_amount"] - row["active_sell_main_amount"]
        )
        row["large_amt_timeline"] = round(cum_main_net, 2)
        for c in FUNDFLOW_BAR_COLUMNS:
            out[c].append(row[c])
    return out


class IFindMockClient:
    """离线合成数据客户端——无凭证时代码路径全覆盖（同一契约）。

    数据确定性可复现（seed = code+date）；quota 记账照走 QuotaTracker
    （预算闸门行为与真实客户端一致，可模拟配额耗尽）。

    ``datavol_multiplier``（L2-T1）：资金流调用的 dataVol 计量倍率——
    ``dataVol = 行数 × multiplier``。1 = 按行计量（默认，当前已知口径）；
    25 = 按 指标×行 计量的风险假设（V1；全 25 指标拉取时的当量）。
    dataVol 口径探针（pipelines.fundflow_ingest.run_datavol_probe）用它
    验证「API dataVol vs 落湖行数」偏差检测逻辑本身。
    """

    def __init__(
        self,
        quota_budget: int = WEEKLY_QUOTE_QUOTA,
        trading_days: Iterable[date] | None = None,
        datavol_multiplier: int = 1,
    ) -> None:
        self.quota = QuotaTracker(weekly_budget=quota_budget)
        self._trading_days = list(trading_days) if trading_days is not None else None
        self._datavol_multiplier = datavol_multiplier
        self.requests = 0

    def _is_trading_day(self, d: date) -> bool:
        if self._trading_days is not None:
            return d in set(self._trading_days)
        if d.weekday() >= 5:
            return False
        return True  # 简化：周末休市；法定假日由管道层日历负责

    def fetch_minute_bars(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
    ) -> pl.DataFrame:
        if freq not in _FREQ_TO_INTERVAL:
            raise ValueError(f"freq {freq!r} 不支持")
        self.requests += 1
        rows: dict[str, list[Any]] = {k: [] for k in MINUTE_BAR_COLUMNS}
        d = start
        while d <= end:
            if self._is_trading_day(d):
                for code in codes:
                    for i, t in enumerate(_session_minutes(d, freq)):
                        px = _mock_price(code, d, i)
                        vol = 1_000 + ((i * 911 + hash(code) % 97) % 50_000)
                        rows["asset_id"].append(code)
                        rows["ts"].append(t)
                        rows["open"].append(round(px - 0.05, 2))
                        rows["high"].append(round(px + 0.08, 2))
                        rows["low"].append(round(px - 0.08, 2))
                        rows["close"].append(px)
                        rows["volume"].append(float(vol))
                        rows["amount"].append(round(px * vol, 2))
            d += timedelta(days=1)
        n = len(rows["asset_id"])
        self.quota.record(n)  # mock 与真实 dataVol 同口径：返回行数
        return pl.DataFrame(rows, schema=_canonical_schema())

    def fetch_fundflow(
        self,
        codes: list[str],
        start: date,
        end: date,
        freq: str = "1m",
        indicators: Iterable[str] | None = None,
    ) -> pl.DataFrame:
        if freq not in _FREQ_TO_INTERVAL:
            raise ValueError(f"freq {freq!r} 不支持")
        cols = tuple(indicators) if indicators is not None else FUNDFLOW_INDICATORS
        unknown = [c for c in cols if c not in FUNDFLOW_INDICATORS]
        if unknown or not cols:
            raise ValueError(
                f"indicators 非法：{unknown or '空'}（支持清单 FUNDFLOW_INDICATORS）"
            )
        self.requests += 1
        rows: dict[str, list[Any]] = {c: [] for c in ("asset_id", "ts", *cols)}
        d = start
        while d <= end:
            if self._is_trading_day(d):
                for code in codes:
                    day = _mock_fundflow_bars(code, d, freq)
                    for k in rows:
                        rows[k].extend(day[k])
            d += timedelta(days=1)
        n = len(rows["asset_id"])
        # dataVol 口径模拟：dataVol = 行数 × 倍率（1=按行；25=按指标×行假设）
        self.quota.record(n * self._datavol_multiplier)
        return pl.DataFrame(rows, schema={
            "asset_id": pl.Utf8,
            "ts": pl.Datetime("us"),
            **{c: pl.Float64 for c in cols},
        })

    def get_data_volume(self) -> dict[str, Any]:
        return {
            "errorcode": 0,
            "errmsg": "",
            "mock": True,
            **self.quota.as_dict(),
        }


# ---------------------------------------------------------------------------
# 工厂（凭证/mock 分派）
# ---------------------------------------------------------------------------

def mock_from_env() -> bool:
    """``CQUANT_IFIND_MOCK`` 环境变量是否启用 mock（'1'/'true'）。"""
    return os.environ.get("CQUANT_IFIND_MOCK", "").strip().lower() in ("1", "true")


def create_ifind_client(
    mock: bool | None = None,
    refresh_token: str | None = None,
    quota_budget: int = WEEKLY_QUOTE_QUOTA,
    token_cache_path: str | Path = "data/ifind/access_token.cache",
    trading_days: Iterable[date] | None = None,
) -> IFindClient:
    """按环境/参数分派真实或 mock 客户端。

    优先级：显式 ``mock`` 参数 > ``CQUANT_IFIND_MOCK`` 环境变量。
    真实模式凭证：``refresh_token`` 参数 > ``CQUANT_IFIND_REFRESH_TOKEN`` >
    ``IFIND_REFRESH_TOKEN``（spike 兼容）。两者皆无 → RuntimeError（G5）。
    """
    if mock is None:
        mock = mock_from_env()
    if mock:
        logger.info("iFinD 连接器运行于 mock 模式（离线合成数据）")
        return IFindMockClient(quota_budget=quota_budget, trading_days=trading_days)

    token = (
        refresh_token
        or os.environ.get("CQUANT_IFIND_REFRESH_TOKEN")
        or os.environ.get("IFIND_REFRESH_TOKEN")
    )
    if not token:
        raise RuntimeError(
            "iFinD 真实模式需要凭证：设置 CQUANT_IFIND_REFRESH_TOKEN（iFinD 超级命令"
            "客户端「工具 → refresh_token 查询/更新」获取），或用 mock 模式"
            "（CQUANT_IFIND_MOCK=1 / --mock）"
        )
    return IFindHTTPClient(
        refresh_token=token,
        token_cache_path=token_cache_path,
        quota_budget=quota_budget,
    )


# ---------------------------------------------------------------------------
# DataConnector 适配器（接入既有 connector 框架）
# ---------------------------------------------------------------------------

class IFindConnector(DataConnector):
    """cQuant connector 框架适配层（source_name='ifind_http'）。

    真实数据规范化到 silver schema 发生在管道层（minute_ingest），本层
    返回 vendor 原生形态的 RawBatch（分钟线规范列）。
    """

    def __init__(self, client: IFindClient | None = None) -> None:
        self._client = client

    @property
    def client(self) -> IFindClient:
        if self._client is None:
            self._client = create_ifind_client()
        return self._client

    @property
    def source_name(self) -> str:
        return "ifind_http"

    @property
    def supported_markets(self) -> list[Market]:
        return [Market.CN]

    @property
    def supported_frequencies(self) -> list[Frequency]:
        return [Frequency.M1, Frequency.M5, Frequency.M15, Frequency.M30, Frequency.H1]

    def fetch(self, spec: DataSpec) -> Iterable[RawBatch]:
        """按 spec 拉分钟线，逐批 yield（月分片由管道层做，这里单批直达）。"""
        freq = spec.frequency.value
        codes = list(spec.symbols)
        if not codes:
            raise ValueError("IFindConnector.fetch 需要 spec.symbols 非空（全市场分片由管道负责）")
        df = self.client.fetch_minute_bars(codes, spec.start_date, spec.end_date, freq=freq)
        yield RawBatch(
            source=self.source_name,
            dataset="minute_bar",
            data=df,
            fetched_at=datetime.now(tz=UTC).isoformat(),
            spec=spec,
        )
