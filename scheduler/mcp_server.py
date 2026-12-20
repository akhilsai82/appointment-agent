"""Interface 2: the scheduling service as MCP tools over streamable HTTP.

Run: uvicorn scheduler.mcp_server:create_app --factory --port 8001
"""

import json
import logging
import secrets
from contextlib import asynccontextmanager
from functools import wraps
from typing import Annotated
from uuid import UUID

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from psycopg import DataError
from pydantic import AwareDatetime, BaseModel, Field
from starlette.responses import JSONResponse

from .config import get_settings
from .db import Database
from .domain import (
    MAX_MEMBERS, UNSTORABLE, Appointment, AppointmentIn, Availability, Caller, DomainError, Email, InvalidRequest,
    MemberIn, QueryResult, Status, Title,
)  # fmt: skip
from .service import Scheduler

log = logging.getLogger(__name__)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

When = Annotated[AwareDatetime, Field(description="ISO 8601 with a UTC offset, e.g. 2030-01-31T15:00:00+05:30")]
Emails = Annotated[list[Email], Field(min_length=1, max_length=MAX_MEMBERS)]


class Appointments(BaseModel):
    appointments: list[Appointment]


def caller_from(ctx: Context) -> Caller:
    """Headers label the audit trail. They can only add the read-only restriction, never lift it."""
    headers = ctx.headers or {}
    try:
        session_id = UUID(headers.get("x-session-id", ""))
    except ValueError:
        session_id = None
    return Caller(
        source="mcp",
        actor=headers.get("x-actor", "mcp-client")[:320],
        session_id=session_id,
        read_only=headers.get("x-read-only", "").lower() == "true",
    )


def expected_errors(fn):
    """Report domain errors to the model as readable tool errors. Anything else stays generic."""

    @wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except DomainError as e:
            raise ToolError(json.dumps(e.as_dict())) from e
        except DataError as e:
            raise ToolError(json.dumps(InvalidRequest(UNSTORABLE).as_dict())) from e

    return wrapper


def build_mcp(service: Scheduler) -> MCPServer:
    mcp = MCPServer(
        "appointment-scheduler",
        version="1.0.0",
        instructions="Book, reschedule and cancel appointments, manage their members, and find free time.",
    )

    @mcp.tool(annotations=WRITE)
    @expected_errors
    async def book_appointment(
        ctx: Context,
        title: Title,
        organizer_email: Email,
        start_at: When,
        end_at: When,
        members: Annotated[list[MemberIn], Field(max_length=MAX_MEMBERS)] = [],  # noqa: B006 (pydantic copies it)
        description: Annotated[str, Field(max_length=2000)] = "",
        location: Annotated[str, Field(max_length=300)] = "",
    ) -> Appointment:
        """Book a new appointment. Fails with code "conflict", listing who is busy and when,
        if the organizer or any required member is already booked at that time."""
        req = AppointmentIn(
            title=title, organizer_email=organizer_email, start_at=start_at, end_at=end_at,
            members=members, description=description, location=location,
        )  # fmt: skip
        return await service.book(caller_from(ctx), req)

    @mcp.tool(annotations=DESTRUCTIVE)
    @expected_errors
    async def cancel_appointment(
        ctx: Context, appointment_id: UUID, reason: Annotated[str, Field(max_length=500)] = ""
    ) -> Appointment:
        """Cancel a booked appointment. This cannot be undone; the time slot is released."""
        return await service.cancel(caller_from(ctx), appointment_id, reason)

    @mcp.tool(annotations=WRITE)
    @expected_errors
    async def reschedule_appointment(
        ctx: Context, appointment_id: UUID, start_at: When, end_at: When
    ) -> Appointment:
        """Move a booked appointment to a new time, keeping its members. Fails with code
        "conflict" if a required member is busy; the original time is then unchanged."""
        return await service.reschedule(caller_from(ctx), appointment_id, start_at, end_at)

    @mcp.tool(annotations=WRITE)
    @expected_errors
    async def add_members(
        ctx: Context,
        appointment_id: UUID,
        members: Annotated[list[MemberIn], Field(min_length=1, max_length=MAX_MEMBERS)],
    ) -> Appointment:
        """Add people to a booked appointment. All are added, or none if any of them fails."""
        return await service.add_members(caller_from(ctx), appointment_id, members)

    @mcp.tool(annotations=DESTRUCTIVE)
    @expected_errors
    async def remove_members(ctx: Context, appointment_id: UUID, emails: Emails) -> Appointment:
        """Remove people from a booked appointment. The organizer cannot be removed."""
        return await service.remove_members(caller_from(ctx), appointment_id, emails)

    @mcp.tool(annotations=READ)
    @expected_errors
    async def get_appointment(appointment_id: UUID) -> Appointment:
        """Get one appointment and its members by id."""
        return await service.get(appointment_id)

    @mcp.tool(annotations=READ)
    @expected_errors
    async def list_appointments(
        member_email: Annotated[Email | None, Field(description="Only appointments this person is in")] = None,
        starts_after: When | None = None,
        starts_before: When | None = None,
        status: Status | None = None,
        text: Annotated[str | None, Field(description="Case-insensitive match in the title", max_length=200)] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
    ) -> Appointments:
        """Find appointments, earliest first. Use this to look up an appointment's id."""
        found = await service.search(member_email, starts_after, starts_before, status, text, limit)
        return Appointments(appointments=found)

    @mcp.tool(annotations=READ)
    @expected_errors
    async def check_availability(
        emails: Emails,
        window_start: When,
        window_end: When,
        duration_minutes: Annotated[int, Field(ge=5, le=720)] = 30,
    ) -> Availability:
        """Find time ranges when all the given people are free, within a window of up to 31 days.
        Working hours are not considered, so ranges can fall at night."""
        return await service.availability(emails, window_start, window_end, duration_minutes)

    @mcp.tool(annotations=READ)
    @expected_errors
    async def run_readonly_query(
        ctx: Context,
        sql: Annotated[str, Field(max_length=4000)],
        params: Annotated[list[str | int | float | bool | None], Field(max_length=50)] = [],  # noqa: B006
    ) -> QueryResult:
        """Run one PostgreSQL SELECT, for counts and statistics the other tools cannot answer.

        Put every text or date value in params and refer to it as $1, $2, ...; string
        literals in the SQL are rejected. Only common operators and functions are allowed.

        appointments(id, title, description, location, start_at, end_at, status
            ['booked'|'cancelled'], cancel_reason, created_at, updated_at)
        appointment_members(appointment_id, email [lowercase], name, attendance
            ['required'|'optional'], is_organizer, start_at, end_at, status, added_at)
        """
        return await service.query(caller_from(ctx), sql, params)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_):
        try:
            await service.db.ping()
        except Exception:
            log.exception("health check failed")
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    return mcp


class BearerAuth:
    """ASGI middleware: every path except /healthz needs the MCP key."""

    def __init__(self, app, key: str):
        self.app = app
        self.expected = f"Bearer {key}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/healthz":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not secrets.compare_digest(given, self.expected):
                response = JSONResponse(
                    {"error": "missing or invalid bearer token"}, 401, {"WWW-Authenticate": "Bearer"}
                )
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)


def create_app():
    s = get_settings()
    logging.basicConfig(level=logging.INFO)
    db = Database(s)
    service = Scheduler(db, read_only=s.read_only_mode, row_limit=s.query_row_limit)
    app = build_mcp(service).streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[h.strip() for h in s.mcp_allowed_hosts.split(",") if h.strip()]
        ),
    )
    mcp_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(inner_app):
        async with db.lifespan(), mcp_lifespan(inner_app) as state:
            yield state

    app.router.lifespan_context = lifespan
    return BearerAuth(app, s.mcp_api_key.get_secret_value())
