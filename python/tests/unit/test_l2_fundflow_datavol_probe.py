"""Tests for L2-T1 dataVol 口径探针 — 三方对账逻辑的 mock 验证.

探针设计（任务卡 §5）：**API dataVol vs 落湖行数 vs 视图 COUNT** 三方
对账，偏差 >1% 显式报警（G5）。mock 下用计量倍率模拟两种口径：

- ``datavol_multiplier=1``（按行）→ 对齐，ok=True，per_row≈1
- ``datavol_multiplier=25``（按指标×行，V1 风险假设）→ 偏差 ~2400%
  被检出：strict 抛 FundFlowDataVolMismatchError / 非严格 ok=False
- 分区文件被外力改动（视图 vs manifest 失配）→ 检出
- 幂等重跑（无增量）→ 显式失败（探针要求新日期）

真实口径结论是凭证后补验收（本文件只验证探针逻辑本身）。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from cquant.core.enums import Exchange
from cquant.datahub.catalog import Catalog
from cquant.datahub.connectors.ifind_http_connector import IFindMockClient
from cquant.datahub.lake.writer import LakeWriter
from cquant.datahub.pipelines.fundflow_ingest import (
    FundFlowDataVolMismatchError,
    run_datavol_probe,
)
from cquant.market_calendar.service import MarketCalendarService

_REPO_ROOT = Path(__file__).resolve().parents[3]

_SVC = MarketCalendarService()
_PROBE_DAY = date(2024, 3, 4)   # 周一（交易日）
_SECOND_DAY = date(2024, 4, 1)  # 周一（另一个月——跨分区场景）
_THIRD_DAY = date(2024, 6, 3)   # 周一（完整性检测的第三个探针日）
_MOCK_DAYS = (
    _SVC.trading_days(date(2024, 3, 4), date(2024, 3, 8), Exchange.SSE)
    + [_SECOND_DAY, _THIRD_DAY]
)


@pytest.fixture()
def catalog(tmp_path):
    cat = Catalog(db_path=tmp_path / "probe_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    yield cat
    cat.close()


def _client(multiplier: int = 1) -> IFindMockClient:
    return IFindMockClient(trading_days=_MOCK_DAYS, datavol_multiplier=multiplier)


# ---------------------------------------------------------------------------
# 按行口径（当前已知）：三方对齐
# ---------------------------------------------------------------------------

class TestProbeByRows:
    def test_ok_per_row_one(self, catalog, tmp_path):
        out = run_datavol_probe(
            catalog, _client(multiplier=1), "SSE:600519", _PROBE_DAY,
            lake_root=str(tmp_path / "lake"),
        )
        assert out["ok"] is True
        assert out["lake_rows"] == 240  # 1 股 × 240 bar
        assert out["api_datavol"] == 240  # 按行口径
        assert out["view_count"] == 240
        assert out["datavol_per_row"] == 1.0
        assert out["datavol_basis_hint"] == "by_rows"
        assert out["deviations_pct"]["api_vs_lake_pct"] == 0.0
        assert out["deviations_pct"]["view_vs_lake_pct"] == 0.0
        # 口径结论栏空置待凭证（探针报告自带留痕说明）
        assert "口径结论栏空置待凭证" in out["note"]


# ---------------------------------------------------------------------------
# 按指标×行口径（V1 风险假设）：偏差被检出
# ---------------------------------------------------------------------------

class TestProbeIndicatorBasis:
    def test_strict_raises_on_2400pct_deviation(self, catalog, tmp_path):
        client = _client(multiplier=25)
        with pytest.raises(FundFlowDataVolMismatchError, match="三方对账偏差超"):
            run_datavol_probe(
                catalog, client, "SSE:600519", _PROBE_DAY,
                lake_root=str(tmp_path / "lake"),
            )

    def test_non_strict_reports_basis_hint(self, catalog, tmp_path):
        out = run_datavol_probe(
            catalog, _client(multiplier=25), "SSE:600519", _PROBE_DAY,
            lake_root=str(tmp_path / "lake"), strict=False,
        )
        assert out["ok"] is False
        assert out["datavol_per_row"] == 25.0
        assert out["datavol_basis_hint"] == "by_indicators_times_rows"
        assert out["deviations_pct"]["api_vs_lake_pct"] == pytest.approx(
            2400.0, abs=1.0
        )
        # view 与 manifest 仍然对齐（湖内完整性无恙——纯计量口径差异）
        assert out["deviations_pct"]["view_vs_lake_pct"] == 0.0


# ---------------------------------------------------------------------------
# 湖完整性检测：视图 vs manifest 失配
# ---------------------------------------------------------------------------

class TestProbeIntegrity:
    def test_view_manifest_mismatch_detected(self, catalog, tmp_path):
        """分区文件被外力改动（删除）→ 视图 COUNT ≠ manifest → strict 抛。"""
        lake = tmp_path / "lake"
        run_datavol_probe(
            catalog, _client(), "SSE:600519", _PROBE_DAY, lake_root=str(lake),
        )
        # 再写一个月分区（manifest 有两分区）
        run_datavol_probe(
            catalog, _client(), "SSE:600519", _SECOND_DAY, lake_root=str(lake),
        )
        writer = LakeWriter(catalog, lake_root=lake)
        assert len(writer.manifest_rows("1m", dataset="fundflow")) == 2

        # 外力删除 3 月分区文件（模拟损坏/误删）
        march = (
            lake / "silver" / "fundflow" / "freq=1m"
            / "year=2024" / "month=03" / "data.parquet"
        )
        march.unlink()

        with pytest.raises(FundFlowDataVolMismatchError, match="view_vs_lake"):
            run_datavol_probe(
                catalog, _client(), "SSE:600519", _THIRD_DAY,
                lake_root=str(lake),
            )

    def test_repeat_probe_same_day_explicit_failure(self, catalog, tmp_path):
        """幂等重跑（样本已在湖 → 锚前移 → up_to_date）→ 显式报错。"""
        run_datavol_probe(
            catalog, _client(), "SSE:600519", _PROBE_DAY,
            lake_root=str(tmp_path / "lake"),
        )
        with pytest.raises(RuntimeError, match="探针回灌未完成"):
            run_datavol_probe(
                catalog, _client(), "SSE:600519", _PROBE_DAY,
                lake_root=str(tmp_path / "lake"),
            )


# ---------------------------------------------------------------------------
# tolerance 参数化
# ---------------------------------------------------------------------------

class TestTolerance:
    def test_tolerance_gates_api_deviation(self, catalog, tmp_path):
        """倍率 2（偏差 100%）：容忍度 150% → ok；默认 1% → strict 抛。"""
        with pytest.raises(FundFlowDataVolMismatchError):
            run_datavol_probe(
                catalog, _client(multiplier=2), "SSE:600519", _PROBE_DAY,
                lake_root=str(tmp_path / "lake"),
            )
        out = run_datavol_probe(
            catalog, _client(multiplier=2), "SSE:600519", date(2024, 4, 1),
            lake_root=str(tmp_path / "lake"), tolerance_pct=150.0, strict=False,
        )
        assert out["ok"] is True
        assert out["deviations_pct"]["api_vs_lake_pct"] == 100.0
        assert out["datavol_basis_hint"] == "unknown"  # 2 既非 1 也非 25
