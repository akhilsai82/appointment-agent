"""Connection management: one read-write and one read-only pool, both bounded."""

from contextlib import asynccontextmanager

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import Settings


class Database:
    def __init__(self, s: Settings):
        self.rw = self._pool(s, s.database_url_rw.get_secret_value(), "rw")
        self.ro = self._pool(s, s.database_url_ro.get_secret_value(), "ro")

    @staticmethod
    def _pool(s: Settings, url: str, name: str) -> AsyncConnectionPool:
        options = (
            f"-c statement_timeout={s.db_statement_timeout_ms} "
            f"-c lock_timeout={s.db_statement_timeout_ms} "
            "-c idle_in_transaction_session_timeout=15000 -c timezone=UTC"
        )
        if name == "ro":
            options += " -c default_transaction_read_only=on"
        return AsyncConnectionPool(
            url,
            name=name,
            min_size=1,
            max_size=s.db_pool_max,
            timeout=5,  # fail fast when the pool is exhausted
            max_lifetime=1800,
            check=AsyncConnectionPool.check_connection,
            kwargs={"row_factory": dict_row, "options": options, "connect_timeout": 5},
            open=False,
        )

    @asynccontextmanager
    async def lifespan(self):
        async with self.rw, self.ro:
            yield self

    async def ping(self) -> None:
        for pool in (self.rw, self.ro):
            async with pool.connection() as conn:
                await conn.execute("SELECT 1")
