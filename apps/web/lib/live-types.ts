// Strict TypeScript mirror of apps/api/live_cases.py, live_quota.py, and live_stream.py.
// Keep STATIC_LIVE_CASES in sync with apps/api/live_cases.py so /live prerenders statically
// without needing a live API connection at build time.

import type { AlertCard, CheckOut, ClaimOut, FlowGraph } from "./api";

export type LivePhase = "maker" | "reviewer";
export type LiveStepKind = "tool_call" | "tool_result";

export interface LiveCaseCard {
  alert_id: string;
  detector: string;
  detector_label: string;
  summary: string;
  anchor: string;
  txn_count: number;
  account_count: number;
  window_start: string;
  window_end: string;
}

/** Static card plus optional preview graph resolved from the committed showcase bundle. */
export interface LiveCaseCardView extends LiveCaseCard {
  preview_graph: FlowGraph | null;
  recorded_run_id: string | null;
}

export interface LiveCasesResponse {
  items: LiveCaseCard[];
  maker_profile: string;
  reviewer_profile: string;
}

export interface QuotaStatus {
  remaining_today: number;
  daily_limit: number;
  global_remaining: number;
  global_limit: number;
  reset_at: string;
  is_vip: boolean;
  turnstile_required: boolean;
  durable_store: boolean;
}

export interface LiveFigureOut {
  kind: "sum" | "count";
  value: string;
  currency: string | null;
  side: string | null;
  txn_ids: number[];
}

export interface LiveReviewOut {
  verdict: string | null;
  failure_reason: string | null;
  reasons: string[];
  concerns: string[];
  confidence: number | null;
  fallback_used: boolean;
  profile: string;
  prompt_version: string;
  wall_ms: number;
  verifiers: CheckOut[];
}

export interface LiveStartedEvent {
  type: "started";
  alert_id: string;
  maker_profile: string;
  reviewer_profile: string | null;
}

export interface LiveDossierLoadedEvent {
  type: "dossier_loaded";
  alert: AlertCard;
  graph: FlowGraph;
  seen_txn_count: number;
}

export interface LiveStepEvent {
  type: "step";
  index: number;
  phase: LivePhase;
  kind: LiveStepKind;
  title: string;
  explanation: string;
  tool: string;
  ok: boolean | null;
  duration_ms: number | null;
  txn_ids: number[];
  graph: FlowGraph;
}

export interface LiveVerifiersEvent {
  type: "verifiers";
  phase: LivePhase;
  passed: boolean;
  checks: CheckOut[];
}

export interface LiveCheckerStartedEvent {
  type: "checker_started";
  profile: string;
  prompt_version: string;
}

export interface LiveCheckerDoneEvent {
  type: "checker_done";
  verdict: string | null;
  failure_reason: string | null;
  reasons: string[];
  concerns: string[];
  confidence: number | null;
  fallback_used: boolean;
  wall_ms: number;
}

export interface LiveCompleteEvent {
  type: "complete";
  case_id: string;
  status: string;
  reason: string | null;
  recommendation: string | null;
  confidence: number | null;
  typology: string | null;
  narrative: string | null;
  claims: ClaimOut[];
  figures: LiveFigureOut[];
  verifiers: CheckOut[];
  review: LiveReviewOut | null;
  graph: FlowGraph;
  tool_steps: number;
  wall_ms: intNumber;
  cost_usd: string;
  input_tokens: number;
  output_tokens: number;
  maker_profile: string;
  reviewer_profile: string | null;
}

type intNumber = number;

export interface LiveErrorEvent {
  type: "error";
  code: string;
  message: string;
}

export type LiveEvent =
  | LiveStartedEvent
  | LiveDossierLoadedEvent
  | LiveStepEvent
  | LiveVerifiersEvent
  | LiveCheckerStartedEvent
  | LiveCheckerDoneEvent
  | LiveCompleteEvent
  | LiveErrorEvent;

export interface LiveQuotaHeaders {
  remainingToday: number | null;
  resetAt: string | null;
}

export class LiveApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
    public readonly resetAt: string | null = null,
    public readonly retryAfterSeconds: number | null = null,
  ) {
    super(message);
    this.name = "LiveApiError";
  }
}

/** Curated allowlist mirrored from apps/api/live_cases.py. No outcomes or labels. */
export const STATIC_LIVE_CASES: readonly LiveCaseCard[] = [
  {
    alert_id: "AL-0679023ed0bc",
    detector: "fan-out",
    detector_label: "One account paid many different accounts in a short time",
    summary:
      "Account 7675/8093BA230 sent to 8 different accounts in 8 transfers between 2022-09-06 17:24 and 2022-09-08 19:48.",
    anchor: "7675/8093BA230",
    txn_count: 8,
    account_count: 9,
    window_start: "2022-09-06T17:24:00",
    window_end: "2022-09-08T19:48:00",
  },
  {
    alert_id: "AL-833c795ec18e",
    detector: "scatter-gather",
    detector_label: "Money was split across several accounts, then gathered back together",
    summary:
      "Account 7675/8093BA230 sent money through 8 middle accounts that all paid account 210261/803B8BFC0, in 18 transfers between 2022-09-06 17:24 and 2022-09-10 15:43.",
    anchor: "7675/8093BA230",
    txn_count: 18,
    account_count: 10,
    window_start: "2022-09-06T17:24:00",
    window_end: "2022-09-10T15:43:00",
  },
  {
    alert_id: "AL-986d0280c6ee",
    detector: "fan-in",
    detector_label: "Many different accounts paid one account in a short time",
    summary:
      "Account 21749/801F05EF0 received from 10 different accounts in 10 transfers between 2022-09-05 18:12 and 2022-09-09 10:44.",
    anchor: "21749/801F05EF0",
    txn_count: 10,
    account_count: 11,
    window_start: "2022-09-05T18:12:00",
    window_end: "2022-09-09T10:44:00",
  },
  {
    alert_id: "AL-01cf1e794cc7",
    detector: "cycle",
    detector_label: "Money went round in a circle and came back to where it started",
    summary:
      "Money went around a loop of 2 accounts that includes 50528/812D0C600 in 4 transfers between 2022-09-03 02:36 and 2022-09-08 12:57.",
    anchor: "50528/812D0C600",
    txn_count: 4,
    account_count: 2,
    window_start: "2022-09-03T02:36:00",
    window_end: "2022-09-08T12:57:00",
  },
  {
    alert_id: "AL-3332102d5f16",
    detector: "gather-scatter",
    detector_label: "Money pooled in one account, then was spread out again",
    summary:
      "Account 10709/80692A790 received from 4 different accounts and paid 3 different accounts in 31 transfers between 2022-09-02 06:04 and 2022-09-10 03:01.",
    anchor: "10709/80692A790",
    txn_count: 31,
    account_count: 8,
    window_start: "2022-09-02T06:04:00",
    window_end: "2022-09-10T03:01:00",
  },
  {
    alert_id: "AL-d6cc244f14e3",
    detector: "scatter-gather",
    detector_label: "Money was split across several accounts, then gathered back together",
    summary:
      "Account 20/8010CDC50 sent money through 3 middle accounts that all paid account 1490/800B65420, in 7 transfers between 2022-09-09 07:08 and 2022-09-12 10:33.",
    anchor: "20/8010CDC50",
    txn_count: 7,
    account_count: 5,
    window_start: "2022-09-09T07:08:00",
    window_end: "2022-09-12T10:33:00",
  },
  {
    alert_id: "AL-70962617aa6d",
    detector: "fan-out",
    detector_label: "One account paid many different accounts in a short time",
    summary:
      "Account 222/800051110 sent to 8 different accounts in 91 transfers between 2022-09-01 10:43 and 2022-09-10 22:00.",
    anchor: "222/800051110",
    txn_count: 91,
    account_count: 9,
    window_start: "2022-09-01T10:43:00",
    window_end: "2022-09-10T22:00:00",
  },
  {
    alert_id: "AL-81f230878896",
    detector: "gather-scatter",
    detector_label: "Money pooled in one account, then was spread out again",
    summary:
      "Account 12/80026DD70 received from 3 different accounts and paid 6 different accounts in 84 transfers between 2022-09-01 18:54 and 2022-09-10 15:55.",
    anchor: "12/80026DD70",
    txn_count: 84,
    account_count: 10,
    window_start: "2022-09-01T18:54:00",
    window_end: "2022-09-10T15:55:00",
  },
];
