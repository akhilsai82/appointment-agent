"""One-shot: create the least-privilege roles and apply schema.sql, as the owner."""

import os
from pathlib import Path

import psycopg
from psycopg import sql

ROLES = {"scheduler_rw": "DB_RW_PASSWORD", "scheduler_ro": "DB_RO_PASSWORD"}


def main() -> None:
    with psycopg.connect(os.environ["DATABASE_URL_OWNER"]) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727001)")  # one migrator at a time
        for role, env in ROLES.items():
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            verb = "ALTER" if exists else "CREATE"
            conn.execute(
                sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(os.environ[env])
                )
            )
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
    print("migration complete")


if __name__ == "__main__":
    main()
