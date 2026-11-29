"""Pure tests for Phase 3 live demo quota, concurrency guard, Turnstile, and Upstash store."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from apps.api import live
from apps.api.live import LiveCaseRunner, LiveInvestigateRequest, LiveRunOptions
from apps.api.live_quota import (
    ConcurrencyGuard,
    LiveQuotaConfig,
    MemoryQuotaStore,
    QuotaDenied,
    QuotaReservation,
    QuotaStatus,
    QuotaStore,
    QuotaStoreError,
    TurnstileVerifier,
    UpstashRestQuotaStore,
    build_quota_store_from_env,
    extract_client_ip,
    hash_client_ip,
    is_vip_code,
    load_live_quota_config,
    verify_turnstile,
)
from apps.api.main import app
from apps.api.test_live import (
    ALERT_ID,
    _FakeAmlTools,
    _FakeLookup,
    _findings_payload,
    _parse_sse,
)
from harness.models.scripted_adapter import ScriptedAdapter, tool_call_response
from harness.models.types import Message, ModelRequest, TextBlock, Usage
from harness.trace import CaseResult, ModelCallRecord
from harness.tracing import Cleaner, TraceMeta
from modules.aml.agent.models import SUBMIT_TOOL_NAME

FIXED_NOW = datetime(2026, 11, 28, 15, 30, 0, tzinfo=UTC)
EXPECTED_RESET = "2026-11-29T00:00:00Z"


def _fixed_clock() -> datetime:
    return FIXED_NOW


def _escalate_adapter(count: int = 4) -> ScriptedAdapter:
    return ScriptedAdapter(
        [
            tool_call_response([(SUBMIT_TOOL_NAME, _findings_payload("escalate"))])
            for _ in range(count)
        ]
    )


@contextmanager
def _quota_client(
    *,
    config: LiveQuotaConfig | None = None,
    store: QuotaStore | None = None,
    concurrency: ConcurrencyGuard | None = None,
    turnstile_verifier: TurnstileVerifier | None = None,
    tools: _FakeAmlTools | None = None,
    adapter: ScriptedAdapter | None = None,
    runner: LiveCaseRunner | None = None,
) -> Iterator[tuple[TestClient, QuotaStore, ConcurrencyGuard]]:
    cfg = config or LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=3,
        global_daily_limit=10,
        max_concurrent=2,
        ip_salt="unit-test-salt-value",
        vip_codes=("VIP-ALPHA", "VIP-BETA"),
        turnstile_secret=None,
    )
    active_store: QuotaStore = store if store is not None else MemoryQuotaStore(clock=_fixed_clock)
    active_guard = concurrency if concurrency is not None else ConcurrencyGuard(cfg.max_concurrent)
    active_verifier: TurnstileVerifier = (
        turnstile_verifier if turnstile_verifier is not None else verify_turnstile
    )
    active_tools = tools if tools is not None else _FakeAmlTools()
    active_adapter = adapter if adapter is not None else _escalate_adapter()
    options = LiveRunOptions(
        maker_profile="scripted",
        reviewer_profile="scripted",
        adapter=active_adapter,
        heartbeat_seconds=0.05,
    )
    overrides: dict[Any, Any] = {
        live.get_live_tools_provider: lambda: lambda: active_tools,
        live.get_live_lookup_provider: lambda: lambda: _FakeLookup,
        live.get_live_run_options: lambda: options,
        live.get_live_quota_config: lambda: cfg,
        live.get_live_quota_store: lambda: active_store,
        live.get_live_concurrency_guard: lambda: active_guard,
        live.get_turnstile_verifier: lambda: active_verifier,
    }
    if runner is not None:
        overrides[live.get_live_runner] = lambda: runner
    previous = dict(app.dependency_overrides)
    app.dependency_overrides.update(overrides)
    try:
        yield TestClient(app), active_store, active_guard
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def test_get_live_quota_public_vs_vip_turnstile_and_durable_flags() -> None:
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=10,
        global_daily_limit=30,
        max_concurrent=2,
        ip_salt="salt-abc",
        vip_codes=("VIP-2026",),
        turnstile_secret="ts-secret-value",
    )
    with _quota_client(config=cfg) as (client, _, _):
        pub_1 = client.get("/api/live/quota", headers={"X-Forwarded-For": "203.0.113.10"})
        pub_2 = client.get("/api/live/quota", headers={"X-Forwarded-For": "203.0.113.10"})
        vip_query = client.get(
            "/api/live/quota",
            params={"invite_code": "VIP-2026"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        vip_header = client.get(
            "/api/live/quota",
            headers={
                "X-Forwarded-For": "203.0.113.10",
                "X-Demo-Invite": "VIP-2026",
            },
        )
        bad_vip = client.get(
            "/api/live/quota",
            params={"invite_code": "WRONG-CODE"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )

    assert pub_1.status_code == 200
    assert pub_1.json() == {
        "remaining_today": 1,
        "daily_limit": 1,
        "global_remaining": 30,
        "global_limit": 30,
        "reset_at": EXPECTED_RESET,
        "is_vip": False,
        "turnstile_required": True,
        "durable_store": False,
    }
    # Repeated quota reads never consume quota.
    assert pub_2.json() == pub_1.json()

    assert vip_query.status_code == 200
    assert vip_query.json()["is_vip"] is True
    assert vip_query.json()["daily_limit"] == 10
    assert vip_query.json()["remaining_today"] == 10
    assert vip_header.json() == vip_query.json()

    assert bad_vip.status_code == 200
    assert bad_vip.json()["is_vip"] is False
    assert bad_vip.json()["daily_limit"] == 1


def test_ip_daily_limit_and_independent_ips_and_privacy() -> None:
    store = MemoryQuotaStore(clock=_fixed_clock)
    ip_a = "198.51.100.42"
    ip_b = "203.0.113.99"

    with _quota_client(store=store) as (client, _, guard):
        first = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip_a},
        )
        second = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip_a},
        )
        other_ip = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip_b},
        )

    assert first.status_code == 200
    assert first.headers["x-demo-quota-remaining"] == "0"
    assert first.headers["x-demo-quota-reset"] == EXPECTED_RESET
    assert [name for name, _ in _parse_sse(first.text)][-1] == "complete"

    assert second.status_code == 429
    assert int(second.headers["retry-after"]) > 0
    detail = second.json()["detail"]
    assert detail["code"] == "ip_limit"
    assert detail["reset_at"] == EXPECTED_RESET

    assert other_ip.status_code == 200
    assert other_ip.headers["x-demo-quota-remaining"] == "0"
    assert guard.active == 0

    # Raw IP addresses must never appear in stored keys.
    stored_keys = store.snapshot_keys()
    assert len(stored_keys) == 2
    for key in stored_keys:
        assert ip_a not in key
        assert ip_b not in key


def test_global_daily_cap_returns_429_across_different_ips() -> None:
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=5,
        global_daily_limit=2,
        max_concurrent=2,
        ip_salt="global-cap-salt",
    )
    with _quota_client(config=cfg) as (client, _, _):
        r1 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"X-Real-IP": "198.51.100.1"},
        )
        r2 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"X-Real-IP": "198.51.100.2"},
        )
        r3 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"X-Real-IP": "198.51.100.3"},
        )
        status_after = client.get("/api/live/quota", headers={"X-Real-IP": "198.51.100.3"})

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) > 0
    assert r3.json()["detail"]["code"] == "global_limit"
    assert r3.json()["detail"]["reset_at"] == EXPECTED_RESET
    assert status_after.json()["global_remaining"] == 0
    assert status_after.json()["remaining_today"] == 0


def test_vip_invite_code_grants_higher_limit_and_invalid_code_falls_back() -> None:
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=2,
        global_daily_limit=10,
        max_concurrent=2,
        ip_salt="vip-salt",
        vip_codes=("SECRET-VIP-1",),
    )
    store = MemoryQuotaStore(clock=_fixed_clock)
    with _quota_client(config=cfg, store=store) as (client, _, _):
        vip_1 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "invite_code": "SECRET-VIP-1"},
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        vip_2 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "invite_code": "SECRET-VIP-1"},
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        vip_3 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "invite_code": "SECRET-VIP-1"},
            headers={"X-Forwarded-For": "203.0.113.5"},
        )

        # Invalid invite code falls back to the public IP daily limit (1).
        bad_1 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "invite_code": "NOT-A-VIP"},
            headers={"X-Forwarded-For": "203.0.113.6"},
        )
        bad_2 = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "invite_code": "NOT-A-VIP"},
            headers={"X-Forwarded-For": "203.0.113.6"},
        )

    assert vip_1.status_code == 200
    assert vip_1.headers["x-demo-quota-remaining"] == "1"
    assert vip_2.status_code == 200
    assert vip_2.headers["x-demo-quota-remaining"] == "0"
    assert vip_3.status_code == 429
    assert vip_3.json()["detail"]["code"] == "ip_limit"

    assert bad_1.status_code == 200
    assert bad_1.headers["x-demo-quota-remaining"] == "0"
    assert bad_2.status_code == 429
    assert bad_2.json()["detail"]["code"] == "ip_limit"

    for key in store.snapshot_keys():
        assert "SECRET-VIP-1" not in key
        assert "203.0.113.5" not in key
        assert "203.0.113.6" not in key


def test_concurrency_cap_returns_busy_429_and_releases_after_stream_or_error() -> None:
    async def _run() -> None:
        cfg = LiveQuotaConfig(
            ip_daily_limit=5,
            vip_daily_limit=10,
            global_daily_limit=20,
            max_concurrent=1,
            ip_salt="conc-salt",
        )
        store = MemoryQuotaStore(clock=_fixed_clock)
        guard = ConcurrencyGuard(1)
        gate = asyncio.Event()
        entered = asyncio.Event()

        class _FakeReq:
            def __init__(self, ip: str) -> None:
                self.headers = {"cf-connecting-ip": ip}
                self.client = SimpleNamespace(host=ip)

            async def is_disconnected(self) -> bool:
                return False

        async def _blocking_runner(alert_id: str, **kwargs: Any) -> CaseResult:
            del alert_id, kwargs
            entered.set()
            await gate.wait()
            raise RuntimeError("boom after wait")

        options = LiveRunOptions(
            maker_profile="scripted",
            reviewer_profile="scripted",
            adapter=_escalate_adapter(),
            heartbeat_seconds=0.05,
        )
        resp_1 = await live.investigate_live(
            cast(Request, _FakeReq("198.51.100.10")),
            LiveInvestigateRequest(alert_id=ALERT_ID),
            lambda: _FakeAmlTools(),
            lambda: _FakeLookup,
            options,
            cast(LiveCaseRunner, _blocking_runner),
            cfg,
            store,
            guard,
            verify_turnstile,
        )

        async def _drain() -> list[str]:
            out: list[str] = []
            async for chunk in resp_1.body_iterator:
                out.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk))
            return out

        consumer = asyncio.create_task(_drain())
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert guard.active == 1

        with pytest.raises(HTTPException) as busy_info:
            await live.investigate_live(
                cast(Request, _FakeReq("198.51.100.11")),
                LiveInvestigateRequest(alert_id=ALERT_ID),
                lambda: _FakeAmlTools(),
                lambda: _FakeLookup,
                options,
                cast(LiveCaseRunner, _blocking_runner),
                cfg,
                store,
                guard,
                verify_turnstile,
            )
        assert busy_info.value.status_code == 429
        assert busy_info.value.headers == {"Retry-After": "10"}
        assert cast(Any, busy_info.value.detail) == {
            "code": "busy",
            "message": live.BUSY_DETAIL,
            "reset_at": None,
        }

        # Rejected busy request must not consume quota for IP 2.
        status_ip2 = await store.status(
            subject_key=hash_client_ip("198.51.100.11", cfg.ip_salt),
            daily_limit=cfg.ip_daily_limit,
            global_limit=cfg.global_daily_limit,
            is_vip=False,
            turnstile_required=False,
        )
        assert status_ip2.remaining_today == 5

        gate.set()
        chunks = await consumer
        assert any("event: error" in c for c in chunks)
        assert guard.active == 0

    asyncio.run(_run())


def test_turnstile_enforcement_and_skip_when_unset() -> None:
    calls: list[tuple[str | None, str, str | None]] = []

    async def _fake_verifier(
        token: str | None,
        secret: str,
        remote_ip: str | None = None,
    ) -> bool:
        calls.append((token, secret, remote_ip))
        return token == "valid-token"

    cfg_enabled = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=5,
        global_daily_limit=10,
        max_concurrent=2,
        ip_salt="ts-salt",
        turnstile_secret="ts-secret-123",
    )
    with _quota_client(config=cfg_enabled, turnstile_verifier=_fake_verifier) as (client, _, _):
        missing = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": "203.0.113.20"},
        )
        bad = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "turnstile_token": "bad-token"},
            headers={"CF-Connecting-IP": "203.0.113.20"},
        )
        good = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID, "turnstile_token": "valid-token"},
            headers={"CF-Connecting-IP": "203.0.113.20"},
        )

    assert missing.status_code == 403
    assert missing.json()["detail"]["code"] == "turnstile_failed"
    assert bad.status_code == 403
    assert bad.json()["detail"]["code"] == "turnstile_failed"
    # Rejected Turnstile requests did not consume the visitor's 1 daily run.
    assert good.status_code == 200
    assert calls == [
        (None, "ts-secret-123", "203.0.113.20"),
        ("bad-token", "ts-secret-123", "203.0.113.20"),
        ("valid-token", "ts-secret-123", "203.0.113.20"),
    ]

    # When turnstile_secret is unset, verifier is never called and run succeeds without a token.
    calls.clear()
    cfg_disabled = LiveQuotaConfig(ip_salt="ts-salt", turnstile_secret=None)
    with _quota_client(config=cfg_disabled, turnstile_verifier=_fake_verifier) as (client, _, _):
        ok = client.post("/api/live/investigate", json={"alert_id": ALERT_ID})
    assert ok.status_code == 200
    assert calls == []


def test_pre_model_tool_failure_refunds_quota_while_model_call_does_not() -> None:
    store = MemoryQuotaStore(clock=_fixed_clock)
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=5,
        global_daily_limit=10,
        max_concurrent=2,
        ip_salt="refund-salt",
    )
    ip = "198.51.100.77"

    # First run hits pre-model tool_failure -> must refund the slot.
    with _quota_client(
        config=cfg,
        store=store,
        tools=_FakeAmlTools(missing_alert=True),
        adapter=ScriptedAdapter([]),
    ) as (client, _, guard):
        failed = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip},
        )
        assert failed.status_code == 200
        events = _parse_sse(failed.text)
        assert events[-1][1]["reason"] == "tool_failure"
        assert guard.active == 0

    # Same IP can now run and succeed because the pre-model failure was refunded.
    with _quota_client(
        config=cfg,
        store=store,
        tools=_FakeAmlTools(),
        adapter=_escalate_adapter(),
    ) as (client, _, guard):
        succeeded = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip},
        )
        blocked = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip},
        )
        assert guard.active == 0

    assert succeeded.status_code == 200
    assert [n for n, _ in _parse_sse(succeeded.text)][-1] == "complete"
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "ip_limit"


def test_post_model_exception_does_not_refund_quota() -> None:
    store = MemoryQuotaStore(clock=_fixed_clock)
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=5,
        global_daily_limit=10,
        max_concurrent=2,
        ip_salt="post-model-salt",
    )
    ip = "198.51.100.88"

    async def _explode_after_model(alert_id: str, **kwargs: Any) -> CaseResult:
        tracer = kwargs["tracer"]
        run = tracer.start_case(
            TraceMeta(
                case_id=alert_id,
                module="aml",
                profile="scripted",
                prompt_version="v1",
                prompt_sha256="0" * 64,
            )
        )
        record = ModelCallRecord(
            index=0,
            provider="scripted",
            model="scripted",
            prompt_version="v1",
            prompt_sha256="0" * 64,
            usage=Usage(input_tokens=10, output_tokens=5),
            cost_usd="0.0001",
            latency_ms=5,
            stop_reason="end_turn",
            request_id=None,
        )
        run.model_call(
            record,
            ModelRequest(system="s", messages=[], tools=[], max_output_tokens=10),
            Message(role="assistant", blocks=[TextBlock(text="ok")]),
        )
        raise RuntimeError("boom after model call")

    with _quota_client(
        config=cfg,
        store=store,
        runner=cast(LiveCaseRunner, _explode_after_model),
    ) as (client, _, guard):
        first = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip},
        )
        second = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"CF-Connecting-IP": ip},
        )
        assert guard.active == 0

    assert first.status_code == 200
    assert _parse_sse(first.text)[-1][0] == "error"
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "ip_limit"


def test_upstash_rest_quota_store_status_reserve_refund_and_errors() -> None:
    secret_url = "https://upstash.example.invalid"
    secret_token = "upstash-super-secret-token-999"
    sent_commands: list[list[str]] = []
    auth_headers: list[str] = []
    redis_state: dict[str, int] = {}
    recorded_expire_at: dict[str, int] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        auth_headers.append(request.headers.get("authorization", ""))
        cmd = json.loads(request.content.decode("utf-8"))
        sent_commands.append(cmd)
        op = cmd[0]
        if op == "MGET":
            return httpx.Response(
                200,
                json={"result": [redis_state.get(cmd[1]), redis_state.get(cmd[2])]},
            )
        if op == "EVAL":
            script = cmd[1]
            subj_key, glob_key = cmd[3], cmd[4]
            if "INCR" in script:
                subj_lim = int(cmd[5])
                glob_lim = int(cmd[6])
                exp = int(cmd[7])
                subj = redis_state.get(subj_key, 0)
                glob = redis_state.get(glob_key, 0)
                if subj >= subj_lim:
                    return httpx.Response(200, json={"result": [0, "ip_limit", subj, glob]})
                if glob >= glob_lim:
                    return httpx.Response(200, json={"result": [0, "global_limit", subj, glob]})
                redis_state[subj_key] = subj + 1
                redis_state[glob_key] = glob + 1
                recorded_expire_at[subj_key] = exp
                recorded_expire_at[glob_key] = exp
                return httpx.Response(200, json={"result": [1, "ok", subj + 1, glob + 1]})
            if "DECR" in script:
                subj = max(0, redis_state.get(subj_key, 0) - 1)
                glob = max(0, redis_state.get(glob_key, 0) - 1)
                redis_state[subj_key] = subj
                redis_state[glob_key] = glob
                return httpx.Response(200, json={"result": [subj, glob]})
        return httpx.Response(400, json={"error": "unsupported"})

    async def _run() -> None:
        transport = httpx.MockTransport(_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            store = UpstashRestQuotaStore(
                secret_url,
                secret_token,
                client=client,
                clock=_fixed_clock,
            )
            assert store.durable is True

            initial = await store.status(
                subject_key="subj-1",
                daily_limit=1,
                global_limit=2,
                is_vip=False,
                turnstile_required=True,
            )
            assert initial.remaining_today == 1
            assert initial.global_remaining == 2
            assert initial.durable_store is True
            assert initial.turnstile_required is True
            assert sent_commands[-1][0] == "MGET"

            res_1 = await store.reserve(
                subject_key="subj-1",
                daily_limit=1,
                global_limit=2,
                is_vip=False,
            )
            assert res_1 == QuotaReservation(
                day_key="2026-11-28",
                subject_key="subj-1",
                is_vip=False,
                remaining_after=0,
                daily_limit=1,
                reset_at=EXPECTED_RESET,
            )
            expected_exp = int(datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC).timestamp()) + 60
            assert all(exp == expected_exp for exp in recorded_expire_at.values())

            # Same subject hits ip_limit.
            with pytest.raises(QuotaDenied) as ip_exc:
                await store.reserve(
                    subject_key="subj-1",
                    daily_limit=1,
                    global_limit=2,
                    is_vip=False,
                )
            assert ip_exc.value.code == "ip_limit"
            assert ip_exc.value.reset_at == EXPECTED_RESET

            # Second subject succeeds, third hits global_limit.
            await store.reserve(
                subject_key="subj-2",
                daily_limit=1,
                global_limit=2,
                is_vip=False,
            )
            with pytest.raises(QuotaDenied) as glob_exc:
                await store.reserve(
                    subject_key="subj-3",
                    daily_limit=1,
                    global_limit=2,
                    is_vip=False,
                )
            assert glob_exc.value.code == "global_limit"

            # Refund subj-1 frees both subject and global counts.
            await store.refund(res_1)
            after_refund = await store.status(
                subject_key="subj-1",
                daily_limit=1,
                global_limit=2,
                is_vip=False,
                turnstile_required=False,
            )
            assert after_refund.remaining_today == 1
            assert after_refund.global_remaining == 1

            assert all(h == f"Bearer {secret_token}" for h in auth_headers)

        # Error handling never leaks URL or bearer token.
        def _boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"failed connecting to {secret_url} with {secret_token}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_boom)) as bad_client:
            failing_store = UpstashRestQuotaStore(
                secret_url,
                secret_token,
                client=bad_client,
                clock=_fixed_clock,
            )
            with pytest.raises(QuotaStoreError) as err_info:
                await failing_store.reserve(
                    subject_key="subj-1",
                    daily_limit=1,
                    global_limit=2,
                    is_vip=False,
                )
            assert secret_url not in str(err_info.value)
            assert secret_token not in str(err_info.value)

        def _http_500(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(500, json={"error": f"bad {secret_token}"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_http_500)) as err_client:
            err_store = UpstashRestQuotaStore(
                secret_url,
                secret_token,
                client=err_client,
                clock=_fixed_clock,
            )
            with pytest.raises(QuotaStoreError) as status_err:
                await err_store.status(
                    subject_key="subj-1",
                    daily_limit=1,
                    global_limit=2,
                    is_vip=False,
                    turnstile_required=False,
                )
            assert secret_token not in str(status_err.value)
            assert secret_url not in str(status_err.value)

    asyncio.run(_run())


def test_verify_turnstile_unit_cases() -> None:
    async def _run() -> None:
        assert await verify_turnstile(None, "secret") is False
        assert await verify_turnstile("   ", "secret") is False

        def _ok_handler(request: httpx.Request) -> httpx.Response:
            body = request.content.decode("utf-8")
            assert "secret=sec-1" in body
            assert "response=tok-ok" in body
            assert "remoteip=203.0.113.5" in body
            return httpx.Response(200, json={"success": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as ok_client:
            assert (
                await verify_turnstile("tok-ok", "sec-1", "203.0.113.5", client=ok_client) is True
            )

        def _fail_handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, json={"success": False})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_handler)) as fail_client:
            assert await verify_turnstile("tok-bad", "sec-1", client=fail_client) is False

        def _bad_json(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(200, text="not-json")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_bad_json)) as json_client:
            assert await verify_turnstile("tok", "sec-1", client=json_client) is False

        def _network_err(request: httpx.Request) -> httpx.Response:
            del request
            raise httpx.ReadTimeout("timed out")

        async with httpx.AsyncClient(transport=httpx.MockTransport(_network_err)) as net_client:
            assert await verify_turnstile("tok", "sec-1", client=net_client) is False

    asyncio.run(_run())


def test_config_ip_extraction_env_store_factory_and_secret_scrubbing() -> None:
    cfg = load_live_quota_config(
        {
            "LIVE_IP_DAILY_LIMIT": "3",
            "LIVE_VIP_DAILY_LIMIT": "12",
            "LIVE_GLOBAL_DAILY_LIMIT": "50",
            "LIVE_MAX_CONCURRENT": "4",
            "LIVE_IP_SALT": "custom-salt-123456",
            "LIVE_VIP_CODES": " alpha-code , beta-code , ",
            "TURNSTILE_SECRET_KEY": "turnstile-secret-xyz",
            "LIVE_TRUST_PROXY_HEADERS": "false",
        }
    )
    assert cfg.ip_daily_limit == 3
    assert cfg.vip_daily_limit == 12
    assert cfg.global_daily_limit == 50
    assert cfg.max_concurrent == 4
    assert cfg.ip_salt == "custom-salt-123456"
    assert cfg.vip_codes == ("alpha-code", "beta-code")
    assert cfg.turnstile_secret == "turnstile-secret-xyz"
    assert cfg.trust_proxy_headers is False
    assert is_vip_code("alpha-code", cfg.vip_codes) is True
    assert is_vip_code("beta-code", cfg.vip_codes) is True
    assert is_vip_code("gamma-code", cfg.vip_codes) is False

    # Process-lifetime default salt is stable when LIVE_IP_SALT is unset.
    default_1 = load_live_quota_config({})
    default_2 = load_live_quota_config({})
    assert default_1.ip_salt == default_2.ip_salt
    assert len(default_1.ip_salt) == 32

    # Proxy header extraction precedence, normalization, and spoofing fallback.
    req_cf = cast(
        Request,
        SimpleNamespace(
            headers={
                "CF-Connecting-IP": "[2001:0db8::1]",
                "X-Real-IP": "198.51.100.1",
                "X-Forwarded-For": "203.0.113.1, 10.0.0.1",
            },
            client=SimpleNamespace(host="127.0.0.1"),
        ),
    )
    assert extract_client_ip(req_cf, trust_proxy_headers=True) == "2001:db8::1"
    assert extract_client_ip(req_cf, trust_proxy_headers=False) == "127.0.0.1"

    req_vercel = cast(
        Request,
        SimpleNamespace(
            headers={
                "x-vercel-forwarded-for": "198.51.100.77, 10.0.0.1",
                "CF-Connecting-IP": "203.0.113.99",
            },
            client=SimpleNamespace(host="127.0.0.1"),
        ),
    )
    assert extract_client_ip(req_vercel, trust_proxy_headers=True) == "198.51.100.77"

    req_spoof = cast(
        Request,
        SimpleNamespace(
            headers={"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "garbage, 10.0.0.1"},
            client=SimpleNamespace(host="198.51.100.55"),
        ),
    )
    assert extract_client_ip(req_spoof, trust_proxy_headers=True) == "198.51.100.55"

    # Store factory chooses Upstash when both vars are set, else MemoryQuotaStore.
    mem = build_quota_store_from_env({})
    assert isinstance(mem, MemoryQuotaStore)
    assert mem.durable is False
    upstash = build_quota_store_from_env(
        {
            "UPSTASH_REDIS_REST_URL": "https://redis.example.invalid",
            "UPSTASH_REDIS_REST_TOKEN": "tok-123456",
        }
    )
    assert isinstance(upstash, UpstashRestQuotaStore)
    assert upstash.durable is True

    # Cleaner scrubs all Phase 3 secret env vars.
    env = {
        "UPSTASH_REDIS_REST_TOKEN": "upstash-secret-token-99",
        "TURNSTILE_SECRET_KEY": "turnstile-secret-99",
        "LIVE_IP_SALT": "live-ip-salt-secret-99",
        "LIVE_VIP_CODES": "vip-secret-code-99",
    }
    cleaner = Cleaner(env)
    combined = " ".join(env.values())
    cleaned = cleaner.text(combined)
    for secret in env.values():
        assert secret not in cleaned
    assert cleaned == "[redacted] [redacted] [redacted] [redacted]"


class _FailingQuotaStore:
    durable: bool = True

    async def status(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
        turnstile_required: bool,
    ) -> QuotaStatus:
        del subject_key, daily_limit, global_limit, is_vip, turnstile_required
        raise QuotaStoreError("quota store unreachable")

    async def reserve(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
    ) -> QuotaReservation:
        del subject_key, daily_limit, global_limit, is_vip
        raise QuotaStoreError("quota store unreachable")

    async def refund(self, reservation: QuotaReservation) -> None:
        del reservation
        raise QuotaStoreError("quota store unreachable")


def test_quota_store_error_returns_503_and_releases_slot() -> None:
    guard = ConcurrencyGuard(1)
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=3,
        global_daily_limit=10,
        max_concurrent=1,
        ip_salt="failing-store-salt",
    )
    failing = _FailingQuotaStore()
    with _quota_client(config=cfg, store=failing, concurrency=guard) as (client, _, _):
        status_resp = client.get("/api/live/quota", headers={"X-Forwarded-For": "203.0.113.90"})
        assert status_resp.status_code == 503
        assert status_resp.json()["detail"] == live.QUOTA_UNAVAILABLE_DETAIL

        run_resp = client.post(
            "/api/live/investigate",
            json={"alert_id": ALERT_ID},
            headers={"X-Forwarded-For": "203.0.113.90"},
        )
        assert run_resp.status_code == 503
        assert run_resp.json()["detail"] == live.QUOTA_UNAVAILABLE_DETAIL
        assert guard.active == 0


def test_pre_stream_disconnect_releases_slot_and_refunds_quota() -> None:
    cfg = LiveQuotaConfig(
        ip_daily_limit=1,
        vip_daily_limit=3,
        global_daily_limit=5,
        max_concurrent=1,
        ip_salt="pre-stream-salt",
    )
    runner_called = False

    async def _never_called_runner(alert_id: str, **kwargs: Any) -> CaseResult:
        nonlocal runner_called
        del alert_id, kwargs
        runner_called = True
        raise AssertionError("runner should not execute if response fails before body starts")

    async def _run() -> None:
        store = MemoryQuotaStore(clock=_fixed_clock)
        guard = ConcurrencyGuard(1)
        ip = "203.0.113.91"

        class _FakeReq:
            def __init__(self) -> None:
                self.headers = {"cf-connecting-ip": ip}
                self.client = SimpleNamespace(host=ip)

            async def is_disconnected(self) -> bool:
                return False

        options = LiveRunOptions(
            maker_profile="scripted",
            reviewer_profile="scripted",
            adapter=_escalate_adapter(),
            heartbeat_seconds=0.05,
        )
        response = await live.investigate_live(
            cast(Request, _FakeReq()),
            LiveInvestigateRequest(alert_id=ALERT_ID),
            lambda: _FakeAmlTools(),
            lambda: _FakeLookup,
            options,
            cast(LiveCaseRunner, _never_called_runner),
            cfg,
            store,
            guard,
            verify_turnstile,
        )
        assert guard.active == 1

        async def _receive() -> MutableMapping[str, Any]:
            return {"type": "http.disconnect"}

        async def _failing_send(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                raise RuntimeError("client disconnected before response start")

        scope: MutableMapping[str, Any] = {
            "type": "http",
            "method": "POST",
            "path": "/api/live/investigate",
            "headers": [],
        }
        # Starlette may surface the error bare or wrapped in an exception group.
        with pytest.raises((RuntimeError, BaseExceptionGroup)):
            await response(scope, _receive, _failing_send)

        assert runner_called is False
        assert guard.active == 0
        after = await store.status(
            subject_key=hash_client_ip(ip, cfg.ip_salt),
            daily_limit=cfg.ip_daily_limit,
            global_limit=cfg.global_daily_limit,
            is_vip=False,
            turnstile_required=False,
        )
        assert after.remaining_today == 1
        assert after.global_remaining == 5

    asyncio.run(_run())


def test_build_quota_store_from_env_accepts_vercel_kv_names() -> None:
    store = build_quota_store_from_env(
        {
            "KV_REST_API_URL": "https://example.upstash.io",
            "KV_REST_API_TOKEN": "kv-token-123",
        }
    )
    assert isinstance(store, UpstashRestQuotaStore)
    assert store.durable is True
