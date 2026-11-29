"""run_case setup failures and opt-in hooks, without a database."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal

from mcp import StdioServerParameters
from pydantic import BaseModel, ConfigDict

from harness.mcp_client import ToolOutcome
from harness.models.scripted_adapter import ScriptedAdapter, text_response, tool_call_response
from harness.models.types import ModelRequest, ModelResponse, ToolSpec
from harness.module_spec import ModuleSpec, ReviewerSpec
from harness.prompts import PromptRef
from harness.runner import run_case
from harness.verifiers.base import VerifierResult, VerifyContext


def _missing_server(url: str) -> StdioServerParameters:
    return StdioServerParameters(command="/nonexistent/tools-server", args=[])


class _Findings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recommendation: Literal["escalate", "close"]
    txn_ids: list[int]


class _Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["approve", "reject"]
    reasons: list[str]


class _SeenVerifier:
    name = "seen"

    def check(self, output: BaseModel, ctx: VerifyContext) -> VerifierResult:
        assert isinstance(output, _Findings)
        missing = [i for i in output.txn_ids if i not in ctx.seen_txn_ids]
        return VerifierResult(
            name=self.name, passed=not missing, errors=[f"missing {i}" for i in missing]
        )


class _AlwaysPass:
    name = "always"

    def check(self, output: BaseModel, ctx: VerifyContext) -> VerifierResult:
        return VerifierResult(name=self.name, passed=True, errors=[])


class _StubTools:
    def __init__(self) -> None:
        self.tools = [ToolSpec(name="ping", description="d", input_schema={"type": "object"})]
        self.closed = False

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        content = json.dumps({"txn_id": 7})
        return ToolOutcome(
            ok=True,
            content=content,
            error_code=None,
            duration_ms=1,
            size=len(content),
            truncated=False,
        )


def _spec_with_reviewer(tmp_path: Path) -> ModuleSpec:
    prompt = tmp_path / "system_v1.md"
    prompt.write_text("system", encoding="utf-8")
    rprompt = tmp_path / "review_v1.md"
    rprompt.write_text("review", encoding="utf-8")
    reviewer = ReviewerSpec(
        prompt=PromptRef(rprompt, "v1"),
        output_model=_Review,
        submit_tool=ToolSpec(name="submit_review", description="d", input_schema={}),
        build_review_message=lambda case_id, findings: f"{case_id}: {findings}",
        make_verifiers=lambda findings: [_AlwaysPass()],
    )
    return ModuleSpec(
        name="test",
        server_params=_missing_server,
        tool_timeout_seconds=1.0,
        prompt=PromptRef(prompt, "v1"),
        output_model=_Findings,
        submit_tool=ToolSpec(name="submit", description="d", input_schema={}),
        verifiers=(_SeenVerifier(),),
        eval_dataset=Path("unused.json"),
        build_case_message=lambda case_id: case_id,
        make_lookup_factory=lambda url: lambda: None,
        reviewer=reviewer,
    )


def test_server_start_failure_is_tool_failure(tmp_path: Path) -> None:
    prompt = tmp_path / "system_v1.md"
    prompt.write_text("system", encoding="utf-8")
    spec = ModuleSpec(
        name="test",
        server_params=_missing_server,
        tool_timeout_seconds=1.0,
        prompt=PromptRef(prompt, "v1"),
        output_model=ToolSpec,
        submit_tool=ToolSpec(name="submit", description="d", input_schema={}),
        verifiers=(),
        eval_dataset=Path("unused.json"),
        build_case_message=lambda case_id: case_id,
        make_lookup_factory=lambda url: lambda: None,
    )
    adapter = ScriptedAdapter([])
    result = asyncio.run(run_case("C-1", spec, "scripted", database_url="unused", adapter=adapter))
    assert result.status == "human_review" and result.reason == "tool_failure"
    assert result.trace.model_calls == [] and result.tool_steps == 0
    assert result.trace.error_class is not None
    assert len(adapter.requests) == 0


def test_reusable_tool_session_and_initial_seen_txn_ids(tmp_path: Path) -> None:
    spec = _spec_with_reviewer(tmp_path)
    tools = _StubTools()
    adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            tool_call_response([("submit_review", {"verdict": "approve", "reasons": ["ok"]})]),
        ]
    )
    result = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
        )
    )
    assert result.status == "proposed"
    assert result.review is not None and result.review.verdict == "approve"
    assert result.trace.seen_txn_ids == [7]


def test_review_recommendations_gates_checker(tmp_path: Path) -> None:
    spec = _spec_with_reviewer(tmp_path)
    tools = _StubTools()
    escalate_adapter = ScriptedAdapter(
        [tool_call_response([("submit", {"recommendation": "escalate", "txn_ids": [7]})])]
    )
    escalated = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=escalate_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
            review_recommendations=frozenset({"close"}),
        )
    )
    assert escalated.status == "proposed"
    assert escalated.review is None and escalated.review_required is False

    close_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            tool_call_response([("submit_review", {"verdict": "approve", "reasons": ["ok"]})]),
        ]
    )
    closed = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=close_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
            review_recommendations=frozenset({"close"}),
        )
    )
    assert closed.status == "proposed"
    assert closed.review is not None and closed.review.verdict == "approve"
    assert closed.review_required is True


def test_reviewer_fallback_on_error_behavior(tmp_path: Path) -> None:
    spec = _spec_with_reviewer(tmp_path)
    tools = _StubTools()

    def rate_limited(req: ModelRequest) -> ModelResponse:
        raise RuntimeError("429 upstream")

    # Default (False) stays fail-closed.
    strict_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            rate_limited,
        ]
    )
    strict = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=strict_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
        )
    )
    assert strict.status == "human_review" and strict.reason == "reviewer_failed"
    assert strict.review is not None and strict.review.failure_reason == "model_error"

    # Opt-in fallback keeps proposed status with attached failed ReviewOutcome.
    fallback_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            rate_limited,
        ]
    )
    degraded = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=fallback_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
            reviewer_fallback_on_error=True,
        )
    )
    assert degraded.status == "proposed" and degraded.reason is None
    assert degraded.review_required is False
    assert degraded.review is not None and degraded.review.failure_reason == "model_error"

    # Explicit rejection still routes to human_review even with fallback enabled.
    reject_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            tool_call_response([("submit_review", {"verdict": "reject", "reasons": ["bad"]})]),
        ]
    )
    rejected = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=reject_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
            reviewer_fallback_on_error=True,
        )
    )
    assert rejected.status == "human_review" and rejected.reason == "reviewer_rejected"

    # limit_output (reasoning model hitting max_tokens) also falls back when enabled.
    strict_output_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            text_response("thinking...", stop_reason="max_tokens"),
        ]
    )
    strict_output = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=strict_output_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
        )
    )
    assert strict_output.status == "human_review" and strict_output.reason == "reviewer_failed"
    assert (
        strict_output.review is not None and strict_output.review.failure_reason == "limit_output"
    )

    fallback_output_adapter = ScriptedAdapter(
        [
            tool_call_response([("submit", {"recommendation": "close", "txn_ids": [7]})]),
            text_response("thinking...", stop_reason="max_tokens"),
        ]
    )
    degraded_output = asyncio.run(
        run_case(
            "C-1",
            spec,
            "scripted",
            database_url="unused",
            adapter=fallback_output_adapter,
            tool_session=tools,
            initial_seen_txn_ids={7},
            reviewer_fallback_on_error=True,
        )
    )
    assert degraded_output.status == "proposed" and degraded_output.reason is None
    assert degraded_output.review_required is False
    assert (
        degraded_output.review is not None
        and degraded_output.review.failure_reason == "limit_output"
    )
