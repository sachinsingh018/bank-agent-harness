// Reads the committed showcase manifest so tests follow whatever runs the bundle holds.

import { readFileSync } from "node:fs";
import path from "node:path";

interface ManifestIds {
  order: string[];
}

export function firstRunId(): string {
  const file = path.join(process.cwd(), "content", "showcase", "v1", "manifest.json");
  const manifest = JSON.parse(readFileSync(file, "utf8")) as ManifestIds;
  const first = manifest.order[0];
  if (!first) throw new Error("The showcase manifest lists no runs.");
  return first;
}

export interface SplitCounts {
  false_closed: number;
  false_total: number;
  real_closed: number;
  real_total: number;
}

interface ResultsFile {
  prompt_version: string;
  splits: { early: { counts: SplitCounts } };
  heldout: {
    eval_run_id: string;
    prompt_version: string;
    splits: { early: { n: number; counts: SplitCounts }; all: { n: number } };
    human_review: { count: number };
    grounding: { claims: number; grounded: number };
  };
}

export interface ModelRunFile {
  tag: string;
  label: string;
  kind: string;
  notes: string[];
  reviewer?: { label: string; reviewed?: number; rejected?: number };
  splits: { early: { n: number; counts: SplitCounts }; all: { n: number } };
  human_review: { count: number };
  grounding: { claims: number; grounded: number };
}

interface ResultsFileModels {
  model_runs?: ModelRunFile[];
  planned_models?: { label: string; status: string }[];
}

function readResults(): ResultsFile {
  const file = path.join(process.cwd(), "content", "showcase", "v1", "results.json");
  return JSON.parse(readFileSync(file, "utf8")) as ResultsFile;
}

/** The development early split counts from the committed results.json. */
export function earlyCounts(): SplitCounts {
  return readResults().splits.early.counts;
}

/** The held-out block from the committed results.json. */
export function heldout(): ResultsFile["heldout"] {
  return readResults().heldout;
}

/** The development prompt version from the committed results.json. */
export function devPromptVersion(): string {
  return readResults().prompt_version;
}

/** Tagged model runs and planned models from results.json; empty when the bundle has none. */
export function modelRuns(): { runs: ModelRunFile[]; planned: string[] } {
  const file = path.join(process.cwd(), "content", "showcase", "v1", "results.json");
  const body = JSON.parse(readFileSync(file, "utf8")) as ResultsFileModels;
  return {
    runs: body.model_runs ?? [],
    planned: (body.planned_models ?? []).filter((m) => m.status === "planned").map((m) => m.label),
  };
}

export interface RunCard {
  run_id: string;
  model_tag?: string | null;
  model_label?: string | null;
  reviewer_label?: string | null;
}

/** The run cards in the committed showcase.json, in curated order. */
export function runCards(): RunCard[] {
  const file = path.join(process.cwd(), "content", "showcase", "v1", "showcase.json");
  return JSON.parse(readFileSync(file, "utf8")) as RunCard[];
}
