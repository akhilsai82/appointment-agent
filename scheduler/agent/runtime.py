"""The agent loop: ask Claude, run the MCP tools it picks, feed results back, repeat."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import anthropic
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel

from ..config import Settings
from ..domain import DomainError
from .prompt import SYSTEM, turn_context
from .store import AgentStore

log = logging.getLogger(__name__)

BETAS = ["server-side-fallback-2026-07-01", "thinking-binding-controls-2026-08-01"]


class AgentUnavailable(DomainError):
    code, http_status = "agent_unavailable", 503


class Step(BaseModel):
    turn_id: UUID
    step: int
    kind: str
    payload: dict[str, Any]
    at: datetime


class TurnResult(BaseModel):
    turn_id: UUID
    status: Literal["completed", "refused", "truncated", "step_limit"]
    reply: str
    steps: list[Step]


class AgentRuntime:
    def __init__(self, settings: Settings, store: AgentStore):
        self.s = settings
        self.store = store
        key = settings.anthropic_api_key.get_secret_value()
        self.llm = anthropic.AsyncAnthropic(api_key=key, timeout=90.0) if key else None

    async def run_turn(self, session_id: UUID, text: str) -> TurnResult:
        if self.llm is None:
            raise AgentUnavailable("The agent is not configured: ANTHROPIC_API_KEY is not set")
        session = await self.store.get_session(session_id)
        turn_id = uuid4()
        # The lease outlives the turn timeout, so two turns can never overlap.
        async with self.store.turn_lock(session_id, self.s.agent_turn_timeout_s + 30):
            try:
                async with asyncio.timeout(self.s.agent_turn_timeout_s):
                    status, reply = await self._loop(session, turn_id, text)
            except Exception as e:
                error = _root_cause(e)
                log.error("turn %s failed", turn_id, exc_info=e)
                await self.store.log_step(session_id, turn_id, 0, "error", {"type": type(error).__name__})
                raise AgentUnavailable(_public_message(error), turn_id=str(turn_id)) from e
        steps = [Step(**row) for row in await self.store.steps(session_id, turn_id)]
        return TurnResult(turn_id=turn_id, status=status, reply=reply, steps=steps)

    async def _loop(self, session: dict, turn_id: UUID, text: str) -> tuple[str, str]:
        sid = session["id"]

        async def record(step: int, kind: str, payload: dict) -> None:
            await self.store.log_step(sid, turn_id, step, kind, payload)

        await record(0, "user_message", {"text": text})
        history = await self.store.messages(sid)
        # `pending` is saved only together with a usable model response, so a failed call
        # never leaves half a turn behind and the client can simply send the message again.
        pending = [
            {"role": "user", "content": text},
            {
                "role": "system",
                "content": turn_context(
                    session["user_email"], session["timezone"], session["read_only"], datetime.now(UTC)
                ),
            },
        ]

        headers = {
            "Authorization": f"Bearer {self.s.mcp_api_key.get_secret_value()}",
            "X-Session-Id": str(sid),
            "X-Actor": session["user_email"],
            "X-Read-Only": str(session["read_only"]).lower(),
        }
        async with (
            httpx2.AsyncClient(headers=headers, timeout=30) as http,
            Client(streamable_http_client(self.s.mcp_url, http_client=http)) as mcp,
        ):
            mcp_tools = {t.name: t for t in (await mcp.list_tools()).tools}
            tools = [
                {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
                for _, t in sorted(mcp_tools.items())
            ]

            for step in range(1, self.s.agent_max_steps + 1):
                response = await self._ask(tools, [*history, *pending])
                content = _replayable([b.to_dict(mode="json") for b in response.content])
                for block in content:
                    if block["type"] == "thinking" and block.get("thinking"):
                        await record(step, "reasoning", {"summary": block["thinking"]})
                await record(step, "model_response", _usage(response))
                reply = "\n".join(b["text"] for b in content if b["type"] == "text").strip()

                # Check these before running tools: the content may be incomplete.
                if response.stop_reason == "refusal":
                    await record(step, "refused", {})
                    return "refused", "Sorry, I can't help with that request."
                if response.stop_reason == "max_tokens":
                    await record(step, "truncated", {})
                    return "truncated", "That needed a longer answer than I can give. Please try a smaller request."

                calls = [b for b in content if b["type"] == "tool_use"]
                pending.append({"role": "assistant", "content": content})
                if calls:
                    results = []
                    for call in calls:  # in order, because later calls may depend on earlier writes
                        await record(step, "tool_call", {"tool": call["name"], "input": call["input"]})
                        started = time.monotonic()
                        output, is_error = await self._call_tool(mcp, mcp_tools, session["read_only"], call)
                        elapsed = round((time.monotonic() - started) * 1000)
                        await record(
                            step, "tool_result",
                            {"tool": call["name"], "is_error": is_error, "ms": elapsed, "output": output},
                        )  # fmt: skip
                        results.append(
                            {"type": "tool_result", "tool_use_id": call["id"], "content": output, "is_error": is_error}
                        )
                    pending.append({"role": "user", "content": results})

                await self.store.append_messages(sid, pending)
                history, pending = [*history, *pending], []
                if not calls:
                    await record(step, "reply", {"text": reply})
                    return "completed", reply

        await record(self.s.agent_max_steps, "step_limit", {})
        return "step_limit", "I stopped before finishing because this took too many steps. Any changes made are kept."

    async def _ask(self, tools: list[dict], messages: list[dict]):
        return await self.llm.beta.messages.create(
            model=self.s.agent_model,
            max_tokens=16000,
            system=SYSTEM,
            tools=tools,
            messages=messages,
            # If a deploy changes the prompt or tools, old reasoning is dropped instead of failing the session.
            thinking={
                "type": "adaptive",
                "display": "summarized",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            },
            output_config={"effort": self.s.agent_effort},
            cache_control={"type": "ephemeral"},
            fallbacks="default",
            betas=BETAS,
        )

    @staticmethod
    async def _call_tool(mcp: Client, known: dict, read_only: bool, call: dict) -> tuple[str, bool]:
        tool = known.get(call["name"])
        if tool is None:
            return f"Unknown tool: {call['name']}", True
        # The MCP server enforces this too. Unannotated tools count as writes.
        if read_only and not (tool.annotations and tool.annotations.read_only_hint):
            return "Refused: this session is read-only, so nothing was changed.", True
        result = await mcp.call_tool(call["name"], call["input"])
        text = "\n".join(c.text for c in result.content if c.type == "text")
        return text or "(no output)", bool(result.is_error)


def _replayable(content: list[dict]) -> list[dict]:
    """After a mid-response model fallback, drop the first model's unfinished tool calls and thinking."""
    last = max((i for i, b in enumerate(content) if b["type"] == "fallback"), default=-1)
    return [b for i, b in enumerate(content) if i >= last or b["type"] in ("text", "fallback")]


def _usage(response) -> dict:
    u = response.usage
    return {
        "model": response.model,
        "stop_reason": response.stop_reason,
        "input_tokens": u.input_tokens,
        "cache_read_input_tokens": u.cache_read_input_tokens or 0,
        "output_tokens": u.output_tokens,
    }


def _root_cause(e: BaseException) -> BaseException:
    """The MCP client runs in a task group, which wraps errors in ExceptionGroup."""
    while isinstance(e, BaseExceptionGroup):
        e = e.exceptions[0]
    return e


def _public_message(e: BaseException) -> str:
    match e:
        case TimeoutError():
            return "The agent took too long. Changes it already made are kept; check before retrying"
        case anthropic.RateLimitError():
            return "The language model is rate limited. Try again shortly"
        case anthropic.AuthenticationError() | anthropic.PermissionDeniedError():
            return "The language model rejected the server's credentials"
        case anthropic.APIConnectionError():
            return "Could not reach the language model"
        case anthropic.APIStatusError():
            return f"The language model returned an error (HTTP {e.status_code})"
        case _:
            return "The agent failed unexpectedly. Changes it already made are kept; check before retrying"
