"""Serverless anti-abuse shield and quota management for live AML demo endpoints.

Enforces per-visitor (salted HMAC-SHA256 IP or VIP invite code) daily caps, a global daily cap,
a non-blocking in-process concurrency slot cap, and optional Cloudflare Turnstile verification.
Supports both an in-memory asyncio.Lock store (local dev/tests) and an atomic Upstash Redis REST
store (serverless multi-instance deployments). Raw IP addresses are never stored or logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import os
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field

IP_DAILY_LIMIT_ENV = "LIVE_IP_DAILY_LIMIT"
VIP_DAILY_LIMIT_ENV = "LIVE_VIP_DAILY_LIMIT"
GLOBAL_DAILY_LIMIT_ENV = "LIVE_GLOBAL_DAILY_LIMIT"
MAX_CONCURRENT_ENV = "LIVE_MAX_CONCURRENT"
IP_SALT_ENV = "LIVE_IP_SALT"
VIP_CODES_ENV = "LIVE_VIP_CODES"
TURNSTILE_SECRET_ENV = "TURNSTILE_SECRET_KEY"
TRUST_PROXY_HEADERS_ENV = "LIVE_TRUST_PROXY_HEADERS"
UPSTASH_URL_ENV = "UPSTASH_REDIS_REST_URL"
UPSTASH_TOKEN_ENV = "UPSTASH_REDIS_REST_TOKEN"
KV_REST_URL_ENV = "KV_REST_API_URL"
KV_REST_TOKEN_ENV = "KV_REST_API_TOKEN"

DEFAULT_IP_DAILY_LIMIT = 1
DEFAULT_VIP_DAILY_LIMIT = 10
DEFAULT_GLOBAL_DAILY_LIMIT = 30
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_TRUST_PROXY_HEADERS = True

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TURNSTILE_TIMEOUT_SECONDS = 5.0
UPSTASH_TIMEOUT_SECONDS = 5.0
UPSTASH_EXPIRE_BUFFER_SECONDS = 60

_PROCESS_DEFAULT_IP_SALT = secrets.token_hex(16)

Clock = Callable[[], datetime]
QuotaDeniedCode = Literal["ip_limit", "global_limit", "busy"]

_RESERVE_LUA = """
local subj = tonumber(redis.call('GET', KEYS[1]) or '0')
local glob = tonumber(redis.call('GET', KEYS[2]) or '0')
local subj_lim = tonumber(ARGV[1])
local glob_lim = tonumber(ARGV[2])
local exp = tonumber(ARGV[3])
if subj >= subj_lim then
    return {0, 'ip_limit', subj, glob}
end
if glob >= glob_lim then
    return {0, 'global_limit', subj, glob}
end
local new_subj = redis.call('INCR', KEYS[1])
local new_glob = redis.call('INCR', KEYS[2])
redis.call('EXPIREAT', KEYS[1], exp)
redis.call('EXPIREAT', KEYS[2], exp)
return {1, 'ok', new_subj, new_glob}
""".strip()

_REFUND_LUA = """
local subj = tonumber(redis.call('GET', KEYS[1]) or '0')
if subj > 0 then
    redis.call('DECR', KEYS[1])
end
local glob = tonumber(redis.call('GET', KEYS[2]) or '0')
if glob > 0 then
    redis.call('DECR', KEYS[2])
end
return {math.max(0, subj - 1), math.max(0, glob - 1)}
""".strip()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LiveQuotaConfig(BaseModel):
    """Validated runtime settings for live demo quotas and anti-abuse checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ip_daily_limit: int = Field(default=DEFAULT_IP_DAILY_LIMIT, ge=1)
    vip_daily_limit: int = Field(default=DEFAULT_VIP_DAILY_LIMIT, ge=1)
    global_daily_limit: int = Field(default=DEFAULT_GLOBAL_DAILY_LIMIT, ge=1)
    max_concurrent: int = Field(default=DEFAULT_MAX_CONCURRENT, ge=1)
    ip_salt: str = Field(default_factory=lambda: _PROCESS_DEFAULT_IP_SALT, min_length=1)
    vip_codes: tuple[str, ...] = ()
    turnstile_secret: str | None = None
    trust_proxy_headers: bool = DEFAULT_TRUST_PROXY_HEADERS


class QuotaStatus(_Strict):
    """Read-only snapshot of a visitor's remaining live demo quota."""

    remaining_today: int
    daily_limit: int
    global_remaining: int
    global_limit: int
    reset_at: str
    is_vip: bool
    turnstile_required: bool
    durable_store: bool


class QuotaReservation(_Strict):
    """Token representing one reserved daily quota unit for an active live run."""

    day_key: str
    subject_key: str
    is_vip: bool
    remaining_after: int
    daily_limit: int
    reset_at: str


class QuotaDenied(Exception):
    """Raised when a visitor or global quota limit prevents starting a live run."""

    def __init__(
        self,
        *,
        code: QuotaDeniedCode,
        message: str,
        retry_after_seconds: int,
        reset_at: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code: QuotaDeniedCode = code
        self.message = message
        self.retry_after_seconds = max(1, retry_after_seconds)
        self.reset_at = reset_at


class QuotaStoreError(RuntimeError):
    """Raised when an external quota backend fails without exposing URLs or secrets."""


class QuotaStore(Protocol):
    """Async quota store supporting status inspection, atomic reserve, and safe refund."""

    @property
    def durable(self) -> bool: ...

    async def status(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
        turnstile_required: bool,
    ) -> QuotaStatus: ...

    async def reserve(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
    ) -> QuotaReservation: ...

    async def refund(self, reservation: QuotaReservation) -> None: ...


class TurnstileVerifier(Protocol):
    """Callable protocol for Cloudflare Turnstile verification."""

    async def __call__(
        self,
        token: str | None,
        secret: str,
        remote_ip: str | None = None,
    ) -> bool: ...


def _parse_int_env(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _parse_bool_env(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def load_live_quota_config(env: Mapping[str, str] | None = None) -> LiveQuotaConfig:
    """Load LiveQuotaConfig from environment variables with safe defaults."""
    source = os.environ if env is None else env
    raw_salt = (source.get(IP_SALT_ENV) or "").strip()
    raw_vip = source.get(VIP_CODES_ENV) or ""
    vip_codes = tuple(part.strip() for part in raw_vip.split(",") if part.strip())
    raw_turnstile = (source.get(TURNSTILE_SECRET_ENV) or "").strip()
    return LiveQuotaConfig(
        ip_daily_limit=_parse_int_env(source, IP_DAILY_LIMIT_ENV, DEFAULT_IP_DAILY_LIMIT),
        vip_daily_limit=_parse_int_env(source, VIP_DAILY_LIMIT_ENV, DEFAULT_VIP_DAILY_LIMIT),
        global_daily_limit=_parse_int_env(
            source, GLOBAL_DAILY_LIMIT_ENV, DEFAULT_GLOBAL_DAILY_LIMIT
        ),
        max_concurrent=_parse_int_env(source, MAX_CONCURRENT_ENV, DEFAULT_MAX_CONCURRENT),
        ip_salt=raw_salt or _PROCESS_DEFAULT_IP_SALT,
        vip_codes=vip_codes,
        turnstile_secret=raw_turnstile or None,
        trust_proxy_headers=_parse_bool_env(
            source, TRUST_PROXY_HEADERS_ENV, DEFAULT_TRUST_PROXY_HEADERS
        ),
    )


def normalize_ip(raw: str | None) -> str | None:
    """Parse and canonicalize an IPv4/IPv6 string, stripping whitespace, brackets, or IPv4 port."""
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _read_header(headers: Mapping[str, str], name: str) -> str | None:
    direct = headers.get(name)
    if direct is not None:
        return direct
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def extract_client_ip(request: Request, *, trust_proxy_headers: bool) -> str:
    """Extract a normalized client IP from trusted proxy headers or the socket peer.

    Checks x-vercel-forwarded-for first so a client cannot spoof cf-connecting-ip when deployed
    directly on Vercel, then cf-connecting-ip, x-real-ip, and x-forwarded-for.
    """
    headers = getattr(request, "headers", None)
    if trust_proxy_headers and isinstance(headers, Mapping):
        for header_name in ("x-vercel-forwarded-for", "cf-connecting-ip", "x-real-ip"):
            raw_val = _read_header(headers, header_name)
            if raw_val:
                first_val = raw_val.split(",", 1)[0]
                parsed = normalize_ip(first_val)
                if parsed is not None:
                    return parsed
        xff = _read_header(headers, "x-forwarded-for")
        if xff:
            first_hop = xff.split(",", 1)[0]
            parsed = normalize_ip(first_hop)
            if parsed is not None:
                return parsed

    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if isinstance(host, str):
        parsed = normalize_ip(host)
        if parsed is not None:
            return parsed
        stripped = host.strip()
        if stripped:
            return stripped
    return "unknown"


def hash_client_ip(ip: str, salt: str) -> str:
    """Return a salted HMAC-SHA256 hex digest so raw IP addresses are never stored or logged."""
    return hmac.new(salt.encode("utf-8"), ip.encode("utf-8"), hashlib.sha256).hexdigest()


def is_vip_code(code: str | None, vip_codes: Sequence[str]) -> bool:
    """Constant-time check of an invite code against all configured VIP codes."""
    if code is None:
        return False
    candidate = code.strip()
    if not candidate or not vip_codes:
        return False
    candidate_bytes = candidate.encode("utf-8")
    matched = False
    for configured in vip_codes:
        if hmac.compare_digest(candidate_bytes, configured.encode("utf-8")):
            matched = True
    return matched


def resolve_quota_subject(
    client_ip: str,
    invite_code: str | None,
    config: LiveQuotaConfig,
) -> tuple[str, bool, int]:
    """Return (subject_key, is_vip, daily_limit) using salted hashes only."""
    if invite_code is not None and is_vip_code(invite_code, config.vip_codes):
        vip_digest = hash_client_ip(invite_code.strip(), config.ip_salt)
        return f"vip:{vip_digest}", True, config.vip_daily_limit
    return hash_client_ip(client_ip, config.ip_salt), False, config.ip_daily_limit


def _utc_day_window(clock: Clock) -> tuple[str, str, int, int]:
    current = clock().astimezone(UTC)
    day_key = current.strftime("%Y-%m-%d")
    next_midnight = datetime(current.year, current.month, current.day, tzinfo=UTC) + timedelta(
        days=1
    )
    reset_at = next_midnight.isoformat().replace("+00:00", "Z")
    retry_after = max(1, int((next_midnight - current).total_seconds()))
    expire_at = int(next_midnight.timestamp()) + UPSTASH_EXPIRE_BUFFER_SECONDS
    return day_key, reset_at, retry_after, expire_at


def _limit_message(code: Literal["ip_limit", "global_limit"], *, is_vip: bool) -> str:
    if code == "global_limit":
        return "Today's shared demo budget has been reached. Quota resets at UTC midnight."
    if is_vip:
        return "Daily VIP demo limit reached. Quota resets at UTC midnight."
    return "Daily demo limit reached for your connection. Quota resets at UTC midnight."


def _parse_redis_count(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise QuotaStoreError("unexpected boolean quota count")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        raise QuotaStoreError("unexpected quota count value") from None


class MemoryQuotaStore:
    """In-memory UTC-day quota store guarded by asyncio.Lock for local dev and tests."""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._subjects: dict[str, dict[str, int]] = {}
        self._globals: dict[str, int] = {}

    @property
    def durable(self) -> bool:
        return False

    def _prune_old_days(self, current_day: str) -> None:
        for stale in [day for day in self._subjects if day != current_day]:
            del self._subjects[stale]
        for stale in [day for day in self._globals if day != current_day]:
            del self._globals[stale]

    def snapshot_keys(self) -> set[str]:
        """Return currently tracked subject keys (for testing IP privacy)."""
        keys: set[str] = set()
        for day_map in self._subjects.values():
            keys.update(day_map.keys())
        return keys

    async def status(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
        turnstile_required: bool,
    ) -> QuotaStatus:
        day_key, reset_at, _, _ = _utc_day_window(self._clock)
        async with self._lock:
            self._prune_old_days(day_key)
            subj_used = self._subjects.get(day_key, {}).get(subject_key, 0)
            glob_used = self._globals.get(day_key, 0)
        subj_remaining = max(0, daily_limit - subj_used)
        glob_remaining = max(0, global_limit - glob_used)
        return QuotaStatus(
            remaining_today=min(subj_remaining, glob_remaining),
            daily_limit=daily_limit,
            global_remaining=glob_remaining,
            global_limit=global_limit,
            reset_at=reset_at,
            is_vip=is_vip,
            turnstile_required=turnstile_required,
            durable_store=False,
        )

    async def reserve(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
    ) -> QuotaReservation:
        day_key, reset_at, retry_after, _ = _utc_day_window(self._clock)
        async with self._lock:
            self._prune_old_days(day_key)
            day_subjects = self._subjects.setdefault(day_key, {})
            subj_used = day_subjects.get(subject_key, 0)
            glob_used = self._globals.get(day_key, 0)
            if subj_used >= daily_limit:
                raise QuotaDenied(
                    code="ip_limit",
                    message=_limit_message("ip_limit", is_vip=is_vip),
                    retry_after_seconds=retry_after,
                    reset_at=reset_at,
                )
            if glob_used >= global_limit:
                raise QuotaDenied(
                    code="global_limit",
                    message=_limit_message("global_limit", is_vip=is_vip),
                    retry_after_seconds=retry_after,
                    reset_at=reset_at,
                )
            new_subj = subj_used + 1
            new_glob = glob_used + 1
            day_subjects[subject_key] = new_subj
            self._globals[day_key] = new_glob
        remaining_after = max(0, min(daily_limit - new_subj, global_limit - new_glob))
        return QuotaReservation(
            day_key=day_key,
            subject_key=subject_key,
            is_vip=is_vip,
            remaining_after=remaining_after,
            daily_limit=daily_limit,
            reset_at=reset_at,
        )

    async def refund(self, reservation: QuotaReservation) -> None:
        async with self._lock:
            day_subjects = self._subjects.get(reservation.day_key)
            if day_subjects is not None:
                current_subj = day_subjects.get(reservation.subject_key, 0)
                if current_subj <= 1:
                    day_subjects.pop(reservation.subject_key, None)
                else:
                    day_subjects[reservation.subject_key] = current_subj - 1
            if reservation.day_key in self._globals:
                current_glob = self._globals[reservation.day_key]
                self._globals[reservation.day_key] = max(0, current_glob - 1)


class UpstashRestQuotaStore:
    """Durable atomic quota store backed by the Upstash Redis REST API."""

    def __init__(
        self,
        rest_url: str,
        rest_token: str,
        *,
        key_prefix: str = "live:quota",
        timeout_seconds: float = UPSTASH_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        cleaned_url = rest_url.strip().rstrip("/")
        cleaned_token = rest_token.strip()
        if not cleaned_url or not cleaned_token:
            raise ValueError("Upstash REST URL and token must be non-empty")
        self._rest_url = cleaned_url
        self._rest_token = cleaned_token
        self._key_prefix = key_prefix.strip(":")
        self._timeout_seconds = timeout_seconds
        self._client = client
        self._clock: Clock = clock or (lambda: datetime.now(UTC))

    @property
    def durable(self) -> bool:
        return True

    def _subject_redis_key(self, day_key: str, subject_key: str) -> str:
        return f"{self._key_prefix}:{day_key}:s:{subject_key}"

    def _global_redis_key(self, day_key: str) -> str:
        return f"{self._key_prefix}:{day_key}:global"

    async def _command(self, command: list[str]) -> Any:
        headers = {
            "Authorization": f"Bearer {self._rest_token}",
            "Content-Type": "application/json",
        }
        try:
            if self._client is not None:
                resp = await self._client.post(
                    self._rest_url,
                    json=command,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as owned:
                    resp = await owned.post(
                        self._rest_url,
                        json=command,
                        headers=headers,
                    )
        except httpx.HTTPError as exc:
            raise QuotaStoreError(f"quota store request failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise QuotaStoreError(f"quota store returned HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError:
            raise QuotaStoreError("quota store returned invalid JSON") from None
        if not isinstance(payload, dict) or "error" in payload or "result" not in payload:
            raise QuotaStoreError("quota store returned an error response")
        return payload["result"]

    async def status(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
        turnstile_required: bool,
    ) -> QuotaStatus:
        day_key, reset_at, _, _ = _utc_day_window(self._clock)
        subj_key = self._subject_redis_key(day_key, subject_key)
        glob_key = self._global_redis_key(day_key)
        raw = await self._command(["MGET", subj_key, glob_key])
        if not isinstance(raw, list) or len(raw) != 2:
            raise QuotaStoreError("unexpected quota status response")
        subj_used = _parse_redis_count(raw[0])
        glob_used = _parse_redis_count(raw[1])
        subj_remaining = max(0, daily_limit - subj_used)
        glob_remaining = max(0, global_limit - glob_used)
        return QuotaStatus(
            remaining_today=min(subj_remaining, glob_remaining),
            daily_limit=daily_limit,
            global_remaining=glob_remaining,
            global_limit=global_limit,
            reset_at=reset_at,
            is_vip=is_vip,
            turnstile_required=turnstile_required,
            durable_store=True,
        )

    async def reserve(
        self,
        *,
        subject_key: str,
        daily_limit: int,
        global_limit: int,
        is_vip: bool,
    ) -> QuotaReservation:
        day_key, reset_at, retry_after, expire_at = _utc_day_window(self._clock)
        subj_key = self._subject_redis_key(day_key, subject_key)
        glob_key = self._global_redis_key(day_key)
        raw = await self._command(
            [
                "EVAL",
                _RESERVE_LUA,
                "2",
                subj_key,
                glob_key,
                str(daily_limit),
                str(global_limit),
                str(expire_at),
            ]
        )
        if not isinstance(raw, list) or len(raw) != 4:
            raise QuotaStoreError("unexpected quota reserve response")
        allowed = _parse_redis_count(raw[0]) == 1
        reason = str(raw[1])
        subj_count = _parse_redis_count(raw[2])
        glob_count = _parse_redis_count(raw[3])
        if not allowed:
            code: Literal["ip_limit", "global_limit"] = (
                "global_limit" if reason == "global_limit" else "ip_limit"
            )
            raise QuotaDenied(
                code=code,
                message=_limit_message(code, is_vip=is_vip),
                retry_after_seconds=retry_after,
                reset_at=reset_at,
            )
        remaining_after = max(0, min(daily_limit - subj_count, global_limit - glob_count))
        return QuotaReservation(
            day_key=day_key,
            subject_key=subject_key,
            is_vip=is_vip,
            remaining_after=remaining_after,
            daily_limit=daily_limit,
            reset_at=reset_at,
        )

    async def refund(self, reservation: QuotaReservation) -> None:
        subj_key = self._subject_redis_key(reservation.day_key, reservation.subject_key)
        glob_key = self._global_redis_key(reservation.day_key)
        await self._command(["EVAL", _REFUND_LUA, "2", subj_key, glob_key])


def build_quota_store_from_env(env: Mapping[str, str] | None = None) -> QuotaStore:
    """Return UpstashRestQuotaStore when Upstash or Vercel KV REST env vars are set."""
    source = os.environ if env is None else env
    rest_url = (source.get(UPSTASH_URL_ENV) or source.get(KV_REST_URL_ENV) or "").strip()
    rest_token = (source.get(UPSTASH_TOKEN_ENV) or source.get(KV_REST_TOKEN_ENV) or "").strip()
    if rest_url and rest_token:
        return UpstashRestQuotaStore(rest_url, rest_token)
    return MemoryQuotaStore()


class ConcurrencyGuard:
    """Non-blocking async slot guard bounding simultaneous live investigations."""

    def __init__(self, max_concurrent: int) -> None:
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        self._max_concurrent = max_concurrent
        self._active = 0
        self._lock = asyncio.Lock()

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def active(self) -> int:
        return self._active

    async def try_acquire(self) -> bool:
        async with self._lock:
            if self._active >= self._max_concurrent:
                return False
            self._active += 1
            return True

    async def release(self) -> None:
        async with self._lock:
            if self._active > 0:
                self._active -= 1


async def verify_turnstile(
    token: str | None,
    secret: str,
    remote_ip: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Verify a Cloudflare Turnstile token against siteverify with a 5-second timeout."""
    if not token or not token.strip() or not secret or not secret.strip():
        return False
    payload: dict[str, str] = {
        "secret": secret.strip(),
        "response": token.strip(),
    }
    if remote_ip and remote_ip.strip():
        payload["remoteip"] = remote_ip.strip()
    try:
        if client is not None:
            resp = await client.post(
                TURNSTILE_VERIFY_URL,
                data=payload,
                timeout=TURNSTILE_TIMEOUT_SECONDS,
            )
        else:
            async with httpx.AsyncClient(timeout=TURNSTILE_TIMEOUT_SECONDS) as owned:
                resp = await owned.post(TURNSTILE_VERIFY_URL, data=payload)
    except httpx.HTTPError:
        return False
    if resp.status_code != 200:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("success") is True
