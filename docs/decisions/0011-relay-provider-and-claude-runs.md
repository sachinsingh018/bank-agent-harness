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
