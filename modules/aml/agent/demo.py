"""Interactive live demo entrypoint for AML alert investigations.

Wires deterministic read-only dossier prefetch, an in-process pooled read-only tool session
scoped to DEMO_TOOLS, the demo ModuleSpec, tighter demo budgets, conditional reviewer gating
on close recommendations, and graceful fallback on upstream reviewer errors.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Callable
from typing import Any

from harness.config import (
    HarnessLimits,
    load_demo_limits,
    load_demo_reviewer_limits,
    load_tracing,
)
from harness.lessons import LessonsProvider
from harness.loop import LookupFactory, ToolSessionLike, human_review_without_run
from harness.models.types import ModelAdapter
from harness.prompts import load_prompt
from harness.review import apply_review
from harness.runner import run_case
from harness.trace import CaseResult
from harness.tracing import (
    NOOP_TRACER,
    NoopTracer,
    RunEnd,
    TraceMeta,
    Tracer,
    safe_tracer,
    sampled,
)
from modules.aml.agent.dossier import PrefetchedDossier, prefetch_aml_dossier
from modules.aml.agent.lookup import AmlLookup
from modules.aml.agent.spec import (
    AML_SPEC,
    DEMO_TOOLS,
    INVESTIGATOR_DEMO_PROMPT,
    build_aml_demo_spec,
)
from tools.aml.inprocess import InProcessAmlTools

DEFAULT_DEMO_MAKER_PROFILE = "openrouter-deepseek-demo"
DEFAULT_DEMO_REVIEWER_PROFILE = "openrouter-nemotron-demo"
DEFAULT_DEMO_REVIEW_RECOMMENDATIONS: frozenset[str] = frozenset({"close"})


def _shared_lookup_factory(engine: Any) -> LookupFactory:
    def _make() -> AmlLookup:
        return AmlLookup(engine)

    return _make


async def _finish_early_tool_failure(
    alert_id: str,
    *,
    profile_name: str,
    review: bool,
    error_class: str | None,
    tracer: Tracer,
    recorder: Callable[[CaseResult], str] | None,
    run_id: str | None,
    sample_routine: float | None,
) -> CaseResult:
    """Build, trace, flush, and optionally record a fail-fast tool_failure before run_case."""
    failed = apply_review(
        human_review_without_run(
            alert_id, AML_SPEC.name, "tool_failure", error_class=error_class
        ),
        None,
        review,
    )
    active_tracer = safe_tracer(tracer)
    if not isinstance(active_tracer, NoopTracer):
        rate = sample_routine if sample_routine is not None else load_tracing().sample_routine
        if not sampled(alert_id, run_id or uuid.uuid4().hex, rate):
            active_tracer = NOOP_TRACER
    if not isinstance(active_tracer, NoopTracer):
        prompt = load_prompt(INVESTIGATOR_DEMO_PROMPT)
        case = active_tracer.start_case(
            TraceMeta(
                case_id=alert_id,
                module=AML_SPEC.name,
                profile=profile_name,
                prompt_version=prompt.version,
                prompt_sha256=prompt.sha256,
            )
        )
        case.end(
            RunEnd(
                status=failed.status,
                reason=failed.reason,
                totals=failed.totals,
                cost_usd=failed.cost_usd,
                tool_steps=failed.tool_steps,
                wall_ms=failed.wall_ms,
                lesson_ids=tuple(failed.trace.lesson_ids),
                error_class=failed.trace.error_class,
            )
        )
        trace_id = case.trace_id
        if trace_id is not None and failed.trace.trace_id != trace_id:
            trace = failed.trace.model_copy(update={"trace_id": trace_id})
            failed = failed.model_copy(update={"trace": trace})
        await asyncio.to_thread(active_tracer.flush)
    if recorder is not None:
        try:
            recorder(failed)
        except Exception as rec_exc:
            print(
                f"error: recording case {alert_id} failed ({type(rec_exc).__name__})",
                file=sys.stderr,
            )
    return failed


async def run_aml_demo_case(
    alert_id: str,
    *,
    database_url: str,
    profile_name: str = DEFAULT_DEMO_MAKER_PROFILE,
    reviewer_profile_name: str | None = None,
    limits: HarnessLimits | None = None,
    reviewer_limits: HarnessLimits | None = None,
    adapter: ModelAdapter | None = None,
    reviewer_adapter: ModelAdapter | None = None,
    tool_session: InProcessAmlTools | ToolSessionLike | None = None,
    lookup_factory: LookupFactory | None = None,
    keep_tool_content: bool = True,
    recorder: Callable[[CaseResult], str] | None = None,
    review: bool = True,
    review_recommendations: frozenset[str] | None = DEFAULT_DEMO_REVIEW_RECOMMENDATIONS,
    reviewer_fallback_on_error: bool = True,
    lessons_provider: LessonsProvider | None = None,
    tracer: Tracer = NOOP_TRACER,
    run_id: str | None = None,
    sample_routine: float | None = None,
    on_dossier: Callable[[PrefetchedDossier], None] | None = None,
) -> CaseResult:
    """Run one AML alert through the fast live demo pipeline.

    When tool_session is None, opens a guarded in-process read-only tool session for this
    call and disposes its engine on exit. When an InProcessAmlTools instance is passed in
    (for example from an API app lifespan pool), it is reused without closing it: prefetch
    uses all read-only tools on the same engine and the agent sees DEMO_TOOLS.

    When reviewer_profile_name is None, uses DEFAULT_DEMO_REVIEWER_PROFILE unless a scripted
    adapter is supplied for tests with profile_name == "scripted" and no reviewer_adapter."""
    demo_limits = limits if limits is not None else load_demo_limits()
    demo_reviewer_limits = (
        reviewer_limits if reviewer_limits is not None else load_demo_reviewer_limits()
    )
    if reviewer_profile_name is None:
        if adapter is not None and reviewer_adapter is None and profile_name == "scripted":
            effective_reviewer_profile = profile_name
        else:
            effective_reviewer_profile = DEFAULT_DEMO_REVIEWER_PROFILE
    else:
        effective_reviewer_profile = reviewer_profile_name

    owned_tools: InProcessAmlTools | None = None
    if tool_session is None:
        try:
            owned_tools = InProcessAmlTools.from_database_url(
                database_url,
                read_timeout_seconds=AML_SPEC.tool_timeout_seconds,
            )
        except Exception as exc:
            return await _finish_early_tool_failure(
                alert_id,
                profile_name=profile_name,
                review=review,
                error_class=type(exc).__name__,
                tracer=tracer,
                recorder=recorder,
                run_id=run_id,
                sample_routine=sample_routine,
            )
        prefetch_tools: ToolSessionLike = owned_tools
        agent_tools: ToolSessionLike = owned_tools.scoped(DEMO_TOOLS)
        shared_engine: Any = owned_tools.engine
    elif isinstance(tool_session, InProcessAmlTools):
        prefetch_tools = tool_session.scoped(None)
        agent_tools = (
            tool_session.scoped(DEMO_TOOLS) if tool_session.allowed_tools is None else tool_session
        )
        shared_engine = tool_session.engine
    else:
        prefetch_tools = tool_session
        agent_tools = tool_session
        shared_engine = None

    effective_lookup = lookup_factory
    if effective_lookup is None and shared_engine is not None:
        effective_lookup = _shared_lookup_factory(shared_engine)

    try:
        try:
            dossier = await prefetch_aml_dossier(alert_id, prefetch_tools)
        except Exception as exc:
            return await _finish_early_tool_failure(
                alert_id,
                profile_name=profile_name,
                review=review,
                error_class=type(exc).__name__,
                tracer=tracer,
                recorder=recorder,
                run_id=run_id,
                sample_routine=sample_routine,
            )
        if not dossier.ok:
            return await _finish_early_tool_failure(
                alert_id,
                profile_name=profile_name,
                review=review,
                error_class=dossier.error_code or "ToolFailure",
                tracer=tracer,
                recorder=recorder,
                run_id=run_id,
                sample_routine=sample_routine,
            )
        if on_dossier is not None:
            try:
                on_dossier(dossier)
            except Exception as exc:
                print(
                    f"warning: on_dossier callback failed ({type(exc).__name__})",
                    file=sys.stderr,
                )
        spec = build_aml_demo_spec(dossier.dossier_text)
        return await run_case(
            alert_id,
            spec,
            profile_name,
            database_url=database_url,
            limits=demo_limits,
            adapter=adapter,
            lookup_factory=effective_lookup,
            keep_tool_content=keep_tool_content,
            recorder=recorder,
            review=review,
            reviewer_profile_name=effective_reviewer_profile,
            reviewer_adapter=reviewer_adapter,
            reviewer_limits=demo_reviewer_limits,
            lessons_provider=lessons_provider,
            tracer=tracer,
            run_id=run_id,
            sample_routine=sample_routine,
            tool_session=agent_tools,
            initial_seen_txn_ids=dossier.seen_txn_ids,
            review_recommendations=review_recommendations,
            reviewer_fallback_on_error=reviewer_fallback_on_error,
        )
    finally:
        if owned_tools is not None:
            owned_tools.close()
