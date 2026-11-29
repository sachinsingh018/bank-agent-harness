// Plain counts read from results.json for the landing and results pages. Every number comes
// from the bundle; when a field is missing the reader returns null and the page hides that
// part instead of showing a made up value.

import type { HeldoutResults, ModelRun, Results, ResultsSplit } from "./bundle-types";

function num(record: unknown, key: string): number | null {
  if (record === null || typeof record !== "object") return null;
  const value = (record as Record<string, unknown>)[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function rec(record: unknown, key: string): Record<string, unknown> | null {
  if (record === null || typeof record !== "object") return null;
  const value = (record as Record<string, unknown>)[key];
  return value !== null && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

/** How one approach handled one population of alerts, in counts. */
export interface Outcome {
  falseClosed: number;
  falseTotal: number;
  realClosed: number;
  realTotal: number;
}

export interface SplitView {
  n: number;
  agent: Outcome;
  /** Rules alone on the same alerts, or null when the baseline is missing. */
  rules: (Outcome & { raised: number }) | null;
}

/** The agent with human review and the same-population rules baseline for one split. */
export function splitView(split: ResultsSplit | null | undefined): SplitView | null {
  const c = split?.counts;
  const n = split?.n;
  if (
    typeof n !== "number" ||
    typeof c?.false_closed !== "number" ||
    typeof c.false_total !== "number" ||
    typeof c.real_closed !== "number" ||
    typeof c.real_total !== "number"
  ) {
    return null;
  }
  const agent: Outcome = {
    falseClosed: c.false_closed,
    falseTotal: c.false_total,
    realClosed: c.real_closed,
    realTotal: c.real_total,
  };

  // Rules escalate every alert they raise, so they close only what their recall leaves out.
  const b = split?.baseline;
  const raised = num(b, "raised");
  const realTotal = num(b, "true_strict");
  const falseTotal = num(b, "false_strict");
  const recall = num(b, "recall_strict");
  let rules: SplitView["rules"] = null;
  if (raised !== null && realTotal !== null && falseTotal !== null && recall !== null) {
    const realEscalated = Math.round(recall * realTotal);
    const falseEscalated = raised - realEscalated;
    rules = {
      raised,
      falseClosed: falseTotal - falseEscalated,
      falseTotal,
      realClosed: realTotal - realEscalated,
      realTotal,
    };
  }
  return { n, agent, rules };
}

export interface HumanReviewView {
  count: number;
  reasons: { key: string; count: number }[];
}

export function humanReviewView(results: Results | HeldoutResults): HumanReviewView | null {
  const count = num(results.human_review, "count");
  if (count === null) return null;
  const raw = rec(results.human_review, "reasons") ?? {};
  const reasons = Object.entries(raw)
    .filter((entry): entry is [string, number] => typeof entry[1] === "number")
    .map(([key, value]) => ({ key, count: value }))
    .sort((a, b) => b.count - a.count || a.key.localeCompare(b.key));
  return { count, reasons };
}

export interface GroundingView {
  claims: number;
  grounded: number;
}

export function groundingView(held: HeldoutResults): GroundingView | null {
  const claims = num(held.grounding, "claims");
  const grounded = num(held.grounding, "grounded");
  return claims === null || grounded === null ? null : { claims, grounded };
}

/** The held-out block when results.json says the headline comes from it, else null. */
export function headlineHeldout(results: Results | null | undefined): HeldoutResults | null {
  if (!results || results.headline_source !== "heldout") return null;
  return results.heldout ?? null;
}

export interface ModelRunView {
  tag: string;
  label: string;
  kind: "heldout" | "dev_sample";
  evalRunId: string | null;
  promptVersion: string | null;
  early: SplitView;
  /** Alerts in the whole run, early and late. */
  total: number | null;
  reviewCount: number | null;
  grounding: GroundingView | null;
  notes: string[];
  /** Short checker name for the table marker, null when no checker was on. */
  checker: string | null;
}

export interface ModelsView {
  heldout: ModelRunView[];
  devSample: ModelRunView[];
  planned: string[];
}

/** "Claude Haiku" from a reviewer label such as "Claude Haiku, answered through ...". */
function checkerName(run: ModelRun): string | null {
  const label = run.reviewer?.label;
  if (typeof label !== "string" || label.trim() === "") return null;
  return label.split(",")[0]?.trim() || null;
}

function modelRunView(run: ModelRun): ModelRunView | null {
  const early = splitView(run.splits?.early);
  const kind = run.kind === "heldout" || run.kind === "dev_sample" ? run.kind : null;
  if (!early || !kind || !run.tag || !run.label) return null;
  return {
    tag: run.tag,
    label: run.label,
    kind,
    evalRunId: run.eval_run_id ?? null,
    promptVersion: run.prompt_version ?? null,
    early,
    total: splitView(run.splits?.all)?.n ?? null,
    reviewCount: humanReviewView(run)?.count ?? null,
    grounding: groundingView(run),
    notes: (run.notes ?? []).filter((n): n is string => typeof n === "string"),
    checker: checkerName(run),
  };
}

/** Model runs split by kind, plus planned model labels. Null when results.json has no usable
 *  model_runs, so the page hides the section. */
export function modelsView(results: Results | null | undefined): ModelsView | null {
  const runs = results?.model_runs;
  if (!Array.isArray(runs)) return null;
  const views = runs.map(modelRunView).filter((v): v is ModelRunView => v !== null);
  if (views.length === 0) return null;
  const planned = (results?.planned_models ?? [])
    .filter((m) => m?.status === "planned" && typeof m.label === "string")
    .map((m) => m.label as string);
  return {
    heldout: views.filter((v) => v.kind === "heldout"),
    devSample: views.filter((v) => v.kind === "dev_sample"),
    planned,
  };
}

export interface RulesContext {
  alerts: number;
  real: number;
  false: number;
  population: string | null;
}

export function rulesContext(results: Results): RulesContext | null {
  const r = results.rules_171;
  const alerts = num(r, "alerts");
  const real = num(r, "true_strict");
  const falseCount = num(r, "false_strict");
  if (alerts === null || real === null || falseCount === null) return null;
  const population =
    r !== null && typeof r === "object" ? (r as Record<string, unknown>).population : null;
  return {
    alerts,
    real,
    false: falseCount,
    population: typeof population === "string" ? population : null,
  };
}

/** Plain words for the reasons a case was routed to analyst review. Unknown keys show as recorded. */
export const REVIEW_REASONS: Record<string, string> = {
  verifier_failed: "failed deterministic verification after 1 retry",
  limit_steps: "step budget reached before submitting findings",
  limit_tokens: "token budget reached before submitting findings",
  limit_time: "wall-clock time limit reached",
  schema_failed: "invalid structured output schema after 1 retry",
  reviewer_failed: "reviewer agent did not finish",
  reviewer_rejected: "reviewer agent rejected recommendation",
};
