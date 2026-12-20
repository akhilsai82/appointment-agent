"""Fast tests for pure logic. No database, network or model needed."""

from datetime import UTC, datetime, timedelta

import pytest

from evals.run_evals import HOSTILE_SQL
from scheduler.agent.runtime import _replayable
from scheduler.domain import QueryRejected, free_ranges
from scheduler.sql_guard import validate


def t(hour: int, minute: int = 0) -> datetime:
    return datetime(2030, 1, 1, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize("sql", HOSTILE_SQL)
def test_hostile_sql_is_rejected(sql):
    with pytest.raises(QueryRejected):
        validate(sql, ["x"] if "$1" in sql else [], 10)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "not sql at all (",
        "SELECT E'x'",
        "SELECT U&'x'",
        "SELECT 'x'::regclass",
        "SELECT $1::regclass",
        "TABLE pg_authid",
        "VALUES (1)",
        "EXPLAIN ANALYZE SELECT 1",
        "SELECT (SELECT rolname FROM pg_roles LIMIT 1) FROM appointments",
        "WITH pg_roles AS (SELECT 1) SELECT * FROM pg_roles",
        "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r) SELECT * FROM r",
        "SELECT * FROM other_db.public.appointments",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM appointments UNION SELECT * FROM audit_log",
        "SELECT * FROM appointments WHERE id = $1 AND title = $3",
        "SELECT " + "(" * 2500 + "1" + ")" * 1400,
    ],
)
def test_other_unsafe_sql_is_rejected(sql):
    with pytest.raises(QueryRejected):
        validate(sql, ["x"] if "$1" in sql else [], 10)


@pytest.mark.parametrize(
    "sql, params",
    [
        ("SELECT * FROM appointments", []),
        ("SELECT count(*) FROM public.appointments WHERE status = $1;", ["booked"]),
        ("SELECT date_trunc('week', start_at) w, count(*) FROM appointments GROUP BY 1 ORDER BY 1", []),
        ("SELECT extract(dow FROM start_at), avg(extract(epoch FROM end_at - start_at)) FROM appointments GROUP BY 1", []),
        ("WITH b AS (SELECT * FROM appointments WHERE start_at > $1::timestamptz) SELECT count(*) FROM b", ["2030-01-01"]),
        ("SELECT email FROM appointment_members WHERE email ILIKE $1 OR name = $1 LIMIT 3", ["%a%"]),
        ("SELECT count(*) FILTER (WHERE status = $1) FROM appointments", ["cancelled"]),
    ],
)  # fmt: skip
def test_useful_sql_is_accepted_and_row_limited(sql, params):
    assert validate(sql, params, 10).endswith("LIMIT 11")


def test_comments_do_not_reach_the_database():
    assert "evil" not in validate("SELECT 1 /* evil */ -- evil", [], 10)


def test_free_ranges():
    hour = timedelta(hours=1)

    def free(busy):
        return [(r.start_at, r.end_at) for r in free_ranges(t(9), t(17), busy, hour)]

    assert free([]) == [(t(9), t(17))]
    assert free([(t(8), t(18))]) == []
    # unsorted, overlapping, nested, and a 30 minute gap that is too short
    busy = [(t(12), t(13)), (t(8), t(10)), (t(9, 30), t(11)), (t(9), t(9, 30)), (t(13, 30), t(15))]
    assert free(busy) == [(t(11), t(12)), (t(15), t(17))]


def test_fallback_drops_the_first_models_unfinished_work():
    before = [{"type": "thinking"}, {"type": "text", "text": "a"}, {"type": "tool_use"}]
    after = [{"type": "fallback"}, {"type": "thinking"}, {"type": "tool_use"}]
    assert _replayable(after[1:]) == after[1:]
    assert _replayable(before + after) == [before[1], *after]
