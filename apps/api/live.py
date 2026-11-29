"""Live read-only streaming AML investigation endpoints (SSE).

GET /api/live/cases returns the curated synthetic alert allowlist without needing DB or API keys.
GET /api/live/quota reports a visitor's remaining daily quota without consuming a run.
POST /api/live/investigate validates the alert against the allowlist, enforces Turnstile,
model/DB readiness, non-blocking concurrency slots, and per-visitor/global daily quotas, then
streams scrubbed Server-Sent Events with periodic keepalives and clean cancellation on disconnect.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Protocol

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Receive, Scope, Send

from apps.api.deps import ALLOW_REMOTE_ENV, NOT_CONFIGURED
from apps.api.live_cases import LIVE_CASES, LiveCaseCard, is_allowed_live_case
from apps.api.live_quota import (
    ConcurrencyGuard,
    LiveQuotaConfig,
    QuotaDenied,
    QuotaStatus,
    QuotaStore,
    QuotaStoreError,
    TurnstileVerifier,
    build_quota_store_from_env,
    extract_client_ip,
    load_live_quota_config,
    normalize_ip,
    resolve_quota_subject,
    verify_turnstile,
)
from apps.api.live_stream import (
    ErrorEvent,
    LiveEvent,
    LiveEventTracer,
    StartedEvent,
    build_complete_event,
    format_sse,
)
from harness.db.session import DatabaseConnectionError, get_database_url, is_local_url
from harness.loop import LookupFactory, ToolSessionLike
from harness.models.config import get_profile
from harness.models.openrouter_adapter import API_KEY_ENV as OPENROUTER_API_KEY_ENV
from harness.models.openrouter_adapter import PROVIDER as OPENROUTER_PROVIDER
from harness.models.types import ModelAdapter
from harness.trace import CaseResult
from harness.tracing import Tracer
from modules.aml.agent.demo import (
    DEFAULT_DEMO_MAKER_PROFILE,
    DEFAULT_DEMO_REVIEWER_PROFILE,
    run_aml_demo_case,
)
from modules.aml.agent.dossier import PrefetchedDossier
from modules.aml.agent.spec import AML_SPEC
from tools.aml.inprocess import InProcessAmlTools

router = APIRouter(prefix="/api/live", tags=["live"])

NOT_ALLOWED_DETAIL = "alert is not in the live demo allowlist"
MODEL_NOT_CONFIGURED = "live demo model service is not configured"
TURNSTILE_FAILED_DETAIL = "Bot verification failed. Please refresh and try again."
BUSY_DETAIL = "All live demo slots are currently busy. Please retry in a few seconds."
QUOTA_UNAVAILABLE_DETAIL = "live demo quota service is temporarily unavailable"
BUSY_RETRY_AFTER_SECONDS = 10
DEFAULT_HEARTBEAT_SECONDS = 1.0
WORKER_CANCEL_TIMEOUT_SECONDS = 5.0
MAX_INVITE_CODE_LEN = 64


class _GuardedStreamingResponse(StreamingResponse):
    """StreamingResponse whose teardown runs even if the body iterator never starts."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        on_finish: Callable[[], Awaitable[None]],
        media_type: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(content, media_type=media_type, headers=headers)
        self._on_finish = on_finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._on_finish()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LiveCasesResponse(_Strict):
    items: list[LiveCaseCard]
    maker_profile: str
    reviewer_profile: str


class LiveInvestigateRequest(_Strict):
    alert_id: str
    include_reviewer: bool = True
    invite_code: str | None = Field(default=None, max_length=MAX_INVITE_CODE_LEN)
    turnstile_token: str | None = Field(default=None, max_length=4096)


@dataclass(frozen=True)
class LiveRunOptions:
    maker_profile: str = DEFAULT_DEMO_MAKER_PROFILE
    reviewer_profile: str = DEFAULT_DEMO_REVIEWER_PROFILE
    adapter: ModelAdapter | None = None
    reviewer_adapter: ModelAdapter | None = None
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS


class LiveCaseRunner(Protocol):
    async def __call__(
        self,
        alert_id: str,
        *,
        database_url: str,
        profile_name: str = ...,
        reviewer_profile_name: str | None = ...,
        adapter: ModelAdapter | None = ...,
        reviewer_adapter: ModelAdapter | None = ...,
        tool_session: InProcessAmlTools | ToolSessionLike | None = ...,
        lookup_factory: LookupFactory | None = ...,
        review: bool = ...,
        reviewer_fallback_on_error: bool = ...,
        tracer: Tracer = ...,
        sample_routine: float | None = ...,
        on_dossier: Callable[[PrefetchedDossier], None] | None = ...,
    ) -> CaseResult: ...


LiveToolsProvider = Callable[[], InProcessAmlTools | ToolSessionLike]
LiveLookupProvider = Callable[[], LookupFactory | None]


def require_allowed_case(body: LiveInvestigateRequest) -> LiveInvestigateRequest:
    """Enforce the curated allowlist before any database or model dependency runs."""
    if not is_allowed_live_case(body.alert_id):
        raise HTTPException(status_code=400, detail=NOT_ALLOWED_DETAIL)
    return body


def require_model_ready(options: LiveRunOptions) -> None:
    """Fail fast before touching Postgres when the active maker model lacks its API key."""
    if options.adapter is not None:
        return
    try:
        profile = get_profile(options.maker_profile)
    except (KeyError, ValueError, OSError):
        raise HTTPException(status_code=503, detail=MODEL_NOT_CONFIGURED) from None
    if profile.provider == OPENROUTER_PROVIDER and not os.environ.get(OPENROUTER_API_KEY_ENV):
        raise HTTPException(status_code=503, detail=MODEL_NOT_CONFIGURED)


@lru_cache(maxsize=1)
def _live_tools() -> InProcessAmlTools:
    url = get_database_url()
    if not is_local_url(url) and os.environ.get(ALLOW_REMOTE_ENV) != "1":
        raise RuntimeError(f"DATABASE_URL is not local; set {ALLOW_REMOTE_ENV}=1 to use it")
    return InProcessAmlTools.from_database_url(
        url,
        read_timeout_seconds=AML_SPEC.tool_timeout_seconds,
        pool_size=4,
        max_overflow=2,
    )


def get_live_tools() -> InProcessAmlTools | ToolSessionLike:
    try:
        return _live_tools()
    except (RuntimeError, DatabaseConnectionError):
        raise HTTPException(status_code=503, detail=NOT_CONFIGURED) from None


def get_live_tools_provider() -> LiveToolsProvider:
    return get_live_tools


def get_live_lookup_factory() -> LookupFactory | None:
    return None


def get_live_lookup_provider() -> LiveLookupProvider:
    return get_live_lookup_factory


def get_live_run_options() -> LiveRunOptions:
    return LiveRunOptions()


def get_live_runner() -> LiveCaseRunner:
    return run_aml_demo_case


@lru_cache(maxsize=1)
def _cached_live_quota_config() -> LiveQuotaConfig:
    return load_live_quota_config()


def get_live_quota_config() -> LiveQuotaConfig:
    return _cached_live_quota_config()


@lru_cache(maxsize=1)
def _cached_live_quota_store() -> QuotaStore:
    return build_quota_store_from_env()


def get_live_quota_store() -> QuotaStore:
    return _cached_live_quota_store()


@lru_cache(maxsize=1)
def _cached_live_concurrency_guard() -> ConcurrencyGuard:
    return ConcurrencyGuard(get_live_quota_config().max_concurrent)


def get_live_concurrency_guard() -> ConcurrencyGuard:
    return _cached_live_concurrency_guard()


def get_turnstile_verifier() -> TurnstileVerifier:
    return verify_turnstile


LiveToolsProviderDep = Annotated[LiveToolsProvider, Depends(get_live_tools_provider)]
LiveLookupProviderDep = Annotated[LiveLookupProvider, Depends(get_live_lookup_provider)]
LiveOptionsDep = Annotated[LiveRunOptions, Depends(get_live_run_options)]
LiveRunnerDep = Annotated[LiveCaseRunner, Depends(get_live_runner)]
LiveQuotaConfigDep = Annotated[LiveQuotaConfig, Depends(get_live_quota_config)]
LiveQuotaStoreDep = Annotated[QuotaStore, Depends(get_live_quota_store)]
LiveConcurrencyDep = Annotated[ConcurrencyGuard, Depends(get_live_concurrency_guard)]
TurnstileVerifierDep = Annotated[TurnstileVerifier, Depends(get_turnstile_verifier)]


def _invite_from_request(body_code: str | None, request: Request) -> str | None:
    if body_code is not None and body_code.strip():
        return body_code
    headers = getattr(request, "headers", None)
    if isinstance(headers, Mapping):
        raw = headers.get("x-demo-invite")
        if raw is None:
            for key, value in headers.items():
                if isinstance(key, str) and key.lower() == "x-demo-invite":
                    raw = value
                    break
        if isinstance(raw, str) and raw.strip() and len(raw) <= MAX_INVITE_CODE_LEN:
            return raw
    return None


@router.get("/cases", response_model=LiveCasesResponse)
def list_live_cases() -> LiveCasesResponse:
    """Return the curated synthetic alerts allowed for live streaming demos."""
    return LiveCasesResponse(
        items=list(LIVE_CASES),
        maker_profile=DEFAULT_DEMO_MAKER_PROFILE,
        reviewer_profile=DEFAULT_DEMO_REVIEWER_PROFILE,
    )


@router.get("/quota", response_model=QuotaStatus)
async def get_live_quota(
    request: Request,
    quota_config: LiveQuotaConfigDep,
    quota_store: LiveQuotaStoreDep,
    invite_code: Annotated[str | None, Query(max_length=MAX_INVITE_CODE_LEN)] = None,
    x_demo_invite: Annotated[
        str | None,
        Header(alias="X-Demo-Invite", max_length=MAX_INVITE_CODE_LEN),
    ] = None,
) -> QuotaStatus:
    """Return the visitor's remaining live demo quota without consuming a run."""
    effective_invite = (
        invite_code if invite_code is not None and invite_code.strip() else x_demo_invite
    )
    client_ip = extract_client_ip(request, trust_proxy_headers=quota_config.trust_proxy_headers)
    subject_key, is_vip, daily_limit = resolve_quota_subject(
        client_ip,
        effective_invite,
        quota_config,
    )
    try:
        return await quota_store.status(
            subject_key=subject_key,
            daily_limit=daily_limit,
            global_limit=quota_config.global_daily_limit,
            is_vip=is_vip,
            turnstile_required=quota_config.turnstile_secret is not None,
        )
    except QuotaStoreError:
        raise HTTPException(status_code=503, detail=QUOTA_UNAVAILABLE_DETAIL) from None


@router.post("/investigate")
async def investigate_live(
    request: Request,
    body: LiveInvestigateRequest,
    tools_provider: LiveToolsProviderDep,
    lookup_provider: LiveLookupProviderDep,
    options: LiveOptionsDep,
    runner: LiveRunnerDep,
    quota_config: LiveQuotaConfigDep,
    quota_store: LiveQuotaStoreDep,
    concurrency: LiveConcurrencyDep,
    turnstile_verifier: TurnstileVerifierDep,
) -> StreamingResponse:
    """Run one vetted synthetic alert through the read-only demo pipeline and stream SSE."""
    require_allowed_case(body)

    client_ip = extract_client_ip(request, trust_proxy_headers=quota_config.trust_proxy_headers)
    if quota_config.turnstile_secret is not None:
        verified = await turnstile_verifier(
            body.turnstile_token,
            quota_config.turnstile_secret,
            normalize_ip(client_ip),
        )
        if not verified:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "turnstile_failed",
                    "message": TURNSTILE_FAILED_DETAIL,
                },
            )

    require_model_ready(options)
    tools = tools_provider()
    lookup_factory = lookup_provider()

    if not await concurrency.try_acquire():
        raise HTTPException(
            status_code=429,
            detail={
                "code": "busy",
                "message": BUSY_DETAIL,
                "reset_at": None,
            },
            headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
        )

    effective_invite = _invite_from_request(body.invite_code, request)
    subject_key, is_vip, daily_limit = resolve_quota_subject(
        client_ip,
        effective_invite,
        quota_config,
    )
    try:
        reservation = await quota_store.reserve(
            subject_key=subject_key,
            daily_limit=daily_limit,
            global_limit=quota_config.global_daily_limit,
            is_vip=is_vip,
        )
    except QuotaDenied as exc:
        with anyio.CancelScope(shield=True):
            await concurrency.release()
        raise HTTPException(
            status_code=429,
            detail={
                "code": exc.code,
                "message": exc.message,
                "reset_at": exc.reset_at,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    except QuotaStoreError:
        with anyio.CancelScope(shield=True):
            await concurrency.release()
        raise HTTPException(status_code=503, detail=QUOTA_UNAVAILABLE_DETAIL) from None
    except BaseException:
        with anyio.CancelScope(shield=True):
            await concurrency.release()
        raise

    queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
    maker_profile = options.maker_profile
    reviewer_profile = options.reviewer_profile if body.include_reviewer else None
    tracer = LiveEventTracer(queue, fallback_on_error=True)
    model_called = False
    worker_cancelled = False
    refunded = False
    slot_released = False

    async def _finalize() -> None:
        nonlocal model_called, refunded, slot_released
        with anyio.CancelScope(shield=True):
            try:
                if tracer.model_calls > 0:
                    model_called = True
                if not model_called and not worker_cancelled and not refunded:
                    refunded = True
                    try:
                        await quota_store.refund(reservation)
                    except QuotaStoreError as exc:
                        print(
                            f"warning: live quota refund failed ({type(exc).__name__})",
                            file=sys.stderr,
                        )
            finally:
                if not slot_released:
                    slot_released = True
                    await concurrency.release()

    async def _worker() -> None:
        nonlocal model_called, worker_cancelled
        try:
            queue.put_nowait(
                StartedEvent(
                    alert_id=tracer.clean_text(body.alert_id),
                    maker_profile=tracer.clean_text(maker_profile),
                    reviewer_profile=tracer.clean_optional_text(reviewer_profile),
                )
            )
            result = await runner(
                body.alert_id,
                database_url="",
                profile_name=maker_profile,
                reviewer_profile_name=reviewer_profile,
                adapter=options.adapter,
                reviewer_adapter=options.reviewer_adapter,
                tool_session=tools,
                lookup_factory=lookup_factory,
                review=body.include_reviewer,
                reviewer_fallback_on_error=True,
                tracer=tracer,
                sample_routine=1.0,
                on_dossier=tracer.handle_dossier,
            )
            if (
                tracer.model_calls > 0
                or result.totals.total_tokens > 0
                or len(result.trace.model_calls) > 0
                or (result.review is not None and result.review.totals.total_tokens > 0)
            ):
                model_called = True
            queue.put_nowait(
                build_complete_event(
                    result,
                    tracer=tracer,
                    maker_profile=maker_profile,
                    reviewer_profile=reviewer_profile,
                )
            )
        except asyncio.CancelledError:
            if tracer.model_calls > 0:
                model_called = True
            worker_cancelled = True
            raise
        except Exception as exc:
            if tracer.model_calls > 0:
                model_called = True
            print(
                f"error: live investigation {body.alert_id} failed ({type(exc).__name__})",
                file=sys.stderr,
            )
            queue.put_nowait(
                ErrorEvent(
                    code="internal_error",
                    message="the live investigation failed unexpectedly",
                )
            )
        finally:
            queue.put_nowait(None)

    async def _event_stream() -> AsyncIterator[str]:
        nonlocal worker_cancelled
        task: asyncio.Task[None] = asyncio.create_task(_worker())
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(
                        queue.get(),
                        timeout=options.heartbeat_seconds,
                    )
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                yield format_sse(item)
        finally:
            with anyio.move_on_after(WORKER_CANCEL_TIMEOUT_SECONDS, shield=True):
                if not task.done():
                    worker_cancelled = True
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await _finalize()

    return _GuardedStreamingResponse(
        _event_stream(),
        on_finish=_finalize,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Demo-Quota-Remaining": str(reservation.remaining_after),
            "X-Demo-Quota-Reset": reservation.reset_at,
        },
    )
