"""The scheduling service. Both interfaces call this; neither contains business rules."""

from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection, AsyncRawCursor, errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .db import Database
from .domain import (
    MAX_MEMBERS, MAX_WINDOW, MIN_DURATION, Appointment, AppointmentIn, Availability, Caller, Conflict,
    DomainError, InvalidRequest, MemberIn, NotFound, QueryRejected, QueryResult, ReadOnly, Status,
    TimeRange, check_times, free_ranges,
)  # fmt: skip
from .sql_guard import validate

_SELECT = """
    SELECT a.id, a.title, a.description, a.location, a.start_at, a.end_at, a.status, a.cancel_reason,
           (SELECT jsonb_agg(jsonb_build_object('email', m.email, 'name', m.name,
                       'attendance', m.attendance, 'is_organizer', m.is_organizer)
                   ORDER BY m.is_organizer DESC, m.email)
              FROM appointment_members m WHERE m.appointment_id = a.id) AS members
      FROM appointments a
"""


class Scheduler:
    def __init__(self, db: Database, *, read_only: bool = False, row_limit: int = 200):
        self.db = db
        self.read_only = read_only
        self.row_limit = row_limit

    # ---- writes -------------------------------------------------------------

    async def book(self, caller: Caller, req: AppointmentIn) -> Appointment:
        async with self._write(caller, "book", None, req.model_dump(mode="json")) as (conn, audit):
            check_times(req.start_at, req.end_at, datetime.now(UTC))
            members = _unique([MemberIn(email=req.organizer_email), *req.members], req.organizer_email)
            cur = await conn.execute(
                "INSERT INTO appointments (title, description, location, start_at, end_at)"
                " VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (req.title, req.description, req.location, req.start_at, req.end_at),
            )
            appointment_id = audit["appointment_id"] = (await cur.fetchone())["id"]
            required = [m.email for m in members if m.attendance == "required"]
            async with self._explain_conflict(required, req.start_at, req.end_at, None):
                await _insert_members(conn, appointment_id, members, organizer=req.organizer_email)
            result = await _fetch(conn, appointment_id)
        return result

    async def cancel(self, caller: Caller, appointment_id: UUID, reason: str = "") -> Appointment:
        async with self._write(caller, "cancel", appointment_id, {"reason": reason}) as (conn, _):
            await _lock_active(conn, appointment_id)
            await conn.execute(
                "UPDATE appointments SET status = 'cancelled', cancel_reason = %s, updated_at = now() WHERE id = %s",
                (reason, appointment_id),
            )
            result = await _fetch(conn, appointment_id)
        return result

    async def reschedule(
        self, caller: Caller, appointment_id: UUID, start_at: datetime, end_at: datetime
    ) -> Appointment:
        details = {"start_at": start_at.isoformat(), "end_at": end_at.isoformat()}
        async with self._write(caller, "reschedule", appointment_id, details) as (conn, _):
            check_times(start_at, end_at, datetime.now(UTC))
            current = await _lock_active(conn, appointment_id)
            required = [m.email for m in current.members if m.attendance == "required"]
            async with self._explain_conflict(required, start_at, end_at, appointment_id):
                await conn.execute(
                    "UPDATE appointments SET start_at = %s, end_at = %s, updated_at = now() WHERE id = %s",
                    (start_at, end_at, appointment_id),
                )
            result = await _fetch(conn, appointment_id)
        return result

    async def add_members(self, caller: Caller, appointment_id: UUID, members: Sequence[MemberIn]) -> Appointment:
        details = {"members": [m.model_dump(mode="json") for m in members]}
        async with self._write(caller, "add_members", appointment_id, details) as (conn, _):
            current = await _lock_active(conn, appointment_id)
            new = _unique(members)
            if already := {m.email for m in current.members} & {m.email for m in new}:
                raise Conflict("Already a member", emails=sorted(already))
            if len(current.members) + len(new) > MAX_MEMBERS + 1:
                raise InvalidRequest(f"An appointment can have at most {MAX_MEMBERS} members besides the organizer")
            required = [m.email for m in new if m.attendance == "required"]
            async with self._explain_conflict(required, current.start_at, current.end_at, appointment_id):
                await _insert_members(conn, appointment_id, new)
            result = await _fetch(conn, appointment_id)
        return result

    async def remove_members(self, caller: Caller, appointment_id: UUID, emails: Sequence[str]) -> Appointment:
        wanted = {e.lower() for e in emails}
        async with self._write(caller, "remove_members", appointment_id, {"emails": sorted(wanted)}) as (conn, _):
            current = await _lock_active(conn, appointment_id)
            if missing := wanted - {m.email for m in current.members}:
                raise NotFound("Not a member of this appointment", emails=sorted(missing))
            if any(m.is_organizer and m.email in wanted for m in current.members):
                raise InvalidRequest("The organizer cannot be removed; cancel the appointment instead")
            await conn.execute(
                "DELETE FROM appointment_members WHERE appointment_id = %s AND email = ANY(%s)",
                (appointment_id, list(wanted)),
            )
            result = await _fetch(conn, appointment_id)
        return result

    # ---- reads (always on the read-only pool) -------------------------------

    async def get(self, appointment_id: UUID) -> Appointment:
        async with self.db.ro.connection() as conn:
            return await _fetch(conn, appointment_id)

    async def search(
        self,
        member_email: str | None = None,
        starts_after: datetime | None = None,
        starts_before: datetime | None = None,
        status: Status | None = None,
        text: str | None = None,
        limit: int = 50,
    ) -> list[Appointment]:
        # Every filter is optional; a NULL parameter switches its condition off.
        query = (
            _SELECT
            + """
            WHERE (%(email)s::text IS NULL OR EXISTS (SELECT 1 FROM appointment_members m
                                                       WHERE m.appointment_id = a.id AND m.email = %(email)s))
              AND (%(after)s::timestamptz IS NULL OR a.start_at >= %(after)s)
              AND (%(before)s::timestamptz IS NULL OR a.start_at < %(before)s)
              AND (%(status)s::text IS NULL OR a.status = %(status)s)
              AND (%(text)s::text IS NULL OR strpos(lower(a.title), lower(%(text)s)) > 0)
            ORDER BY a.start_at, a.id LIMIT %(limit)s"""
        )
        args = {
            "email": member_email.lower() if member_email else None,
            "after": starts_after, "before": starts_before, "status": status, "text": text,
            "limit": max(1, min(limit, 100)),
        }  # fmt: skip
        async with self.db.ro.connection() as conn:
            cur = await conn.execute(query, args)
            return [Appointment(**row) for row in await cur.fetchall()]

    async def availability(
        self, emails: Sequence[str], window_start: datetime, window_end: datetime, duration_minutes: int
    ) -> Availability:
        start = max(window_start, datetime.now(UTC))
        duration = timedelta(minutes=duration_minutes)
        if duration < MIN_DURATION:
            raise InvalidRequest("duration_minutes must be at least 5")
        if not timedelta(0) < window_end - start <= MAX_WINDOW:
            raise InvalidRequest("The window must end in the future and span at most 31 days")
        people = sorted({e.lower() for e in emails})
        rows = await self._busy(people, start, window_end, None)
        busy: dict[str, list[TimeRange]] = {p: [] for p in people}
        for r in rows:
            busy[r["email"]].append(TimeRange(start_at=r["start_at"], end_at=r["end_at"]))
        intervals = [(r["start_at"], r["end_at"]) for r in rows]
        return Availability(free=free_ranges(start, window_end, intervals, duration), busy=busy)

    async def query(self, caller: Caller, sql: str, params: list[str | int | float | bool | None]) -> QueryResult:
        """Run validated ad-hoc SQL. Every attempt is audited, including rejected ones."""
        details: dict[str, Any] = {"sql": sql[:4000], "param_count": len(params)}
        try:
            safe_sql = validate(sql, params, self.row_limit)
            async with self.db.ro.connection() as conn:
                await conn.set_read_only(True)
                try:
                    async with AsyncRawCursor(conn, row_factory=dict_row) as cur:
                        await cur.execute(safe_sql, params)
                        columns = [c.name for c in cur.description]
                        if len(set(columns)) < len(columns):  # rows are dicts, so one would be lost
                            raise QueryRejected("Two result columns have the same name; rename one with AS")
                        rows = await cur.fetchall()
                finally:
                    await conn.rollback()
                    await conn.set_read_only(None)
        except errors.QueryCanceled as e:
            await self._audit(caller, "query", "timeout", None, details)
            raise QueryRejected("The query took too long and was stopped") from e
        except (errors.DataError, errors.ProgrammingError) as e:
            await self._audit(caller, "query", "failed", None, details)
            raise QueryRejected(f"PostgreSQL rejected the query: {e.diag.message_primary or e}") from e
        except QueryRejected as e:
            await self._audit(caller, "query", e.code, None, {**details, "error": e.message})
            raise
        await self._audit(caller, "query", "ok", None, {**details, "rows": len(rows)})
        return QueryResult(columns=columns, rows=rows[: self.row_limit], truncated=len(rows) > self.row_limit)

    async def audit_trail(self, appointment_id: UUID | None, session_id: UUID | None, limit: int) -> list[dict]:
        async with self.db.rw.connection() as conn:  # the read-only role cannot see logs
            cur = await conn.execute(
                "SELECT * FROM audit_log WHERE (%(a)s::uuid IS NULL OR appointment_id = %(a)s)"
                " AND (%(s)s::uuid IS NULL OR session_id = %(s)s) ORDER BY id DESC LIMIT %(n)s",
                {"a": appointment_id, "s": session_id, "n": limit},
            )
            return await cur.fetchall()

    # ---- plumbing -----------------------------------------------------------

    @asynccontextmanager
    async def _write(self, caller: Caller, action: str, appointment_id: UUID | None, details: dict):
        """One transaction per change. Success is audited inside it; failures separately.

        Return values must be used only after this block exits, i.e. after the commit.
        """
        audit: dict[str, Any] = {"appointment_id": appointment_id}
        try:
            if self.read_only or caller.read_only:
                raise ReadOnly("This session is read-only; no changes were made")
            async with self.db.rw.connection() as conn:
                yield conn, audit
                await self._audit(caller, action, "ok", audit["appointment_id"], details, conn)
        except DomainError as e:
            # The id of a booking that was rolled back never existed, so log the original one.
            await self._audit(caller, action, e.code, appointment_id, {**details, "error": e.message})
            raise
        except (errors.DeadlockDetected, errors.LockNotAvailable) as e:
            await self._audit(caller, action, "conflict", appointment_id, details)
            raise Conflict("Another change was in progress; nothing was saved. Please try again") from e

    @asynccontextmanager
    async def _explain_conflict(self, emails: list[str], start: datetime, end: datetime, own_id: UUID | None):
        """Turn the double-booking constraint into an error naming who is busy and when."""
        try:
            yield
        except errors.ExclusionViolation as e:
            busy = [
                {"email": r["email"], "start_at": r["start_at"].isoformat(), "end_at": r["end_at"].isoformat()}
                for r in await self._busy(emails, start, end, own_id)
            ]
            raise Conflict("A required member is already booked at that time", busy=busy) from e

    async def _busy(self, emails: list[str], start: datetime, end: datetime, ignore: UUID | None) -> list[dict]:
        async with self.db.ro.connection() as conn:
            cur = await conn.execute(
                "SELECT email, start_at, end_at FROM appointment_members"
                " WHERE email = ANY(%s) AND status = 'booked' AND attendance = 'required'"
                " AND tstzrange(start_at, end_at) && tstzrange(%s, %s)"
                " AND appointment_id IS DISTINCT FROM %s::uuid ORDER BY start_at, email",
                (emails, start, end, ignore),
            )
            return await cur.fetchall()

    async def _audit(
        self, caller: Caller, action: str, outcome: str, appointment_id: UUID | None, details: dict,
        conn: AsyncConnection | None = None,
    ) -> None:  # fmt: skip
        if conn is None:
            async with self.db.rw.connection() as own:
                return await self._audit(caller, action, outcome, appointment_id, details, own)
        await conn.execute(
            "INSERT INTO audit_log (source, actor, session_id, action, outcome, appointment_id, details)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (caller.source, caller.actor, caller.session_id, action, outcome, appointment_id, Jsonb(details)),
        )


def _unique(members: Sequence[MemberIn], organizer: str | None = None) -> list[MemberIn]:
    """Reject duplicates, but let the organizer also appear in the member list."""
    by_email: dict[str, MemberIn] = {}
    for m in members:
        if m.email in by_email:
            if m.email != organizer:
                raise InvalidRequest("Member listed twice", email=m.email)
            m = m.model_copy(update={"attendance": "required"})
        by_email[m.email] = m
    return [by_email[e] for e in sorted(by_email)]  # a fixed order makes deadlocks unlikely


async def _insert_members(
    conn: AsyncConnection, appointment_id: UUID, members: Sequence[MemberIn], organizer: str | None = None
) -> None:
    async with conn.cursor() as cur:
        await cur.executemany(
            "INSERT INTO appointment_members"
            " (appointment_id, email, name, attendance, is_organizer, start_at, end_at, status)"
            " SELECT id, %s, %s, %s, %s, start_at, end_at, status FROM appointments WHERE id = %s",
            [(m.email, m.name, m.attendance, m.email == organizer, appointment_id) for m in members],
        )


async def _fetch(conn: AsyncConnection, appointment_id: UUID) -> Appointment:
    cur = await conn.execute(_SELECT + " WHERE a.id = %s", (appointment_id,))
    row = await cur.fetchone()
    if row is None:
        raise NotFound("No appointment with that id")
    return Appointment(**row)


async def _lock_active(conn: AsyncConnection, appointment_id: UUID) -> Appointment:
    await conn.execute("SELECT 1 FROM appointments WHERE id = %s FOR UPDATE", (appointment_id,))
    appointment = await _fetch(conn, appointment_id)
    if appointment.status != "booked":
        raise Conflict("This appointment is already cancelled")
    if appointment.end_at <= datetime.now(UTC):
        raise Conflict("This appointment is already over")
    return appointment
