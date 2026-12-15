"""L2-T3b 看板端点契约测试 — /l2/sentiment/overview / /l2/flows/ranking /
/l2/flows/{asset_id} + l2_divergence 告警接线.

契约锚点（docs/design/2026-12-14-l2-monitor-page.md §5）：
- §5.4 红线 1：value 全为 number 原始值（元/比例/z），无展示层格式化；
- §5.4 红线 2：as_of / available_at 键永在（无数据 = null）；
- §5.4 红线 4：空数据 = 空数组 + 完整外层，HTTP 200；
- §11-1 口径语义锁：main_net_inflow_1m = vendor **累计**（单调不减），
  main_net_ratio_1m = **bar 级**（逐 bar 波动可为负）——两条断言注释
  锁死，改动口径必须先改设计文档；
- §11-2 stale 判定下沉：is_stale 由服务端给出（盘中 + now-available_at>5min）；
- rank_lookback 端点侧现算（§11-3）：cutoff = as_of − lookback_bars 分钟。

合成湖与 test_l2_indicators.py 同构（3 股 × 3 日 × 4 bar，D0 warmup），
黄金值手算依据见该文件 docstring。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl
import pytest
from fastapi.testclient import TestClient

import cquant.api_server.deps as deps
from cquant.api_server.app import app
from cquant.datahub.catalog import Catalog
from cquant.datahub.lake.writer import (
    FUNDFLOW_BAR_COLUMNS,
    MINUTE_BAR_COLUMNS,
    LakeWriter,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]

_ASSETS = ["SSE:600000", "SSE:600036", "SZSE:000002"]
_SHORT = ["A", "B", "C"]
_D0, _D1, _D2 = date(2024, 3, 4), date(2024, 3, 5), date(2024, 3, 6)
_TODS = [(9, 31), (9, 32), (9, 33), (9, 34)]
_AVAIL_T1 = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)

_BASE = "/api/v1/l2"


def _ts(d: date, i: int) -> datetime:
    h, m = _TODS[i]
    return datetime(d.year, d.month, d.day, h, m)


def _prices_frame() -> pl.DataFrame:
    design: dict[date, dict[str, list[float]]] = {
        _D0: {"A": [10.0] * 4, "B": [20.0] * 4, "C": [30.0] * 4},
        _D1: {
            "A": [10.5, 10.5, 10.6, 10.6],
            "B": [19.5, 19.6, 21.2, 21.3],
            "C": [30.0, 30.5, 30.0, 30.5],
        },
        _D2: {"A": [10.4] * 4, "B": [20.5] * 4, "C": [30.5] * 4},
    }
    limits = {"A": (11.0, 9.0), "B": (21.0, 19.0), "C": (31.0, 29.0)}
    amounts = {"A": 300.0, "B": 100.0, "C": 500.0}
    rows: dict[str, list[Any]] = {k: [] for k in MINUTE_BAR_COLUMNS}
    for d in (_D0, _D1, _D2):
        for ai, a in enumerate(_ASSETS):
            s = _SHORT[ai]
            for bi in range(4):
                c = design[d][s][bi]
                hi = 11.0 if (s == "A" and d == _D1 and bi == 1) else c + 0.01
                rows["asset_id"].append(a)
                rows["ts"].append(_ts(d, bi))
                rows["open"].append(c - 0.01)
                rows["high"].append(hi)
                rows["low"].append(c - 0.02)
                rows["close"].append(c)
                rows["volume"].append(1000.0 * (bi + 1))
                rows["amount"].append(amounts[s] * (bi + 1))
                rows["limit_up"].append(limits[s][0])
                rows["limit_down"].append(limits[s][1])
    return pl.DataFrame(rows)


def _fundflow_frame() -> pl.DataFrame:
    rows: dict[str, list[Any]] = {k: [] for k in FUNDFLOW_BAR_COLUMNS}
    for d in (_D0, _D1, _D2):
        for ai, a in enumerate(_ASSETS):
            s = _SHORT[ai]
            tl = 0.0
            for bi in range(4):
                tl += 100.0 * (bi + 1) * (ai + 1)
                rows["asset_id"].append(a)
                rows["ts"].append(_ts(d, bi))
                for c in FUNDFLOW_BAR_COLUMNS[2:]:
                    rows[c].append(0.0)
                i = len(rows["asset_id"]) - 1
                rows["large_amt_timeline"][i] = round(tl, 2)
                rows["active_buy_large_volume"][i] = 300.0
                rows["active_sell_large_volume"][i] = 100.0 if not (s == "C" and bi == 3) else 0.0
                rows["active_buy_large_amount"][i] = 100.0 * (bi + 1)
                rows["active_buy_main_amount"][i] = 50.0 * (bi + 1)
    return pl.DataFrame(rows)


@pytest.fixture()
def lake(tmp_path):
    """合成湖 + 刷新后的 catalog + 默认监视池（3 成员）+ 资产名。"""
    from cquant.datahub.pipelines.l2_indicators import run_l2_indicator_refresh
    from cquant.datahub.pipelines.watchlist import WatchlistStore

    cat = Catalog(db_path=tmp_path / "l2_routes.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    writer = LakeWriter(cat, lake_root=tmp_path / "lake")
    writer.merge_write_month_partition(_prices_frame(), "1m", 2024, 3, dataset="prices")
    writer.merge_write_month_partition(_fundflow_frame(), "1m", 2024, 3, dataset="fundflow")
    run_l2_indicator_refresh(
        cat,
        start=_D1,
        end=_D2,
        lake_root=str(tmp_path / "lake"),
        lookback_days=7,
        m4_window=3,
        available_at=_AVAIL_T1,
    )
    store = WatchlistStore(cat)
    store.create("default", exist_ok=True)
    store.add_members("default", _ASSETS)
    store.create("empty_pool", exist_ok=True)
    cat.executemany(
        "INSERT INTO silver_assets (asset_id, symbol, exchange, asset_class, "
        "currency, name, effective_from) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("SSE:600000", "600000", "SSE", "EQUITY", "CNY", "浦发银行", _D0),
            ("SSE:600036", "600036", "SSE", "EQUITY", "CNY", "招商银行", _D0),
            ("SZSE:000002", "000002", "SZSE", "EQUITY", "CNY", "万科A", _D0),
        ],
    )
    yield cat
    cat.close()


@pytest.fixture()
def client(lake, monkeypatch):
    monkeypatch.setenv("CQUANT_AUTH_MODE", "dev")
    monkeypatch.delenv("CQUANT_API_KEY", raising=False)
    # alert_checker 的进程级 ensure flag 会跨函数级 tmp catalog 串表
    # （前一个 catalog 建过表后 flag=True，本 catalog 永远不建）——逐测重置
    from cquant.api_server import alert_checker as _ac

    monkeypatch.setattr(_ac, "_alert_tables_ensured", False)
    app.dependency_overrides[deps.get_catalog] = lambda: lake
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides = {}


# ── GET /l2/sentiment/overview ───────────────────────────────────────────────


class TestSentimentOverview:
    def test_contract_snapshot_golden(self, client):
        """D1 黄金值 + 外层契约（as_of/available_at 语义分离，红线 2）。"""
        resp = client.get(f"{_BASE}/sentiment/overview?date=2024-03-05")
        assert resp.status_code == 200
        body = resp.json()
        # 外层键完整（红线 4：空/满数据外层同构）
        assert set(body) == {
            "trade_date",
            "as_of",
            "available_at",
            "market_status",
            "is_stale",
            "indicators",
        }
        assert body["trade_date"] == "2024-03-05"
        # as_of = 最新已计算 bar 的 ts（09:34，+08:00 ISO）；available_at = 批次时刻
        assert body["as_of"] == "2024-03-05T09:34:00+08:00"
        assert body["available_at"] == "2026-12-12T09:00:00+08:00"
        assert body["market_status"] in {"open", "closed", "lunch_break"}
        assert body["is_stale"] is False  # 历史日期永不 stale（§11-2）

        ind = body["indicators"]
        assert set(ind) == {
            "ad_ratio",
            "limit_bust_rate",
            "amt_hhi",
            "vol_percentile",
            "sentiment_flow_composite_1m",
        }
        # S1 黄金值：[1.0, 2.0, 2.0, 3.0]（昨收 A10/B20/C30 手算）
        s1 = ind["ad_ratio"]
        assert s1["latest"] == pytest.approx(3.0)
        assert [p["value"] for p in s1["series"]] == pytest.approx([1.0, 2.0, 2.0, 3.0])
        assert [p["ts"] for p in s1["series"]] == [
            "2024-03-05T09:31:00+08:00",
            "2024-03-05T09:32:00+08:00",
            "2024-03-05T09:33:00+08:00",
            "2024-03-05T09:34:00+08:00",
        ]
        # 服务端口径常量透出（前端不硬编码，§5.1）
        assert ind["vol_percentile"]["threshold"] == 0.8
        assert ind["sentiment_flow_composite_1m"]["alert_z"] == 2.0
        # 五键 series 全量返回（MVP 简化，§5.1 注）；S2 首分钟无触板 → 3 点
        # （结构性 skip 是引擎语义，契约不要求各键等长）
        assert len(ind["ad_ratio"]["series"]) == 4
        assert len(ind["limit_bust_rate"]["series"]) == 3
        assert len(ind["amt_hhi"]["series"]) == 4
        assert len(ind["vol_percentile"]["series"]) == 4
        assert len(ind["sentiment_flow_composite_1m"]["series"]) == 4

    def test_empty_day_full_envelope_http_200(self, client):
        """无数据日：series 空数组 + latest null + 外层完整（红线 4）。"""
        resp = client.get(f"{_BASE}/sentiment/overview?date=2024-03-10")
        assert resp.status_code == 200
        body = resp.json()
        assert body["as_of"] is None
        assert body["available_at"] is None
        assert body["is_stale"] is False
        for v in body["indicators"].values():
            assert v["series"] == []
            assert v["latest"] is None

    def test_pit_gate_excludes_future_available_rows(self, client, lake):
        """PIT 闸门：available_at > now 的行不可见（侦察 §7.4）。"""
        lake.execute(
            "INSERT INTO gold_l2_indicators (indicator_key, asset_id, ts, value, available_at) "
            "VALUES ('ad_ratio', '__MARKET__', '2024-03-05 09:35:00', 9.9, ?)",
            [datetime.now(tz=UTC) + timedelta(days=1)],
        )
        body = client.get(f"{_BASE}/sentiment/overview?date=2024-03-05").json()
        assert len(body["indicators"]["ad_ratio"]["series"]) == 4
        assert all(
            p["ts"] != "2024-03-05T09:35:00+08:00" for p in body["indicators"]["ad_ratio"]["series"]
        )

    def test_bad_date_422(self, client):
        assert client.get(f"{_BASE}/sentiment/overview?date=20240305").status_code == 422


# ── GET /l2/flows/ranking ────────────────────────────────────────────────────


class TestFlowsRanking:
    def test_contract_snapshot_golden(self, client):
        """D1 截面：C(3000) > B(2000) > A(1000)；名次/口径/名称全字段核对。"""
        resp = client.get(f"{_BASE}/flows/ranking?date=2024-03-05")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "watchlist",
            "as_of",
            "available_at",
            "lookback_bars",
            "rows",
            "source",
        }
        assert body["watchlist"] == "default"
        assert body["source"] == "ifind_vendor"  # vendor 口径脚注透传（V4 纪律）
        assert body["lookback_bars"] == 30
        rows = body["rows"]
        assert [r["asset_id"] for r in rows] == [
            "SZSE:000002",
            "SSE:600036",
            "SSE:600000",
        ]
        by_id = {r["asset_id"]: r for r in rows}
        # M1 累计口径黄金值（口径语义锁 §11-1：vendor large_amt_timeline 透传）
        assert by_id["SSE:600000"]["main_net_inflow_1m"] == pytest.approx(1000.0)
        assert by_id["SSE:600036"]["main_net_inflow_1m"] == pytest.approx(2000.0)
        assert by_id["SZSE:000002"]["main_net_inflow_1m"] == pytest.approx(3000.0)
        # M2 bar 级口径黄金值：bar 净额/当 bar 额 = 1/3、2.0、0.6（逐 bar 恒定设计）
        # ——若把 M2 误当累计画，此断言即红（§11-1 语义锁）
        assert by_id["SSE:600000"]["main_net_ratio_1m"] == pytest.approx(1 / 3, abs=1e-4)
        assert by_id["SSE:600036"]["main_net_ratio_1m"] == pytest.approx(2.0)
        assert by_id["SZSE:000002"]["main_net_ratio_1m"] == pytest.approx(0.6)
        # M3 截面 z（黄金值来自 test_l2_indicators 手算）
        assert (
            by_id["SSE:600036"]["flow_zscore_1m"]
            > by_id["SZSE:000002"]["flow_zscore_1m"]
            > by_id["SSE:600000"]["flow_zscore_1m"]
        )
        # 名次 + 回看名次（§11-3 端点现算）
        assert [r["rank_now"] for r in rows] == [1, 2, 3]
        # 默认 lookback 30 分钟 > 当日数据跨度（4 bar）→ cutoff 在日前 → null
        assert all(r["rank_lookback"] is None for r in rows)
        # 名称关联（silver_assets 有则给）
        assert by_id["SSE:600000"]["name"] == "浦发银行"
        # M4 当前值 ∈ {0, 1}（warmup 后的最新 bar）
        assert all(r["divergence"] in (0.0, 1.0, None) for r in rows)

    def test_rank_lookback_within_day(self, client):
        """lookback_bars=2：cutoff=09:32，三股截面同构 → 名次不变。"""
        body = client.get(f"{_BASE}/flows/ranking?date=2024-03-05&lookback_bars=2").json()
        for r in body["rows"]:
            assert r["rank_lookback"] == r["rank_now"]

    def test_limit_clamps_after_ranking(self, client):
        """limit 截断在名次计算之后：top1 仍是全池名次 1。"""
        body = client.get(f"{_BASE}/flows/ranking?date=2024-03-05&limit=1").json()
        assert len(body["rows"]) == 1
        assert body["rows"][0]["asset_id"] == "SZSE:000002"
        assert body["rows"][0]["rank_now"] == 1

    def test_unknown_watchlist_404(self, client):
        resp = client.get(f"{_BASE}/flows/ranking?watchlist=nope")
        assert resp.status_code == 404

    def test_empty_watchlist_empty_rows_200(self, client):
        """池无成员：rows=[] + 外层完整（空态原因判定靠字段组合，红线 4）。"""
        resp = client.get(f"{_BASE}/flows/ranking?watchlist=empty_pool")
        assert resp.status_code == 200
        body = resp.json()
        assert body["rows"] == []
        assert body["as_of"] is None

    def test_pit_gate_on_ranking(self, client, lake):
        lake.execute(
            "INSERT INTO gold_l2_indicators (indicator_key, asset_id, ts, value, available_at) "
            "VALUES ('main_net_inflow_1m', 'SZSE:000002', '2024-03-05 09:35:00', 999999.0, ?)",
            [datetime.now(tz=UTC) + timedelta(days=1)],
        )
        body = client.get(f"{_BASE}/flows/ranking?date=2024-03-05").json()
        top = body["rows"][0]
        assert top["main_net_inflow_1m"] == pytest.approx(3000.0)  # 未来行未进截面


# ── GET /l2/flows/{asset_id} ─────────────────────────────────────────────────


class TestStockFlowSeries:
    def test_contract_snapshot_golden(self, client):
        resp = client.get(f"{_BASE}/flows/SSE:600000?date=2024-03-05")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "asset_id",
            "trade_date",
            "as_of",
            "available_at",
            "source",
            "price",
            "series",
            "divergence_window_bars",
        }
        assert body["divergence_window_bars"] == 30
        assert body["source"] == "ifind_vendor"

        series = body["series"]
        # 六键恒在（缺数据 = 空数组，不省略键——§5.3 红线）
        assert set(series) == {
            "main_net_inflow_1m",
            "main_net_ratio_1m",
            "main_buy_amt_share_1m",
            "active_buy_sell_ratio_1m",
            "flow_zscore_1m",
            "main_price_divergence_1m",
        }
        # 口径语义锁（§11-1）：
        # M1 = vendor 累计口径 —— [100, 300, 600, 1000] 单调不减，直接画即累计线
        m1 = [p["value"] for p in series["main_net_inflow_1m"]]
        assert m1 == pytest.approx([100.0, 300.0, 600.0, 1000.0])
        assert m1 == sorted(m1)  # 累计口径的单调性锚
        # M2 = bar 级口径 —— 恒 1/3（净额 100k·i / 额 300·i），与 M1 语义互补
        m2 = [p["value"] for p in series["main_net_ratio_1m"]]
        assert m2 == pytest.approx([1 / 3] * 4, abs=1e-4)
        # M5 / D1 黄金值
        assert [p["value"] for p in series["active_buy_sell_ratio_1m"]] == pytest.approx([3.0] * 4)
        assert [p["value"] for p in series["main_buy_amt_share_1m"]] == pytest.approx([0.5] * 4)
        # M4 warmup（引擎 m4_window=3，bar_idx 从 1 计）：bar3-4 有行、bar1-2 无行
        # （偏离声明 4：窗口未满不产出——前端 warmup_note 的判定依据）
        div_ts = [p["ts"] for p in series["main_price_divergence_1m"]]
        assert div_ts == ["2024-03-05T09:33:00+08:00", "2024-03-05T09:34:00+08:00"]

        # price：昨收走分钟湖 D0 兜底（A D0 收盘 10.0）→ pct = close/10 - 1
        price = body["price"]
        assert len(price) == 4
        assert price[0]["close"] == pytest.approx(10.5)
        assert price[0]["pct_chg"] == pytest.approx(0.05)
        assert price[3]["pct_chg"] == pytest.approx(0.06000000000000005, abs=1e-6)
        # 红线 1：value/close 全为 number，无展示层字符串
        assert isinstance(price[0]["close"], float)

    def test_unknown_asset_all_empty_200(self, client):
        """无数据资产：series 六键空数组 + price 空 + as_of null（红线 4）。"""
        resp = client.get(f"{_BASE}/flows/SZSE:999999?date=2024-03-05")
        assert resp.status_code == 200
        body = resp.json()
        assert body["price"] == []
        assert all(v == [] for v in body["series"].values())
        assert body["as_of"] is None

    def test_pit_gate_on_flows(self, client, lake):
        lake.execute(
            "INSERT INTO gold_l2_indicators (indicator_key, asset_id, ts, value, available_at) "
            "VALUES ('main_net_inflow_1m', 'SSE:600000', '2024-03-05 09:35:00', 8888.0, ?)",
            [datetime.now(tz=UTC) + timedelta(days=1)],
        )
        body = client.get(f"{_BASE}/flows/SSE:600000?date=2024-03-05").json()
        assert len(body["series"]["main_net_inflow_1m"]) == 4


# ── l2_divergence 告警接线（M4 → AlertsPage，§2.5）─────────────────────────


class TestL2DivergenceAlert:
    def _insert_m4_today(self, lake, asset_id: str, value: float) -> None:
        from zoneinfo import ZoneInfo

        today = datetime.now(tz=ZoneInfo("Asia/Shanghai")).date()
        lake.execute(
            "INSERT INTO gold_l2_indicators (indicator_key, asset_id, ts, value, available_at) "
            "VALUES ('main_price_divergence_1m', ?, ?, ?, ?)",
            [
                asset_id,
                datetime(today.year, today.month, today.day, 9, 31),
                value,
                datetime.now(tz=UTC) - timedelta(minutes=1),
            ],
        )

    def test_alert_with_deep_link_and_dedupe(self, client, lake):
        from cquant.api_server.alert_checker import _ensure_tables, check_l2_divergence

        _ensure_tables(lake)
        self._insert_m4_today(lake, "SSE:600000", 1.0)  # 触发态
        self._insert_m4_today(lake, "SSE:600036", 0.0)  # 未触发

        rule_id = "ar_l2test"
        assert check_l2_divergence(lake, rule_id, {"watchlist": "default"}) is True

        hist = lake.query(
            "SELECT rule_type, severity, message, deep_link FROM meta_alert_history "
            "WHERE rule_id = ?",
            [rule_id],
        ).to_dicts()
        assert len(hist) == 1  # 只有 value=1 的资产触发
        assert hist[0]["rule_type"] == "l2_divergence"
        assert hist[0]["severity"] == "warning"
        assert "SSE:600000" in hist[0]["message"]
        assert "30" in hist[0]["message"]  # 引擎窗口常量进文案
        assert hist[0]["deep_link"] == "/l2-monitor?asset=SSE:600000"

        # 去重：同 rule 同资产同日第二次检查不重复（返回 False = 本次无新告警）
        assert check_l2_divergence(lake, rule_id, {"watchlist": "default"}) is False
        n = lake.query(
            "SELECT COUNT(*) AS n FROM meta_alert_history WHERE rule_id = ?", [rule_id]
        ).item(0, "n")
        assert n == 1

        # 单股模式：只查指定资产
        assert check_l2_divergence(lake, "ar_l2single", {"asset_id": "SSE:600036"}) is False

    def test_history_endpoint_returns_deep_link(self, client, lake):
        from cquant.api_server.alert_checker import _ensure_tables, check_l2_divergence

        _ensure_tables(lake)
        self._insert_m4_today(lake, "SZSE:000002", 1.0)
        check_l2_divergence(lake, "ar_l2hist", {"asset_id": "SZSE:000002"})
        body = client.get("/api/v1/alerts/history").json()
        ours = [i for i in body["items"] if i["rule_id"] == "ar_l2hist"]
        assert len(ours) == 1
        assert ours[0]["deep_link"] == "/l2-monitor?asset=SZSE:000002"

    def test_rules_endpoint_lists_l2_type(self, client):
        body = client.get("/api/v1/alerts/rules").json()
        types = [rt["type"] for rt in body["rule_types"]]
        assert "l2_divergence" in types
