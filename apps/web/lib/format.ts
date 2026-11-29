// Small display helpers and a defensive reader for the findings JSON.

export function formatTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${date.toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

export function formatConfidence(value: number | null): string {
  return value === null ? "" : value.toFixed(2);
}

export function formatStatus(status: string, reason: string | null): string {
  if (status === "human_review") {
    return reason ? `analyst review (${reason.replaceAll("_", " ")})` : "analyst review";
  }
  return status;
}

/** The checker's verdict for display; empty when the checker did not run. */
export function reviewLabel(verdict: string | null): string {
  if (verdict === "approve") return "approved";
  if (verdict === "reject") return "rejected";
  if (verdict === "failed") return "failed";
  return "";
}

export interface CitedAmount {
  txn_id: number;
  side: string;
  value: string;
  currency: string;
}

export interface Claim {
  statement: string;
  txn_ids: number[];
  amounts: CitedAmount[];
}

export interface Figure {
  kind: string;
  value: string;
  currency: string | null;
  side: string | null;
  txn_ids: number[];
}

export interface Findings {
  narrative: string;
  claims: Claim[];
  figures: Figure[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function optStr(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function ids(value: unknown): number[] {
  return Array.isArray(value)
    ? value.filter((v): v is number => typeof v === "number" && Number.isInteger(v))
    : [];
}

function records(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.filter(isRecord) : [];
}

export function readFindings(findings: Record<string, unknown> | null): Findings | null {
  if (findings === null) return null;
  return {
    narrative: str(findings.narrative),
    claims: records(findings.claims).map((c) => ({
      statement: str(c.statement),
      txn_ids: ids(c.txn_ids),
      amounts: records(c.amounts).map((a) => ({
        txn_id: typeof a.txn_id === "number" ? a.txn_id : 0,
        side: str(a.side),
        value: str(a.value),
        currency: str(a.currency),
      })),
    })),
    figures: records(findings.figures).map((f) => ({
      kind: str(f.kind),
      value: str(f.value),
      currency: optStr(f.currency),
      side: optStr(f.side),
      txn_ids: ids(f.txn_ids),
    })),
  };
}

export function findingText(findings: Record<string, unknown> | null, key: string): string {
  if (findings === null) return "";
  const value = findings[key];
  if (typeof value === "string") return value;
  if (typeof value === "number") return value.toFixed(2);
  return "";
}

// Choices for the "approve with edits" form. The API checks the values with the module's
// output model, so these lists only make the form easier to fill in.
export const RECOMMENDATIONS = ["escalate", "close"] as const;
export const TYPOLOGIES = [
  "FAN-OUT",
  "FAN-IN",
  "CYCLE",
  "SCATTER-GATHER",
  "GATHER-SCATTER",
  "STACK",
  "BIPARTITE",
  "RANDOM",
  "NONE",
] as const;
export const CORRECTION_KINDS = [
  "recommendation",
  "typology",
  "confidence",
  "evidence",
  "other",
] as const;

/** A rate in [0, 1] as a whole percent; "n/a" when there is nothing to divide by. */
export function formatRate(value: number | null | undefined): string {
  if (value === null || value === undefined) return "n/a";
  return `${Math.round(value * 100)}%`;
}

/** A change in a rate, in percentage points, with a word for the direction. */
export function formatPointChange(value: number | null | undefined): string {
  if (value === null || value === undefined) return "n/a";
  const points = Math.round(value * 100);
  if (points === 0) return "no change";
  return points > 0 ? `up ${points} points` : `down ${Math.abs(points)} points`;
}

export function formatCount(value: number | null | undefined): string {
  return value === null || value === undefined ? "n/a" : String(value);
}

export function formatUsd(value: string | null | undefined): string {
  if (value === null || value === undefined) return "n/a";
  const n = Number(value);
  if (!Number.isFinite(n)) return value;
  if (n === 0) return "$0";
  return n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

export function formatSeconds(ms: number): string {
  return `${(ms / 1000).toFixed(1)} s`;
}

export function shortHash(value: string | null | undefined, length = 8): string {
  return value ? value.slice(0, length) : "n/a";
}

/** The visual kind of an agent answer: drives the colour and the shape of its mark. */
export type SaysKind = "escalate" | "close" | "review" | "none";

export function saysKind(recommendation: string | null, status: string): SaysKind {
  if (recommendation === "escalate") return "escalate";
  if (recommendation === "close") return "close";
  if (status === "human_review") return "review";
  return "none";
}

export function saysLabel(kind: SaysKind): string {
  if (kind === "escalate") return "Escalate";
  if (kind === "close") return "Close";
  return "No answer";
}

/** One-sentence plain-English explanation of the agent's recommendation. */
export function saysDescription(kind: SaysKind): string {
  if (kind === "escalate") {
    return "Suspicious patterns found. Flagged for a human compliance analyst to investigate further.";
  }
  if (kind === "close") {
    return "Looks like ordinary activity. Recommended to dismiss as a false alarm after human sign-off.";
  }
  return "No automated recommendation. Routed directly to a human analyst for review.";
}

/** Plain-English summary of the confidence score against the 0.50 decision threshold. */
export function confidenceSummary(value: number): string {
  const pct = Math.round(value * 100);
  if (value >= 0.5) {
    return `${pct}% estimated likelihood of real money laundering (0.50+ triggers Escalate; below 0.50 recommends Close).`;
  }
  return `${pct}% estimated likelihood of real money laundering (below 0.50 recommends Close; 0.50+ triggers Escalate).`;
}

const REASON_LABELS: Record<string, string> = {
  verifier_failed: "deterministic check failed after 1 retry",
  verifier_error: "deterministic verifier errored",
  schema_failed: "output schema invalid after 1 retry",
  limit_steps: "step budget reached",
  limit_tokens: "token budget reached",
  limit_time: "time limit reached",
  limit_output: "output token cap reached",
  refusal: "model declined to answer",
  model_error: "upstream model request failed",
  no_answer: "model finished without submitting findings",
  tool_failure: "read-only database tool failed",
  internal_error: "unexpected harness error",
  reviewer_failed: "reviewer agent did not finish",
  reviewer_rejected: "reviewer agent rejected recommendation",
};

const CHECK_LABELS: Record<string, string> = {
  citations: "Citation grounding",
  grounded_citations: "Citation grounding",
  arithmetic: "Arithmetic verification",
  arithmetic_figures: "Arithmetic verification",
  alert_membership: "Alert scope check",
  schema: "Output schema check",
};

const CHECK_DEFINITIONS: Record<string, string> = {
  citations:
    "Verifies that every cited transfer ID exists in the read-only ledger and was actually retrieved during this run.",
  grounded_citations:
    "Verifies that every cited transfer ID exists in the read-only ledger and was actually retrieved during this run.",
  arithmetic:
    "Recalculates every cited amount, currency, sum, and transfer count directly against the stored ledger.",
  arithmetic_figures:
    "Recalculates every cited amount, currency, sum, and transfer count directly against the stored ledger.",
  alert_membership:
    "Confirms that escalation claims cite at least one transfer belonging to the original alert.",
  schema:
    "Validates that the agent output matches the strict Pydantic findings schema with no malformed fields.",
};

const AUDIT_EVENT_LABELS: Record<string, string> = {
  proposal_created: "Recommendation proposed (pending human approval)",
  human_review_created: "Routed to human review",
  approved: "Approved by analyst",
  rejected: "Rejected by analyst",
  approved_with_edits: "Approved with edits by analyst",
};

const REASON_EXPLANATIONS: Record<string, string> = {
  verifier_failed:
    "A deterministic code check failed after 1 retry, so the alert was blocked from auto-closing.",
  verifier_error:
    "The deterministic verification step errored, so a human analyst must review the alert.",
  schema_failed:
    "The model output did not match the required structured format after 1 retry, so a human must review it.",
  limit_steps:
    "The investigation reached its maximum tool-step safety cap before finishing, so it was safely routed to a human.",
  limit_tokens:
    "The investigation reached its token safety cap before finishing, so it was safely routed to a human.",
  limit_time:
    "The investigation reached its time limit before finishing, so it was safely routed to a human.",
  limit_output:
    "The model hit its per-turn output limit before completing the structured findings.",
  refusal: "The model declined to produce a recommendation, so a human analyst must review it.",
  model_error: "An upstream model API error interrupted the run, so a human analyst must review it.",
  no_answer:
    "The model finished without submitting structured findings, so a human analyst must review it.",
  tool_failure:
    "A read-only database lookup failed, so the run stopped safely and routed to a human.",
  internal_error: "An unexpected harness error occurred, so the alert was routed to a human.",
  reviewer_failed:
    "The second-opinion reviewer did not finish, so the alert requires human review.",
  reviewer_rejected:
    "The second-opinion reviewer disagreed with closing this alert, so a human analyst must make the final call.",
};

/** Human review reasons in plain, exact technical words. */
export function reasonLabel(reason: string | null): string {
  if (!reason) return "no reason recorded";
  return REASON_LABELS[reason] ?? reason.replaceAll("_", " ");
}

/** One-sentence plain-English explanation for why a case routed to analyst review. */
export function reasonExplanation(reason: string | null): string {
  if (!reason) return "Routed to a human analyst for review. Alerts never auto-close.";
  return (
    REASON_EXPLANATIONS[reason] ??
    `Stopped safely (${reason.replaceAll("_", " ")}) and routed to a human analyst.`
  );
}

/** Verifier names in clear technical words. */
export function checkLabel(name: string): string {
  return CHECK_LABELS[name] ?? name.replaceAll("_", " ");
}

/** Short technical definition for a deterministic verifier, when known. */
export function checkDefinition(name: string): string | null {
  return CHECK_DEFINITIONS[name] ?? null;
}

/** Audit log event names in clear technical words. */
export function auditEventLabel(event: string): string {
  return AUDIT_EVENT_LABELS[event] ?? event.replaceAll("_", " ");
}

export function actorLabel(actor: string): string {
  if (actor.startsWith("human:")) return actor.slice("human:".length);
  if (actor === "agent-runner") return "Harness (agent runner)";
  return actor.replaceAll("_", " ");
}

export function decisionLabel(decision: string): string {
  if (decision === "approve") return "Approved";
  if (decision === "reject") return "Rejected";
  if (decision === "approve_with_edits") return "Approved with edits";
  return decision;
}
