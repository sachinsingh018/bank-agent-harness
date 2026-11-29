"""In-process read-only AML tool session matching harness.loop.ToolSessionLike.

Reuses QUERY_REGISTRY, load_descriptions, open_readonly(engine), TOOL_TIMEOUT_SECONDS, and the
same JSON serialization, error payload, and truncation conventions as tools/aml/server.py and
harness/mcp_client.py, without spawning a stdio MCP subprocess per case.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import TracebackType
from typing import Any, Self

from pydantic import BaseModel, ValidationError

from harness.mcp_client import OutcomeCode, ToolErrorPayload, ToolOutcome
from harness.models.types import ToolSpec
from tools.aml.caps import TOOL_TIMEOUT_SECONDS
from tools.aml.db import build_tool_engine, open_readonly
from tools.aml.descriptions import load_descriptions
from tools.aml.paging import ToolFailure
from tools.aml.query_registry import QUERY_REGISTRY, QueryEntry

INTERNAL_MESSAGE = "internal error while running the tool (details hidden)"
NO_DATABASE_MESSAGE = "database is not configured (details hidden)"
CLOSED_MESSAGE = "the tool session is closed (details hidden)"
MAX_ERROR_MESSAGE_CHARS = 1000

log = logging.getLogger("aml_tools")

_ENTRIES_BY_NAME: dict[str, QueryEntry] = {entry.name: entry for entry in QUERY_REGISTRY}


def _dump(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _truncated(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if isinstance(data.get("truncated"), bool):
        return bool(data["truncated"])
    transfers = data.get("transfers")
    if isinstance(transfers, dict) and isinstance(transfers.get("truncated"), bool):
        return bool(transfers["truncated"])
    return False


def _failure_for(exc: Exception) -> ToolFailure:
    """Turn any exception into a typed failure safe to show the agent."""
    if isinstance(exc, ToolFailure):
        return exc
    if isinstance(exc, ValidationError):
        parts = [
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False, include_context=False)
        ]
        message = ("invalid arguments: " + "; ".join(parts))[:MAX_ERROR_MESSAGE_CHARS]
        return ToolFailure("invalid_argument", message)
    return ToolFailure("internal", INTERNAL_MESSAGE)


def _execute(entry: QueryEntry, engine: Any, arguments: dict[str, Any]) -> BaseModel:
    """Runs in a worker thread: validate, open a read-only transaction, run the query."""
    inp = entry.input_model.model_validate(arguments)
    if not entry.needs_connection:
        return entry.call(None, inp)
    if engine is None:
        raise ToolFailure("internal", NO_DATABASE_MESSAGE)
    with open_readonly(engine) as conn:
        return entry.call(conn, inp)


def _log_call(name: str, started: float, status: str, size: int, truncated: bool) -> None:
    millis = int((time.perf_counter() - started) * 1000)
    log.info("tool=%s ms=%d status=%s size=%d truncated=%s", name, millis, status, size, truncated)


def _validate_allowed_tools(allowed_tools: frozenset[str] | None) -> None:
    if allowed_tools is not None:
        unknown = sorted(allowed_tools - _ENTRIES_BY_NAME.keys())
        if unknown:
            raise ValueError(f"unknown allowed_tools: {unknown}")


def _build_all_tool_specs() -> dict[str, ToolSpec]:
    all_names = [entry.name for entry in QUERY_REGISTRY]
    descriptions = load_descriptions(all_names)
    return {
        entry.name: ToolSpec(
            name=entry.name,
            description=descriptions.tools[entry.name],
            input_schema=entry.input_model.model_json_schema(),
        )
        for entry in QUERY_REGISTRY
    }


def _filter_tool_specs(
    specs_by_name: dict[str, ToolSpec],
    allowed_tools: frozenset[str] | None,
) -> list[ToolSpec]:
    return [
        specs_by_name[entry.name]
        for entry in QUERY_REGISTRY
        if allowed_tools is None or entry.name in allowed_tools
    ]


class InProcessAmlTools:
    """Pooled, read-only in-process AML tool session implementing ToolSessionLike."""

    def __init__(
        self,
        engine: Any,
        *,
        read_timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
        allowed_tools: frozenset[str] | None = None,
        owns_engine: bool = False,
        _specs_by_name: dict[str, ToolSpec] | None = None,
        _parent: InProcessAmlTools | None = None,
    ) -> None:
        _validate_allowed_tools(allowed_tools)
        self._engine = engine
        self._timeout = float(read_timeout_seconds)
        self._allowed_tools = allowed_tools
        self._owns_engine = owns_engine
        self._parent = _parent
        self._closed = False
        self._specs_by_name: dict[str, ToolSpec] = (
            _specs_by_name if _specs_by_name is not None else _build_all_tool_specs()
        )
        self.tools: list[ToolSpec] = _filter_tool_specs(self._specs_by_name, allowed_tools)
        self._active: dict[str, QueryEntry] = {
            spec.name: _ENTRIES_BY_NAME[spec.name] for spec in self.tools
        }

    @classmethod
    def from_database_url(
        cls,
        database_url: str,
        *,
        read_timeout_seconds: float = TOOL_TIMEOUT_SECONDS,
        allowed_tools: frozenset[str] | None = None,
        pool_size: int = 6,
        max_overflow: int = 4,
    ) -> InProcessAmlTools:
        """Build a guarded read-only engine for database_url and wrap it in a session."""
        engine = build_tool_engine(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
        )
        return cls(
            engine,
            read_timeout_seconds=read_timeout_seconds,
            allowed_tools=allowed_tools,
            owns_engine=True,
        )

    @property
    def engine(self) -> Any:
        return self._engine

    @property
    def allowed_tools(self) -> frozenset[str] | None:
        return self._allowed_tools

    @property
    def closed(self) -> bool:
        """True once this session or any ancestor session has been closed."""
        return self._closed or (self._parent is not None and self._parent.closed)

    def scoped(self, allowed_tools: frozenset[str] | None) -> InProcessAmlTools:
        """Return a view over the same engine with a different allowed_tools filter."""
        return InProcessAmlTools(
            self._engine,
            read_timeout_seconds=self._timeout,
            allowed_tools=allowed_tools,
            owns_engine=False,
            _specs_by_name=self._specs_by_name,
            _parent=self,
        )

    def close(self) -> None:
        self._closed = True
        if self._owns_engine and self._engine is not None:
            self._engine.dispose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _failure(
        self,
        name: str,
        code: OutcomeCode,
        message: str,
        started: float,
        *,
        session_dead: bool = False,
    ) -> ToolOutcome:
        trimmed = message[:MAX_ERROR_MESSAGE_CHARS]
        content = ToolErrorPayload(code=code, message=trimmed).model_dump_json()
        _log_call(name, started, code, 0, False)
        return ToolOutcome(
            ok=False,
            content=content,
            error_code=code,
            duration_ms=int((time.perf_counter() - started) * 1000),
            size=len(content),
            truncated=False,
            session_dead=session_dead,
        )

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        started = time.perf_counter()
        if self.closed:
            return self._failure(name, "internal", CLOSED_MESSAGE, started, session_dead=True)
        entry = self._active.get(name)
        if entry is None:
            return self._failure(name, "invalid_argument", "unknown tool", started)
        if not isinstance(arguments, dict):
            return self._failure(name, "invalid_argument", "arguments must be an object", started)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(_execute, entry, self._engine, arguments),
                timeout=self._timeout,
            )
        except TimeoutError:
            message = f"the tool did not answer within {self._timeout:g} seconds"
            return self._failure(name, "timeout", message, started)
        except Exception as exc:
            failure = _failure_for(exc)
            return self._failure(name, failure.code, failure.message, started)
        data = result.model_dump(mode="json")
        content = _dump(data)
        truncated = _truncated(data)
        _log_call(name, started, "ok", len(content), truncated)
        return ToolOutcome(
            ok=True,
            content=content,
            error_code=None,
            duration_ms=int((time.perf_counter() - started) * 1000),
            size=len(content),
            truncated=truncated,
        )
