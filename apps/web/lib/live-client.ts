// Browser client for the live read-only streaming AML endpoints (/api/live/*).
// Uses same-origin URLs by default (Vercel Services rewrites /api/live/* to FastAPI),
// with optional NEXT_PUBLIC_LIVE_API_URL override for split local development.

import {
  LiveApiError,
  type LiveCasesResponse,
  type LiveEvent,
  type LiveQuotaHeaders,
  type QuotaStatus,
} from "./live-types";

export function liveApiBase(): string {
  const configured = process.env.NEXT_PUBLIC_LIVE_API_URL?.trim();
  if (!configured) return "";
  return configured.replace(/\/+$/, "");
}

export function turnstileSiteKey(): string | null {
  const key = process.env.NEXT_PUBLIC_TURNSTILE_SITE_KEY?.trim();
  return key ? key : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function parseApiError(response: Response): Promise<LiveApiError> {
  const retryRaw = response.headers.get("retry-after");
  const retryParsed = retryRaw ? Number.parseInt(retryRaw, 10) : Number.NaN;
  const retryAfter = Number.isFinite(retryParsed) ? retryParsed : null;

  const fallbackMessage =
    response.status === 429
      ? "Live demo limit reached. Please try again later or browse the recorded replays."
      : response.status === 503
        ? "The live investigation backend is temporarily unavailable."
        : `Live demo request failed (${response.status}).`;

  try {
    const body: unknown = await response.json();
    if (isRecord(body)) {
      const detail = body.detail;
      if (typeof detail === "string" && detail.trim()) {
        return new LiveApiError(response.status, `http_${response.status}`, detail, null, retryAfter);
      }
      if (isRecord(detail)) {
        const code = typeof detail.code === "string" ? detail.code : `http_${response.status}`;
        const message =
          typeof detail.message === "string" && detail.message.trim()
            ? detail.message
            : fallbackMessage;
        const resetAt = typeof detail.reset_at === "string" ? detail.reset_at : null;
        return new LiveApiError(response.status, code, message, resetAt, retryAfter);
      }
    }
  } catch {
    // Non-JSON error body (for example a proxy 502 or 404 page).
  }

  return new LiveApiError(response.status, `http_${response.status}`, fallbackMessage, null, retryAfter);
}

export async function fetchLiveCases(signal?: AbortSignal): Promise<LiveCasesResponse> {
  const response = await fetch(`${liveApiBase()}/api/live/cases`, {
    method: "GET",
    headers: { Accept: "application/json" },
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    throw await parseApiError(response);
  }
  return (await response.json()) as LiveCasesResponse;
}

export async function fetchLiveQuota(
  inviteCode?: string | null,
  signal?: AbortSignal,
): Promise<QuotaStatus> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const trimmed = inviteCode?.trim() ?? "";
  if (trimmed) {
    headers["X-Demo-Invite"] = trimmed;
  }
  const response = await fetch(`${liveApiBase()}/api/live/quota`, {
    method: "GET",
    headers,
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    throw await parseApiError(response);
  }
  return (await response.json()) as QuotaStatus;
}

export interface StreamInvestigationRequest {
  alertId: string;
  includeReviewer: boolean;
  inviteCode?: string | null;
  turnstileToken?: string | null;
}

export interface StreamInvestigationCallbacks {
  onQuotaHeaders?: (headers: LiveQuotaHeaders) => void;
  onEvent: (event: LiveEvent) => void;
}

function dispatchSseFrame(rawFrame: string, onEvent: (event: LiveEvent) => void): void {
  const lines = rawFrame.split(/\r?\n/);
  const dataLines: string[] = [];
  for (const line of lines) {
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("data:")) {
      const value = line.slice(5);
      dataLines.push(value.startsWith(" ") ? value.slice(1) : value);
    }
  }
  if (dataLines.length === 0) return;
  const payload = dataLines.join("\n").trim();
  if (!payload) return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(payload);
  } catch {
    return;
  }
  if (isRecord(parsed) && typeof parsed.type === "string") {
    onEvent(parsed as unknown as LiveEvent);
  }
}

/** POST /api/live/investigate and stream parsed Server-Sent Events until EOF or abort. */
export async function streamLiveInvestigation(
  request: StreamInvestigationRequest,
  callbacks: StreamInvestigationCallbacks,
  signal?: AbortSignal,
): Promise<void> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  const trimmedInvite = request.inviteCode?.trim() ?? "";
  if (trimmedInvite) {
    headers["X-Demo-Invite"] = trimmedInvite;
  }

  const response = await fetch(`${liveApiBase()}/api/live/investigate`, {
    method: "POST",
    headers,
    cache: "no-store",
    body: JSON.stringify({
      alert_id: request.alertId,
      include_reviewer: request.includeReviewer,
      invite_code: trimmedInvite || null,
      turnstile_token: request.turnstileToken?.trim() || null,
    }),
    signal,
  });

  if (!response.ok) {
    throw await parseApiError(response);
  }

  const remainingHeader = response.headers.get("x-demo-quota-remaining");
  const remainingParsed = remainingHeader ? Number.parseInt(remainingHeader, 10) : Number.NaN;
  const resetHeader = response.headers.get("x-demo-quota-reset");
  if (callbacks.onQuotaHeaders && (Number.isFinite(remainingParsed) || resetHeader)) {
    callbacks.onQuotaHeaders({
      remainingToday: Number.isFinite(remainingParsed) ? remainingParsed : null,
      resetAt: resetHeader,
    });
  }

  if (!response.body) {
    throw new LiveApiError(502, "empty_stream", "The live stream closed before sending any events.");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const normalized = buffer.replace(/\r\n/g, "\n");
      const frames = normalized.split("\n\n");
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        if (frame.trim()) {
          dispatchSseFrame(frame, callbacks.onEvent);
        }
      }
    }
    buffer += decoder.decode();
    const trailing = buffer.replace(/\r\n/g, "\n").trim();
    if (trailing) {
      for (const frame of trailing.split("\n\n")) {
        if (frame.trim()) {
          dispatchSseFrame(frame, callbacks.onEvent);
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}
