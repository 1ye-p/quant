"""cquant.datahub.pipelines.watchlist — L2 监视池配置面（L2-T1）.

监视池 = 资金流/快照类 L2 数据的回灌范围控制（侦察 §3.1：dataVol 口径
未知前，保守形态是「监视池资金流 + 全市场裸分钟」；全市场升级是凭证后
裁决）。默认池 ≤300 只（侦察量级锚点）。

存储落 catalog（DDL 归位 sql/duckdb/meta.sql，与本模块自带 CREATE IF
NOT EXISTS 同源）。API 侧仅暴露必要端点（管理 UI 归 L2-T3，本卡不做
前端）。

G5：未知池/超容量/非法 asset_id 全部显式报错；成员添加幂等（已存在
跳过并报告，不算错误——回灌工具反复同步同一池是常态）。
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cquant.datahub.catalog import Catalog

logger = logging.getLogger(__name__)

#: 默认监视池名（资金流回灌 scope='watchlist' 的缺省目标）
DEFAULT_WATCHLIST = "default"

#: 默认容量上限（侦察 §3.1 量级锚点：监视池 ≤300 只）
DEFAULT_MAX_MEMBERS = 300

_ASSET_ID_RE = re.compile(r"^[A-Z]+:[A-Za-z0-9]+$")

WATCHLIST_DDL = """
CREATE TABLE IF NOT EXISTS meta_watchlists (
    name         VARCHAR PRIMARY KEY,
    description  VARCHAR,
    max_members  INTEGER NOT NULL DEFAULT 300,
    created_at   TIMESTAMPTZ NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS meta_watchlist_members (
    name      VARCHAR NOT NULL,
    asset_id  VARCHAR NOT NULL,
    added_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (name, asset_id)
);
"""


def _validate_name(name: str) -> None:
    if not name or not re.fullmatch(r"[A-Za-z0-9_\-一-鿿]+", name):
        raise ValueError(
            f"监视池名 {name!r} 非法（允许字母/数字/_/-/中文，禁空白与标点）"
        )


def _validate_asset_id(asset_id: str) -> None:
    if not _ASSET_ID_RE.fullmatch(asset_id):
        raise ValueError(
            f"asset_id {asset_id!r} 非法（期望 'EXCH:symbol' 形式，如 'SSE:600519'）"
        )


class WatchlistStore:
    """监视池 CRUD（catalog 持久化；表幂等自建）。

    Parameters
    ----------
    catalog:
        DuckDB catalog（meta_watchlists / meta_watchlist_members 落此处）。
    """

    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        self._ensured = False

    def ensure_tables(self) -> None:
        if self._ensured:
            return
        self._catalog.execute(WATCHLIST_DDL)
        self._ensured = True

    # -- 池级 CRUD ---------------------------------------------------------

    def create(
        self,
        name: str,
        description: str | None = None,
        max_members: int = DEFAULT_MAX_MEMBERS,
        exist_ok: bool = False,
    ) -> dict[str, Any]:
        """建池；重名且 ``exist_ok=False`` → ValueError（G5）。"""
        _validate_name(name)
        if max_members < 1:
            raise ValueError(f"max_members 必须 ≥1（收到 {max_members}）")
        self.ensure_tables()
        if self.get(name) is not None:
            if exist_ok:
                return self.get(name)  # type: ignore[return-value]
            raise ValueError(f"监视池 {name!r} 已存在（exist_ok=True 可幂等）")
        now = datetime.now(tz=UTC)
        self._catalog.execute(
            "INSERT INTO meta_watchlists (name, description, max_members, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            [name, description, max_members, now, now],
        )
        logger.info("监视池已创建：%s（max_members=%d）", name, max_members)
        return {"name": name, "description": description,
                "max_members": max_members, "member_count": 0}

    def get(self, name: str) -> dict[str, Any] | None:
        """池信息（含成员数）；不存在返回 None。"""
        self.ensure_tables()
        df = self._catalog.query(
            """
            SELECT w.name, w.description, w.max_members, w.created_at, w.updated_at,
                   COUNT(m.asset_id) AS member_count
            FROM meta_watchlists w
            LEFT JOIN meta_watchlist_members m ON m.name = w.name
            WHERE w.name = ?
            GROUP BY w.name, w.description, w.max_members, w.created_at, w.updated_at
            """,
            [name],
        )
        if df.is_empty():
            return None
        return df.to_dicts()[0]

    def list_all(self) -> list[dict[str, Any]]:
        """全部池（含成员数），按名排序。

        （不叫 ``list``：方法名会在类作用域遮蔽内建 ``list`` 类型，
        mypy 对类内 ``list[...]`` 注解报 valid-type——Q1 钉版教训。）
        """
        self.ensure_tables()
        df = self._catalog.query(
            """
            SELECT w.name, w.description, w.max_members, w.created_at, w.updated_at,
                   COUNT(m.asset_id) AS member_count
            FROM meta_watchlists w
            LEFT JOIN meta_watchlist_members m ON m.name = w.name
            GROUP BY w.name, w.description, w.max_members, w.created_at, w.updated_at
            ORDER BY w.name
            """
        )
        return df.to_dicts() if not df.is_empty() else []

    def drop(self, name: str, missing_ok: bool = False) -> None:
        """删池（连带成员）；不存在且 ``missing_ok=False`` → ValueError。"""
        self.ensure_tables()
        if self.get(name) is None:
            if missing_ok:
                return
            raise ValueError(f"监视池 {name!r} 不存在")
        self._catalog.execute(
            "DELETE FROM meta_watchlist_members WHERE name = ?", [name]
        )
        self._catalog.execute("DELETE FROM meta_watchlists WHERE name = ?", [name])
        logger.info("监视池已删除：%s", name)

    # -- 成员级 CRUD -------------------------------------------------------

    def add_members(self, name: str, asset_ids: list[str]) -> dict[str, int]:
        """批量加成员（幂等：已存在跳过）。

        Returns: ``{added, skipped_already_present}``。

        Raises:
            ValueError: 池不存在 / asset_id 非法 / 加入后超容量（整批拒绝，
                不留半批——调用方修清单重试，G5）。
        """
        self.ensure_tables()
        info = self.get(name)
        if info is None:
            raise ValueError(f"监视池 {name!r} 不存在（先 create）")
        clean: list[str] = []
        seen: set[str] = set()
        for a in asset_ids:
            _validate_asset_id(a)
            if a not in seen:
                seen.add(a)
                clean.append(a)
        existing = set(self.members(name))
        to_add = [a for a in clean if a not in existing]
        if info["max_members"] < len(existing) + len(to_add):
            raise ValueError(
                f"监视池 {name!r} 容量超限：现有 {len(existing)} + 新增 "
                f"{len(to_add)} > max_members {info['max_members']}（整批拒绝，"
                "请缩减清单或调容量）"
            )
        if to_add:
            now = datetime.now(tz=UTC)
            rows = [(name, a, now) for a in to_add]
            self._catalog.executemany(
                "INSERT INTO meta_watchlist_members (name, asset_id, added_at) "
                "VALUES (?, ?, ?)",
                rows,
            )
            self._catalog.execute(
                "UPDATE meta_watchlists SET updated_at = ? WHERE name = ?",
                [now, name],
            )
        logger.info("监视池 %s 加成员：%d 新增 / %d 已在池", name, len(to_add), len(clean) - len(to_add))
        return {"added": len(to_add), "skipped_already_present": len(clean) - len(to_add)}

    def remove_members(self, name: str, asset_ids: list[str]) -> int:
        """批量移除成员，返回实际移除数（不在池的静默跳过——移除幂等）。"""
        self.ensure_tables()
        if self.get(name) is None:
            raise ValueError(f"监视池 {name!r} 不存在")
        removed = 0
        now = datetime.now(tz=UTC)
        for a in asset_ids:
            _validate_asset_id(a)
            before = self._catalog.query(
                "SELECT COUNT(*) AS n FROM meta_watchlist_members "
                "WHERE name = ? AND asset_id = ?",
                [name, a],
            ).item(0, "n")
            if before:
                self._catalog.execute(
                    "DELETE FROM meta_watchlist_members WHERE name = ? AND asset_id = ?",
                    [name, a],
                )
                removed += 1
        if removed:
            self._catalog.execute(
                "UPDATE meta_watchlists SET updated_at = ? WHERE name = ?",
                [now, name],
            )
        return removed

    def members(self, name: str) -> list[str]:
        """成员 asset_id 升序；池不存在显式报错（与 get 的 None 语义分野）。"""
        self.ensure_tables()
        if self.get(name) is None:
            raise ValueError(f"监视池 {name!r} 不存在")
        df = self._catalog.query(
            "SELECT asset_id FROM meta_watchlist_members WHERE name = ? "
            "ORDER BY asset_id",
            [name],
        )
        return df["asset_id"].to_list() if not df.is_empty() else []


def ensure_default_watchlist(catalog: Catalog) -> dict[str, Any]:
    """确保默认池存在（幂等；fundflow 回灌 scope='watchlist' 的前置）。"""
    store = WatchlistStore(catalog)
    return store.create(DEFAULT_WATCHLIST, exist_ok=True)
