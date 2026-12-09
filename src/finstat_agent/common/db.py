"""財報資料庫連線（唯讀）。MCP 工具只讀不寫，資料只由 scripts/fetch_data.py 寫入。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import duckdb

from .config import Settings


class DatabaseNotReadyError(RuntimeError):
    pass


@contextmanager
def connect(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    if not settings.database.exists():
        raise DatabaseNotReadyError(
            f"找不到財報資料庫 {settings.relpath(settings.database)}，請先執行 scripts/fetch_data.py"
        )
    con = duckdb.connect(str(settings.database), read_only=True)
    try:
        yield con
    finally:
        con.close()
