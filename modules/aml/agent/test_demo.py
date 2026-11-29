"""Pure unit tests for AML dossier prefetch, demo spec, demo profiles, and run_aml_demo_case."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from harness.mcp_client import ToolOutcome
from harness.models.config import get_profile
from harness.models.scripted_adapter import ScriptedAdapter, text_response, tool_call_response
from harness.models.types import ModelRequest, ModelResponse, ToolSpec
from harness.prompts import load_prompt
from harness.test_tracing import RecordingTracer
from harness.trace import CaseResult
from modules.aml.agent.demo import (
    DEFAULT_DEMO_MAKER_PROFILE,
    DEFAULT_DEMO_REVIEWER_PROFILE,
    run_aml_demo_case,
)
from modules.aml.agent.dossier import (
    prefetch_aml_dossier,
    render_case_dossier,
    render_review_dossier,
)
from modules.aml.agent.lookup import TransferView
from modules.aml.agent.models import REVIEW_TOOL_NAME, SUBMIT_TOOL_NAME
from modules.aml.agent.spec import DEMO_TOOLS, build_aml_demo_spec

ALERT_ID = "AL-0123456789ab"


def _ok(data: dict[str, Any]) -> ToolOutcome:
    content = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return ToolOutcome(
        ok=True,
        content=content,
        error_code=None,
        duration_ms=1,
        size=len(content),
        truncated=False,
    )


class _FakeAmlTools:
    def __init__(self, *, include_anchor: bool = True) -> None:
        self.tools = [
            ToolSpec(name=name, description="d", input_schema={"type": "object"})
            for name in sorted(DEMO_TOOLS)
        ]
        self.include_anchor = include_anchor
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, arguments))
        if name == "get_alert":
            return _ok(
                {
                    "alert_id": ALERT_ID,
                    "detector": "fan-out",
                    "anchor": {"bank": 10, "acct": "ACC1"} if self.include_anchor else None,
                    "transfers": {
                        "items": [
                            {
                                "txn_id": 101,
                                "amount_paid": {"value": "500.00", "currency": "US Dollar"},
                                "amount_received": {"value": "500.00", "currency": "US Dollar"},
                            }
                        ],
                        "total_count": 1,
                        "returned": 1,
                        "truncated": False,
                    },
                }
            )
        if name == "describe_detector":
            return _ok({"detector": "fan-out", "meaning": "one sends to many"})
        if name == "get_account":
            return _ok({"account": {"bank": 10, "acct": "ACC1"}, "transfers_out": 5})
        if name == "get_counterparties":
            return _ok({"account": {"bank": 10, "acct": "ACC1"}, "items": []})
        if name == "get_transaction_graph":
            return _ok({"root": {"bank": 10, "acct": "ACC1"}, "edges": [{"txn_id": 202}]})
        raise AssertionError(f"unexpected tool call: {name}")


class _FakeLookup:
    def transfers(self, txn_ids: Iterable[int]) -> dict[int, TransferView]:
        table = {
            101: TransferView(
                txn_id=101,
                paid=Decimal("500.00"),
                paid_currency="US Dollar",
                received=Decimal("500.00"),
                received_currency="US Dollar",
            )
        }
        return {i: table[i] for i in txn_ids if i in table}

    def alert_txn_ids(self, alert_id: str) -> frozenset[int] | None:
        return frozenset({101}) if alert_id == ALERT_ID else None


def _findings_payload(recommendation: str) -> dict[str, Any]:
    return {
        "alert_id": ALERT_ID,
        "recommendation": recommendation,
        "confidence": 0.75 if recommendation == "escalate" else 0.2,
        "typology": "FAN-OUT" if recommendation == "escalate" else "NONE",
        "narrative": "Demo test finding based on prefetched dossier.",
        "claims": [
            {
                "statement": "Alert transfer 101 paid 500.00 US Dollar.",
                "txn_ids": [101],
                "amounts": [
                    {
                        "txn_id": 101,
                        "side": "paid",
                        "value": "500.00",
                        "currency": "US Dollar",
                    }
                ],
            }
        ],
        "figures": [],
    }


def test_demo_profiles_and_spec_wire_cleanly() -> None:
    maker_profile = get_profile(DEFAULT_DEMO_MAKER_PROFILE)
    reviewer_profile = get_profile(DEFAULT_DEMO_REVIEWER_PROFILE)
    assert maker_profile.provider == "openrouter"
    assert maker_profile.max_output_tokens == 16000
    assert reviewer_profile.provider == "openrouter"
    assert reviewer_profile.max_output_tokens == 16000

    spec = build_aml_demo_spec("DOSSIER_BODY")
    assert load_prompt(spec.prompt).version == "v1"
    assert spec.build_case_message(ALERT_ID) == "DOSSIER_BODY"
    assert spec.reviewer is not None
    assert load_prompt(spec.reviewer.prompt).version == "v1"
    review_msg = spec.reviewer.build_review_message(ALERT_ID, {"recommendation": "close"})
    assert "DOSSIER_BODY" in review_msg and ALERT_ID in review_msg


def test_prefetch_aml_dossier_fetches_parallel_followups_and_collects_ids() -> None:
    tools = _FakeAmlTools(include_anchor=True)
    dossier = asyncio.run(prefetch_aml_dossier(ALERT_ID, tools))
    assert dossier.seen_txn_ids == frozenset({101})
    assert [name for name, _ in tools.calls] == [
        "get_alert",
        "describe_detector",
        "get_account",
        "get_counterparties",
    ]
    assert ALERT_ID in dossier.dossier_text and "fan-out" in dossier.dossier_text

    no_anchor = _FakeAmlTools(include_anchor=False)
    dossier_no_anchor = asyncio.run(prefetch_aml_dossier(ALERT_ID, no_anchor))
    assert [name for name, _ in no_anchor.calls] == ["get_alert", "describe_detector"]
    assert dossier_no_anchor.anchor_account_json == "null"
    assert dossier_no_anchor.anchor_counterparties_json == "null"


def test_run_aml_demo_case_gates_review_and_falls_back_on_reviewer_error() -> None:
    # Escalate skips the checker completely.
    esc_adapter = ScriptedAdapter(
        [tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("escalate"))])]
    )
    escalated = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            reviewer_profile_name="scripted",
            adapter=esc_adapter,
            tool_session=_FakeAmlTools(),
            lookup_factory=_FakeLookup,
        )
    )
    assert escalated.status == "proposed"
    assert escalated.review is None and escalated.review_required is False
    assert escalated.trace.seen_txn_ids == [101]

    # Close triggers the checker and approves cleanly.
    close_adapter = ScriptedAdapter(
        [
            tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]),
            tool_call_response(
                [
                    (
                        REVIEW_TOOL_NAME,
                        {
                            "verdict": "approve",
                            "reasons": ["Supported by dossier."],
                            "concerns": [],
                            "confidence": 0.85,
                        },
                    )
                ]
            ),
        ]
    )
    closed = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            reviewer_profile_name="scripted",
            adapter=close_adapter,
            tool_session=_FakeAmlTools(),
            lookup_factory=_FakeLookup,
        )
    )
    assert closed.status == "proposed"
    assert closed.review is not None and closed.review.verdict == "approve"

    # Upstream reviewer model_error degrades gracefully in demo mode.
    def boom(req: ModelRequest) -> ModelResponse:
        raise RuntimeError("upstream 429")

    fallback_adapter = ScriptedAdapter(
        [tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]), boom]
    )
    degraded = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            reviewer_profile_name="scripted",
            adapter=fallback_adapter,
            tool_session=_FakeAmlTools(),
            lookup_factory=_FakeLookup,
        )
    )
    assert degraded.status == "proposed" and degraded.reason is None
    assert degraded.review is not None and degraded.review.failure_reason == "model_error"

    # Reviewer hitting max_tokens (limit_output) also degrades gracefully in demo mode,
    # and omitting reviewer_profile_name defaults cleanly to scripted for scripted adapters.
    limit_output_adapter = ScriptedAdapter(
        [
            tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]),
            text_response("thinking...", stop_reason="max_tokens"),
        ]
    )
    degraded_output = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            adapter=limit_output_adapter,
            tool_session=_FakeAmlTools(),
            lookup_factory=_FakeLookup,
        )
    )
    assert degraded_output.status == "proposed" and degraded_output.reason is None
    assert degraded_output.review_required is False
    assert (
        degraded_output.review is not None
        and degraded_output.review.failure_reason == "limit_output"
    )


def test_failed_get_alert_fails_fast_with_zero_model_calls() -> None:
    class _MissingAlertTools(_FakeAmlTools):
        async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
            self.calls.append((name, arguments))
            content = json.dumps({"code": "not_found", "message": "alert not found"})
            return ToolOutcome(
                ok=False,
                content=content,
                error_code="not_found",
                duration_ms=1,
                size=len(content),
                truncated=False,
            )

    tools = _MissingAlertTools()
    dossier = asyncio.run(prefetch_aml_dossier(ALERT_ID, tools))
    assert not dossier.ok and dossier.error_code == "not_found" and not dossier.session_dead
    assert dossier.seen_txn_ids == frozenset()
    assert [name for name, _ in tools.calls] == ["get_alert"]

    adapter = ScriptedAdapter([])
    recorded: list[CaseResult] = []

    def _record_missing(res: CaseResult) -> str:
        recorded.append(res)
        return "run-1"

    tracer = RecordingTracer()
    result = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            adapter=adapter,
            tool_session=_MissingAlertTools(),
            lookup_factory=_FakeLookup,
            recorder=_record_missing,
            tracer=tracer,
            run_id="r-missing",
            sample_routine=1.0,
        )
    )
    assert result.status == "human_review" and result.reason == "tool_failure"
    assert result.trace.error_class == "not_found"
    assert len(adapter.requests) == 0
    assert len(recorded) == 1 and recorded[0].case_id == ALERT_ID
    assert tracer.events == [
        ("start", ALERT_ID),
        ("end", "maker", "human_review", "tool_failure"),
        ("flush",),
    ]
    assert result.trace.trace_id == "trace-1"


def test_prefetch_exception_fails_fast_with_zero_model_calls() -> None:
    class _ExplodingTools(_FakeAmlTools):
        async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
            raise RuntimeError("db unavailable")

    adapter = ScriptedAdapter([])
    recorded: list[CaseResult] = []

    def _record_boom(res: CaseResult) -> str:
        recorded.append(res)
        return "run-2"

    tracer = RecordingTracer()
    result = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            adapter=adapter,
            tool_session=_ExplodingTools(),
            lookup_factory=_FakeLookup,
            recorder=_record_boom,
            tracer=tracer,
            run_id="r-boom",
            sample_routine=1.0,
        )
    )
    assert result.status == "human_review" and result.reason == "tool_failure"
    assert result.trace.error_class == "RuntimeError"
    assert len(adapter.requests) == 0
    assert len(recorded) == 1
    assert tracer.events == [
        ("start", ALERT_ID),
        ("end", "maker", "human_review", "tool_failure"),
        ("flush",),
    ]


def test_dossier_rendering_is_immune_to_placeholder_injection() -> None:
    poisoned_findings = {
        "narrative": "Literal {dossier_text} and {alert_id} must not expand.",
        "recommendation": "close",
    }
    rendered = render_review_dossier(ALERT_ID, poisoned_findings, "UNIQUE_DOSSIER_SENTINEL")
    assert rendered.count("UNIQUE_DOSSIER_SENTINEL") == 1
    assert "Literal {dossier_text} and {alert_id} must not expand." in rendered

    case_rendered = render_case_dossier(
        ALERT_ID,
        alert_json='{"note":"{detector_json} {anchor_account_json}"}',
        detector_json='{"sentinel":"DETECTOR_SENTINEL"}',
        anchor_account_json='{"sentinel":"ACCOUNT_SENTINEL"}',
        anchor_counterparties_json="[]",
    )
    assert case_rendered.count("DETECTOR_SENTINEL") == 1
    assert case_rendered.count("ACCOUNT_SENTINEL") == 1
    assert "{detector_json} {anchor_account_json}" in case_rendered
