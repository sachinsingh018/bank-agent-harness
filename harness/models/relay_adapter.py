"""Relay adapter: a human-driven Claude session answers model calls through files.

Each call writes req_<n>.json into <HARNESS_RELAY_DIR>/<alert_id>/ and waits for
resp_<n>.json. The harness loop, tools, verifiers and limits are unchanged. Token usage is an
estimate (characters / 4 of the request and response JSON) and cost is not measured.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from harness.models.config import ModelProfile
from harness.models.types import (
    Message,
    ModelRequest,
    ModelResponse,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    Usage,
)

RELAY_DIR_ENV = "HARNESS_RELAY_DIR"
RELAY_TIMEOUT_ENV = "HARNESS_RELAY_TIMEOUT_SECONDS"
DEFAULT_RELAY_DIR = "evals/relay"
DEFAULT_TIMEOUT_SECONDS = 900.0
POLL_SECONDS = 0.5
RELAY_RUN_ENV = "HARNESS_RELAY_RUN"
ALERT_ID_PATTERN = re.compile(r"AL-[0-9a-f]{12}")
RUN_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
ROLES = ("maker", "checker")


def validate_run(run: str | None) -> str:
    if not run:
        raise ValueError(f"relay: the run id is not set (set {RELAY_RUN_ENV})")
    if RUN_PATTERN.match(run) is None:
        raise ValueError("relay: the run id must match [A-Za-z0-9_-]{1,64}")
    return run


def channel_path(run: str, role: str, alert_id: str) -> Path:
    """<relay dir>/<run>/<role>/<alert_id>, so each run and role has its own files."""
    base = Path(os.environ.get(RELAY_DIR_ENV, DEFAULT_RELAY_DIR))
    return base / validate_run(run) / role / alert_id


def write_json_atomic(path: Path, data: object) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _estimate_tokens(text: str) -> int:
    return len(text) // 4


class RelayAdapter:
    def __init__(self, profile: ModelProfile) -> None:
        self.profile: ModelProfile = profile
        self._turn = 0
        self._seen_messages = 0
        self._channel: Path | None = None

    def _channel_dir(self, req: ModelRequest) -> Path:
        if self._channel is None:
            text = req.messages[0].text() if req.messages else ""
            match = ALERT_ID_PATTERN.search(text)
            if match is None:
                raise ValueError("relay: no alert id (AL-<12 hex>) in the first user message")
            role = "checker" if any(t.name == "submit_review" for t in req.tools) else "maker"
            channel = channel_path(os.environ.get(RELAY_RUN_ENV, ""), role, match.group(0))
            channel.mkdir(parents=True, exist_ok=True)
            if any(channel.glob("req_*")) or any(channel.glob("resp_*")):
                raise ValueError("relay: the channel already has request or response files")
            self._channel = channel
        return self._channel

    def _new_results(self, req: ModelRequest) -> list[dict[str, Any]]:
        names: dict[str, str] = {}
        for message in req.messages:
            for call in message.tool_calls():
                names[call.id] = call.name
        out: list[dict[str, Any]] = []
        for message in req.messages[self._seen_messages :]:
            if message.role != "user":
                continue
            for block in message.blocks:
                if isinstance(block, ToolResultBlock):
                    item: dict[str, Any] = {"tool_call_id": block.tool_call_id}
                    if block.tool_call_id in names:
                        item["name"] = names[block.tool_call_id]
                    item["content"] = block.content
                    item["is_error"] = block.is_error
                    out.append(item)
                elif isinstance(block, TextBlock):
                    out.append({"text": block.text})
        return out

    async def complete(self, req: ModelRequest) -> ModelResponse:
        channel = self._channel_dir(req)
        self._turn += 1
        n = self._turn
        payload: dict[str, Any] = {"turn": n}
        if n == 1:
            payload["system"] = req.system
            payload["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in req.tools
            ]
            payload["new_results"] = req.messages[0].text()
        else:
            payload["new_results"] = self._new_results(req)
        self._seen_messages = len(req.messages)
        started = time.monotonic()
        write_json_atomic(channel / f"req_{n}.json", payload)
        raw = await self._wait_for_response(channel / f"resp_{n}.json")
        text, calls = self._parse(raw)
        if not text and not calls:
            raise ValueError("relay: empty response (no text and no tool calls)")
        blocks: list[TextBlock | ToolCallBlock] = []
        if text:
            blocks.append(TextBlock(text=text))
        for i, (name, arguments) in enumerate(calls, start=1):
            blocks.append(ToolCallBlock(id=f"relay-{n}-{i}", name=name, arguments=arguments))
        request_json = json.dumps(
            {"system": req.system, "messages": [m.model_dump() for m in req.messages]}
        )
        return ModelResponse(
            message=Message(role="assistant", blocks=list(blocks)),
            stop_reason="tool_use" if calls else "end_turn",
            usage=Usage(
                input_tokens=_estimate_tokens(request_json),
                output_tokens=_estimate_tokens(raw),
            ),
            latency_ms=int((time.monotonic() - started) * 1000),
            model=self.profile.model,
            provider="relay",
        )

    async def _wait_for_response(self, path: Path) -> str:
        timeout = float(os.environ.get(RELAY_TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS))
        deadline = time.monotonic() + timeout
        while True:
            if path.exists():
                return path.read_text(encoding="utf-8")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"relay: no response within {timeout:g} seconds")
            await asyncio.sleep(POLL_SECONDS)

    @staticmethod
    def _parse(raw: str) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
        generic = ValueError("relay: malformed response file")
        try:
            data = json.loads(raw)
        except ValueError:
            raise generic from None
        if not isinstance(data, dict):
            raise generic
        text = data.get("text", "")
        calls = data.get("tool_calls", [])
        if not isinstance(text, str) or not isinstance(calls, list):
            raise generic
        parsed: list[tuple[str, dict[str, Any]]] = []
        for call in calls:
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("name"), str)
                or not isinstance(call.get("arguments"), dict)
            ):
                raise generic
            parsed.append((call["name"], call["arguments"]))
        return text, parsed
