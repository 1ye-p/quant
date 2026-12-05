#!/usr/bin/env python3
"""T1 调研卡原型：同花顺 iFinD HTTP API 历史 L2 数据接入 spike。

两个模式：
  --mock        离线模式：生成 1 股 × 1 日的合成数据（1min K 线 + 3s 十档快照），
                走完整落湖路径（hive 分区 parquet + 原子 rename + DuckDB 视图），
                验证 schema 可行性并输出行数对账。不需要凭证。
  --real        真实模式：调用 quantapi.51ifind.com（需要 IFIND_REFRESH_TOKEN 环境变量，
                付费账号）。拉 1 股 × 1 日的 THS_HF 分钟线 + THS_SS 快照并落湖。

不触碰生产 catalog（data/catalog.duckdb）；一切产物落 /tmp/cquant-ifind-spike/。

用法：
  conda run -n cQuanty python scripts/spike/ths_ifind_l2_spike.py --mock
  IFIND_REFRESH_TOKEN=xxx conda run -n cQuanty python scripts/spike/ths_ifind_l2_spike.py --real \
      --code 600519.SH --date 2026-11-28

调研报告：docs/research/2026-12-04-ths-l2-research.md
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://quantapi.51ifind.com/api/v1"
SPIKE_ROOT = Path("/tmp/cquant-ifind-spike")
LAKE_ROOT = SPIKE_ROOT / "lake"

# 官方 HTTP 手册（nnquant/ifindpy docs/ifind_http_manual.pdf, 错误说明节）确认的硬约束
PER_COMMAND_ROW_LIMIT = 2_000_000  # -4304(THS_HF)/-4306(THS_SS): 单条命令 <= 200 万条
SNAPSHOT_SAME_DAY_ONLY = True  # -4209: Snapshot 起止必须同一天
REQUESTS_PER_MINUTE = 600  # -4400: 每分钟最多 600 条请求
WEEKLY_QUOTE_QUOTA = 150_000_000  # -4302: 报价数据 1.5 亿条/周


class IFindApiError(RuntimeError):
    """iFinD API 显式错误（errorcode != 0）。不吞错（G5 纪律）。"""

    def __init__(self, errorcode: int, errmsg: str, context: str) -> None:
        super().__init__(f"[{context}] errorcode={errorcode} errmsg={errmsg}")
        self.errorcode = errorcode
        self.errmsg = errmsg
        self.context = context


class IFindHTTPClient:
    """最小 iFinD HTTP API 客户端（stdlib only，避免给项目引新依赖）。

    token 管理：refresh_token 换 access_token（7 天有效，-1302 过期自动重取；
    每日获取次数有限制 -1305，故缓存到 spike 目录复用）。
    """

    def __init__(self, refresh_token: str, base_url: str = DEFAULT_BASE_URL) -> None:
        self._refresh_token = refresh_token
        self._base_url = base_url.rstrip("/")
        self._access_token: str | None = None
        self._token_cache = SPIKE_ROOT / "access_token.cache"

    def _post(self, path: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", **headers}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise IFIndTransportError(f"HTTP {e.code} on {path}: {e.read()[:200]!r}") from e

    def get_access_token(self, refresh: bool = False) -> str:
        if not refresh and self._access_token:
            return self._access_token
        if not refresh and self._token_cache.exists():
            cached = self._token_cache.read_text(encoding="utf-8").strip()
            if cached:
                self._access_token = cached
                return cached
        path = "/update_access_token" if refresh else "/get_access_token"
        out = self._post(path, {}, {"refresh_token": self._refresh_token})
        token = out.get("access_token") or out.get("data", {}).get("access_token")
        if not token:
            raise IFIndTransportError(f"token response missing access_token: {list(out)[:5]}")
        self._access_token = token
        self._token_cache.parent.mkdir(parents=True, exist_ok=True)
        self._token_cache.write_text(token, encoding="utf-8")
        return token

    def _data_call(self, path: str, payload: dict[str, Any], context: str) -> dict[str, Any]:
        """数据调用：errorcode != 0 显式抛错；token 过期类错误码自动刷新一次重试。"""
        for attempt in (1, 2):
            token = self.get_access_token(refresh=attempt == 2)
            out = self._post(path, payload, {"access_token": token})
            code = int(out.get("errorcode", -1))
            if code == 0:
                return out
            if code in (-1010, -1003, -1300, -1302) and attempt == 1:
                continue  # token 失效 -> 刷新后重试一次
            raise IFindApiError(code, str(out.get("errmsg", "")), context)
        raise IFIndTransportError(f"{context}: unreachable retry state")

    # ---- 数据接口（手册二、各函数 URL） ----

    def fetch_minute_bars(
        self, codes: list[str], start: str, end: str,
        indicators: str = "open,high,low,close,volume,amount",
        interval_min: int = 1,
    ) -> dict[str, Any]:
        """THS_HF 高频序列：/high_frequency。Interval 1/3/5/10/15/30/60 分钟。"""
        return self._data_call("/high_frequency", {
            "codes": ",".join(codes),
            "indicators": indicators,
            "starttime": start,
            "endtime": end,
            "functionpara": {"Interval": str(interval_min)},
        }, f"THS_HF({codes[0]}..×{len(codes)})")

    def fetch_snapshots(
        self, codes: list[str], day: str,
        indicators: str | None = None,
    ) -> dict[str, Any]:
        """THS_SS 日内快照：/snap_shot。十档盘口历史快照。

        -4209：起止必须同一天 → 按日组织调用。
        默认指标集 = 手册「日内快照」节股票类指标全集（57 列）。
        """
        if indicators is None:
            ind = ["tradeDate", "tradeTime", "preClose", "open", "high", "low", "latest",
                   "amt", "vol", "amount", "volume", "tradeNum"]
            for lvl in range(10, 0, -1):
                ind.append(f"bid{lvl}")
            for lvl in range(1, 11):
                ind.append(f"ask{lvl}")
            for lvl in range(10, 0, -1):
                ind.append(f"bidSize{lvl}")
            for lvl in range(1, 11):
                ind.append(f"askSize{lvl}")
            ind += ["avgBuyPrice", "avgSellPrice", "totalBuyVolume", "totalSellVolume"]
            indicators = ",".join(ind)
        return self._data_call("/snap_shot", {
            "codes": ",".join(codes),
            "indicators": indicators,
            "starttime": f"{day} 09:00:00",
            "endtime": f"{day} 15:30:00",
        }, f"THS_SS({codes[0]}..×{len(codes)} @{day})")

    def get_data_volume(self) -> dict[str, Any]:
        """/get_data_volume 数据量查询（配额余量监控）。"""
        return self._post("/get_data_volume", {}, {"access_token": self.get_access_token()})


class IFIndTransportError(RuntimeError):
    """网络/协议层错误。"""


# ---------------------------------------------------------------------------
# 落湖路径（对接 db-assessment 路线 B 的 hive 分区布局）
# ---------------------------------------------------------------------------

def _atomic_write_parquet(
    rows: list[dict[str, Any]], dest: Path, sort_keys: tuple[str, ...],
) -> None:
    """写 parquet：.tmp -> 原子 rename，分区级幂等重写（路线 B 惯例）。"""
    import polars as pl

    df = pl.DataFrame(rows).sort(list(sort_keys))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".parquet.tmp")
    df.write_parquet(tmp, compression="zstd", statistics=True)
    tmp.rename(dest)


def write_minute_partition(rows: list[dict[str, Any]], year: int, month: int) -> Path:
    """分钟线分区：lake/silver/prices/freq=1m/year=YYYY/month=MM.parquet。"""
    dest = LAKE_ROOT / "silver" / "prices" / "freq=1m" / f"year={year}" / f"month={month}.parquet"
    _atomic_write_parquet(rows, dest, ("asset_id", "ts"))
    return dest


def write_snapshot_partition(rows: list[dict[str, Any]], year: int, month: int, day: int) -> Path:
    """快照分区：lake/silver/l2/snapshots3s/year=YYYY/month=MM/day=DD.parquet。

    快照按日分区：与 THS_SS 单日拉取约束（-4209）对齐，分区级幂等重写单位 = 日。
    """
    dest = (LAKE_ROOT / "silver" / "l2" / "snapshots3s" / f"year={year}"
            / f"month={month}" / f"day={day}.parquet")
    _atomic_write_parquet(rows, dest, ("asset_id", "ts"))
    return dest


def verify_with_duckdb_views() -> dict[str, Any]:
    """DuckDB 外部视图验证 + 行数对账（内存库，不碰生产 catalog）。"""
    import duckdb

    con = duckdb.connect(database=":memory:")
    minute_glob = str(LAKE_ROOT / "silver" / "prices" / "freq=1m" / "*" / "*.parquet")
    snap_glob = str(LAKE_ROOT / "silver" / "l2" / "snapshots3s" / "*" / "*" / "*.parquet")
    con.execute(
        f"CREATE VIEW silver_prices_1min AS "
        f"SELECT * FROM read_parquet('{minute_glob}', hive_partitioning=true)")
    con.execute(
        f"CREATE VIEW silver_l2_snapshots AS "
        f"SELECT * FROM read_parquet('{snap_glob}', hive_partitioning=true)")
    out: dict[str, Any] = {}
    out["minute_rows"] = con.execute("SELECT COUNT(*) FROM silver_prices_1min").fetchone()[0]
    out["minute_assets"] = con.execute(
        "SELECT COUNT(DISTINCT asset_id) FROM silver_prices_1min").fetchone()[0]
    out["snapshot_rows"] = con.execute("SELECT COUNT(*) FROM silver_l2_snapshots").fetchone()[0]
    out["snapshot_assets"] = con.execute(
        "SELECT COUNT(DISTINCT asset_id) FROM silver_l2_snapshots").fetchone()[0]
    out["snapshot_cols"] = [r[0] for r in con.execute(
        "SELECT column_name FROM duckdb_columns() "
        "WHERE table_name='silver_l2_snapshots' ORDER BY column_index").fetchall()]
    # 谓词下推抽查：单资产时间窗扫描行数应等于该资产全量（1 股场景）
    out["snapshot_window_probe"] = con.execute(
        "SELECT COUNT(*) FROM silver_l2_snapshots WHERE asset_id='600519.SH' "
        "AND ts BETWEEN '2026-11-27 09:30:00' AND '2026-11-27 11:30:00'").fetchone()[0]
    con.close()
    return out


# ---------------------------------------------------------------------------
# mock 数据生成（离线验证 schema）
# ---------------------------------------------------------------------------

def _session_minutes(d: date) -> list[datetime]:
    """A 股连续竞价 4h = 240 根 1min bar（不含集合竞价 bar）。"""
    out: list[datetime] = []
    for h0, m0, h1, m1 in ((9, 30, 11, 30), (13, 0, 15, 0)):
        t = datetime(d.year, d.month, d.day, h0, m0)
        end = datetime(d.year, d.month, d.day, h1, m1)
        while t < end:
            out.append(t)
            t += timedelta(minutes=1)
    return out


def gen_mock_minute(code: str, d: date) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    px = 1500.0
    for i, t in enumerate(_session_minutes(d)):
        px = max(1.0, px + ((i * 37) % 23 - 11) * 0.05)
        rows.append({
            "asset_id": code, "ts": t,
            "open": round(px - 0.3, 2), "high": round(px + 0.5, 2),
            "low": round(px - 0.5, 2), "close": round(px, 2),
            "volume": 10_000 + (i * 911) % 50_000,
            "amount": round(px * (10_000 + (i * 911) % 50_000), 2),
            # 派生列：由 rules 层（market_calendar）按 session prev_close 计算，撮合内核只比较
            "limit_up": round(1650.0, 2), "limit_down": round(1350.0, 2),
        })
    return rows


def gen_mock_snapshots(code: str, d: date, step_seconds: int = 3) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, t in enumerate(_session_minutes(d)):
        for s in range(0, 60, step_seconds):
            ts = t + timedelta(seconds=s)
            bid0 = 1500.0 + ((i + s) % 17) * 0.01
            row: dict[str, Any] = {
                "asset_id": code, "ts": ts,
                "pre_close": 1500.0, "open": 1499.8, "high": 1501.2, "low": 1498.9,
                "latest": round(bid0 + 0.01, 2),
                "vol": 100 + (i * 13 + s) % 900,
                "amt": round((bid0 + 0.01) * (100 + (i * 13 + s) % 900), 2),
                "volume": 5_000_000 + i * 21_000,
                "amount": round(1500.0 * (5_000_000 + i * 21_000), 2),
                "trade_num": 2_000 + i * 8,
            }
            for lvl in range(1, 11):
                row[f"bid{lvl}"] = round(bid0 - (lvl - 1) * 0.01, 2)
                row[f"ask{lvl}"] = round(bid0 + lvl * 0.01, 2)
                row[f"bid_size{lvl}"] = 500 + ((i + lvl * 7) % 40) * 10
                row[f"ask_size{lvl}"] = 480 + ((i + lvl * 5) % 42) * 10
            row["avg_buy_price"] = round(bid0 + 0.005, 3)
            row["avg_sell_price"] = round(bid0 + 0.015, 3)
            row["total_buy_volume"] = sum(row[f"bid_size{l}"] for l in range(1, 11))
            row["total_sell_volume"] = sum(row[f"ask_size{l}"] for l in range(1, 11))
            rows.append(row)
    return rows


def run_mock(code: str, day: date) -> int:
    SPIKE_ROOT.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    minute_rows = gen_mock_minute(code, day)
    snap_rows = gen_mock_snapshots(code, day)
    p1 = write_minute_partition(minute_rows, day.year, day.month)
    p2 = write_snapshot_partition(snap_rows, day.year, day.month, day.day)
    write_s = time.perf_counter() - t0

    verify = verify_with_duckdb_views()
    snap_bytes = p2.stat().st_size
    print(json.dumps({
        "mode": "mock",
        "code": code, "day": day.isoformat(),
        "minute_generated": len(minute_rows),
        "snapshot_generated": len(snap_rows),
        "minute_partition": str(p1), "minute_partition_bytes": p1.stat().st_size,
        "snapshot_partition": str(p2), "snapshot_partition_bytes": snap_bytes,
        "snapshot_bytes_per_row_zstd": round(snap_bytes / max(1, len(snap_rows)), 1),
        "write_seconds": round(write_s, 3),
        "duckdb_view_reconciliation": verify,
        "reconciliation_ok": (
            verify["minute_rows"] == len(minute_rows)
            and verify["snapshot_rows"] == len(snap_rows)
            and verify["snapshot_window_probe"] == 2 * 60 * 20  # 上午 2h × 每 3s 一笔
        ),
    }, ensure_ascii=False, indent=2, default=str))
    ok = (verify["minute_rows"] == len(minute_rows)
          and verify["snapshot_rows"] == len(snap_rows)
          and verify["snapshot_window_probe"] == 2 * 60 * 20)
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# real 模式（需凭证）
# ---------------------------------------------------------------------------

def _tables_to_rows(resp: dict[str, Any], code_field: str = "thscode") -> list[dict[str, Any]]:
    """把 iFinD tables 结构压平为行列表（逐行 dict）。"""
    rows: list[dict[str, Any]] = []
    for table in resp.get("tables", []):
        thscode = table.get(code_field, "")
        tid = table.get("table", {})
        times = tid.get("time", [])
        cols: dict[str, list[Any]] = {k: v for k, v in tid.items() if k != "time"}
        n = len(times)
        for i in range(n):
            row = {"asset_id": thscode}
            t = times[i]
            row["ts"] = t if isinstance(t, str) else str(t)
            for k, vs in cols.items():
                row[k] = vs[i] if i < len(vs) else None
            rows.append(row)
    dv = resp.get("dataVol")
    if dv is not None:
        print(f"[dataVol] 本次命令消耗数据量: {dv}")
    return rows


def run_real(code: str, day: date) -> int:
    refresh_token = os.environ.get("IFIND_REFRESH_TOKEN")
    if not refresh_token:
        print("需要凭证：请设置 IFIND_REFRESH_TOKEN（付费 iFinD 账号在超级命令客户端"
              "「工具-refresh_token查询/更新」获取）。本原型只做文档级调研。", file=sys.stderr)
        return 2
    client = IFindHTTPClient(refresh_token)
    print("[quota-before]", json.dumps(client.get_data_volume(), ensure_ascii=False))

    # THS_HF：1 股 × 1 日 × 1min（240 行，远低于单命令 200 万上限）
    hf = client.fetch_minute_bars([code], f"{day} 09:00:00", f"{day} 15:30:00", interval_min=1)
    hf_rows = _tables_to_rows(hf)
    print(f"[THS_HF] rows={len(hf_rows)} sample={hf_rows[:2]}")

    # THS_SS：1 股 × 1 日十档快照（-4209 单日约束已内建）
    ss = client.fetch_snapshots([code], day.isoformat())
    ss_rows = _tables_to_rows(ss)
    print(f"[THS_SS] rows={len(ss_rows)}（即该股该日快照笔数，用于确认采样频率）")
    if ss_rows:
        times = sorted({r["ts"] for r in ss_rows})
        gaps = []
        for a, b in zip(times[:200], times[1:200]):
            try:
                ta = datetime.strptime(str(a)[:19], "%Y-%m-%d %H:%M:%S")
                tb = datetime.strptime(str(b)[:19], "%Y-%m-%d %H:%M:%S")
                gaps.append(int((tb - ta).total_seconds()))
            except ValueError:
                pass
        common = max(set(gaps), key=gaps.count) if gaps else None
        print(f"[THS_SS] 采样间隔推断（众数）: {common}s · 覆盖 {times[0]} ~ {times[-1]}")

    p1 = write_minute_partition(hf_rows, day.year, day.month)
    p2 = write_snapshot_partition(ss_rows, day.year, day.month, day.day)
    print(f"[lake] minute -> {p1} ({p1.stat().st_size}B)")
    print(f"[lake] snapshot -> {p2} ({p2.stat().st_size}B)")
    print("[quota-after]", json.dumps(client.get_data_volume(), ensure_ascii=False))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mock", action="store_true", help="离线合成数据验证落湖 schema")
    ap.add_argument("--real", action="store_true", help="真实调用（需 IFIND_REFRESH_TOKEN）")
    ap.add_argument("--code", default="600519.SH")
    ap.add_argument("--date", default="2026-11-27")
    args = ap.parse_args()
    day = date.fromisoformat(args.date)
    if args.mock:
        return run_mock(args.code, day)
    if args.real:
        return run_real(args.code, day)
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
