"""测试用 SQLite 驱动的 PostgreSQL ``PostgresPool`` / ``PostgresConnection`` 适配器。

模拟真实 ``asyncpg`` 关键行为：
- 强制校验 ``TIMESTAMPTZ`` 参数必须为带时区的 Python ``datetime`` 对象（传 ``str`` 抛
  :class:`FakePgDataError`，还原真实 ``asyncpg.DataError`` 行为，杜绝编解码隐患）；
- 支持 ``conn.transaction(isolation="repeatable_read")`` 并记录隔离级别；
- 翻译 ``$1..$N``、``::jsonb``、``JSONB``、``TIMESTAMPTZ``、``BIGSERIAL``、``FOR UPDATE``、
  ``information_schema.columns`` / ``information_schema.tables``、``ON CONFLICT (...) DO NOTHING``
  到 SQLite，并记录所有原始 PostgreSQL SQL 与 ``sqlstate='23505'`` 唯一约束错误。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import Any


class FakePgUniqueViolation(Exception):
    sqlstate = "23505"


class FakePgDataError(Exception):
    """模拟 ``asyncpg.exceptions.DataError``（例如把 ISO 字符串传给 TIMESTAMPTZ 参数）。"""

    sqlstate = "22007"


_DOLLAR_RE = re.compile(r"\$(\d+)")
_CAST_RE = re.compile(r"::(jsonb|timestamptz)\b", re.IGNORECASE)
_TIMESTAMPTZ_CAST_PARAM_RE = re.compile(r"\$(\d+)::timestamptz\b", re.IGNORECASE)
_TIMESTAMPTZ_COLS = frozenset({"applied_at", "created_at", "updated_at", "deleted_at", "ts"})


def _check_asyncpg_timestamptz_args(sql: str, args: Sequence[Any]) -> None:
    """严格检查绑定到 TIMESTAMPTZ 参数的实参必须是 tz-aware datetime（非 str）。"""
    # 1. 显式 ::timestamptz cast
    for m in _TIMESTAMPTZ_CAST_PARAM_RE.finditer(sql):
        idx = int(m.group(1)) - 1
        val = args[idx]
        if val is not None and not (isinstance(val, datetime) and val.tzinfo is not None):
            raise FakePgDataError(
                f"asyncpg TIMESTAMPTZ parameter ${idx + 1} requires tz-aware datetime, got {type(val).__name__}"
            )

    # 2. INSERT INTO tbl (col1, col2, ...) VALUES ($1, $2, ...) 隐式列匹配
    ins = re.search(
        r"INSERT\s+INTO\s+\S+\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)",
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if ins:
        cols = [c.strip().strip('"').lower() for c in ins.group(1).split(",")]
        vals = [v.strip() for v in ins.group(2).split(",")]
        if len(cols) == len(vals):
            for col, vexpr in zip(cols, vals):
                if col in _TIMESTAMPTZ_COLS:
                    pm = re.match(r"^\$(\d+)", vexpr)
                    if pm:
                        idx = int(pm.group(1)) - 1
                        val = args[idx]
                        if val is not None and not (isinstance(val, datetime) and val.tzinfo is not None):
                            raise FakePgDataError(
                                f"asyncpg TIMESTAMPTZ column {col!r} (${idx + 1}) requires tz-aware datetime, "
                                f"got {type(val).__name__}"
                            )

    # 3. UPDATE ... SET col = $N 隐式列匹配
    for m in re.finditer(r"(\b[a-z_][a-z0-9_]*)\s*=\s*\$(\d+)", sql, flags=re.IGNORECASE):
        col = m.group(1).lower()
        if col in _TIMESTAMPTZ_COLS:
            idx = int(m.group(2)) - 1
            val = args[idx]
            if val is not None and not (isinstance(val, datetime) and val.tzinfo is not None):
                raise FakePgDataError(
                    f"asyncpg TIMESTAMPTZ column {col!r} (${idx + 1}) requires tz-aware datetime, "
                    f"got {type(val).__name__}"
                )


def _translate_pg_sql(sql: str, args: Sequence[Any]) -> tuple[str, list[Any]]:
    """将 PostgreSQL SQL 与位置参数翻译为等价 SQLite SQL 与参数序列。"""
    _check_asyncpg_timestamptz_args(sql, args)
    s = sql.strip()

    if "information_schema.columns" in s:
        return "__PG_INFO_COLUMNS__", list(args)
    if "information_schema.tables" in s:
        return "__PG_INFO_TABLES__", list(args)

    s = _CAST_RE.sub("", s)
    s = re.sub(r"\bBIGSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bJSONB\b", "TEXT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBIGINT\b", "INTEGER", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBOOLEAN\b", "INTEGER", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDEFAULT\s+FALSE\b", "DEFAULT 0", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDEFAULT\s+TRUE\b", "DEFAULT 1", s, flags=re.IGNORECASE)
    s = re.sub(r"\bFOR\s+UPDATE\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bON\s+CONFLICT\s*\([^)]*\)\s*DO\s+NOTHING\b", "", s, flags=re.IGNORECASE)
    if "ON CONFLICT" not in s and "DO NOTHING" in sql.upper():
        s = re.sub(r"^INSERT\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.IGNORECASE)

    ordered_args: list[Any] = []

    def _sub_param(m: re.Match[str]) -> str:
        idx = int(m.group(1)) - 1
        val = args[idx]
        if isinstance(val, bool):
            val = 1 if val else 0
        elif isinstance(val, datetime):
            val = val.isoformat()
        ordered_args.append(val)
        return "?"

    s = _DOLLAR_RE.sub(_sub_param, s)
    return s, ordered_args


class FakePgConnection:
    def __init__(
        self,
        conn: sqlite3.Connection,
        lock: asyncio.Lock,
        log: list[str],
        isolations: list[str | None],
    ) -> None:
        self._conn = conn
        self._lock = lock
        self._log = log
        self._isolations = isolations
        self._tx_depth = 0

    @asynccontextmanager
    async def transaction(self, *, isolation: str | None = None):
        self._isolations.append(isolation)
        if self._tx_depth == 0:
            self._conn.execute("BEGIN IMMEDIATE")
        else:
            self._conn.execute(f"SAVEPOINT sp_{self._tx_depth}")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.execute("ROLLBACK")
            else:
                self._conn.execute(f"ROLLBACK TO SAVEPOINT sp_{self._tx_depth}")
                self._conn.execute(f"RELEASE SAVEPOINT sp_{self._tx_depth}")
            raise
        else:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                self._conn.execute("COMMIT")
            else:
                self._conn.execute(f"RELEASE SAVEPOINT sp_{self._tx_depth}")

    def _exec_sync(self, sql: str, args: Sequence[Any]) -> sqlite3.Cursor:
        self._log.append(sql)
        translated, params = _translate_pg_sql(sql, args)
        if translated == "__PG_INFO_COLUMNS__":
            table = str(params[0])
            rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            cur = self._conn.cursor()
            col_names = [(r[1],) for r in rows]
            if not col_names:
                return cur.execute("SELECT NULL WHERE 0")
            placeholders = " UNION ALL ".join("SELECT ?" for _ in col_names)
            return cur.execute(placeholders, [c[0] for c in col_names])
        if translated == "__PG_INFO_TABLES__":
            table = str(params[0])
            return self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            )
        try:
            return self._conn.execute(translated, params)
        except sqlite3.IntegrityError as exc:
            raise FakePgUniqueViolation(str(exc)) from exc

    async def execute(self, sql: str, *args: Any) -> str:
        cur = self._exec_sync(sql, args)
        verb = sql.strip().split()[0].upper() if sql.strip() else "OK"
        rc = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        return f"{verb} {rc}"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        cur = self._exec_sync(sql, args)
        return cur.fetchall()

    async def fetchrow(self, sql: str, *args: Any) -> Any | None:
        cur = self._exec_sync(sql, args)
        return cur.fetchone()

    async def fetchval(self, sql: str, *args: Any) -> Any:
        row = await self.fetchrow(sql, *args)
        return row[0] if row is not None else None

    async def executemany(self, sql: str, args: Sequence[Sequence[Any]]) -> None:
        for row_args in args:
            self._exec_sync(sql, row_args)


class FakePgPool:
    """实现 ``PostgresPool`` 协议的测试连接池（底层 SQLite 文件或内存库，严格模拟 asyncpg 编解码）。"""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._conn = sqlite3.connect(self._db_path, isolation_level=None)
        self._lock = asyncio.Lock()
        self.executed_sql: list[str] = []
        self.tx_isolations: list[str | None] = []
        self.closed = False

    @asynccontextmanager
    async def acquire(self):
        if self.closed:
            raise RuntimeError("FakePgPool is closed")
        async with self._lock:
            yield FakePgConnection(self._conn, self._lock, self.executed_sql, self.tx_isolations)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._conn.close()
