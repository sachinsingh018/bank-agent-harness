// Small pure helpers for the watch pages. Safe to import from client components: no server
// env, no fetch. Types come from api.ts as type-only imports.

import type { FlowGraph, ShowcaseItem, StepActor, StepKind } from "./api";
import type { RunEffort, StepEffort, ToolEffort } from "./bundle-types";

export const PATTERNS = [
  { key: "fan-out", label: "Fan-out" },
  { key: "fan-in", label: "Fan-in" },
  { key: "cycle", label: "Cycle" },
  { key: "scatter-gather", label: "Scatter-gather" },
  { key: "gather-scatter", label: "Gather-scatter" },
] as const;

export const PATTERN_DEFINITIONS: Record<string, string> = {
  "fan-out": "One source account sending rapid transfers to many recipients.",
  "fan-in": "Many source accounts funneling transfers into one recipient.",
  cycle: "Funds routed through a loop of accounts back toward the origin.",
  "scatter-gather":
    "Funds split from one source across intermediary accounts, then reconsolidated at a single destination.",
  "gather-scatter":
    "Funds collected from multiple sources into a hub account, then dispersed to multiple destinations.",
  "FAN-OUT": "One source account sending rapid transfers to many recipients.",
  "FAN-IN": "Many source accounts funneling transfers into one recipient.",
  CYCLE: "Funds routed through a loop of accounts back toward the origin.",
  "SCATTER-GATHER":
    "Funds split from one source across intermediary accounts, then reconsolidated at a single destination.",
  "GATHER-SCATTER":
    "Funds collected from multiple sources into a hub account, then dispersed to multiple destinations.",
};

const TOOL_LABELS: Record<string, string> = {
  prefetch_case_dossier: "Load initial alert, anchor profile, and counterparties",
  get_alert: "Fetch alert metadata and seed transfers",
  get_alert_transactions: "Page through transfers in the alert window",
  get_transaction: "Inspect a single transfer record",
  get_account: "Inspect account profile and activity summary",
  get_account_history: "Query historical transfers for an account",
  get_counterparties: "List direct upstream and downstream counterparties",
  get_transaction_graph: "Trace multi-hop transfer graph",
  sum_transfers: "Compute exact per-currency totals",
  describe_detector: "Read monitoring rule parameters",
  run_pattern_check: "Run structural pattern check on transfer set",
  submit_findings: "Submit structured Pydantic findings",
  submit_review: "Submit second-opinion review verdict",
};

export function toolLabel(name: string): string {
  return TOOL_LABELS[name] ?? name.replaceAll("_", " ");
}

export type OutcomeKey = "escalate" | "close" | "person";

export const OUTCOMES: { key: OutcomeKey; label: string }[] = [
  { key: "escalate", label: "Escalate" },
  { key: "close", label: "Close" },
  { key: "person", label: "Analyst review" },
];

export function patternLabel(detector: string | null): string {
  const found = PATTERNS.find((p) => p.key === detector);
  return found ? found.label : "Alert";
}

/** Where a case ended: a proposal to escalate or close, or analyst review. */
export function outcomeOf(item: { status: string; recommendation: string | null }): OutcomeKey {
  if (item.status !== "proposed") return "person";
  return item.recommendation === "escalate" ? "escalate" : "close";
}

export function outcomeLabel(key: OutcomeKey): string {
  if (key === "escalate") return "Recommended: escalate";
  if (key === "close") return "Recommended: close";
  return "Routed to analyst review";
}

/** The mark class from globals.css for an outcome. */
export function outcomeMark(key: OutcomeKey): "escalate" | "close" | "review" {
  return key === "person" ? "review" : key;
}

export const ACTOR_LABELS: Record<StepActor, string> = {
  rule: "Monitoring rule",
  agent: "Investigator agent",
  tools: "Read-only MCP tools",
  harness: "Harness (verifier & limits)",
  reviewer: "Reviewer agent (second check)",
};

/** A run answered through a Claude Code session: tokens are estimates, cost is not measured. */
export function isRelay(provider: string | null | undefined): boolean {
  return provider === "relay";
}

export function modelLabel(model: { provider: string; model: string }): string {
  if (model.provider === "scripted") return "scripted test run";
  if (isRelay(model.provider)) {
    if (model.model.toLowerCase().includes("gemini")) {
      return "Gemini 3.8 Flash, answered through a relay session";
    }
    return "Claude, answered through a Claude Code session";
  }
  const name = model.model.split("/").pop() ?? model.model;
  return name.replace(/:free$/, "");
}

/** A featured case for the landing page: a real model run that got through the checks, with
 * a few tool calls, else the newest run. */
export function pickFeatured(items: ShowcaseItem[]): ShowcaseItem | null {
  const real = items.filter((i) => i.model.provider !== "scripted" && i.graph.nodes.length > 2);
  const good = real.filter((i) => i.status === "proposed" && i.tool_steps >= 4);
  return good[0] ?? real[0] ?? items[0] ?? null;
}

export function countVisible(graph: FlowGraph, upTo: number): { nodes: number; edges: number } {
  return {
    nodes: graph.nodes.filter((n) => n.step <= upTo).length,
    edges: graph.edges.filter((e) => e.step <= upTo).length,
  };
}

/** Argument values as short text for the step chips. */
export function argText(value: unknown): string {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  if (text === undefined) return "";
  return text.length > 60 ? `${text.slice(0, 57)}...` : text;
}

// ------------------------------------------------------------------ replay pacing and effort

/** Guided mode plays the whole run in about this long. */
export const GUIDED_TOTAL_MS = 60_000;

/** Relative reading time per step kind; guided mode scales these to GUIDED_TOTAL_MS. */
export const STEP_WEIGHT: Record<StepKind, number> = {
  alert: 3400,
  thinking: 3600,
  tool_call: 2200,
  tool_result: 2900,
  retry: 3400,
  checks: 3000,
  review: 3400,
  outcome: 0,
};

/** Milliseconds to stay on each step in guided mode, so the run lasts about total ms. The
 * last step has no delay: the replay stops there. */
export function guidedDelays(kinds: readonly StepKind[], total = GUIDED_TOTAL_MS): number[] {
  const weights = kinds.map((k, i) => (i === kinds.length - 1 ? 0 : STEP_WEIGHT[k] || 1));
  const sum = weights.reduce((a, b) => a + b, 0) || 1;
  return weights.map((w) => Math.round((w / sum) * total));
}

/** Model effort and tool timing for one step, from the bundle effort block. */
export function effortFor(
  effort: RunEffort | null | undefined,
  stepIndex: number,
): { model: StepEffort | null; tool: ToolEffort | null } {
  return {
    model: effort?.per_step?.find((e) => e.step === stepIndex) ?? null,
    tool: effort?.tools?.find((t) => t.step === stepIndex) ?? null,
  };
}

const REVIEW_FAILURES: Record<string, string> = {
  limit_time: "time limit",
  limit_steps: "step limit",
  limit_tokens: "token limit",
  model_error: "model error",
};

/** Plain words for why the reviewer agent stopped, from its stored failure_reason. */
export function reviewFailureText(reason: string | null | undefined): string {
  const why = reason ? (REVIEW_FAILURES[reason] ?? reason.replaceAll("_", " ")) : null;
  return why
    ? `The reviewer agent did not finish (${why}).`
    : "The reviewer agent did not finish.";
}

/** An amount with its currency, grouped for reading: "10,740.09 US Dollar". */
export function amountText(amount: string, currency: string): string {
  const n = Number(amount);
  const value = Number.isFinite(n)
    ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })
    : amount;
  return `${value} ${currency}`;
}

/** Recorded timestamps as "2022-09-06 17:24" (data time, no zone conversion). */
export function shortTs(ts: string): string {
  return ts.replace("T", " ").slice(0, 16);
}

/** Total tokens, in and out, as a grouped number. */
export function tokenText(tokensIn: number, tokensOut: number): string {
  return `${(tokensIn + tokensOut).toLocaleString("en-US")} tokens`;
}

function letterCode(index: number): string {
  let n = index;
  let out = "";
  while (n >= 0) {
    out = String.fromCharCode(65 + (n % 26)) + out;
    n = Math.floor(n / 26) - 1;
  }
  return out;
}

/** Deterministic readable aliases ("Anchor account", "Account A", "Account B", ...) for graph nodes. */
export function buildAccountAliases(
  nodes: readonly { id: string; role?: string }[],
): Map<string, string> {
  const aliases = new Map<string, string>();
  let seq = 0;
  for (const node of nodes) {
    if (aliases.has(node.id)) continue;
    if (node.role === "anchor") {
      aliases.set(node.id, "Anchor account");
    } else {
      aliases.set(node.id, `Account ${letterCode(seq++)}`);
    }
  }
  return aliases;
}

export interface TransferDisplayInfo {
  label: string;
  detail: string;
}

/** Readable transfer labels ("Transfer 1 (5,832.55 Euro)") paired with raw IDs and accounts. */
export function buildTransferInfo(
  graph: FlowGraph,
  aliases: ReadonlyMap<string, string>,
): Map<number, TransferDisplayInfo> {
  const info = new Map<number, TransferDisplayInfo>();
  const all: { txn_id: number; ts: string; amount: string; currency: string; source: string; target: string }[] = [];
  for (const edge of graph.edges) {
    for (const t of edge.transfers ?? []) {
      all.push({ ...t, source: edge.source, target: edge.target });
    }
  }
  all.sort((a, b) => a.ts.localeCompare(b.ts) || a.txn_id - b.txn_id);
  all.forEach((t, idx) => {
    const fromName = aliases.get(t.source) ?? t.source;
    const toName = aliases.get(t.target) ?? t.target;
    info.set(t.txn_id, {
      label: `Transfer ${idx + 1} (${amountText(t.amount, t.currency)})`,
      detail: `Transfer ID ${t.txn_id} | ${fromName} (${t.source}) -> ${toName} (${t.target}) | ${shortTs(t.ts)}`,
    });
  });
  return info;
}
