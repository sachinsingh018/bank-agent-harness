"""Pure tests for the live streaming AML endpoints, allowlist, SSE scrubbing, and cancellation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, cast

import anyio
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from apps.api import deps, live
from apps.api.live import LiveCaseRunner, LiveInvestigateRequest, LiveRunOptions
from apps.api.live_cases import LIVE_CASES, get_live_case, is_allowed_live_case
from apps.api.live_quota import (
    ConcurrencyGuard,
    LiveQuotaConfig,
    MemoryQuotaStore,
    verify_turnstile,
)
from apps.api.live_stream import (
    CheckerDoneEvent,
    LiveEvent,
    LiveEventTracer,
    LiveRunTracer,
    _build_review_out,
    _extract_review_details,
)
from apps.api.main import app
from harness.mcp_client import ToolOutcome
from harness.models.openrouter_adapter import API_KEY_ENV as OPENROUTER_API_KEY_ENV
from harness.models.scripted_adapter import ScriptedAdapter, text_response, tool_call_response
from harness.models.types import ModelRequest, ModelResponse, ToolSpec, Usage
from harness.trace import CaseResult, ReviewOutcome
from harness.tracing import Cleaner, RunEnd
from modules.aml.agent.demo import (
    DEFAULT_DEMO_MAKER_PROFILE,
    DEFAULT_DEMO_REVIEWER_PROFILE,
    run_aml_demo_case,
)
from modules.aml.agent.dossier import PrefetchedDossier
from modules.aml.agent.lookup import TransferView
from modules.aml.agent.models import REVIEW_TOOL_NAME, SUBMIT_TOOL_NAME
from modules.aml.agent.spec import DEMO_TOOLS

ALERT_ID = "AL-0679023ed0bc"
ANCHOR = {"bank": 7675, "acct": "8093BA230"}
ALERT_PEER = {"bank": 3698, "acct": "808222DA0"}
FOUND_PEER = {"bank": 9999, "acct": "80NEWACCT"}


def _ok(data: dict[str, Any]) -> ToolOutcome:
    content = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return ToolOutcome(
        ok=True,
        content=content,
        error_code=None,
        duration_ms=2,
        size=len(content),
        truncated=False,
    )


class _FakeAmlTools:
    def __init__(self, *, summary: str | None = None, missing_alert: bool = False) -> None:
        self.tools = [
            ToolSpec(name=name, description="d", input_schema={"type": "object"})
            for name in sorted(DEMO_TOOLS)
        ]
        self._summary = summary or "Account 7675/8093BA230 sent to 1 account."
        self._missing_alert = missing_alert
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, arguments))
        if name == "get_alert":
            if self._missing_alert:
                content = json.dumps({"code": "not_found", "message": "alert not found"})
                return ToolOutcome(
                    ok=False,
                    content=content,
                    error_code="not_found",
                    duration_ms=1,
                    size=len(content),
                    truncated=False,
                )
            return _ok(
                {
                    "alert_id": ALERT_ID,
                    "detector": "fan-out",
                    "summary": self._summary,
                    "anchor": ANCHOR,
                    "txn_count": 1,
                    "account_count": 2,
                    "window_start": "2022-09-06T17:24:00",
                    "window_end": "2022-09-08T19:48:00",
                    "transfers": {
                        "items": [
                            {
                                "txn_id": 101,
                                "from_account": ANCHOR,
                                "to_account": ALERT_PEER,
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
            return _ok({"detector": "fan-out", "meaning": "One account pays many accounts."})
        if name == "get_account":
            return _ok({"account": ANCHOR, "transfers_out": 5, "transfers_in": 1})
        if name == "get_counterparties":
            return _ok({"account": ANCHOR, "items": []})
        if name == "get_transaction_graph":
            return _ok(
                {
                    "root": ANCHOR,
                    "nodes": [{"account": ANCHOR}, {"account": FOUND_PEER}],
                    "edges": [
                        {
                            "txn_id": 202,
                            "from_account": ALERT_PEER,
                            "to_account": FOUND_PEER,
                            "amount_paid": {"value": "250.00", "currency": "US Dollar"},
                            "amount_received": {"value": "250.00", "currency": "US Dollar"},
                        }
                    ],
                    "total_nodes_found": 2,
                    "total_edges_found": 1,
                }
            )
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
            ),
            202: TransferView(
                txn_id=202,
                paid=Decimal("250.00"),
                paid_currency="US Dollar",
                received=Decimal("250.00"),
                received_currency="US Dollar",
            ),
        }
        return {i: table[i] for i in txn_ids if i in table}

    def alert_txn_ids(self, alert_id: str) -> frozenset[int] | None:
        return frozenset({101}) if alert_id == ALERT_ID else None


def _findings_payload(
    recommendation: str,
    *,
    narrative: str = "Verified finding based on dossier.",
    statement: str = "Transfer 101 paid 500.00 US Dollar.",
) -> dict[str, Any]:
    return {
        "alert_id": ALERT_ID,
        "recommendation": recommendation,
        "confidence": 0.8 if recommendation == "escalate" else 0.2,
        "typology": "FAN-OUT" if recommendation == "escalate" else "NONE",
        "narrative": narrative,
        "claims": [
            {
                "statement": statement,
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
        "figures": [
            {
                "kind": "sum",
                "value": "500.00",
                "currency": "US Dollar",
                "side": "paid",
                "txn_ids": [101],
            }
        ],
    }


def _parse_sse(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.split("\n\n"):
        lines = [line for line in block.splitlines() if line and not line.startswith(":")]
        if not lines:
            continue
        event_name = ""
        data_parts: list[str] = []
        for line in lines:
            if line.startswith("event: "):
                event_name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data_parts.append(line.removeprefix("data: "))
        if event_name:
            events.append((event_name, json.loads("\n".join(data_parts))))
    return events


@contextmanager
def _live_client(
    *,
    tools: _FakeAmlTools,
    adapter: ScriptedAdapter,
    heartbeat_seconds: float = 0.2,
    runner: LiveCaseRunner | None = None,
) -> Iterator[TestClient]:
    options = LiveRunOptions(
        maker_profile="scripted",
        reviewer_profile="scripted",
        adapter=adapter,
        heartbeat_seconds=heartbeat_seconds,
    )
    quota_config = LiveQuotaConfig(
        ip_daily_limit=10,
        vip_daily_limit=20,
        global_daily_limit=100,
        max_concurrent=4,
        ip_salt="test-live-salt",
        turnstile_secret=None,
    )
    quota_store = MemoryQuotaStore()
    concurrency = ConcurrencyGuard(quota_config.max_concurrent)
    overrides: dict[Any, Any] = {
        live.get_live_tools_provider: lambda: (lambda: tools),
        live.get_live_lookup_provider: lambda: (lambda: _FakeLookup),
        live.get_live_run_options: lambda: options,
        live.get_live_quota_config: lambda: quota_config,
        live.get_live_quota_store: lambda: quota_store,
        live.get_live_concurrency_guard: lambda: concurrency,
        live.get_turnstile_verifier: lambda: verify_turnstile,
    }
    if runner is not None:
        overrides[live.get_live_runner] = lambda: runner
    previous = dict(app.dependency_overrides)
    app.dependency_overrides.update(overrides)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def test_get_live_cases_needs_no_db_or_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client = TestClient(app)
    resp = client.get("/api/live/cases")
    assert resp.status_code == 200
    data = resp.json()
    assert data["maker_profile"] == DEFAULT_DEMO_MAKER_PROFILE
    assert data["reviewer_profile"] == DEFAULT_DEMO_REVIEWER_PROFILE
    assert len(data["items"]) == 8
    assert [item["alert_id"] for item in data["items"]] == [c.alert_id for c in LIVE_CASES]
    assert is_allowed_live_case(ALERT_ID)
    assert not is_allowed_live_case("AL-ffffffffffff")
    card = get_live_case(ALERT_ID)
    assert card is not None and card.detector == "fan-out"
    assert get_live_case("AL-ffffffffffff") is None


def test_investigate_rejects_disallowed_alert_before_db_and_invalid_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv(OPENROUTER_API_KEY_ENV, raising=False)
    live._live_tools.cache_clear()
    client = TestClient(app)
    try:
        # Schema errors must always return 422 before allowlist, API key, or DB checks.
        extra_field = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "extra": True},
        )
        assert extra_field.status_code == 422

        missing_id = client.post("/api/live/investigate", json={})
        assert missing_id.status_code == 422

        wrong_type = client.post("/api/live/investigate", json={"alert_id": 123})
        assert wrong_type.status_code == 422

        malformed_json = client.post(
            "/api/live/investigate",
            content="{not-json",
            headers={"content-type": "application/json"},
        )
        assert malformed_json.status_code == 422

        # Disallowed alert_id must return 400 before API key or DB checks.
        rejected = client.post("/api/live/investigate", json={"alert_id": "AL-ffffffffffff"})
        assert rejected.status_code == 400
        assert rejected.json() == {"detail": live.NOT_ALLOWED_DETAIL}
    finally:
        live._live_tools.cache_clear()


def test_investigate_returns_503_when_openrouter_api_key_missing_before_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv(OPENROUTER_API_KEY_ENV, raising=False)
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    live._live_tools.cache_clear()
    live._cached_live_quota_config.cache_clear()
    db_calls = 0

    def _spy_tools() -> _FakeAmlTools:
        nonlocal db_calls
        db_calls += 1
        return _FakeAmlTools()

    previous = dict(app.dependency_overrides)
    app.dependency_overrides[live.get_live_tools_provider] = lambda: _spy_tools
    try:
        client = TestClient(app)
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
        assert resp.status_code == 503
        assert resp.json() == {"detail": live.MODEL_NOT_CONFIGURED}
        assert db_calls == 0

        # Once API key is present, DB readiness check runs and returns 503 when unset.
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        monkeypatch.setenv(OPENROUTER_API_KEY_ENV, "sk-or-test-key-present")
        db_resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
        assert db_resp.status_code == 503
        assert db_resp.json() == {"detail": deps.NOT_CONFIGURED}
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        live._live_tools.cache_clear()
        live._cached_live_quota_config.cache_clear()


def test_get_live_tools_enforces_remote_database_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    remote = "postgresql+psycopg://user:pw@example.invalid:5432/aml"
    monkeypatch.setenv("DATABASE_URL", remote)
    monkeypatch.delenv(deps.ALLOW_REMOTE_ENV, raising=False)
    live._live_tools.cache_clear()
    try:
        with pytest.raises(HTTPException) as info:
            live.get_live_tools()
        assert info.value.status_code == 503
        assert info.value.detail == deps.NOT_CONFIGURED
        assert "example.invalid" not in str(info.value.detail)

        monkeypatch.delenv("DATABASE_URL", raising=False)
        with pytest.raises(HTTPException) as unset_info:
            live.get_live_tools()
        assert unset_info.value.status_code == 503
    finally:
        live._live_tools.cache_clear()


def test_sse_stream_close_case_with_incremental_graph_and_approved_checker() -> None:
    adapter = ScriptedAdapter(
        [
            tool_call_response(
                [("get_transaction_graph", {"bank": 7675, "acct": "8093BA230", "hops": 1})]
            ),
            tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]),
            tool_call_response(
                [
                    (
                        REVIEW_TOOL_NAME,
                        {
                            "verdict": "approve",
                            "reasons": ["Evidence matches prefetched dossier."],
                            "concerns": [],
                            "confidence": 0.9,
                        },
                    )
                ]
            ),
        ]
    )
    with _live_client(tools=_FakeAmlTools(), adapter=adapter) as client:
        resp = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "include_reviewer": True},
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    assert "\u2014" not in resp.text

    events = _parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names[0] == "started"
    assert names[1] == "dossier_loaded"
    assert "checker_started" in names
    assert "checker_done" in names
    assert names[-1] == "complete"

    dossier_payload = events[1][1]
    assert dossier_payload["alert"]["alert_id"] == ALERT_ID
    assert dossier_payload["seen_txn_count"] == 1
    assert len(dossier_payload["graph"]["nodes"]) == 2

    tool_results = [p for n, p in events if n == "step" and p["kind"] == "tool_result"]
    assert len(tool_results) == 1
    assert tool_results[0]["phase"] == "maker"
    assert tool_results[0]["tool"] == "get_transaction_graph"
    assert tool_results[0]["ok"] is True
    assert tool_results[0]["txn_ids"] == [202]
    found_nodes = {node["id"]: node for node in tool_results[0]["graph"]["nodes"]}
    assert "9999/80NEWACCT" in found_nodes
    assert found_nodes["9999/80NEWACCT"]["role"] == "found"

    verifier_events = [p for n, p in events if n == "verifiers"]
    assert [v["phase"] for v in verifier_events] == ["maker", "reviewer"]
    assert all(v["passed"] for v in verifier_events)

    checker_done = next(p for n, p in events if n == "checker_done")
    assert checker_done["verdict"] == "approve"
    assert checker_done["fallback_used"] is False
    assert checker_done["reasons"] == ["Evidence matches prefetched dossier."]
    assert checker_done["confidence"] == 0.9

    complete = events[-1][1]
    assert complete["case_id"] == ALERT_ID
    assert complete["status"] == "proposed"
    assert complete["reason"] is None
    assert complete["recommendation"] == "close"
    assert complete["tool_steps"] == 1
    assert len(complete["claims"]) == 1
    assert len(complete["figures"]) == 1
    assert complete["review"]["verdict"] == "approve"
    assert complete["review"]["fallback_used"] is False


def test_sse_stream_escalate_case_skips_checker() -> None:
    adapter = ScriptedAdapter(
        [tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("escalate"))])]
    )
    with _live_client(tools=_FakeAmlTools(), adapter=adapter) as client:
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    names = [name for name, _ in events]
    assert names == ["started", "dossier_loaded", "step", "verifiers", "complete"]
    assert "checker_started" not in names
    assert "checker_done" not in names

    complete = events[-1][1]
    assert complete["status"] == "proposed"
    assert complete["recommendation"] == "escalate"
    assert complete["review"] is None


def test_sse_stream_checker_fallback_on_limit_output_and_model_error() -> None:
    limit_adapter = ScriptedAdapter(
        [
            tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]),
            text_response("thinking...", stop_reason="max_tokens"),
        ]
    )
    with _live_client(tools=_FakeAmlTools(), adapter=limit_adapter) as client:
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    checker_done = next(p for n, p in events if n == "checker_done")
    assert checker_done["verdict"] is None
    assert checker_done["failure_reason"] == "limit_output"
    assert checker_done["fallback_used"] is True
    complete = events[-1][1]
    assert complete["status"] == "proposed"
    assert complete["reason"] is None
    assert complete["review"]["fallback_used"] is True
    assert complete["review"]["failure_reason"] == "limit_output"

    def _boom(req: ModelRequest) -> ModelResponse:
        del req
        raise RuntimeError("upstream 429")

    error_adapter = ScriptedAdapter(
        [tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("close"))]), _boom]
    )
    with _live_client(tools=_FakeAmlTools(), adapter=error_adapter) as client:
        err_resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert err_resp.status_code == 200
    err_events = _parse_sse(err_resp.text)
    err_checker = next(p for n, p in err_events if n == "checker_done")
    assert err_checker["failure_reason"] == "model_error"
    assert err_checker["fallback_used"] is True
    err_complete = err_events[-1][1]
    assert err_complete["status"] == "proposed"
    assert err_complete["review"]["fallback_used"] is True
    assert err_complete["review"]["failure_reason"] == "model_error"


def test_sse_stream_early_prefetch_tool_failure_emits_terminal_complete() -> None:
    adapter = ScriptedAdapter([])
    tools = _FakeAmlTools(missing_alert=True)
    with _live_client(tools=tools, adapter=adapter) as client:
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [name for name, _ in events] == ["started", "complete"]
    assert len(adapter.requests) == 0
    complete = events[-1][1]
    assert complete["status"] == "human_review"
    assert complete["reason"] == "tool_failure"
    assert complete["recommendation"] is None


def test_sse_stream_scrubs_secrets_and_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_key = "sk-or-super-secret-value-999999"
    secret_db = "postgresql+psycopg://u:secretpass999@db.example.invalid:5432/aml"
    leaked_url = "https://secret.example.invalid/token?x=1"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret_key)
    monkeypatch.setenv("DATABASE_URL", secret_db)

    adapter = ScriptedAdapter(
        [
            tool_call_response(
                [
                    (
                        SUBMIT_TOOL_NAME,
                        _findings_payload(
                            "close",
                            narrative=f"Key {secret_key} fetched from {leaked_url}.",
                            statement=f"Transfer 101 saw {secret_key} and {leaked_url}.",
                        ),
                    )
                ]
            ),
            tool_call_response(
                [
                    (
                        REVIEW_TOOL_NAME,
                        {
                            "verdict": "approve",
                            "reasons": [f"Checked {secret_key} at {leaked_url}."],
                            "concerns": [
                                {
                                    "claim_index": 0,
                                    "issue": f"Database leak {secret_db} seen.",
                                }
                            ],
                            "confidence": 0.85,
                        },
                    )
                ]
            ),
        ]
    )
    tools = _FakeAmlTools(
        summary=f"Alert summary leaking {secret_key}, {secret_db}, and {leaked_url}."
    )
    with _live_client(tools=tools, adapter=adapter) as client:
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert resp.status_code == 200
    raw = resp.text
    assert secret_key not in raw
    assert "secretpass999" not in raw
    assert "db.example.invalid" not in raw
    assert leaked_url not in raw
    assert "[redacted]" in raw
    assert "[url]" in raw

    events = _parse_sse(raw)
    checker_done = next(p for n, p in events if n == "checker_done")
    assert checker_done["concerns"] == ["Database leak [redacted] seen."]
    complete = events[-1][1]
    assert complete["review"]["concerns"] == ["Database leak [redacted] seen."]


def test_extract_review_details_coerces_confidence_and_scrubs_failure_reason() -> None:
    secret_url = "https://internal.example.invalid/trace"
    clean = Cleaner({"OPENROUTER_API_KEY": "sk-or-secret-token-123"})

    _, _, num_conf = _extract_review_details({"confidence": "0.9"}, clean)
    assert num_conf == pytest.approx(0.9)
    _, _, float_conf = _extract_review_details({"confidence": 0.75}, clean)
    assert float_conf == pytest.approx(0.75)
    for bad in ("nan", "inf", "-inf", "not-a-number", True, False, None):
        _, _, parsed = _extract_review_details({"confidence": bad}, clean)
        assert parsed is None

    queue: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
    tracer = LiveEventTracer(queue, env={"OPENROUTER_API_KEY": "sk-or-secret-token-123"})
    reviewer = LiveRunTracer(tracer, phase="reviewer")
    reviewer.end(
        RunEnd(
            status="human_review",
            reason=f"failed sk-or-secret-token-123 at {secret_url}",
            totals=Usage(input_tokens=0, output_tokens=0),
            cost_usd="0",
            tool_steps=0,
            wall_ms=10,
        )
    )
    event = queue.get_nowait()
    assert isinstance(event, CheckerDoneEvent)
    assert event.failure_reason == "failed [redacted] at [url]"

    review = ReviewOutcome.model_construct(
        verdict=None,
        failure_reason=f"err sk-or-secret-token-123 {secret_url}",
        review=None,
        verifier_results=[],
        profile="scripted",
        provider="scripted",
        model="scripted",
        prompt_version="v1",
        prompt_sha256="abc",
        totals=Usage(input_tokens=0, output_tokens=0),
        cost_usd="0",
        tool_steps=0,
        wall_ms=12,
        trace=None,
    )
    result = CaseResult.model_construct(
        case_id=ALERT_ID,
        status="human_review",
        reason="reviewer_failed",
        findings=None,
        verifier_results=[],
        totals=Usage(input_tokens=0, output_tokens=0),
        cost_usd="0",
        tool_steps=0,
        wall_ms=12,
        trace=None,
        review=review,
        review_required=True,
    )
    review_out = _build_review_out(review, result=result, clean=clean)
    assert review_out is not None
    assert review_out.failure_reason == "err [redacted] [url]"


def test_sse_stream_emits_generic_error_when_runner_raises() -> None:
    async def _exploding_runner(alert_id: str, **kwargs: Any) -> CaseResult:
        del alert_id, kwargs
        raise RuntimeError("secret https://internal.example.invalid/boom")

    with _live_client(
        tools=_FakeAmlTools(),
        adapter=ScriptedAdapter([]),
        runner=cast(LiveCaseRunner, _exploding_runner),
    ) as client:
        resp = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [name for name, _ in events] == ["started", "error"]
    assert "internal.example.invalid" not in resp.text
    assert events[-1][1]["code"] == "internal_error"


def test_live_stream_cancels_worker_task_on_disconnect() -> None:
    class _DisconnectRequest:
        def __init__(self) -> None:
            self.disconnected = False

        async def is_disconnected(self) -> bool:
            return self.disconnected

    async def _run() -> None:
        runner_started = asyncio.Event()
        runner_cancelled = asyncio.Event()

        async def _slow_runner(alert_id: str, **kwargs: Any) -> CaseResult:
            del alert_id, kwargs
            runner_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                runner_cancelled.set()
                raise
            raise AssertionError("unreachable")

        req = _DisconnectRequest()
        body = LiveInvestigateRequest(alert_id=ALERT_ID, include_reviewer=True)
        options = LiveRunOptions(
            maker_profile="scripted",
            reviewer_profile="scripted",
            heartbeat_seconds=0.02,
        )
        guard = ConcurrencyGuard(2)
        response = await live.investigate_live(
            cast(Request, req),
            body,
            lambda: _FakeAmlTools(),
            lambda: _FakeLookup,
            options,
            cast(LiveCaseRunner, _slow_runner),
            LiveQuotaConfig(ip_salt="test-live-salt"),
            MemoryQuotaStore(),
            guard,
            verify_turnstile,
        )
        chunks: list[str] = []
        async for chunk in response.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            chunks.append(text)
            if "event: started" in text:
                await asyncio.wait_for(runner_started.wait(), timeout=1.0)
            if ": keepalive" in text:
                req.disconnected = True
        assert any("event: started" in c for c in chunks)
        assert any(": keepalive" in c for c in chunks)
        assert runner_cancelled.is_set()
        assert guard.active == 0

    asyncio.run(_run())


def test_live_stream_shields_worker_cancellation_on_anyio_cancel() -> None:
    class _ConnectedRequest:
        async def is_disconnected(self) -> bool:
            return False

    async def _run() -> None:
        started_seen = asyncio.Event()
        runner_started = asyncio.Event()
        cleanup_finished = asyncio.Event()

        async def _slow_cleanup_runner(alert_id: str, **kwargs: Any) -> CaseResult:
            del alert_id, kwargs
            runner_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                cleanup_finished.set()
                raise
            raise AssertionError("unreachable")

        body = LiveInvestigateRequest(alert_id=ALERT_ID, include_reviewer=True)
        options = LiveRunOptions(
            maker_profile="scripted",
            reviewer_profile="scripted",
            heartbeat_seconds=1.0,
        )
        guard = ConcurrencyGuard(2)
        response = await live.investigate_live(
            cast(Request, _ConnectedRequest()),
            body,
            lambda: _FakeAmlTools(),
            lambda: _FakeLookup,
            options,
            cast(LiveCaseRunner, _slow_cleanup_runner),
            LiveQuotaConfig(ip_salt="test-live-salt"),
            MemoryQuotaStore(),
            guard,
            verify_turnstile,
        )

        async with anyio.create_task_group() as tg:

            async def _stream_consumer() -> None:
                async for chunk in response.body_iterator:
                    text = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                    if "event: started" in text:
                        started_seen.set()

            async def _disconnect_watcher() -> None:
                await asyncio.wait_for(started_seen.wait(), timeout=1.0)
                await asyncio.wait_for(runner_started.wait(), timeout=1.0)
                await asyncio.sleep(0.02)
                tg.cancel_scope.cancel()

            tg.start_soon(_stream_consumer)
            tg.start_soon(_disconnect_watcher)

        assert cleanup_finished.is_set()
        assert guard.active == 0

    anyio.run(_run)


def test_on_dossier_callback_invoked_and_exceptions_swallowed() -> None:
    seen: list[PrefetchedDossier] = []

    def _capture_and_fail(dossier: PrefetchedDossier) -> None:
        seen.append(dossier)
        raise RuntimeError("callback bug")

    adapter = ScriptedAdapter(
        [tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("escalate"))])]
    )
    result = asyncio.run(
        run_aml_demo_case(
            ALERT_ID,
            database_url="unused",
            profile_name="scripted",
            reviewer_profile_name="scripted",
            adapter=adapter,
            tool_session=_FakeAmlTools(),
            lookup_factory=_FakeLookup,
            on_dossier=_capture_and_fail,
        )
    )
    assert len(seen) == 1 and seen[0].alert_id == ALERT_ID and seen[0].ok
    assert result.status == "proposed"
