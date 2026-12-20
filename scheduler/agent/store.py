"""Persistent agent state: sessions, the append-only conversation, and the step log."""

from contextlib import asynccontextmanager
from uuid import UUID

from psycopg.types.json import Json, Jsonb

from ..db import Database
from ..domain import Conflict, NotFound


class AgentStore:
    def __init__(self, db: Database):
        self.db = db

    async def create_session(self, user_email: str, timezone: str, read_only: bool) -> dict:
        async with self.db.rw.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO agent_sessions (user_email, timezone, read_only) VALUES (%s, %s, %s)"
                " RETURNING id, user_email, timezone, read_only, created_at",
                (user_email, timezone, read_only),
            )
            return await cur.fetchone()

    async def get_session(self, session_id: UUID) -> dict:
        async with self.db.rw.connection() as conn:
            cur = await conn.execute(
                "SELECT id, user_email, timezone, read_only, created_at FROM agent_sessions WHERE id = %s",
                (session_id,),
            )
            if (row := await cur.fetchone()) is None:
                raise NotFound("No agent session with that id")
            return row

    @asynccontextmanager
    async def turn_lock(self, session_id: UUID, seconds: int):
        """Allow one turn at a time per session. The lease expires by itself after a crash."""
        async with self.db.rw.connection() as conn:
            cur = await conn.execute(
                "UPDATE agent_sessions SET locked_until = now() + make_interval(secs => %s)"
                " WHERE id = %s AND (locked_until IS NULL OR locked_until < now()) RETURNING id",
                (seconds, session_id),
            )
            if await cur.fetchone() is None:
                raise Conflict("This session is still working on the previous message")
        try:
            yield
        finally:
            async with self.db.rw.connection() as conn:
                await conn.execute("UPDATE agent_sessions SET locked_until = NULL WHERE id = %s", (session_id,))

    async def messages(self, session_id: UUID) -> list[dict]:
        async with self.db.rw.connection() as conn:
            cur = await conn.execute(
                "SELECT role, content FROM agent_messages WHERE session_id = %s ORDER BY seq", (session_id,)
            )
            return await cur.fetchall()

    async def append_messages(self, session_id: UUID, messages: list[dict]) -> None:
        async with self.db.rw.connection() as conn, conn.cursor() as cur:
            await cur.executemany(
                "INSERT INTO agent_messages (session_id, role, content) VALUES (%s, %s, %s)",
                [(session_id, m["role"], Json(m["content"])) for m in messages],
            )

    async def log_step(self, session_id: UUID, turn_id: UUID, step: int, kind: str, payload: dict) -> None:
        async with self.db.rw.connection() as conn:
            await conn.execute(
                "INSERT INTO agent_steps (session_id, turn_id, step, kind, payload) VALUES (%s, %s, %s, %s, %s)",
                (session_id, turn_id, step, kind, Jsonb(payload)),
            )

    async def steps(self, session_id: UUID, turn_id: UUID | None = None) -> list[dict]:
        async with self.db.rw.connection() as conn:
            cur = await conn.execute(
                "SELECT turn_id, step, kind, payload, at FROM agent_steps WHERE session_id = %(s)s"
                " AND (%(t)s::uuid IS NULL OR turn_id = %(t)s) ORDER BY id",
                {"s": session_id, "t": turn_id},
            )
            return await cur.fetchall()
