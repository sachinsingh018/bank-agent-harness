# 0011: Relay provider and the Claude runs shown on the site

**What:** A relay model provider lets a Claude Code session answer the harness's model calls through files: the harness writes a request, the session writes the answer, the loop continues unchanged. Two local eval runs used it and are now shown on /results as tagged model runs next to Nemotron:
- Held-out run 20261121T151107Z-5cdc9d (73 alerts) and dev sample run 20261121T152522Z-c3f54c (27 alerts).
- Both ran with prompt v5, the checker (reviewer agent) off, concurrency 20 and max-wall 1800 s.
- `results.json` gains `model_runs` (Nemotron held-out, Claude held-out, Claude dev sample, each with tag, label, kind and notes) and `planned_models` (DeepSeek). Every older key is unchanged.

**Why:** There was no API credit for a paid model. The relay gives a second model on the same alerts, tools, verifiers and scoring, so the comparison is at least on the same harness.

**Naming:** Results are tagged `claude-code-session`, not `claude-opus-5-5` or any API model ID. It is not a paid API run of a Claude API model, and the site says so.

**Limits, stated on the site:**
- Isolation of labels is by instruction only. The answering agents were told to use only the harness tools and not to look up labels. That is an instruction, not a technical block.
- Token counts are estimates and cost per case is not measured.
- No reviewer agent was used.
- The dev sample is 27 alerts drawn by a fixed hash rule. It is indicative only, and the prompts were tuned on development alerts.
- The sample file was reworded after the run: alert ids are unchanged, only the `created_by` text, so its file hash differs from the one in the run manifest.
- AL-0679023ed0bc, one of the 27 sampled alerts, had been seen in project notes, so the answering session may have known its outcome.

**Exporter and site:** Claude score files are optional in the exporter: a missing file skips that entry, so the old export still works. The /results section is hidden when `model_runs` is absent. The landing headline stays the held-out Nemotron run.

**Alternatives:**
- Wait for API credit: delays any second-model result with no benefit to the harness work.
- Run a free OpenRouter model only: no stronger model to compare against.
- Hide the caveats and label the runs as Claude Opus: misleading, so rejected.

## Addendum, 2026-11-28: Nemotron with a Claude Haiku checker

**What:** Eval run 20261128T155109Z-f2dafd is a second run of Nemotron 3 Ultra (free model, prompt v5) on the 73 held-out alerts, this time with the checker (reviewer agent, prompt v2, max 3 tool steps) on. The checker was Claude Haiku answering through a Claude Code session via the relay. It is the fourth entry in `model_runs`, tagged nemotron with label "Nemotron 3 Ultra with a Claude Haiku checker" and a `reviewer` block of checker counts. The /results table shows a "Checker: Claude Haiku" marker on that row.

**Setup:** Commit f1d00f9 added the `claude-haiku-session` profile and `--reviewer-max-wall-seconds`. Concurrency 10, reviewer wall clock 900 s. The first attempt was stopped after about 36 tool calls and restarted with higher concurrency under a new relay run id. One helper made a stray Claude Docs guide call that had no effect on any answer.

**Limits, stated on the site:** It is the same alerts, model and prompt as the first Nemotron run, so the difference includes ordinary run to run variation. Token counts are estimates and cost is not measured. The helpers were told to use only the harness tools, an instruction and not a block. Every case the checker rejects goes to an analyst, so recall rose but most cases went to review.

## Addendum, 2026-11-28: model badges and more Claude replays

**What:** Each run card in `showcase.json` now carries `model_tag` (nemotron, claude or null), `model_label` and, when the run has a recorded checker review whose model we can name, `reviewer_label`. They come only from the recorded `agent_runs.model` and `agent_reviews.model`. An unknown model gets no tag and a neutral badge; an unknown reviewer model is left out. The site shows a text badge with an abstract mark (not a logo) in the gallery, above each replay and in the case file header.
- Eight more replays from the 27 Claude dev sample runs (story "claude-dev-sample"): 2 true positives escalated, 1 true positive closed (a miss), 3 escalated false positives, 2 false positives cleared. Held-out alerts are still never replays. No run had a retry or verifier failure, so none is shown.
- DeepSeek has run nothing, so it has no badge. /watch and /results say only that it was tried separately by the author and its results are not in this dataset.
- AL-0679023ed0bc, one of the new cases, had been seen in project notes (see above).
- `harness/test_no_model_ids.py` allows the story id `claude-dev-sample`, which only starts like a model id.

## Addendum, 2026-11-29: Gemini 3.8 Flash relay runs and Gemini badge

**What:** Two local eval runs used the `gemini-session` relay profile (Gemini 3.8 Flash workers answering through `evals/relay`) with prompt v5, maker-only (`--no-review`), max-wall 1800 s, and are now shown on `/results` and `/watch`:
- Held-out run `20261129T232347Z-7f688e` (73 alerts, concurrency 15).
- Dev sample run `20261129T231248Z-587d18` (27 alerts, concurrency 10).
- Eight replays from the 27 dev sample alerts (story `gemini-dev-sample`, matching the same 8 alerts as `claude-dev-sample`): 3 true positives escalated, 3 false positives cleared, 2 false positives escalated.
- `apps/web/app/_ui/model-badge.tsx` adds the Gemini mark and `evals/export_showcase.py` maps `gemini*` models to `("gemini", "Gemini 3.8 Flash")`, which also populates the `/watch?model=gemini` filter chip.

**Limits, stated on the site:**
- This is a Gemini 3.8 Flash relay session, not a paid API run.
- Isolation of labels is by instruction only: the answering workers were told to use only the tools and data in `req_<n>.json` and not to inspect `transaction_labels`, `evals/datasets/`, `docs/session-log.md`, or `apps/web/content/showcase/v1/`. That is an instruction, not a technical block.
- Token counts are estimates (`characters / 4` of the request and response JSON) and cost per case is not measured.
- No reviewer agent was used.
- In the held-out run, 2 cases (`AL-93b61dc94674` and `AL-967d6c0484d7`) hit the 1800 s wall-clock limit during a 20-minute quota reset and were routed to analyst review.
- `harness/test_no_model_ids.py` allows the story id `gemini-dev-sample`.
