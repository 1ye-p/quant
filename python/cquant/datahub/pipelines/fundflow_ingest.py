"""cquant.datahub.pipelines.fundflow_ingest — 资金流回灌管道 + dataVol 口径探针（L2-T1）.

iFinD THS_HF 25 资金流指标列 → LakeWriter ``fundflow`` dataset 月分区 →
DuckDB 视图 ``silver_fundflow_1min``。仿 T1-A minute_ingest 三件套模式
（分片/增量锚/配额闸门全部复用既有设施）：

- **按月分批 + 按股票分片**：月分区是原子重写单位；``codes_per_command``
  控制 -4304（≤200 万条/命令）。
- **增量**：锚定 fundflow dataset 自己的 manifest ``max_trade_date``
  （与 prices 锚独立——资金流接入进度允许落后于分钟线；锚 = 数据自身
  MAX，禁 CURRENT_DATE）。
- **范围两档**：``scope='watchlist'``（默认，监视池，配额保守形态）/
  ``scope='all'``（全市场——**dataVol 口径结论出来前的升级决策归
  Lead+用户**，侦察 §7.2）。
- **配额闸门**：QuotaTracker.check_budget 按行预估拦截；**注意 dataVol
  实际计量口径未知**（按行 vs 指标×行，侦察 V1）——若按指标×行，实际
  消耗是预估 ×25，靠响应 dataVol 记账 + ``run_datavol_probe`` 对账发现。

G5：抓取失败/配额耗尽/锁号/空监视池全部显式抛出——不静默跳过任何
(月, 股票分片)。月分片中途失败已写分区幂等可重入。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from cquant.core.enums import Exchange
from cquant.datahub.connectors.ifind_http_connector import (
    FUNDFLOW_INDICATORS,
    IFindClient,
    IFindMockClient,
    create_ifind_client,
    mock_from_env,
)
from cquant.datahub.lake.writer import BARS_PER_DAY, LakeWriter, month_iter
from cquant.datahub.pipelines.minute_ingest import (
    DEFAULT_CODES_PER_COMMAND,
    _resolve_symbols,
)
from cquant.datahub.pipelines.watchlist import DEFAULT_WATCHLIST
from cquant.market_calendar.service import MarketCalendarService

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

SCOPES = ("watchlist", "all")


def run_fundflow_ingest(
    catalog: Catalog,
    start: date,
    end: date,
    freq: str = "1m",
    scope: str = "watchlist",
    watchlist_name: str = DEFAULT_WATCHLIST,
    symbols: list[str] | None = None,
    dry_run: bool = False,
    mock: bool | None = None,
    quota_budget: int | None = None,
    lake_root: str = "data/lake",
    codes_per_command: int = DEFAULT_CODES_PER_COMMAND,
    client: IFindClient | None = None,
) -> dict[str, Any]:
    """资金流回灌（iFinD THS_HF 25 指标列 → fundflow dataset → 视图）。

    Parameters
    ----------
    scope:
        ``watchlist``（默认）= 回灌 ``watchlist_name`` 池成员；
        ``all`` = 全市场（dataVol 口径未定前的激进档，配额当量见 dry-run
        报告的双口径估算）。
    symbols:
        显式股票清单（优先级最高，覆盖 scope）。
    dry_run:
        只出估算报告（零 API、零写盘、零配额）。报告同时给按行与按
        指标×行（×25）两种口径的配额当量——V1 裁决输入。

    Raises
    ------
    IFindQuotaExhaustedError / IFindAccountLockedError / IFindApiError / IFindTransportError
        显式上抛（G5）。ValueError：窗口/参数/空监视池。
    """
    if start > end:
        raise ValueError(f"回灌窗口非法：start={start} > end={end}")
    if freq not in BARS_PER_DAY:
        raise ValueError(f"freq {freq!r} 不支持（{sorted(BARS_PER_DAY)}）")
    if scope not in SCOPES:
        raise ValueError(f"scope {scope!r} 非法（允许 {SCOPES}）")

    svc = MarketCalendarService()
    writer = LakeWriter(catalog, lake_root=lake_root)

    # 增量锚：fundflow dataset 独立（数据自身 MAX；禁 CURRENT_DATE）
    anchor = writer.max_trade_date(freq, dataset="fundflow")
    eff_start = start
    anchor_note: str | None = None
    mode_mock = mock if mock is not None else mock_from_env()
    if anchor is not None and anchor + timedelta(days=1) > start:
        eff_start = anchor + timedelta(days=1)
        anchor_note = f"湖内锚 {anchor}，start 前移至 {eff_start}"
        if eff_start > end:
            return {
                "status": "up_to_date",
                "mode": "mock" if mode_mock else "real",
                "dataset": "fundflow",
                "freq": freq,
                "anchor": str(anchor),
                "start": str(start),
                "end": str(end),
                "months": [],
                "rows_written": 0,
            }

    # 范围解析：显式 symbols > watchlist 池 > 全市场
    scope_resolved_via: str
    if symbols:
        codes = list(symbols)
        scope_resolved_via = "explicit symbols"
    elif scope == "watchlist":
        from cquant.datahub.pipelines.watchlist import WatchlistStore

        store = WatchlistStore(catalog)
        if store.get(watchlist_name) is None:
            raise ValueError(
                f"监视池 {watchlist_name!r} 不存在（先建池：WatchlistStore.create "
                "或 API POST /datasets/watchlists）"
            )
        codes = store.members(watchlist_name)
        scope_resolved_via = f"watchlist:{watchlist_name}"
        if not codes:
            raise ValueError(
                f"监视池 {watchlist_name!r} 为空——加成员或改 scope='all'（G5："
                "空范围静默零行会掩盖配置缺失）"
            )
    else:
        codes = _resolve_symbols(catalog, None, eff_start, end)
        scope_resolved_via = "full market"

    trading_days = svc.trading_days(eff_start, end, Exchange.SSE)
    if not trading_days:
        raise ValueError(
            f"回灌窗口 {eff_start}~{end} 内无交易日（日历判定）——"
            "检查日期或节假日窗口"
        )
    months = month_iter(eff_start, end)
    month_reports: list[dict[str, Any]] = []

    # ---- dry-run：纯估算报告（双口径配额当量 = V1 裁决输入）----
    if dry_run:
        total_est = 0
        total_cmds = 0
        for y, m in months:
            days = sum(1 for d in trading_days if d.year == y and d.month == m)
            est = len(codes) * days * BARS_PER_DAY[freq]
            cmds = -(-len(codes) // codes_per_command)
            total_est += est
            total_cmds += cmds
            month_reports.append({
                "year": y, "month": m,
                "trading_days": days,
                "assets": len(codes),
                "estimated_rows": est,
                "commands": cmds,
            })
        n_ind = len(FUNDFLOW_INDICATORS)
        return {
            "status": "dry_run",
            "mode": "mock" if mode_mock else "real",
            "dataset": "fundflow",
            "freq": freq,
            "start": str(eff_start),
            "end": str(end),
            "anchor": str(anchor) if anchor else None,
            "anchor_note": anchor_note,
            "scope": scope,
            "scope_resolved_via": scope_resolved_via,
            "symbols": len(codes),
            "sample_symbols": codes[:5],
            "months": month_reports,
            "estimated_rows_total": total_est,
            "estimated_commands": total_cmds,
            "estimated_quota_weeks_by_rows": round(total_est / 150_000_000, 2),
            "estimated_quota_weeks_by_indicators_times_rows": round(
                total_est * n_ind / 150_000_000, 2
            ),
            "datavol_basis_note": (
                f"dataVol 口径未知（V1）：按行 = {round(total_est / 1.5e8, 2)} 周配额"
                f"当量；按指标×行（×{n_ind}）= "
                f"{round(total_est * n_ind / 1.5e8, 2)} 周——凭证后跑 "
                "run_datavol_probe 定口径"
            ),
            "rows_written": 0,
        }

    # ---- 实跑 ----
    if client is None:
        client = create_ifind_client(
            mock=mock,
            quota_budget=quota_budget if quota_budget is not None else 150_000_000,
            trading_days=trading_days,
        )

    quota_before = client.quota.as_dict()
    rows_total = 0

    for y, m in months:
        month_start = date(y, m, 1)
        next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
        month_end = date(next_y, next_m, 1) - timedelta(days=1)
        days_in_month = sum(1 for d in trading_days if d.year == y and d.month == m)

        month_rows_written = 0
        assets_seen: set[str] = set()
        fetch_end = min(month_end, end)
        for i in range(0, len(codes), codes_per_command):
            chunk = codes[i:i + codes_per_command]
            est = len(chunk) * days_in_month * BARS_PER_DAY[freq]
            client.quota.check_budget(est)  # -4302 客户端预防闸门（按行估）
            df = client.fetch_fundflow(chunk, month_start, fetch_end, freq=freq)
            if df.is_empty():
                raise RuntimeError(
                    f"THS_HF 资金流返回空数据（{len(chunk)} 股 × {month_start}~"
                    f"{fetch_end} freq={freq}）——空结果显式报错（G5：静默空会"
                    "掩盖配额/参数问题）"
                )
            info = writer.merge_write_month_partition(df, freq, y, m, dataset="fundflow")
            month_rows_written += info.written_rows
            rows_total += info.written_rows
            assets_seen.update(df["asset_id"].unique().to_list())

        month_reports.append({
            "year": y, "month": m,
            "assets": len(assets_seen),
            "rows_written": month_rows_written,
            "partition": writer.partition_key(freq, y, m, dataset="fundflow"),
        })

    views = writer.ensure_lake_views(freqs=(freq,), dataset="fundflow")
    report: dict[str, Any] = {
        "status": "completed",
        "mode": "mock" if isinstance(client, IFindMockClient) else "real",
        "dataset": "fundflow",
        "freq": freq,
        "start": str(eff_start),
        "end": str(end),
        "anchor": str(anchor) if anchor else None,
        "anchor_note": anchor_note,
        "scope": scope,
        "scope_resolved_via": scope_resolved_via,
        "symbols": len(codes),
        "months": month_reports,
        "rows_written": rows_total,
        "quota_before": quota_before,
        "quota_after": client.quota.as_dict(),
        "views": views,
    }
    logger.info(
        "fundflow_ingest 完成：freq=%s %s~%s，%d 股，%d 月分片，%d 行",
        freq, eff_start, end, len(codes), len(months), rows_total,
    )
    return report


# ---------------------------------------------------------------------------
# dataVol 口径探针（凭证到位后第一个跑——侦察 V1 / 任务卡 §5）
# ---------------------------------------------------------------------------

class FundFlowDataVolMismatchError(RuntimeError):
    """dataVol 三方对账偏差超容忍度（G5 显式报警）。"""


def _fundflow_view_count(catalog: Catalog, freq: str = "1m") -> int | None:
    """视图 COUNT（视图不存在返回 None——探针报告区分「无视图」与「0 行」）。"""
    view = f"silver_fundflow_{freq[:-1]}min"
    try:
        return int(
            catalog.query(f"SELECT COUNT(*) AS n FROM {view}").item(0, "n")
        )
    except Exception as exc:  # 视图缺失是合法前置态，探针要报告而非崩
        logger.debug("fundflow 视图查询失败（%s）", exc)
        return None


def run_datavol_probe(
    catalog: Catalog,
    client: IFindClient,
    code: str,
    day: date,
    freq: str = "1m",
    lake_root: str = "data/lake",
    tolerance_pct: float = 1.0,
    strict: bool = True,
) -> dict[str, Any]:
    """dataVol 口径探针：**API dataVol vs 落湖行数 vs 视图 COUNT 三方对账**。

    流程（凭证后第一跑的执行体，侦察 V1 实验的直接工具）：
    1. 快照 client 配额记帐（API 响应 dataVol 的累计值）与 manifest 行数；
    2. 对 ``code`` × ``day`` 跑一次最小回灌（1 股 1 日，幂等可重入）；
    3. 三方取增量：``api_datavol``（quota.spent 差）/ ``lake_rows``
       （manifest row_count 差）/ ``view_count``（视图 COUNT，建视图后）；
    4. 两两偏差 > ``tolerance_pct``% → ``strict=True`` 抛
       FundFlowDataVolMismatchError（G5），否则仅记录。

    口径判读（``datavol_per_row``）：≈1 → 按行计量；≈指标数（25）→ 按
    指标×行计量（全市场方案作废，退池化）；其余 → 未知口径，人工排查。

    mock 验证：``IFindMockClient(datavol_multiplier=1)`` → ok=True；
    ``datavol_multiplier=25`` → 模拟按指标×行口径，偏差 ~2400% 被检出。
    """
    writer = LakeWriter(catalog, lake_root=lake_root)
    writer.ensure_manifest_table()

    def _lake_rows() -> int:
        rows = writer.manifest_rows(freq, dataset="fundflow")
        return int(sum(r["row_count"] or 0 for r in rows))

    spent_before = client.quota.spent
    lake_before = _lake_rows()

    report = run_fundflow_ingest(
        catalog, start=day, end=day, freq=freq, symbols=[code],
        lake_root=lake_root, client=client,
    )
    if report["status"] != "completed":
        raise RuntimeError(
            f"探针回灌未完成（status={report['status']}）——探针要求最小回灌真实落湖"
        )

    api_datavol = client.quota.spent - spent_before
    lake_rows = _lake_rows() - lake_before
    writer.ensure_lake_views(freqs=(freq,), dataset="fundflow")
    view_total = _fundflow_view_count(catalog, freq)

    deviations: dict[str, float] = {}
    if lake_rows > 0:
        deviations["api_vs_lake_pct"] = round(
            abs(api_datavol - lake_rows) / lake_rows * 100.0, 3
        )
        if view_total is not None:
            # 视图 vs manifest：两边都是并入探针样本后的全量（视图读 parquet
            # 实时、manifest 是写入时点快照——不一致=分区文件被外力改动）
            deviations["view_vs_lake_pct"] = round(
                abs(view_total - _lake_rows()) / _lake_rows() * 100.0, 3
            )
    else:
        # 幂等重跑（样本 (code, day) 已在湖）→ 无增量可测，探针要求换新日期
        deviations["no_increment"] = 100.0
    ok = all(v <= tolerance_pct for v in deviations.values())
    per_row = round(api_datavol / lake_rows, 3) if lake_rows else None
    n_ind = len(FUNDFLOW_INDICATORS)
    if per_row is not None and abs(per_row - 1.0) <= 0.02:
        basis = "by_rows"
    elif per_row is not None and abs(per_row - n_ind) <= 0.5:
        basis = "by_indicators_times_rows"
    else:
        basis = "unknown"
    out: dict[str, Any] = {
        "ok": ok,
        "code": code,
        "day": str(day),
        "freq": freq,
        "api_datavol": api_datavol,
        "lake_rows": lake_rows,
        "view_count": view_total,
        "deviations_pct": deviations,
        "tolerance_pct": tolerance_pct,
        "datavol_per_row": per_row,
        "datavol_basis_hint": basis,
        "n_indicators": n_ind,
        "api_data_volume_raw": client.get_data_volume(),
        "note": (
            "口径结论栏空置待凭证——本探针在 mock 下只验证对账逻辑；真实口径"
            "判读（by_rows vs by_indicators_times_rows）是凭证后补验收项"
        ),
    }
    if not ok and strict:
        raise FundFlowDataVolMismatchError(
            f"dataVol 三方对账偏差超 {tolerance_pct}%：{deviations}"
            f"（api={api_datavol}, lake={lake_rows}, view={view_total}）"
            f"——口径 hint={basis}, per_row={per_row}"
        )
    return out
