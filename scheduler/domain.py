"""Types, errors and pure logic shared by the REST API and the MCP server."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, EmailStr, Field

MIN_DURATION = timedelta(minutes=5)
MAX_DURATION = timedelta(hours=12)
MAX_MEMBERS = 50
MAX_WINDOW = timedelta(days=31)

Email = Annotated[EmailStr, AfterValidator(str.lower)]
Title = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
Attendance = Literal["required", "optional"]
Status = Literal["booked", "cancelled"]


class MemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Email
    name: str = Field("", max_length=200)
    attendance: Attendance = Field("required", description="Only required members block a time slot.")


class AppointmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title
    organizer_email: Email
    start_at: AwareDatetime
    end_at: AwareDatetime
    members: list[MemberIn] = Field(default_factory=list, max_length=MAX_MEMBERS)
    description: str = Field("", max_length=2000)
    location: str = Field("", max_length=300)


class Member(BaseModel):
    email: str
    name: str
    attendance: Attendance
    is_organizer: bool


class Appointment(BaseModel):
    id: UUID
    title: str
    description: str
    location: str
    start_at: datetime
    end_at: datetime
    status: Status
    cancel_reason: str | None
    members: list[Member]


class TimeRange(BaseModel):
    start_at: datetime
    end_at: datetime


class Availability(BaseModel):
    free: list[TimeRange] = Field(description="Ranges when everyone is free, each at least the requested duration.")
    busy: dict[str, list[TimeRange]]


class QueryResult(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool


@dataclass(frozen=True)
class Caller:
    """Who is acting. `actor` is a label for the audit trail, not an authenticated identity."""

    source: Literal["api", "mcp"]
    actor: str
    session_id: UUID | None = None
    read_only: bool = False


# For input that passes our checks but PostgreSQL cannot store, such as NUL characters.
UNSTORABLE = "A value cannot be stored: text must not contain NUL characters and dates must be before year 9999"


class DomainError(Exception):
    """An expected failure, safe to show to the caller."""

    code = "error"
    http_status = 400

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.message = message
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **({"details": self.details} if self.details else {})}


class InvalidRequest(DomainError):
    code, http_status = "invalid_request", 422


class NotFound(DomainError):
    code, http_status = "not_found", 404


class Conflict(DomainError):
    code, http_status = "conflict", 409


class ReadOnly(DomainError):
    code, http_status = "read_only", 403


class QueryRejected(DomainError):
    code, http_status = "query_rejected", 400


def check_times(start: datetime, end: datetime, now: datetime) -> None:
    if start <= now:
        raise InvalidRequest("start_at must be in the future", now=now.isoformat())
    if not MIN_DURATION <= end - start <= MAX_DURATION:
        raise InvalidRequest("An appointment must last between 5 minutes and 12 hours")


def free_ranges(
    start: datetime, end: datetime, busy: list[tuple[datetime, datetime]], duration: timedelta
) -> list[TimeRange]:
    """Gaps of at least `duration` in [start, end) not covered by any busy interval."""
    free, cursor = [], start
    for busy_start, busy_end in [*sorted(busy), (end, end)]:
        gap_end = min(busy_start, end)
        if gap_end - cursor >= duration:
            free.append(TimeRange(start_at=cursor, end_at=gap_end))
        cursor = max(cursor, busy_end)
    return free
