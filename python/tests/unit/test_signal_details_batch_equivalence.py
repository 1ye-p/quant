"""R3-P5：signal_details 物化批量化（向量化构造 + Arrow 批量写）等价闸门。

等价口径（任务卡 docs/plans/2026-12-18-r3p5-signal-details-batch.md）：
- ``_signal_detail_frame``（Polars 向量化）与旧逐行 Python 构造
  **row-for-row 逐行逐值一致**（含行序 = record 序 × asset_id 升序）；
- D2-A ``4×top_n/日`` 截断语义逐位保持：候选按 rank 预算收纳 + cap 击穿
  优先级裁剪（exit/hold → rank），选取集与行序都不许漂；
- ``factor_scores_json`` 必须保持 Python ``json.dumps`` 格式（json 的
  ``1e-05``/``Infinity`` 与 Polars cast 的 ``0.00001``/``inf`` 不同——
  向量化路径不得改用 Polars 字符串构造）；
- 落库侧：frame → Arrow 批量 upsert 与旧 tuple → executemany 写出的
  表内容逐行一致（Date/JSON/INTEGER 列型双向同值）；
- NULL asset_id：旧路径在 sorted() 上崩溃（→ signals_persisted=false），
  新路径显式 raise → 同样可见失败，不得静默写 NULL 键行。

oracle：``_legacy_rows`` 是旧 ``BacktestRunner._signal_detail_rows``
（逐行 iter_rows + classified dict）的忠实复刻，冻结为参照。
真实装配级 A/B（MF 5000×500 全链双跑 digest 对照）见任务卡验收留痕。
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest

from cquant.backtest_vector.run import (
    _SIGNAL_DETAIL_COLUMNS,
    BacktestRunner,
)
from cquant.datahub.catalog import Catalog

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DAY = date(2025, 6, 2)


@pytest.fixture()
def catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(db_path=tmp_path / "sigdetail_batch_test.duckdb", repo_root=_REPO_ROOT)
    cat.initialize()
    return cat


def _insert_run_row(cat: Catalog, run_id: str) -> None:
    cat.execute(
        "INSERT OR REPLACE INTO gold_backtest_runs "
        "(run_id, engine, strategy_id, dataset_version, started_at, status, tags) "
        "VALUES (?, 'vector', 'sigdetail_batch_unit', 'v1', now(), 'completed', 'null')",
        [run_id],
    )


# ── oracle：旧逐行构造的忠实复刻（改造前 run.py 原文） ────────────────────────

def _legacy_rows(rec: dict, run_id: str, top_n: int) -> list[tuple]:
    detail = rec.get("detail")
    if detail is None or (hasattr(detail, "is_empty") and detail.is_empty()):
        return []

    td = rec.get("trade_date")
    prev: dict[str, float] = rec.get("prev_weights") or {}
    new: dict[str, float] = rec.get("new_weights") or {}
    cap = 4 * top_n

    weight_cols = [c for c in detail.columns if c.startswith("_w_")]
    classified: dict[str, dict] = {}
    for row in detail.iter_rows(named=True):
        aid = row["asset_id"]
        if aid in new:
            action = "enter" if aid not in prev else "hold"
        elif aid in prev:
            action = "exit"
        else:
            action = "candidate"
        classified[aid] = {
            "score": None if row.get("score") is None else float(row["score"]),
            "rank": None if row.get("rank") is None else int(row["rank"]),
            "action": action,
            "factor_scores": {
                c[len("_w_"):]: None if row[c] is None else float(row[c])
                for c in weight_cols
            },
        }

    # holdings (enter+hold) + the day's exits
    keep = set(new.keys()) | (set(prev.keys()) - set(new.keys()))
    # candidates best-rank first, fitted into the remaining budget
    budget = max(cap - len(keep), 0)
    candidates = sorted(
        (a for a, r in classified.items() if r["action"] == "candidate"),
        key=lambda a: (classified[a]["rank"] is None, classified[a]["rank"] or 0),
    )
    keep.update(candidates[:budget])

    rows: list[tuple] = []
    for aid in sorted(keep):
        info = classified.get(aid)
        if info is not None:
            score, rank, action = info["score"], info["rank"], info["action"]
            factor_json = json.dumps(info["factor_scores"])
        else:
            # unscored keep-member (not in the day's cross-section):
            # exit when held-and-dropped, else enter/hold by membership
            score, rank, factor_json = None, None, None
            if aid in prev and aid not in new:
                action = "exit"
            elif aid in prev:
                action = "hold"
            else:
                action = "enter"
        rows.append((
            run_id,
            str(td),
            aid,
            score,
            rank,
            action,
            float(prev.get(aid, 0.0)),
            float(new.get(aid, 0.0)),
            factor_json,
        ))
    if len(rows) > cap:
        _prio = {"exit": 0, "hold": 1, "enter": 2}
        rows = sorted(rows, key=lambda r: (_prio.get(r[5], 3), r[4] is None, r[4] or 0))
        rows = rows[:cap]
    return rows


def _tuples_equal_nanwise(a: list[tuple], b: list[tuple]) -> bool:
    if len(a) != len(b):
        return False
    for ta, tb in zip(a, b, strict=True):
        if len(ta) != len(tb):
            return False
        for x, y in zip(ta, tb, strict=True):
            if x is None or y is None:
                if x is not y:
                    return False
            elif isinstance(x, float) and isinstance(y, float):
                if math.isnan(x) and math.isnan(y):
                    continue
                if x != y:
                    return False
            elif x != y:
                return False
    return True


def _first_diff(a: list[tuple], b: list[tuple]) -> str:
    for i, (ta, tb) in enumerate(zip(a, b, strict=False)):
        if ta != tb:
            return f"row {i}: new={ta!r} legacy={tb!r}"
    return f"length {len(a)} vs {len(b)}"


# ── fuzz：新向量化 vs 旧逐行，row-for-row（含行序） ──────────────────────────

_NASTY_VALUES = [
    0.1, 0.30000000000000004, 1e-05, 1e-07, 1e-09, 1e16, 5e-324, -0.0, 0.0,
    3.141592653589793, 123456789.123456789, 1 / 3, -1 / 3, 7.0 * 0.6,
    float("inf"), float("-inf"), float("nan"), 100.0, -2.5,
]


def _rand_record(rng: np.random.Generator) -> dict:
    """覆盖语义边界的随机记录：rank 平列/NULL、score NULL、重复 asset_id、
    未打分持仓成员、缺失 score/rank 列、0..3 个 `_w_` 列（含恶劣浮点值）。"""
    n = int(rng.integers(0, 50))
    pool = [f"A{i:03d}" for i in range(60)] + [f"U{i}" for i in range(6)]
    ids = [str(pool[i]) for i in rng.integers(0, len(pool), size=n)]
    if n and rng.random() < 0.3 and len(ids) > 2:  # 注入重复 asset_id
        ids[-1] = ids[0]

    n_w = int(rng.integers(0, 4))
    data: dict[str, list] = {"asset_id": ids}
    if rng.random() < 0.85:
        data["score"] = [
            None if rng.random() < 0.2 else float(rng.normal(0, 3))
            for _ in range(n)
        ]
    if rng.random() < 0.85:
        # 平列 + NULL + 偶发整列浮点 rank（int() 截断语义；单一 dtype）
        as_float = rng.random() < 0.25
        data["rank"] = [
            None if rng.random() < 0.2
            else float(int(rng.integers(1, 8))) + (0.5 if as_float else 0.0)
            for _ in range(n)
        ]
    for k in range(n_w):
        data[f"_w_f{k}"] = [
            None if rng.random() < 0.15
            else _NASTY_VALUES[int(rng.integers(0, len(_NASTY_VALUES)))]
            if rng.random() < 0.4
            else float(rng.normal(0, 2))
            for _ in range(n)
        ]
    detail = pl.DataFrame(data) if n else pl.DataFrame(schema={"asset_id": pl.Utf8})

    all_ids = list(dict.fromkeys(ids)) + [f"U{i}" for i in range(6)]
    prev: dict[str, float] = {}
    new: dict[str, float] = {}
    for a in all_ids:
        r = rng.random()
        if r < 0.25:
            prev[a] = float(round(rng.random(), 3))
        elif r < 0.5:
            new[a] = float(round(rng.random(), 3))
        elif r < 0.6:
            w = float(round(rng.random(), 3))
            prev[a] = w
            new[a] = w
    td = _DAY + timedelta(days=int(rng.integers(0, 30)))
    return {
        "trade_date": td if rng.random() < 0.9 else str(td),
        "detail": detail,
        "prev_weights": prev,
        "new_weights": new,
    }


class TestVectorizedVsLegacyFuzz:
    def test_fuzz_row_for_row_identical(self) -> None:
        """200 个随机记录 × 随机 top_n：行序/截断集/JSON 格式逐位一致。"""
        for seed in range(200):
            rng = np.random.default_rng(seed)
            rec = _rand_record(rng)
            top_n = int(rng.integers(1, 7))
            legacy = _legacy_rows(rec, "run_fuzz", top_n)
            new = BacktestRunner._signal_detail_rows(rec, "run_fuzz", top_n)
            assert _tuples_equal_nanwise(new, legacy), (
                f"seed={seed} top_n={top_n} "
                f"diff: {_first_diff(new, legacy)} rec_detail_cols="
                f"{rec['detail'].columns}"
            )

    def test_row_order_is_asset_id_sorted_per_record(self) -> None:
        """行序闸门：record 序 × record 内 asset_id 升序（= 旧 sorted(keep)）。
        cap 击穿的 record 除外——旧实现击穿后按 (prio, rank) 稳定重排，新实现
        同序（该 parity 由 fuzz oracle 逐行锁定）；这里锚未击穿路径的升序
        不变式，防止回归成截面序/哈希序。"""
        rng = np.random.default_rng(1234)
        recs = [_rand_record(rng) for _ in range(5)]
        non_empty = 0
        for rec in recs:
            top_n = 6  # cap=24，多数 record 不击穿
            rows = BacktestRunner._signal_detail_rows(rec, "run_ord", top_n)
            if not rows:
                continue
            non_empty += 1
            aids = [r[2] for r in rows]
            if len(rows) < 4 * top_n:  # 未击穿
                assert aids == sorted(aids), (
                    f"{rec['trade_date']} 行序必须 record 内 asset_id 升序: {aids}"
                )
        assert non_empty >= 2


# ── 截断语义（D2-A）专项 ──────────────────────────────────────────────────────

class TestTruncationSemantics:
    def test_cap_breach_trim_set_identical(self) -> None:
        """>4×top_n 超额截面：击穿裁剪（exit/hold 优先 → rank）逐位一致。"""
        # 40 资产截面；top_n=3 → cap=12；prev 15 + new 15（union 18 > 12）
        n = 40
        prev = {f"A{i:02d}": 1 / 15 for i in range(15)}
        new = {f"A{i:02d}": 1 / 15 for i in range(15, 30)}
        detail = pl.DataFrame({
            "asset_id": [f"A{i:02d}" for i in range(n)],
            "score": [float(n - i) for i in range(n)],
            "rank": list(range(1, n + 1)),
            "_w_momentum": [float(n - i) * 0.6 for i in range(n)],
            "_w_value": [float(n - i) * 0.4 for i in range(n)],
        })
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": prev, "new_weights": new}
        legacy = _legacy_rows(rec, "run_cap", 3)
        new_rows = BacktestRunner._signal_detail_rows(rec, "run_cap", 3)
        assert len(legacy) == 12, "oracle 必须击穿到 cap"
        assert _tuples_equal_nanwise(new_rows, legacy), _first_diff(new_rows, legacy)
        # 击穿裁剪语义锚：exit 全保留（15 个 exit 中 12 个 cap 全给 exit，
        # rank 最小的前 12 个 —— A00..A11）
        assert [r[2] for r in new_rows] == [f"A{i:02d}" for i in range(12)]
        assert all(r[5] == "exit" for r in new_rows)

    def test_candidate_budget_rank_ties_stable(self) -> None:
        """候选 rank 平列 + NULL：按截面序稳定收纳，与 oracle 逐位一致。"""
        # rank 全部平列（=1）→ 旧稳定序 = 截面序；NULL rank 排最后
        n = 20
        detail = pl.DataFrame({
            "asset_id": [f"B{i:02d}" for i in range(n)],
            "score": [None] * n,
            "rank": [1 if i < n - 3 else None for i in range(n)],
        })
        prev = {"B00": 1.0}
        new = {"B19": 1.0}
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": prev, "new_weights": new}
        legacy = _legacy_rows(rec, "run_tie", 2)   # cap=8, budget=6
        new_rows = BacktestRunner._signal_detail_rows(rec, "run_tie", 2)
        assert _tuples_equal_nanwise(new_rows, legacy), _first_diff(new_rows, legacy)
        kept_candidates = [r[2] for r in new_rows if r[5] == "candidate"]
        # 平列 rank 稳定序：截面序前 6 个有 rank 候选（B01..B06）
        assert kept_candidates == [f"B{i:02d}" for i in range(1, 7)]
        # NULL-rank 候选排在有 rank 候选之后（budget 耗尽后不收纳）
        assert "B17" not in kept_candidates

    def test_duplicate_asset_id_dict_semantics(self) -> None:
        """重复 asset_id：值取末次、序取首见（旧 classified dict 语义）。"""
        detail = pl.DataFrame({
            "asset_id": ["A", "B", "A", "C"],
            "score": [1.0, 2.0, 9.0, 4.0],
            "rank": [3, 2, 1, 4],       # A 重复：首见位 rank=3，末次值 rank=1
            "_w_x": [0.1, 0.2, 0.9, 0.4],
        })
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": {}, "new_weights": {"Z": 1.0}}
        legacy = _legacy_rows(rec, "run_dup", 2)   # cap=8
        new_rows = BacktestRunner._signal_detail_rows(rec, "run_dup", 2)
        assert _tuples_equal_nanwise(new_rows, legacy), _first_diff(new_rows, legacy)
        by_asset = {r[2]: r for r in new_rows}
        assert by_asset["A"][4] == 1       # 末次值
        assert json.loads(by_asset["A"][8]) == {"x": 0.9}
        # 候选收纳序 = 首见位：A(rank=1 值) 在 B(rank=2) 之前入 keep，
        # 与 oracle 一致即被上断言覆盖；这里锚 A 的序位语义
        assert by_asset["B"][4] == 2


# ── factor JSON 格式红线（不得走 Polars 字符串构造） ─────────────────────────

class TestFactorJsonFormat:
    def test_json_repr_parity_nasty_floats(self) -> None:
        """json.dumps 浮点格式（1e-05 / Infinity / NaN / -0.0）逐字符一致。"""
        vals = [1e-05, 1e-07, 1e-09, 1e16, 5e-324, float("inf"),
                float("-inf"), float("nan"), -0.0, 0.1, 1 / 3]
        detail = pl.DataFrame({
            "asset_id": [f"F{i:02d}" for i in range(len(vals))],
            "score": vals,
            "rank": list(range(1, len(vals) + 1)),
            "_w_mom": vals,
            "_w_val": list(reversed(vals)),
        })
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": {}, "new_weights": {}}
        legacy = _legacy_rows(rec, "run_fmt", 10)
        new_rows = BacktestRunner._signal_detail_rows(rec, "run_fmt", 10)
        assert _tuples_equal_nanwise(new_rows, legacy), _first_diff(new_rows, legacy)
        # 显式锚：字符串本体（json 格式）逐位相等，非仅解析等价
        assert [r[8] for r in new_rows] == [r[8] for r in legacy]
        # F00: mom=vals[0]=1e-05, val=reversed[0]=1/3（json repr 非科学计数
        # 区、json 的 NaN/Infinity 形态由上面逐字符串对照整体锁定）
        assert new_rows[0][8] == json.dumps({"mom": 1e-05, "val": 1 / 3})
        # F03: val=reversed[3]=nan → json "NaN"（Polars cast 会产 "nan" 的红线位）
        f03 = next(r for r in new_rows if r[2] == "F03")
        assert '"val": NaN' in f03[8]

    def test_no_weight_cols_empty_json_object(self) -> None:
        detail = pl.DataFrame({
            "asset_id": ["A", "B"], "score": [1.0, 2.0], "rank": [1, 2],
        })
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": {}, "new_weights": {}}
        new_rows = BacktestRunner._signal_detail_rows(rec, "run_nw", 5)
        legacy = _legacy_rows(rec, "run_nw", 5)
        assert [r[8] for r in new_rows] == ["{}", "{}"]
        assert _tuples_equal_nanwise(new_rows, legacy)


# ── 落库侧：frame Arrow 批量 vs 旧 tuple executemany ─────────────────────────

class TestPersistBatchVsTuples:
    def _records(self) -> list[dict]:
        rng = np.random.default_rng(77)
        recs = [_rand_record(rng) for _ in range(6)]
        # 补一个超额截面记录，覆盖 cap 击穿路径的落库形态
        n = 30
        recs.append({
            "trade_date": _DAY + timedelta(days=40),
            "detail": pl.DataFrame({
                "asset_id": [f"A{i:02d}" for i in range(n)],
                "score": [float(n - i) for i in range(n)],
                "rank": list(range(1, n + 1)),
                "_w_momentum": [float(n - i) * 0.6 for i in range(n)],
            }),
            "prev_weights": {f"A{i:02d}": 0.1 for i in range(14)},
            "new_weights": {f"A{i:02d}": 0.1 for i in range(14, 24)},
        })
        return recs

    def test_table_contents_identical_batch_vs_tuple_path(
        self, catalog: Catalog,
    ) -> None:
        """新路径（frame → Arrow 批量）与旧 tuple → executemany 落库后
        表内容逐行一致（含 Date/JSON/INTEGER 列型同值）。"""
        recs = self._records()
        _insert_run_row(catalog, "run_new")
        _insert_run_row(catalog, "run_old")
        runner = BacktestRunner(catalog)
        runner._persist_signal_details(
            SimpleNamespace(signal_details=recs, missing_factors=[]),
            "run_new", SimpleNamespace(top_n=3),
        )
        legacy_tuples: list[tuple] = []
        for rec in recs:
            legacy_tuples.extend(_legacy_rows(rec, "run_old", 3))
        catalog.upsert(
            "gold_bt_signal_details",
            list(_SIGNAL_DETAIL_COLUMNS),
            legacy_tuples,
            ["run_id", "trade_date", "asset_id"],
        )

        # run_id 是「任意两次 run 都不同」的列（P0 口径：排除后全列对照）
        comparable = [c for c in _SIGNAL_DETAIL_COLUMNS if c != "run_id"]
        cols = ", ".join(comparable)
        read_new = catalog.query(
            f"SELECT {cols} FROM gold_bt_signal_details "
            "WHERE run_id = 'run_new' ORDER BY trade_date, asset_id"
        )
        read_old = catalog.query(
            f"SELECT {cols} FROM gold_bt_signal_details "
            "WHERE run_id = 'run_old' ORDER BY trade_date, asset_id"
        )
        assert read_new.height == read_old.height > 0
        assert read_new.rows() == read_old.rows(), (
            f"batch vs tuple 落库不一致:\n{read_new}\nvs\n{read_old}"
        )

    def test_empty_records_no_write(self, catalog: Catalog) -> None:
        _insert_run_row(catalog, "run_empty")
        runner = BacktestRunner(catalog)
        runner._persist_signal_details(
            SimpleNamespace(signal_details=[], missing_factors=[]),
            "run_empty", SimpleNamespace(top_n=5),
        )
        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_bt_signal_details WHERE run_id = 'run_empty'"
        ).item(0, "n")
        assert n == 0

    def test_null_asset_id_visible_failure(self, catalog: Catalog) -> None:
        """NULL asset_id：显式 raise → signals_persisted=false（旧路径在
        sorted() 崩溃后同样可见失败；不得静默写 NULL 键行）。"""
        detail = pl.DataFrame({
            "asset_id": ["A", None, "B"],
            "score": [1.0, 2.0, 3.0],
            "rank": [1, 2, 3],
        })
        rec = {"trade_date": _DAY, "detail": detail,
               "prev_weights": {}, "new_weights": {"A": 1.0}}
        _insert_run_row(catalog, "run_null")
        runner = BacktestRunner(catalog)
        runner._persist_signal_details(
            SimpleNamespace(signal_details=[rec], missing_factors=[]),
            "run_null", SimpleNamespace(top_n=5),
        )
        n = catalog.query(
            "SELECT COUNT(*) n FROM gold_bt_signal_details WHERE run_id = 'run_null'"
        ).item(0, "n")
        assert n == 0, "不得写入任何行"
        raw = catalog.query(
            "SELECT tags FROM gold_backtest_runs WHERE run_id = 'run_null'"
        )["tags"][0]
        tags = json.loads(raw) if isinstance(raw, str) else dict(raw)
        assert tags.get("signals_persisted") is False
        assert "NULL asset_id" in tags.get("signals_error", "")

    def test_write_channel_is_dataframe(self, catalog: Catalog, monkeypatch) -> None:
        """通道闸门：persist 必须走 DataFrame 批量路径（R3-P0 Arrow），
        不再回退 tuple executemany。"""
        _insert_run_row(catalog, "run_ch")
        seen: list[type | None] = []
        orig = catalog.upsert

        def spy(table: str, cols, rows, conflict):
            if table == "gold_bt_signal_details":
                seen.append(type(rows))
            return orig(table, cols, rows, conflict)

        monkeypatch.setattr(catalog, "upsert", spy)
        runner = BacktestRunner(catalog)
        runner._persist_signal_details(
            SimpleNamespace(signal_details=self._records(), missing_factors=[]),
            "run_ch", SimpleNamespace(top_n=3),
        )
        assert seen == [pl.DataFrame], (
            f"必须以单个 DataFrame 走批量通道，got {seen}"
        )
