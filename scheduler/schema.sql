-- Idempotent schema. Applied by scheduler.migrate as the database owner.
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS appointments (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    title          text        NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description    text        NOT NULL DEFAULT '' CHECK (length(description) <= 2000),
    location       text        NOT NULL DEFAULT '' CHECK (length(location) <= 300),
    start_at       timestamptz NOT NULL,
    end_at         timestamptz NOT NULL,
    status         text        NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled')),
    cancel_reason  text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (end_at > start_at),
    UNIQUE (id, start_at, end_at, status)
);
CREATE INDEX IF NOT EXISTS appointments_start_idx ON appointments (start_at);

-- start_at, end_at and status are copies of the parent row. The composite foreign key
-- keeps them in step (ON UPDATE CASCADE), which lets the exclusion constraint below
-- make double-booking a person impossible, even under concurrent requests.
CREATE TABLE IF NOT EXISTS appointment_members (
    appointment_id uuid        NOT NULL,
    email          text        NOT NULL CHECK (email = lower(email)),
    name           text        NOT NULL DEFAULT '' CHECK (length(name) <= 200),
    attendance     text        NOT NULL DEFAULT 'required' CHECK (attendance IN ('required', 'optional')),
    is_organizer   boolean     NOT NULL DEFAULT false,
    start_at       timestamptz NOT NULL,
    end_at         timestamptz NOT NULL,
    status         text        NOT NULL,
    added_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (appointment_id, email),
    FOREIGN KEY (appointment_id, start_at, end_at, status)
        REFERENCES appointments (id, start_at, end_at, status) ON UPDATE CASCADE,
    CONSTRAINT member_not_double_booked EXCLUDE USING gist (
        email WITH =, tstzrange(start_at, end_at) WITH &&
    ) WHERE (status = 'booked' AND attendance = 'required')
);
CREATE UNIQUE INDEX IF NOT EXISTS one_organizer_idx ON appointment_members (appointment_id) WHERE is_organizer;

-- Who tried to change what, through which interface, and what happened.
CREATE TABLE IF NOT EXISTS audit_log (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    source         text        NOT NULL CHECK (source IN ('api', 'mcp')),
    actor          text        NOT NULL,
    session_id     uuid,
    action         text        NOT NULL,
    outcome        text        NOT NULL,
    appointment_id uuid,
    details        jsonb       NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_appointment_idx ON audit_log (appointment_id);
CREATE INDEX IF NOT EXISTS audit_session_idx ON audit_log (session_id);

CREATE TABLE IF NOT EXISTS agent_sessions (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_email   text        NOT NULL,
    timezone     text        NOT NULL,
    read_only    boolean     NOT NULL DEFAULT false,
    locked_until timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- The exact model conversation. Append-only: replayed thinking blocks are only valid
-- while everything before them is unchanged.
CREATE TABLE IF NOT EXISTS agent_messages (
    seq        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id uuid  NOT NULL REFERENCES agent_sessions (id),
    role       text  NOT NULL,
    content    json  NOT NULL -- json, not jsonb: jsonb would reorder keys
);
CREATE INDEX IF NOT EXISTS agent_messages_session_idx ON agent_messages (session_id, seq);

-- Human-readable trace: reasoning summaries, tool calls, results, errors.
CREATE TABLE IF NOT EXISTS agent_steps (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id uuid        NOT NULL REFERENCES agent_sessions (id),
    turn_id    uuid        NOT NULL,
    step       int         NOT NULL,
    kind       text        NOT NULL,
    payload    jsonb       NOT NULL,
    at         timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS agent_steps_session_idx ON agent_steps (session_id, id);

-- Least privilege. Neither role can run DDL, delete appointments, or alter logs.
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO scheduler_rw, scheduler_ro;

GRANT SELECT, INSERT, UPDATE ON appointments TO scheduler_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON appointment_members TO scheduler_rw;
GRANT SELECT, INSERT ON audit_log, agent_messages, agent_steps TO scheduler_rw;
GRANT SELECT, INSERT, UPDATE ON agent_sessions TO scheduler_rw;

GRANT SELECT ON appointments, appointment_members TO scheduler_ro;
ALTER ROLE scheduler_ro SET default_transaction_read_only = on;
