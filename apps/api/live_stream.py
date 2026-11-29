"""Live SSE event models and tracer adapter for interactive AML investigations.

Implements harness.tracing.Tracer and harness.tracing.RunTracer backed by an asyncio.Queue
and harness.tracing.Cleaner so secrets and URLs are scrubbed before leaving the process.
Reuses apps.api.replay helpers for incremental money-flow graphs and plain-English steps.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from apps.api.replay import (
    MAX_EDGE_TXNS,
    SUBMIT_TOOLS,
    AlertCard,
    CheckOut,
    ClaimOut,
    FlowGraph,
    GraphBuilder,
    accounts_in,
    alert_card,
    call_explanation,
    call_title,
    claims_of,
    links_in,
    result_summary,
    result_title,
    transfers_in,
)
from harness.loop import REPEAT_NOTE
from harness.models.types import Message, ModelRequest
from harness.trace import (
    FALLBACK_REVIEW_REASONS,
    CaseResult,
    ModelCallRecord,
    ReviewOutcome,
    ToolCallRecord,
)
from harness.tracing import Cleaner, RunEnd, RunTracer, TraceMeta
from harness.verifiers.base import VerifierResult
from modules.aml.agent.dossier import PrefetchedDossier

Phase = Literal["maker", "reviewer"]
LiveStepKind = Literal["tool_call", "tool_result"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FigureOut(_Strict):
    kind: Literal["sum", "count"]
    value: str
    currency: str | None = None
    side: str | None = None
    txn_ids: list[int] = Field(default_factory=list)


class ReviewOut(_Strict):
    verdict: str | None
    failure_reason: str | None
    reasons: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list)
    confidence: float | None = None
    fallback_used: bool = False
    profile: str
    prompt_version: str
    wall_ms: int = 0
    verifiers: list[CheckOut] = Field(default_factory=list)


class StartedEvent(_Strict):
    type: Literal["started"] = "started"
    alert_id: str
    maker_profile: str
    reviewer_profile: str | None


class DossierLoadedEvent(_Strict):
    type: Literal["dossier_loaded"] = "dossier_loaded"
    alert: AlertCard
    graph: FlowGraph
    seen_txn_count: int


class StepEvent(_Strict):
    type: Literal["step"] = "step"
    index: int
    phase: Phase
    kind: LiveStepKind
    title: str
    explanation: str
    tool: str
    ok: bool | None = None
    duration_ms: int | None = None
    txn_ids: list[int] = Field(default_factory=list)
    graph: FlowGraph


class VerifiersEvent(_Strict):
    type: Literal["verifiers"] = "verifiers"
    phase: Phase
    passed: bool
    checks: list[CheckOut]


class CheckerStartedEvent(_Strict):
    type: Literal["checker_started"] = "checker_started"
    profile: str
    prompt_version: str


class CheckerDoneEvent(_Strict):
    type: Literal["checker_done"] = "checker_done"
    verdict: str | None
    failure_reason: str | None
    reasons: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list)
    confidence: float | None = None
    fallback_used: bool = False
    wall_ms: int = 0


class CompleteEvent(_Strict):
    type: Literal["complete"] = "complete"
    case_id: str
    status: str
    reason: str | None
    recommendation: str | None
    confidence: float | None
    typology: str | None
    narrative: str | None
    claims: list[ClaimOut]
    figures: list[FigureOut]
    verifiers: list[CheckOut]
    review: ReviewOut | None
    graph: FlowGraph
    tool_steps: int
    wall_ms: int
    cost_usd: str
    input_tokens: int
    output_tokens: int
    maker_profile: str
    reviewer_profile: str | None


class ErrorEvent(_Strict):
    type: Literal["error"] = "error"
    code: str
    message: str


LiveEvent = (
    StartedEvent
    | DossierLoadedEvent
    | StepEvent
    | VerifiersEvent
    | CheckerStartedEvent
    | CheckerDoneEvent
    | CompleteEvent
    | ErrorEvent
)


def format_sse(event: LiveEvent) -> str:
    """Serialize one strict LiveEvent into an SSE frame."""
    return f"event: {event.type}\ndata: {event.model_dump_json()}\n\n"


def _parse_json(content: str) -> Any:
    try:
        return json.loads(content)
    except ValueError:
        return None


def _maybe_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        parsed = _parse_json(value)
        if isinstance(parsed, list):
            return parsed
    return []


def _clean_alert_card(card: AlertCard, clean: Cleaner) -> AlertCard:
    return AlertCard(
        alert_id=clean.text(card.alert_id),
        detector=None if card.detector is None else clean.text(card.detector),
        detector_label=None if card.detector_label is None else clean.text(card.detector_label),
        summary=None if card.summary is None else clean.text(card.summary),
        anchor=None if card.anchor is None else clean.text(card.anchor),
        txn_count=card.txn_count,
        account_count=card.account_count,
        window_start=None if card.window_start is None else clean.text(card.window_start),
        window_end=None if card.window_end is None else clean.text(card.window_end),
    )


def _clean_checks(results: Sequence[VerifierResult], clean: Cleaner) -> list[CheckOut]:
    return [
        CheckOut(
            name=clean.text(item.name),
            passed=item.passed,
            errors=[clean.text(err) for err in item.errors],
        )
        for item in results
    ]


def _call_txn_ids(name: str, args: Mapping[str, Any]) -> list[int]:
    if name in SUBMIT_TOOLS:
        claims = claims_of(args)
        return sorted({t for claim in claims for t in claim.txn_ids})[:MAX_EDGE_TXNS]
    txns: set[int] = set()
    raw_list = args.get("txn_ids")
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, int) and not isinstance(item, bool):
                txns.add(item)
    raw_one = args.get("txn_id")
    if isinstance(raw_one, int) and not isinstance(raw_one, bool):
        txns.add(raw_one)
    return sorted(txns)[:MAX_EDGE_TXNS]


def _figures_of(findings: Mapping[str, Any] | None, clean: Cleaner) -> list[FigureOut]:
    if not isinstance(findings, Mapping):
        return []
    raw_figures = findings.get("figures")
    if not isinstance(raw_figures, list):
        return []
    out: list[FigureOut] = []
    for item in raw_figures:
        if not isinstance(item, Mapping):
            continue
        kind = item.get("kind")
        value = item.get("value")
        if kind not in ("sum", "count") or not isinstance(value, str):
            continue
        currency = item.get("currency")
        side = item.get("side")
        raw_ids = item.get("txn_ids")
        txn_ids = (
            [t for t in raw_ids if isinstance(t, int) and not isinstance(t, bool)]
            if isinstance(raw_ids, list)
            else []
        )
        out.append(
            FigureOut(
                kind="sum" if kind == "sum" else "count",
                value=clean.text(value),
                currency=clean.text(currency) if isinstance(currency, str) else None,
                side=clean.text(side) if isinstance(side, str) else None,
                txn_ids=txn_ids,
            )
        )
    return out


def _coerce_confidence(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float | str):
        try:
            parsed = float(value)
        except (ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _extract_review_details(
    body: Mapping[str, Any] | None,
    clean: Cleaner,
) -> tuple[list[str], list[str], float | None]:
    if not isinstance(body, Mapping):
        return [], [], None
    reasons = [clean.text(r) for r in _maybe_list(body.get("reasons")) if isinstance(r, str)]
    concerns: list[str] = []
    for item in _maybe_list(body.get("concerns")):
        if isinstance(item, Mapping):
            issue = item.get("issue")
            if isinstance(issue, str) and issue:
                concerns.append(clean.text(issue))
        elif isinstance(item, str) and item:
            concerns.append(clean.text(item))
    confidence = _coerce_confidence(body.get("confidence"))
    return reasons, concerns, confidence


class LiveRunTracer:
    """RunTracer implementation emitting cleaned live SSE events for one maker or reviewer run."""

    def __init__(self, parent: LiveEventTracer, *, phase: Phase) -> None:
        self._parent = parent
        self._phase: Phase = phase
        self._last_review_args: Mapping[str, Any] | None = None

    @property
    def trace_id(self) -> str | None:
        return None

    def model_call(self, record: ModelCallRecord, request: ModelRequest, output: Message) -> None:
        del record, request
        self._parent.record_model_call()
        clean = self._parent.cleaner
        for call in output.tool_calls():
            idx = self._parent.next_step_index()
            self._parent.emit(
                StepEvent(
                    index=idx,
                    phase=self._phase,
                    kind="tool_call",
                    title=clean.text(call_title(call.name, call.arguments)),
                    explanation=clean.text(call_explanation(call.name, call.arguments)),
                    tool=clean.text(call.name),
                    ok=None,
                    duration_ms=None,
                    txn_ids=_call_txn_ids(call.name, call.arguments),
                    graph=self._parent.graph_snapshot(),
                )
            )

    def tool_call(self, record: ToolCallRecord, content: str) -> None:
        clean = self._parent.cleaner
        if record.name == "submit_review" and record.ok:
            self._last_review_args = record.arguments
        if record.name in SUBMIT_TOOLS:
            if record.ok:
                return
            idx = self._parent.next_step_index()
            self._parent.emit(
                StepEvent(
                    index=idx,
                    phase=self._phase,
                    kind="tool_result",
                    title="Submission rejected",
                    explanation=clean.text(result_summary(record.name, content, False)),
                    tool=clean.text(record.name),
                    ok=False,
                    duration_ms=record.duration_ms,
                    txn_ids=[],
                    graph=self._parent.graph_snapshot(),
                )
            )
            return

        raw_content = content.removeprefix(REPEAT_NOTE)
        idx = self._parent.next_step_index()
        data = _parse_json(raw_content) if record.ok else None
        new_txns: set[int] = set()
        for acct in accounts_in(record.name, record.arguments, data):
            self._parent.graph.add_node(acct, idx)
        if data is not None:
            for src, dst, txn, count in links_in(record.name, data):
                self._parent.graph.add_link(src, dst, txn, count, idx)
                if txn is not None:
                    new_txns.add(txn)
        title = result_title(record.name) if record.ok else "The tool refused"
        self._parent.emit(
            StepEvent(
                index=idx,
                phase=self._phase,
                kind="tool_result",
                title=clean.text(title),
                explanation=clean.text(result_summary(record.name, raw_content, record.ok)),
                tool=clean.text(record.name),
                ok=record.ok,
                duration_ms=record.duration_ms,
                txn_ids=sorted(new_txns)[:MAX_EDGE_TXNS],
                graph=self._parent.graph_snapshot(),
            )
        )

    def verifiers(self, results: Sequence[VerifierResult]) -> None:
        checks = _clean_checks(results, self._parent.cleaner)
        self._parent.emit(
            VerifiersEvent(
                phase=self._phase,
                passed=all(check.passed for check in checks),
                checks=checks,
            )
        )

    def start_review(self, profile: str, prompt_version: str, prompt_sha256: str) -> RunTracer:
        del prompt_sha256
        clean = self._parent.cleaner
        self._parent.emit(
            CheckerStartedEvent(
                profile=clean.text(profile),
                prompt_version=clean.text(prompt_version),
            )
        )
        return LiveRunTracer(self._parent, phase="reviewer")

    def end(self, end: RunEnd) -> None:
        if self._phase != "reviewer":
            return
        clean = self._parent.cleaner
        verdict = end.status if end.status in ("approve", "reject") else None
        reasons: list[str] = []
        concerns: list[str] = []
        confidence: float | None = None
        if verdict is not None:
            reasons, concerns, confidence = _extract_review_details(
                self._last_review_args,
                clean,
            )
        fallback_used = bool(
            self._parent.fallback_on_error
            and verdict is None
            and end.reason in FALLBACK_REVIEW_REASONS
        )
        self._parent.emit(
            CheckerDoneEvent(
                verdict=verdict,
                failure_reason=None if end.reason is None else clean.text(end.reason),
                reasons=reasons,
                concerns=concerns,
                confidence=confidence,
                fallback_used=fallback_used,
                wall_ms=end.wall_ms,
            )
        )


class LiveEventTracer:
    """Tracer implementation pushing cleaned LiveEvents onto an asyncio.Queue."""

    def __init__(
        self,
        queue: asyncio.Queue[LiveEvent | None],
        *,
        env: Mapping[str, str] | None = None,
        fallback_on_error: bool = True,
    ) -> None:
        self._queue = queue
        self._clean = Cleaner(os.environ if env is None else env)
        self._graph = GraphBuilder()
        self._anchor: str | None = None
        self._detector: str | None = None
        self._step_index = 0
        self._model_calls = 0
        self._fallback_on_error = fallback_on_error

    @property
    def host(self) -> str | None:
        return None

    @property
    def model_calls(self) -> int:
        return self._model_calls

    def record_model_call(self) -> None:
        self._model_calls += 1

    @property
    def cleaner(self) -> Cleaner:
        return self._clean

    @property
    def graph(self) -> GraphBuilder:
        return self._graph

    @property
    def fallback_on_error(self) -> bool:
        return self._fallback_on_error

    def clean_text(self, value: str) -> str:
        return self._clean.text(value)

    def clean_optional_text(self, value: str | None) -> str | None:
        return None if value is None else self._clean.text(value)

    def next_step_index(self) -> int:
        self._step_index += 1
        return self._step_index

    def emit(self, event: LiveEvent) -> None:
        self._queue.put_nowait(event)

    def graph_snapshot(self) -> FlowGraph:
        raw = self._graph.graph(self._anchor, self._detector, core_step=0)
        nodes = [
            node.model_copy(
                update={
                    "id": self._clean.text(node.id),
                    "acct": self._clean.text(node.acct),
                }
            )
            for node in raw.nodes
        ]
        edges = [
            edge.model_copy(
                update={
                    "id": self._clean.text(edge.id),
                    "source": self._clean.text(edge.source),
                    "target": self._clean.text(edge.target),
                }
            )
            for edge in raw.edges
        ]
        return raw.model_copy(update={"nodes": nodes, "edges": edges})

    def handle_dossier(self, dossier: PrefetchedDossier) -> None:
        """Seed the money-flow graph from the prefetched alert and emit dossier_loaded."""
        parsed = _parse_json(dossier.alert_json)
        alert_data = parsed if isinstance(parsed, dict) else None
        raw_alert = alert_card(alert_data, dossier.alert_id)
        self._anchor = raw_alert.anchor
        self._detector = raw_alert.detector
        if raw_alert.anchor:
            self._graph.add_node(raw_alert.anchor, 0)
        if alert_data is not None:
            for src, dst, txn in transfers_in(alert_data.get("transfers")):
                self._graph.add_link(src, dst, txn, 1, 0)
        self.emit(
            DossierLoadedEvent(
                alert=_clean_alert_card(raw_alert, self._clean),
                graph=self.graph_snapshot(),
                seen_txn_count=len(dossier.seen_txn_ids),
            )
        )

    def start_case(self, meta: TraceMeta) -> RunTracer:
        del meta
        return LiveRunTracer(self, phase="maker")

    def flush(self) -> None:
        return None


def _build_review_out(
    review: ReviewOutcome | None,
    *,
    result: CaseResult,
    clean: Cleaner,
) -> ReviewOut | None:
    if review is None:
        return None
    reasons, concerns, confidence = _extract_review_details(review.review, clean)
    fallback_used = bool(
        not result.review_required
        and result.status == "proposed"
        and review.verdict is None
        and review.failure_reason in FALLBACK_REVIEW_REASONS
    )
    return ReviewOut(
        verdict=review.verdict,
        failure_reason=(
            None if review.failure_reason is None else clean.text(review.failure_reason)
        ),
        reasons=reasons,
        concerns=concerns,
        confidence=confidence,
        fallback_used=fallback_used,
        profile=clean.text(review.profile),
        prompt_version=clean.text(review.prompt_version),
        wall_ms=review.wall_ms,
        verifiers=_clean_checks(review.verifier_results, clean),
    )


def build_complete_event(
    result: CaseResult,
    *,
    tracer: LiveEventTracer,
    maker_profile: str,
    reviewer_profile: str | None,
) -> CompleteEvent:
    """Build the scrubbed terminal CompleteEvent from a finished CaseResult."""
    clean = tracer.cleaner
    findings = result.findings if isinstance(result.findings, dict) else None
    raw_rec = findings.get("recommendation") if findings is not None else None
    raw_conf = findings.get("confidence") if findings is not None else None
    raw_typology = findings.get("typology") if findings is not None else None
    raw_narrative = findings.get("narrative") if findings is not None else None
    claims = [
        ClaimOut(statement=clean.text(c.statement), txn_ids=c.txn_ids)
        for c in claims_of(findings)
    ]
    return CompleteEvent(
        case_id=clean.text(result.case_id),
        status=clean.text(result.status),
        reason=clean.text(result.reason) if result.reason is not None else None,
        recommendation=clean.text(raw_rec) if isinstance(raw_rec, str) else None,
        confidence=_coerce_confidence(raw_conf),
        typology=clean.text(raw_typology) if isinstance(raw_typology, str) else None,
        narrative=clean.text(raw_narrative) if isinstance(raw_narrative, str) else None,
        claims=claims,
        figures=_figures_of(findings, clean),
        verifiers=_clean_checks(result.verifier_results, clean),
        review=_build_review_out(result.review, result=result, clean=clean),
        graph=tracer.graph_snapshot(),
        tool_steps=result.tool_steps,
        wall_ms=result.wall_ms,
        cost_usd=clean.text(result.cost_usd),
        input_tokens=result.totals.input_tokens,
        output_tokens=result.totals.output_tokens,
        maker_profile=clean.text(maker_profile),
        reviewer_profile=None if reviewer_profile is None else clean.text(reviewer_profile),
    )
