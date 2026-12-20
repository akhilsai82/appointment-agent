# Appointment agent

An appointment scheduling service with two interfaces over one core: a REST API and an MCP server. An agent runtime turns natural-language requests into MCP tool calls using Claude.

It can book, cancel and reschedule appointments, add and remove members, find free time, and answer questions about the calendar with guarded read-only SQL.

```
 REST client ──► agent service (:8000) ──────────────┐
                  ├─ REST API ─► scheduling service ─┤
                  └─ agent loop ─► Claude            ├─► PostgreSQL
                       │ MCP over HTTP               │    ├ scheduler_rw  (pool)
 MCP client ───► MCP server (:8001) ─► scheduling ───┘    └ scheduler_ro  (pool)
                                       service
```

Both interfaces call the same `Scheduler` class, so the rules are identical. The agent has no database shortcut for scheduling: it can act only through MCP tools.

## Run it

You need Docker. Python is used only to generate the secrets.

```
python scripts/init_env.py        # writes .env with random keys and passwords
                                  # then set ANTHROPIC_API_KEY in .env
docker compose up -d --build --wait
```

| | |
|---|---|
| REST API and docs | http://localhost:8000/docs (click Authorize, paste `API_KEY` from `.env`) |
| MCP endpoint | http://localhost:8001/mcp, with header `Authorization: Bearer <MCP_API_KEY>` |

Without `ANTHROPIC_API_KEY`, everything works except the chat endpoint, which returns 503.

### Talk to the agent

```bash
API=http://localhost:8000/api/v1
AUTH="Authorization: Bearer $API_KEY"

curl -s $API/agent/sessions -H "$AUTH" -H 'content-type: application/json' \
  -d '{"user_email": "alice@example.com", "timezone": "Asia/Kolkata"}'

curl -s $API/agent/sessions/<session id>/messages -H "$AUTH" -H 'content-type: application/json' \
  -d '{"message": "Book 30 minutes with bob@example.com next Tuesday at 3pm"}'
```

Send more messages to the same session to continue the conversation ("move it to 5pm"). Each response includes the steps taken in that turn.

### Connect an MCP client

```
claude mcp add --transport http scheduler http://localhost:8001/mcp --header "Authorization: Bearer <MCP_API_KEY>"
```

## Interfaces

| Capability | REST (`/api/v1`) | MCP tool |
|---|---|---|
| Book | `POST /appointments` | `book_appointment` |
| Cancel | `POST /appointments/{id}/cancel` | `cancel_appointment` |
| Reschedule | `POST /appointments/{id}/reschedule` | `reschedule_appointment` |
| Add members | `POST /appointments/{id}/members` | `add_members` |
| Remove members | `DELETE /appointments/{id}/members/{email}` | `remove_members` |
| Look up | `GET /appointments`, `GET /appointments/{id}` | `list_appointments`, `get_appointment` |
| Find free time | `GET /availability` | `check_availability` |
| Ad-hoc read-only SQL | `POST /query` | `run_readonly_query` |
| Agent chat | `POST /agent/sessions`, `POST /agent/sessions/{id}/messages` | |
| Logs | `GET /agent/sessions/{id}/steps`, `GET /audit` | |

## Database guardrails

**Values never become SQL.** Every built-in query uses bound parameters.

**Ad-hoc SQL passes three independent layers**, so a gap in one does not expose the data:

1. [`sql_guard.py`](scheduler/sql_guard.py) parses the query and allows only listed syntax, functions, types and two tables. Anything unknown is refused. Text values must be passed as `$1, $2, ...` parameters. The SQL that runs is regenerated from the parsed tree, with a row limit.
2. It runs in a `READ ONLY` transaction with a 5 second timeout.
3. It connects as `scheduler_ro`, a role that can only `SELECT` from those two tables.

**Least privilege.** The application role `scheduler_rw` cannot run DDL, delete appointments, or change logs. Only the one-shot `migrate` container has the owner password.

**No double booking.** A PostgreSQL exclusion constraint makes it impossible for a required member to be in two booked appointments at once, even with simultaneous requests. Optional members do not block a slot.

**Read-only mode.** A session created with `"read_only": true` refuses every tool that changes data. Both the agent runtime and the MCP server enforce this. `READ_ONLY_MODE=true` applies it to the whole service.

**Bounded connections.** There is one pool per role, with size limits and timeouts for statements, locks and idle transactions.

## Agent loop, memory and logs

[`runtime.py`](scheduler/agent/runtime.py) sends the conversation and the MCP tool list to Claude, runs the tools it picks, returns the results, and repeats until there is a final answer. A turn is limited to 12 steps and 180 seconds. Tool errors go back to the model so it can correct itself.

- **Conversation state** is stored in PostgreSQL after every step and survives restarts. History is append-only. If a model call fails, the unanswered message is not saved, so it can be sent again.
- **Step log** (`agent_steps`): the user message, reasoning summaries, each tool call with its input, result and duration, token usage, and errors. Reasoning entries are the summaries Claude provides, not its raw reasoning.
- **Audit log** (`audit_log`): every attempted change and ad-hoc query through either interface, including refused ones. It records the caller label, and the session id when an agent made the call.
- **Prompt injection:** titles and descriptions come from other people, so the system prompt treats tool results as data. The database rules above apply whatever the model decides.
- **Refusals:** server-side model fallback is on, so a request declined by the main model's safety filter is retried on the fallback Anthropic recommends.

## Tests and evals

Unit tests, with no services needed:

```
pip install -r requirements-dev.txt
python -m pytest
```

End-to-end evals, in a separate throwaway stack with its own database:

```
docker compose -f docker-compose.yml -f docker-compose.eval.yml run --build --rm evals
docker compose -f docker-compose.yml -f docker-compose.eval.yml down -v
```

These use a [scripted model](evals/llm_stub.py) behind the real HTTP protocol, so they are free and repeatable. They show that the runtime, tools, database and error handling work. They do not measure how well the model understands requests.

For that, run the same agent conversations with the real model. This costs tokens:

```
docker compose -f docker-compose.yml -f docker-compose.eval.yml -f docker-compose.eval-live.yml run --build --rm evals
```

[`run_evals.py`](evals/run_evals.py) judges results mainly by what is in the database and audit trail. It covers:

- **Tool use:** a multi-turn conversation that books, moves, edits and cancels; conflicts; ambiguous requests; statistics
- **Database:** parameterized queries, 18 hostile queries through both interfaces, role permissions, 12 simultaneous bookings for one slot
- **Errors:** invalid input, unknown tools, model errors, overloads, refusals, cut-off replies, endless loops, read-only sessions, instructions planted in calendar data

To run them against a deployed service, set `API_URL`, `API_KEY`, `MCP_URL` and `MCP_API_KEY`, then run `python -m evals.run_evals --mode live`. This leaves test appointments in that database.

## Deploy

On a server with Docker, ports 80 and 443 open, and a hostname pointing to it:

```
python3 scripts/init_env.py       # then set ANTHROPIC_API_KEY and SITE_HOST in .env
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --wait
```

Caddy gets the TLS certificate. The API is then at `https://SITE_HOST/docs` and MCP at `https://SITE_HOST/mcp`. If you have no domain, `SITE_HOST=<ip-with-dashes>.sslip.io` works.

## Limits

- Each interface has one shared key. `user_email` and `X-Actor` label the audit trail but are not verified, so anyone with a key can act for any user. Per-user sign-in is the first thing to add for real use.
- There is no rate limiting. Set a spend limit on the Anthropic key used for a public deployment.
- There are no recurring appointments, invitations or calendar sync.
