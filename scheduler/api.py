"""Interface 1: REST API, plus the agent chat endpoints.

Run: uvicorn scheduler.api:create_app --factory --port 8000
"""

import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg import DataError
from psycopg_pool import PoolTimeout
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from .agent.runtime import AgentRuntime, Step, TurnResult
from .agent.store import AgentStore
from .config import get_settings
from .db import Database
from .domain import (
    MAX_MEMBERS, UNSTORABLE, Appointment, AppointmentIn, Availability, Caller, DomainError, Email, InvalidRequest,
    MemberIn, QueryResult, Status,
)  # fmt: skip
from .service import Scheduler

log = logging.getLogger(__name__)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CancelIn(Body):
    reason: str = Field("", max_length=500)


class RescheduleIn(Body):
    start_at: AwareDatetime
    end_at: AwareDatetime


class MembersIn(Body):
    members: list[MemberIn] = Field(min_length=1, max_length=MAX_MEMBERS)


class QueryIn(Body):
    sql: str = Field(max_length=4000, examples=["SELECT count(*) FROM appointments WHERE status = $1"])
    params: list[str | int | float | bool | None] = Field(default_factory=list, max_length=50)


class SessionIn(Body):
    user_email: Email
    timezone: str = Field("UTC", examples=["Asia/Kolkata"])
    read_only: bool = Field(False, description="Refuse every tool that changes data, for the whole session.")

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, v: str) -> str:
        if v not in available_timezones():
            raise ValueError("unknown IANA time zone")
        return v


class Session(BaseModel):
    id: UUID
    user_email: str
    timezone: str
    read_only: bool
    created_at: datetime


class MessageIn(Body):
    message: str = Field(min_length=1, max_length=4000, pattern=r"^[^\x00]*[^\s\x00][^\x00]*$")


class AuditEntry(BaseModel):
    id: int
    at: datetime
    source: str
    actor: str
    session_id: UUID | None
    action: str
    outcome: str
    appointment_id: UUID | None
    details: dict[str, Any]


bearer = HTTPBearer(auto_error=False)


def require_key(request: Request, creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> None:
    given = creds.credentials if creds else ""
    if not secrets.compare_digest(given.encode(), request.app.state.api_key.encode()):
        raise HTTPException(401, "missing or invalid bearer token", {"WWW-Authenticate": "Bearer"})


def get_caller(x_actor: Annotated[str, Header(max_length=320)] = "api-client") -> Caller:
    return Caller(source="api", actor=x_actor)


def get_service(request: Request) -> Scheduler:
    return request.app.state.service


def get_runtime(request: Request) -> AgentRuntime:
    return request.app.state.runtime


Service = Annotated[Scheduler, Depends(get_service)]
Who = Annotated[Caller, Depends(get_caller)]
Runtime = Annotated[AgentRuntime, Depends(get_runtime)]

v1 = APIRouter(prefix="/api/v1", dependencies=[Depends(require_key)])


@v1.post("/appointments", status_code=201, tags=["appointments"])
async def book(body: AppointmentIn, service: Service, who: Who) -> Appointment:
    return await service.book(who, body)


@v1.get("/appointments", tags=["appointments"])
async def search(
    service: Service,
    member_email: Email | None = None,
    starts_after: AwareDatetime | None = None,
    starts_before: AwareDatetime | None = None,
    status: Status | None = None,
    text: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[Appointment]:
    return await service.search(member_email, starts_after, starts_before, status, text, limit)


@v1.get("/appointments/{appointment_id}", tags=["appointments"])
async def get(appointment_id: UUID, service: Service) -> Appointment:
    return await service.get(appointment_id)


@v1.post("/appointments/{appointment_id}/cancel", tags=["appointments"])
async def cancel(appointment_id: UUID, body: CancelIn, service: Service, who: Who) -> Appointment:
    return await service.cancel(who, appointment_id, body.reason)


@v1.post("/appointments/{appointment_id}/reschedule", tags=["appointments"])
async def reschedule(appointment_id: UUID, body: RescheduleIn, service: Service, who: Who) -> Appointment:
    return await service.reschedule(who, appointment_id, body.start_at, body.end_at)


@v1.post("/appointments/{appointment_id}/members", tags=["members"])
async def add_members(appointment_id: UUID, body: MembersIn, service: Service, who: Who) -> Appointment:
    return await service.add_members(who, appointment_id, body.members)


@v1.delete("/appointments/{appointment_id}/members/{email}", tags=["members"])
async def remove_member(appointment_id: UUID, email: Email, service: Service, who: Who) -> Appointment:
    return await service.remove_members(who, appointment_id, [email])


@v1.get("/availability", tags=["appointments"])
async def availability(
    service: Service,
    emails: Annotated[list[Email], Query(min_length=1, max_length=MAX_MEMBERS)],
    window_start: AwareDatetime,
    window_end: AwareDatetime,
    duration_minutes: Annotated[int, Query(ge=5, le=720)] = 30,
) -> Availability:
    return await service.availability(emails, window_start, window_end, duration_minutes)


@v1.post("/query", tags=["guardrails"])
async def readonly_query(body: QueryIn, service: Service, who: Who) -> QueryResult:
    """Run one validated SELECT on the read-only connection. Values go in params as $1, $2, ..."""
    return await service.query(who, body.sql, body.params)


@v1.get("/audit", tags=["audit"])
async def audit(
    service: Service,
    appointment_id: UUID | None = None,
    session_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditEntry]:
    """Every attempted change and ad-hoc query, newest first, including refused ones."""
    return await service.audit_trail(appointment_id, session_id, limit)


@v1.post("/agent/sessions", status_code=201, tags=["agent"])
async def create_session(body: SessionIn, runtime: Runtime) -> Session:
    return await runtime.store.create_session(body.user_email, body.timezone, body.read_only)


@v1.get("/agent/sessions/{session_id}", tags=["agent"])
async def get_session(session_id: UUID, runtime: Runtime) -> Session:
    return await runtime.store.get_session(session_id)


@v1.post("/agent/sessions/{session_id}/messages", tags=["agent"])
async def send_message(session_id: UUID, body: MessageIn, runtime: Runtime) -> TurnResult:
    """Send one natural-language message. The reply includes every step the agent took."""
    return await runtime.run_turn(session_id, body.message)


@v1.get("/agent/sessions/{session_id}/steps", tags=["agent"])
async def session_steps(session_id: UUID, runtime: Runtime) -> list[Step]:
    """The full reasoning and tool log of a session, oldest first."""
    await runtime.store.get_session(session_id)
    return await runtime.store.steps(session_id)


def create_app() -> FastAPI:
    s = get_settings()
    logging.basicConfig(level=logging.INFO)
    db = Database(s)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with db.lifespan():
            yield

    app = FastAPI(title="Appointment agent", version="1.0.0", lifespan=lifespan)
    app.state.api_key = s.api_key.get_secret_value()
    app.state.service = Scheduler(db, read_only=s.read_only_mode, row_limit=s.query_row_limit)
    app.state.runtime = AgentRuntime(s, AgentStore(db))
    app.include_router(v1)

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, e: DomainError):
        return JSONResponse({"error": e.as_dict()}, e.http_status)

    @app.exception_handler(DataError)
    async def unstorable(request: Request, _: DataError):
        return await domain_error(request, InvalidRequest(UNSTORABLE))

    @app.exception_handler(PoolTimeout)
    async def pool_timeout(_: Request, e: PoolTimeout):
        return JSONResponse({"error": {"code": "busy", "message": "The database is busy. Try again shortly"}}, 503)

    @app.get("/healthz", tags=["health"])
    async def healthz():
        try:
            await db.ping()
        except Exception:
            log.exception("health check failed")
            return JSONResponse({"status": "unavailable"}, 503)
        return {"status": "ok"}

    return app
