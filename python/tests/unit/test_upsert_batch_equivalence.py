"""R3-P0：Catalog 批量 upsert（Arrow register + INSERT OR REPLACE ... SELECT）
与旧逐行 executemany 路径的等价闸门。

等价口径（任务卡 docs/plans/2026-12-11-r3p0-persist-batch.md）：
- 写出的行与原逐行路径**逐行逐值一致**（值/类型/列序）——不是「差不多」；
- 幂等重放：同批二次写不重复、不丢行；
- 行数一致：批量 vs 逐行（含空表/单行/边界）；
- 批内重复冲突键：last-wins（= executemany 顺序语义；DuckDB 单语句
  INSERT OR REPLACE 对批内重复 PK 保留首见行，故批量路径先按冲突列
  dedup keep="last" 再写）。

Runner 侧（_persist_signals/_persist_fills/_persist_positions 改走批量）：
- 手工 oracle（旧逐行 tuple 逻辑在测试内复刻）对照落库行；
- 空表/None/0 边界（raw_close None 与 0 → NULL；positions None 权重 →
  NULL 而 signals None 权重 → 0）；
- 幂等重放 + 失败路径 monkeypatch（入口仍是 Catalog.upsert，签名不变）。
"""

from __future__ import annotations

import math
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from cquant.backtest_vector.run import (
    _GOLD_FILLS_COLUMNS,
    BacktestRunner,
)
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "upsert_batch_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    return cat


# ── Backend 层：批量 vs 逐行 等价 ────────────────────────────────────────────

_GOLD_FILLS_COLS = [c for c, _ in _GOLD_FILLS_COLUMNS]


def _fills_frame() -> pl.DataFrame:
    """覆盖边界值的 fills 形状帧：NULL 成本、0 raw_close、非零 raw_close、
    NaN notional、负数、unicode asset_id、单字符 side。"""
    return pl.DataFrame({
        "trade_date": [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6),
                       date(2025, 1, 7)],
        "asset_id": ["SSE:600000", "深圳:000001", "SSE:600000", "SSE:600036"],
        "side": ["buy", "sell", "buy", "sell"],
        "qty": [100, 0, 2_000_000_000, 1],
        "price": [10.5, -3.25, 0.0, 1e-8],
        "notional": [1050.0, -3.25, 0.0, 1e-8],
        "commission": [None, 0.0, 5.5, -1.0],
        "stamp_duty": [0.0, None, 0.0, 0.0],
        "slippage": [None, None, None, None],
        "total_cost": [1.0, 2.0, 3.0, math.nan],
        "raw_close": [None, 0.0, 10.4, math.nan],
    })


def _fills_tuples(frame: pl.DataFrame, run_id: str, fill_ids: list[str]) -> list[tuple]:
    """旧 _persist_fills 逐行 tuple 构造的忠实复刻（oracle）。"""
    rows = []
    for i, row in enumerate(frame.iter_rows(named=True)):
        rows.append((
            fill_ids[i],
            run_id,
            str(row["trade_date"]),
            row["asset_id"],
            row["side"],
            int(row["qty"]),
            float(row["price"]),
            float(row["notional"]),
            float(row.get("commission", 0) or 0),
            float(row.get("stamp_duty", 0) or 0),
            float(row.get("slippage", 0) or 0),
            float(row.get("total_cost", 0) or 0),
            float(row.get("raw_close") or 0) or None,
        ))
    return rows


class TestUpsertBatchVsRowByRow:
    def test_rows_identical_values_types_column_order(self, catalog: Catalog) -> None:
        """核心等价闸门：两路写同数据 → 表内容/列序/类型逐行逐值一致。

        fill_id（uuid4 按 run 随机）与 run_id 是「任意两次 run 都不同」的
        既有随机列——排除后全列对照（G3 digest 同口径）。
        """
        fills = _fills_frame()
        fill_ids = [f"fill-{i}" for i in range(fills.height)]

        runner = BacktestRunner(catalog)
        result = SimpleNamespace(fills=fills)
        runner._persist_fills(result, "run_batch")

        catalog.upsert(
            "gold_fills",
            _GOLD_FILLS_COLS,
            _fills_tuples(fills, "run_rows", fill_ids),
            ["fill_id"],
        )

        schema_cols = catalog.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'gold_fills' ORDER BY ordinal_position"
        )["column_name"].to_list()
        assert schema_cols[:len(_GOLD_FILLS_COLS)] == _GOLD_FILLS_COLS, (
            "列序必须与 _GOLD_FILLS_COLUMNS 一致"
        )

        comparable = [c for c in _GOLD_FILLS_COLS if c not in ("fill_id", "run_id")]
        read_batch = catalog.query(
            f"SELECT {', '.join(comparable)} FROM gold_fills "
            "WHERE run_id = 'run_batch' ORDER BY trade_date, asset_id, side"
        )
        read_rows = catalog.query(
            f"SELECT {', '.join(comparable)} FROM gold_fills "
            "WHERE run_id = 'run_rows' ORDER BY trade_date, asset_id, side"
        )
        assert read_batch.rows() == read_rows.rows() or _frames_equal_nanwise(
            read_batch, read_rows
        ), f"batch vs row-by-row 落库行不一致:\n{read_batch}\nvs\n{read_rows}"

    def test_empty_and_single_row_paths(self, catalog: Catalog) -> None:
        """空帧 no-op；单行批量 == 单行逐行。"""
        empty = pl.DataFrame(schema=dict(zip(
            [c for c, _ in _GOLD_FILLS_COLUMNS[1:]],
            [pl.Utf8, pl.Date, pl.Utf8, pl.Utf8, pl.Int64, pl.Float64,
             pl.Float64, pl.Float64, pl.Float64, pl.Float64, pl.Float64,
             pl.Float64],
            strict=False,
        )))
        runner = BacktestRunner(catalog)
        runner._persist_fills(SimpleNamespace(fills=empty), "run_empty")
        n = catalog.query("SELECT COUNT(*) n FROM gold_fills").item(0, "n")
        assert n == 0, "空帧必须 no-op"

        one = _fills_frame().head(1)
        runner._persist_fills(SimpleNamespace(fills=one), "run_one")
        got = catalog.query(
            "SELECT trade_date, asset_id, side, qty, price, notional, "
            "commission, stamp_duty, slippage, total_cost, raw_close "
            "FROM gold_fills WHERE run_id = 'run_one'"
        )
        assert got.height == 1
        assert got["raw_close"][0] is None, "raw_close=None → NULL"
        assert got["commission"][0] == 0.0, "commission=None → 0（or 0 语义）"

    def test_idempotent_replay_no_duplicate_no_loss(self, catalog: Catalog) -> None:
        """幂等重放：同冲突键同批二次写 → 行数不变、值不漂。

        注：runner 级 ``_persist_fills`` 二次调用会重新生成 uuid4 fill_id
        （新旧两路共同的既有语义，非本卡回归）——键稳定表的 runner 级幂等
        见 test_positions_idempotent_replay / test_signals_idempotent_replay。
        """
        frame = pl.DataFrame({
            "fill_id": ["f1", "f2", "f3"],
            "run_id": ["run_idem"] * 3,
            "trade_date": [date(2025, 1, 2)] * 3,
            "asset_id": ["SSE:600000", "SSE:600036", "SSE:600000"],
            "side": ["buy", "sell", "sell"],
            "qty": [100, 200, 300],
            "price": [10.0, 11.0, 12.0],
            "notional": [1000.0, 2200.0, 3600.0],
            "commission": [1.0, 2.0, 3.0],
            "stamp_duty": [0.0, 0.0, 0.0],
            "slippage": [0.0, 0.0, 0.0],
            "total_cost": [1.0, 2.0, 3.0],
            "raw_close": [10.0, None, None],
        })
        cols = list(frame.columns)
        catalog.upsert("gold_fills", cols, frame, ["fill_id"])
        catalog.upsert("gold_fills", cols, frame, ["fill_id"])  # 重放

        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_fills WHERE run_id = 'run_idem'"
        ).item(0, "n")
        assert n == 3, f"同键重放不得翻倍/丢行（got {n}）"
        assert catalog.query(
            "SELECT COUNT(DISTINCT fill_id) n FROM gold_fills "
            "WHERE run_id = 'run_idem'"
        ).item(0, "n") == n

    def test_in_batch_duplicate_conflict_keys_last_wins(self, catalog: Catalog) -> None:
        """批内重复冲突键 → last-wins，与 executemany 顺序语义一致。"""
        frame = pl.DataFrame({
            "k": ["a", "a", "b"],
            "v": [1.0, 2.0, 3.0],
        })
        catalog.execute(
            "CREATE TABLE dup_t (k VARCHAR PRIMARY KEY, v DOUBLE)"
        )
        catalog.upsert("dup_t", ["k", "v"], frame, ["k"])
        got = catalog.query("SELECT k, v FROM dup_t ORDER BY k")
        assert got.rows() == [("a", 2.0), ("b", 3.0)], (
            "批内重复 k 必须保留最后一行（executemany last-wins）"
        )

    def test_update_on_conflict_replaces_values(self, catalog: Catalog) -> None:
        """冲突键二次写 → 新值覆盖旧值（upsert 语义不变）。"""
        catalog.execute("CREATE TABLE upd_t (k VARCHAR PRIMARY KEY, v DOUBLE)")
        first = pl.DataFrame({"k": ["x"], "v": [1.0]})
        second = pl.DataFrame({"k": ["x"], "v": [9.0]})
        catalog.upsert("upd_t", ["k", "v"], first, ["k"])
        catalog.upsert("upd_t", ["k", "v"], second, ["k"])
        assert catalog.query("SELECT v FROM upd_t").rows() == [(9.0,)]


def _frames_equal_nanwise(a: pl.DataFrame, b: pl.DataFrame) -> bool:
    if a.shape != b.shape or a.columns != b.columns:
        return False
    for col in a.columns:
        ca, cb = a[col], b[col]
        if ca.dtype != cb.dtype:
            return False
        va, vb = ca.to_list(), cb.to_list()
        for x, y in zip(va, vb, strict=False):
            if x is None and y is None:
                continue
            if isinstance(x, float) and isinstance(y, float):
                if math.isnan(x) and math.isnan(y):
                    continue
            if x != y:
                return False
    return True


# ── Runner 层：_persist_signals / _persist_positions 语义锁定 ────────────────

class TestRunnerPersistSemantics:
    def _positions_result(self, positions: pl.DataFrame) -> SimpleNamespace:
        return SimpleNamespace(
            strategy_id="upsert_unit",
            spec=SimpleNamespace(
                initial_cash=Decimal("100000"),
                extra={},
                benchmark_asset_id="",
            ),
            portfolio_returns=pl.DataFrame({
                "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
                "portfolio_return": [0.01, 0.02],
                "nav": [101000.0, 103020.0],
            }),
            positions=positions,
        )

    def test_signals_null_weight_becomes_zero(self, catalog: Catalog) -> None:
        """signals：target_weight None → 0（`or 0` 语义）；direction/confidence
        常量列与列集锁定。"""
        positions = pl.DataFrame({
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
            "asset_id": ["SSE:600000", "SSE:600036"],
            "target_weight": [None, 0.25],
        })
        runner = BacktestRunner(catalog)
        runner._persist_signals(
            self._positions_result(positions), "run_sig", SimpleNamespace()
        )
        got = catalog.query(
            "SELECT signal_set_version, strategy_id, trade_date, asset_id, "
            "signal, direction, confidence, target_weight FROM gold_signals "
            "ORDER BY trade_date"
        )
        assert got.height == 2
        assert got["signal_set_version"].to_list() == ["run_sig"] * 2
        assert got["signal"].to_list() == [0.0, 0.25], "None 权重 → 0"
        assert got["target_weight"].to_list() == [0.0, 0.25]
        assert got["direction"].to_list() == ["long", "long"]
        assert got["confidence"].to_list() == [1.0, 1.0]
        assert got["trade_date"].to_list() == [date(2025, 1, 2), date(2025, 1, 3)]

    def test_signals_missing_weight_column_all_zero(self, catalog: Catalog) -> None:
        positions = pl.DataFrame({
            "trade_date": [date(2025, 1, 2)],
            "asset_id": ["SSE:600000"],
        })
        runner = BacktestRunner(catalog)
        runner._persist_signals(
            self._positions_result(positions), "run_sig2", SimpleNamespace()
        )
        got = catalog.query("SELECT signal, target_weight FROM gold_signals")
        assert got.rows() == [(0.0, 0.0)]

    def test_signals_idempotent_replay(self, catalog: Catalog) -> None:
        """runner 级幂等（键稳定表）：同 run 二次 _persist_signals 不翻倍。"""
        positions = pl.DataFrame({
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
            "asset_id": ["SSE:600000", "SSE:600036"],
            "target_weight": [0.5, 0.5],
        })
        runner = BacktestRunner(catalog)
        result = self._positions_result(positions)
        runner._persist_signals(result, "run_sig_idem", SimpleNamespace())
        runner._persist_signals(result, "run_sig_idem", SimpleNamespace())
        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_signals WHERE signal_set_version = 'run_sig_idem'"
        ).item(0, "n")
        assert n == 2, f"同 run 二次落盘不得重复（got {n}）"

    def test_positions_null_weight_stays_null(self, catalog: Catalog) -> None:
        """positions：target_weight None → NULL（与 signals 的 0 语义不同）。"""
        positions = pl.DataFrame({
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
            "asset_id": ["SSE:600000", "SSE:600036"],
            "target_weight": [None, 0.5],
        })
        runner = BacktestRunner(catalog)
        runner._persist_positions(self._positions_result(positions), "run_pos")
        got = catalog.query(
            "SELECT run_id, trade_date, asset_id, weight FROM gold_positions "
            "ORDER BY trade_date"
        )
        assert got.rows() == [
            ("run_pos", date(2025, 1, 2), "SSE:600000", None),
            ("run_pos", date(2025, 1, 3), "SSE:600036", 0.5),
        ], "None 权重必须保持 NULL"

    def test_positions_idempotent_replay(self, catalog: Catalog) -> None:
        positions = pl.DataFrame({
            "trade_date": [date(2025, 1, 2), date(2025, 1, 3)],
            "asset_id": ["SSE:600000", "SSE:600036"],
            "target_weight": [0.5, 0.5],
        })
        runner = BacktestRunner(catalog)
        result = self._positions_result(positions)
        runner._persist_positions(result, "run_pos_idem")
        runner._persist_positions(result, "run_pos_idem")
        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_positions WHERE run_id = 'run_pos_idem'"
        ).item(0, "n")
        assert n == 2

    def test_tuple_reference_gold_positions_identical(
        self, catalog: Catalog, tmp_path: Path
    ) -> None:
        """oracle 对照：新批量路径 vs 测试内复刻的旧 tuple 逐行路径。"""
        ref_cat = Catalog(
            db_path=tmp_path / "ref.duckdb", repo_root=_REPO_ROOT
        )
        ref_cat.initialize()
        try:
            positions = pl.DataFrame({
                "trade_date": [date(2025, 1, d) for d in (2, 3, 6)],
                "asset_id": ["SSE:600000", "SSE:600036", "深圳:000001"],
                "target_weight": [0.4, None, 0.6],
            })
            BacktestRunner(catalog)._persist_positions(
                self._positions_result(positions), "run_new"
            )
            ref_rows = [
                ("run_new", str(row["trade_date"]), row["asset_id"],
                 float(row["target_weight"])
                 if row.get("target_weight") is not None else None)
                for row in positions.iter_rows(named=True)
            ]
            ref_cat.upsert(
                "gold_positions",
                ["run_id", "trade_date", "asset_id", "weight"],
                ref_rows,
                ["run_id", "trade_date", "asset_id"],
            )
            new = catalog.query(
                "SELECT run_id, trade_date, asset_id, weight FROM gold_positions "
                "ORDER BY trade_date"
            )
            ref = ref_cat.query(
                "SELECT run_id, trade_date, asset_id, weight FROM gold_positions "
                "ORDER BY trade_date"
            )
            assert new.rows() == ref.rows()
        finally:
            ref_cat.close()

    def test_fills_failure_path_still_intercepted_via_upsert(
        self, catalog: Catalog, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """失败路径入口不变：monkeypatch Catalog.upsert 仍能拦截批量写并盖戳。"""
        original = catalog.upsert

        def exploding(table: str, *args: object, **kwargs: object) -> None:
            if table == "gold_fills":
                raise RuntimeError("batch write boom")
            return original(table, *args, **kwargs)

        monkeypatch.setattr(catalog, "upsert", exploding)
        catalog.execute(
            "INSERT INTO gold_backtest_runs "
            "(run_id, engine, strategy_id, dataset_version, started_at, status) "
            "VALUES ('run_fail', 'vector', 's', 'v', now(), 'completed')"
        )
        with caplog.at_level("ERROR", logger="cquant.backtest_vector.run"):
            BacktestRunner(catalog)._persist_fills(
                SimpleNamespace(fills=_fills_frame()), "run_fail"
            )
        import json

        raw = catalog.query(
            "SELECT tags FROM gold_backtest_runs WHERE run_id = 'run_fail'"
        )["tags"][0]
        tags = json.loads(raw) if isinstance(raw, str) else dict(raw)
        assert tags.get("fills_persisted") is False
        assert "batch write boom" in tags.get("fills_error", "")
