"""A scripted stand-in for the Claude Messages API, for repeatable evals without a key.

POST /script queues replies; each call to /v1/messages plays the next one. It also checks
what the real API would be strict about: every tool call is answered, and within a
conversation earlier messages, tools and the system prompt never change.

Reply fields, all optional:
  think, text    content to return
  tools          [[name, input], ...]; "$id" in input becomes the last appointment id seen
  stop           override stop_reason
  error          return this HTTP status instead
"""

import json
import re
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()
script: list[dict] = []
last_request: dict = {}


@app.post("/script")
async def set_script(replies: list[dict]):
    script[:] = replies
    return {"queued": len(script)}


@app.get("/script")
async def remaining():
    return {"remaining": len(script)}


def api_error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": "stub_error", "message": message}}, status)


def protocol_problem(body: dict) -> str | None:
    messages = body["messages"]
    for message, following in zip(messages, [*messages[1:], {"content": []}]):
        if message["role"] == "assistant":
            called = {b["id"] for b in message["content"] if b["type"] == "tool_use"}
            answered = {
                b["tool_use_id"]
                for b in following["content"]
                if isinstance(b, dict) and b["type"] == "tool_result"
            }
            if called != answered:
                return "tool_use without matching tool_result"
    previous = list(last_request.get("messages", []))
    while previous and previous[-1]["role"] != "assistant":
        previous.pop()  # an unanswered message may be dropped: no reply was based on it
    if previous and previous[:2] == messages[:2]:  # same conversation
        if previous != messages[: len(previous)]:
            return "conversation history was edited"
        if (body["system"], body["tools"]) != (last_request["system"], last_request["tools"]):
            return "system prompt or tools changed mid-conversation"
    return None


@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    if problem := protocol_problem(body):
        return api_error(400, problem)
    last_request.clear()
    last_request.update(body)
    if not script:
        return api_error(400, "script exhausted")
    reply = script.pop(0)
    if "error" in reply:
        return api_error(reply["error"], "scripted error")

    results = [
        b["content"]
        for m in body["messages"] if m["role"] == "user" and isinstance(m["content"], list)
        for b in m["content"] if b["type"] == "tool_result"
    ]  # fmt: skip
    ids = re.findall(r'"id":\s*"([0-9a-f-]{36})"', "\n".join(results))

    content = []
    if "think" in reply:
        content.append({"type": "thinking", "thinking": reply["think"], "signature": "stub"})
    if "text" in reply:
        content.append({"type": "text", "text": reply["text"]})
    for name, tool_input in reply.get("tools", []):
        raw = json.dumps(tool_input).replace("$id", ids[-1] if ids else "no-id-seen")
        content.append({"type": "tool_use", "id": f"toolu_{uuid4().hex}", "name": name, "input": json.loads(raw)})
    return {
        "id": f"msg_{uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": body["model"],
        "content": content,
        "stop_reason": reply.get("stop", "tool_use" if "tools" in reply else "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
