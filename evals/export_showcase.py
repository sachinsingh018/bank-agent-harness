"""Export the curated showcase runs as a static JSON bundle for the public site (replay only).

Usage:
    python -m evals.export_showcase --database-url <local url> --export-date 2026-11-19 \
        --git-commit <sha> --out apps/web/content/showcase/v1

Read only. It calls the existing API functions (get_run_steps, get_run) and builds showcase
cards with the API's own helpers, without changing them, on an engine whose every transaction
is read only, and looks up edge transfers through the guarded tool engine. It refuses a
non-local database, scripted runs, alerts outside the development list or inside the held-out
list, runs whose results.jsonl is missing, and files over the size limits. Held-out alerts
appear only as aggregate eval counts in results.json, never as replay cases. Only allowlisted
fields are written. Output is deterministic: sorted keys, fixed separators, trailing newline,
no clock reads.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from sqlalchemy import Engine, create_engine, select

from apps.api.queue import TRACE_FILE_NAME, ModelInfo, RunDetail, get_run, review_state
from apps.api.replay import alert_card, card_graph
from apps.api.watch import RunSteps, ShowcaseItem, get_run_steps, teaser
from harness.db.models import Alert
from harness.db.records_models import AgentReview, AgentRun, RunTraceRow
from harness.db.session import DatabaseConnectionError, is_local_url
from tools.aml.db import build_tool_engine, open_readonly
from tools.aml.models import TransactionInput, TransferRecord
from tools.aml.paging import ToolFailure
from tools.aml.queries import get_transaction

FORMAT = 1
SCRIPTED = "scripted"
RAW_CAP = 2000
MAX_RUN_BYTES = 120_000
MAX_BUNDLE_BYTES = 1_500_000
EVENT_PAYLOAD_KEYS = frozenset(
    {"event", "status", "reason", "recommendation", "confidence", "typology", "decision", "note"}
)
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")

DEV_DATASET = Path("evals/datasets/aml_alerts_dev_v1.json")
HELDOUT_DATASET = Path("evals/datasets/aml_alerts_heldout_v1.json")
SCORE_PATH = Path("evals/runs/20261118T234719Z-cd5c6c/score.json")
HELDOUT_SCORE_PATH = Path("evals/runs/20261120T032954Z-00b166/score.json")
CLAUDE_HELDOUT_SCORE_PATH = Path("evals/runs/20261121T151107Z-5cdc9d/score.json")
CLAUDE_DEV_SCORE_PATH = Path("evals/runs/20261121T152522Z-c3f54c/score.json")
NEMOTRON_CHECKED_SCORE_PATH = Path("evals/runs/20261128T155109Z-f2dafd/score.json")
GEMINI_HELDOUT_SCORE_PATH = Path("evals/runs/20261129T232347Z-7f688e/score.json")
GEMINI_DEV_SCORE_PATH = Path("evals/runs/20261129T231248Z-587d18/score.json")
RULES_BASELINE = Path("evals/baselines/aml_rules_v1.json")


class ExportError(Exception):
    """The export was refused. The message says why, in plain words."""


@dataclass(frozen=True)
class Story:
    id: str
    title: str


@dataclass(frozen=True)
class Curated:
    run_id: str
    label: str
    caption: str
    story: str | None  # a Story id, or None for a single case


STORIES: tuple[Story, ...] = (
    Story("prompt-versions", "One alert, four prompt versions"),
    Story("other-detectors", "True positives across other scenarios"),
    Story("claude-dev-sample", "Claude on the same development alerts"),
    Story("gemini-dev-sample", "Gemini 3.8 Flash on the same development alerts"),
)

# The gallery, in order. Labels and captions are written by hand from the stored runs.
CURATED: tuple[Curated, ...] = (
    Curated(
        "f7eb0d02-e996-4921-9278-1762e0e5ed03",
        "True positive, escalated",
        "Prompt v1 recommended escalating this fan-out alert at confidence 0.85.",
        "prompt-versions",
    ),
    Curated(
        "823c8309-3f1d-465e-8b70-5ffb4fe19909",
        "True positive, escalated faster",
        "Prompt v2 recommended escalating the same alert at confidence 0.75, in about 73 "
        "seconds against 187 for v1.",
        "prompt-versions",
    ),
    Curated(
        "29c00e8b-abe7-4fd9-80a1-1f920c492ab0",
        "False negative, closed",
        "Prompt v3 recommended closing the same alert at confidence 0.15. The alert is a true "
        "positive, so this is a false negative. The analyst rejected the closure.",
        "prompt-versions",
    ),
    Curated(
        "e75bcdb8-6779-4261-afed-3e70f759a2ff",
        "Routed to analyst review",
        "Prompt v5 also recommended closing it at confidence 0.15, as v4 did. The reviewer "
        "agent hit its time limit, so the case was routed to analyst review. The analyst "
        "rejected the closure: the alert is a true positive.",
        "prompt-versions",
    ),
    Curated(
        "029a419f-6e72-4ef8-85da-25a6fe1d5e8e",
        "True positive, escalated",
        "Prompt v3 recommended escalating this scatter-gather alert at confidence 0.9.",
        "other-detectors",
    ),
    Curated(
        "20be587f-cbd0-4b2c-ad74-fbee69513bb5",
        "True positive, escalated",
        "Prompt v3 recommended escalating this fan-in alert at confidence 0.75.",
        "other-detectors",
    ),
    Curated(
        "70353513-1255-4b6f-aba7-267c3402dd6e",
        "False positive, cleared",
        "Prompt v3 recommended closing this cycle alert at confidence 0.15. The ground truth "
        "labels it a false positive.",
        None,
    ),
    Curated(
        "61e56e79-9dd9-4115-8172-36e7775ddc24",
        "Failed validation, routed to analyst",
        "The findings failed the deterministic checks after one retry, so the case was routed "
        "to analyst review. The analyst rejected the escalation: only 2 of 31 transfers are "
        "laundering.",
        None,
    ),
    Curated(
        "3cfe3322-034a-4cf3-a253-aee09dae5195",
        "True positive, escalated",
        "Claude, answered through a Claude Code session, recommended escalating this "
        "scatter-gather alert at confidence 0.82. The alert is a true positive, so the "
        "recommendation was right.",
        "claude-dev-sample",
    ),
    Curated(
        "9533c9c0-e990-42f1-a300-6a38e0df8f4a",
        "True positive, escalated",
        "Claude, answered through a Claude Code session, recommended escalating this fan-in "
        "alert at confidence 0.65. The alert is a true positive, so the recommendation was "
        "right.",
        "claude-dev-sample",
    ),
    Curated(
        "0b8f69d4-e1d8-42ad-a00c-9f51fd7582ec",
        "True positive, closed",
        "Claude, answered through a Claude Code session, recommended closing this fan-out "
        "alert at confidence 0.35. The alert is a true positive, so this is a false negative. "
        "It is the same alert as the first case in this library.",
        "claude-dev-sample",
    ),
    Curated(
        "1a2b2442-778d-4fa8-85c6-6ca202e25437",
        "Escalated, a false positive",
        "Claude, answered through a Claude Code session, recommended escalating this fan-out "
        "alert at confidence 0.55. Under strict truth it is a false positive, though some of "
        "its transfers are labelled laundering. An analyst would have worked it.",
        "claude-dev-sample",
    ),
    Curated(
        "14682335-957b-422a-af9a-cf97e2c7f639",
        "Escalated, a false positive",
        "Claude, answered through a Claude Code session, recommended escalating this "
        "gather-scatter alert at confidence 0.55. Under strict truth it is a false positive, "
        "though some of its transfers are labelled laundering.",
        "claude-dev-sample",
    ),
    Curated(
        "4e321be1-db7a-4e8b-90e2-323b973ce725",
        "Escalated, a false positive",
        "Claude, answered through a Claude Code session, recommended escalating this fan-in "
        "alert at confidence 0.55. Under strict truth it is a false positive, though some of "
        "its transfers are labelled laundering.",
        "claude-dev-sample",
    ),
    Curated(
        "0844eac5-58a5-4f9c-8f85-1a59528b6ed1",
        "False positive, cleared",
        "Claude, answered through a Claude Code session, recommended closing this fan-out "
        "alert at confidence 0.15. The ground truth labels it a false positive, so the "
        "recommendation was right.",
        "claude-dev-sample",
    ),
    Curated(
        "9a1e9405-a43c-4939-84ea-a8405e56c9ea",
        "False positive, cleared",
        "Claude, answered through a Claude Code session, recommended closing this "
        "gather-scatter alert at confidence 0.15. The ground truth labels it a false "
        "positive, so the recommendation was right.",
        "claude-dev-sample",
    ),
    Curated(
        "56c3ff9b-b260-4a0a-be62-e9d89122cc01",
        "True positive, escalated",
        "Gemini 3.8 Flash, answered through a relay session, recommended escalating this "
        "scatter-gather alert at confidence 0.85. The alert is a true positive, so the "
        "recommendation was right.",
        "gemini-dev-sample",
    ),
    Curated(
        "4ae69cc5-168d-4f41-be9f-d7ca1b0a9a67",
        "True positive, escalated",
        "Gemini 3.8 Flash, answered through a relay session, recommended escalating this "
        "fan-in alert at confidence 0.82. The alert is a true positive, so the "
        "recommendation was right.",
        "gemini-dev-sample",
    ),
    Curated(
        "6e4b4ba3-3c6c-4ef0-ae09-9f781253a2d0",
        "True positive, escalated",
        "Gemini 3.8 Flash, answered through a relay session, recommended escalating this "
        "fan-out alert at confidence 0.85. It is the same alert as the first case in this "
        "library, and the recommendation was right.",
        "gemini-dev-sample",
    ),
    Curated(
        "1132095c-4892-443d-84df-ede0918905a0",
        "False positive, cleared",
        "Gemini 3.8 Flash, answered through a relay session, recommended closing this "
        "fan-out alert at confidence 0.2. The ground truth labels it a false positive, so "
        "the recommendation was right.",
        "gemini-dev-sample",
    ),
    Curated(
        "99a5afbc-374d-445e-93f8-6da01a3abb0f",
        "Escalated, a false positive",
        "Gemini 3.8 Flash, answered through a relay session, recommended escalating this "
        "gather-scatter alert at confidence 0.55. Under strict truth it is a false "
        "positive, though some of its transfers are labelled laundering.",
        "gemini-dev-sample",
    ),
    Curated(
        "96204301-ced4-4939-836e-dff2082fcaec",
        "Escalated, a false positive",
        "Gemini 3.8 Flash, answered through a relay session, recommended escalating this "
        "fan-in alert at confidence 0.75. Under strict truth it is a false positive, "
        "though some of its transfers are labelled laundering.",
        "gemini-dev-sample",
    ),
    Curated(
        "1d693574-9d85-48f0-8f82-c88e705236eb",
        "False positive, cleared",
        "Gemini 3.8 Flash, answered through a relay session, recommended closing this "
        "fan-out alert at confidence 0.15. The ground truth labels it a false positive, so "
        "the recommendation was right.",
        "gemini-dev-sample",
    ),
    Curated(
        "34052124-b3ac-4ed8-89fb-51c0d82c6d85",
        "False positive, cleared",
        "Gemini 3.8 Flash, answered through a relay session, recommended closing this "
        "gather-scatter alert at confidence 0.15. The ground truth labels it a false "
        "positive, so the recommendation was right.",
        "gemini-dev-sample",
    ),
)
FEATURED = "f7eb0d02-e996-4921-9278-1762e0e5ed03"


@dataclass(frozen=True)
class Sources:
    """Files the export reads besides the database. Tests pass temporary ones."""

    dev_dataset: Path = DEV_DATASET
    heldout_dataset: Path = HELDOUT_DATASET
    score: Path = SCORE_PATH
    heldout_score: Path = HELDOUT_SCORE_PATH
    claude_heldout_score: Path = CLAUDE_HELDOUT_SCORE_PATH
    claude_dev_score: Path = CLAUDE_DEV_SCORE_PATH
    nemotron_checked_score: Path = NEMOTRON_CHECKED_SCORE_PATH
    gemini_heldout_score: Path = GEMINI_HELDOUT_SCORE_PATH
    gemini_dev_score: Path = GEMINI_DEV_SCORE_PATH
    rules_baseline: Path = RULES_BASELINE


# ------------------------------------------------------------------ helpers


def dumps(value: Any) -> bytes:
    """Stable JSON: sorted keys, compact fixed separators, UTF-8, trailing newline. Compact,
    not indented, because indenting pushes the longest curated run over MAX_RUN_BYTES."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return (text + "\n").encode("utf-8")


def _read_json(path: Path, what: str) -> Any:
    if not path.is_file():
        raise ExportError(f"{what} not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ExportError(f"{what} is not valid JSON: {path}") from None


def _alert_ids(path: Path, what: str) -> frozenset[str]:
    body = _read_json(path, what)
    ids = body.get("alert_ids") if isinstance(body, dict) else None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise ExportError(f"{what} has no alert_ids list: {path}")
    return frozenset(ids)


def readonly_engine(url: str) -> Engine:
    """A plain engine for a local URL where every transaction is read only."""
    if not is_local_url(url):
        raise ExportError("refusing a non-local database URL")
    return create_engine(
        url,
        echo=False,
        hide_parameters=True,
        connect_args={"options": "-c default_transaction_read_only=on"},
    )


def _call[T](run_id: str, fn: Callable[..., T], *args: Any) -> T:
    try:
        return fn(*args)
    except HTTPException as exc:
        raise ExportError(f"run {run_id}: {exc.detail} (status {exc.status_code})") from None


# ------------------------------------------------------------------ run facts


@dataclass(frozen=True)
class RunFacts:
    run_id: str
    case_id: str
    profile: str
    provider: str
    trace_path: str | None
    ruleset_version: str | None


def read_run_facts(engine: Engine, run_ids: Iterable[str]) -> dict[str, RunFacts]:
    ids = list(run_ids)
    stmt = (
        select(
            AgentRun.run_id,
            AgentRun.case_id,
            AgentRun.profile,
            AgentRun.provider,
            AgentRun.trace_path,
            Alert.ruleset_version,
        )
        .outerjoin(Alert, Alert.alert_id == AgentRun.case_id)
        .where(AgentRun.run_id.in_(ids))
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt).all()
    return {
        r.run_id: RunFacts(
            r.run_id, r.case_id, r.profile, r.provider, r.trace_path, r.ruleset_version
        )
        for r in rows
    }


def check_run(
    facts: RunFacts | None, run_id: str, dev: frozenset[str], held: frozenset[str]
) -> str:
    """Refuse a run that must not be shown. Returns its ruleset version."""
    if facts is None:
        raise ExportError(f"run {run_id}: not found")
    if SCRIPTED in (facts.profile, facts.provider):
        raise ExportError(f"run {run_id}: scripted runs are never exported")
    if facts.case_id in held:
        raise ExportError(f"run {run_id}: alert {facts.case_id} is held out")
    if facts.case_id not in dev:
        raise ExportError(f"run {run_id}: alert {facts.case_id} is not a development alert")
    path = Path(facts.trace_path) if facts.trace_path else None
    if path is None or path.name != TRACE_FILE_NAME or not path.is_file():
        raise ExportError(
            f"run {run_id}: {TRACE_FILE_NAME} is missing at {facts.trace_path!r}; "
            "the export needs the local eval run folder"
        )
    if facts.ruleset_version is None:
        raise ExportError(f"run {run_id}: alert {facts.case_id} is not in the alerts table")
    return facts.ruleset_version


def _finding(findings: Any, key: str) -> Any:
    return findings.get(key) if isinstance(findings, dict) else None


def showcase_items(engine: Engine, run_ids: Iterable[str]) -> dict[str, ShowcaseItem]:
    """Showcase cards for the curated runs only, built the way GET /showcase builds them.
    The API lists only the newest runs, so later eval runs would push curated runs off it."""
    stmt = (
        select(
            AgentRun.run_id,
            AgentRun.case_id,
            AgentRun.created_at,
            AgentRun.status,
            AgentRun.reason,
            AgentRun.findings,
            AgentRun.tool_steps,
            AgentRun.profile,
            AgentRun.provider,
            AgentRun.model,
            RunTraceRow.case_card,
            AgentReview.run_id.label("review_run_id"),
            AgentReview.verdict.label("review_verdict"),
        )
        .join(RunTraceRow, RunTraceRow.run_id == AgentRun.run_id)
        .outerjoin(AgentReview, AgentReview.run_id == AgentRun.run_id)
        .where(AgentRun.run_id.in_(list(run_ids)))
    )
    with engine.connect() as conn:
        rows = conn.execute(stmt).all()
    items: dict[str, ShowcaseItem] = {}
    for r in rows:
        recommendation = _finding(r.findings, "recommendation")
        confidence = _finding(r.findings, "confidence")
        items[r.run_id] = ShowcaseItem(
            run_id=r.run_id,
            case_id=r.case_id,
            created_at=r.created_at,
            status=r.status,
            reason=r.reason,
            recommendation=recommendation if isinstance(recommendation, str) else None,
            confidence=float(confidence) if isinstance(confidence, int | float) else None,
            typology=_finding(r.findings, "typology"),
            review_verdict=review_state(r.review_verdict, r.review_run_id is not None),
            tool_steps=r.tool_steps,
            model=ModelInfo(profile=r.profile, provider=r.provider, model=r.model),
            alert=alert_card(r.case_card, r.case_id),
            graph=card_graph(r.case_card),
            teaser=teaser(r.status, r.reason, recommendation, r.tool_steps),
        )
    return items


def model_badge(model: str) -> tuple[str | None, str]:
    """Tag and readable label from a recorded model string. Only models seen in the data are
    mapped; anything else gets no tag and its own recorded name, never a guess."""
    lowered = model.lower()
    if "nemotron" in lowered:
        return "nemotron", "Nemotron 3 Ultra"
    if lowered.startswith("claude"):
        if "haiku" in lowered:
            return "claude", "Claude Haiku"
        return "claude", "Claude"
    if lowered.startswith("gemini"):
        return "gemini", "Gemini 3.8 Flash"
    return None, model.split("/")[-1].removesuffix(":free")


def review_models(engine: Engine, run_ids: Iterable[str]) -> dict[str, str]:
    """The recorded model of each run's checker review, for runs that have one."""
    stmt = select(AgentReview.run_id, AgentReview.model).where(
        AgentReview.run_id.in_(list(run_ids))
    )
    with engine.connect() as conn:
        return {r.run_id: r.model for r in conn.execute(stmt).all()}


def badge_fields(model: str, reviewer_model: str | None) -> dict[str, Any]:
    """Badge fields for a run card, from recorded data only. reviewer_label is left out when
    there is no review or its recorded model is not one we can name."""
    tag, label = model_badge(model)
    out: dict[str, Any] = {"model_tag": tag, "model_label": label}
    if reviewer_model is not None:
        reviewer_tag, reviewer_label = model_badge(reviewer_model)
        if reviewer_tag is not None:
            out["reviewer_label"] = reviewer_label
    return out


# ------------------------------------------------------------------ transfers on edges


def _account(ref: Any) -> str:
    return f"{ref.bank}/{ref.acct}"


def lookup_transfers(tool_engine: Engine, txn_ids: Iterable[int]) -> dict[int, TransferRecord]:
    found: dict[int, TransferRecord] = {}
    with open_readonly(tool_engine) as conn:
        for txn_id in sorted(set(txn_ids)):
            try:
                found[txn_id] = get_transaction(conn, TransactionInput(txn_id=txn_id))
            except ToolFailure:
                continue
    return found


def edge_transfers(edge: dict[str, Any], known: dict[int, TransferRecord]) -> list[dict[str, Any]]:
    """Transfers of one edge that exist and run from its source to its target, in time order."""
    out: list[TransferRecord] = []
    for txn_id in edge.get("txn_ids", []):
        t = known.get(txn_id)
        if t is None:
            continue
        if _account(t.from_account) != edge["source"] or _account(t.to_account) != edge["target"]:
            continue
        out.append(t)
    out.sort(key=lambda t: (t.ts, t.txn_id))
    return [
        {
            "txn_id": t.txn_id,
            "ts": t.ts.isoformat(),
            "amount": t.amount_paid.value,
            "currency": t.amount_paid.currency,
        }
        for t in out
    ]


def add_transfers(graph: dict[str, Any], known: dict[int, TransferRecord]) -> None:
    for edge in graph.get("edges", []):
        edge["transfers"] = edge_transfers(edge, known)


def graph_txn_ids(graph: dict[str, Any]) -> set[int]:
    return {t for e in graph.get("edges", []) for t in e.get("txn_ids", [])}


# ------------------------------------------------------------------ allowlist


def steps_out(steps: RunSteps) -> dict[str, Any]:
    body = steps.model_dump(mode="json")
    for step in body["steps"]:
        raw = step.get("raw")
        if isinstance(raw, str) and len(raw) > RAW_CAP:
            step["raw"] = raw[:RAW_CAP]
            step["raw_truncated"] = True
    return body


def case_out(detail: RunDetail) -> dict[str, Any]:
    body = detail.model_dump(mode="json", exclude={"trace_id"})
    for event in body["events"]:
        payload = event.get("payload") or {}
        event["payload"] = {k: v for k, v in payload.items() if k in EVENT_PAYLOAD_KEYS}
    return body


def provenance(detail: RunDetail, ruleset_version: str) -> dict[str, Any]:
    return {
        "recorded_at": detail.created_at.isoformat(),
        "model": detail.model.model,
        "provider": detail.model.provider,
        "prompt_version": detail.prompt.version,
        "ruleset_version": ruleset_version,
    }


def effort(steps: RunSteps, detail: RunDetail) -> dict[str, Any]:
    """Tokens and latency per tool_call step, only when model calls line up one to one with
    tool_call steps; run totals always; tool durations matched to steps by order and name."""
    call_steps = [s for s in steps.steps if s.kind == "tool_call"]
    calls = detail.model_calls
    per_step: list[dict[str, Any]] | None = None
    if calls and len(calls) == len(call_steps):
        per_step = [
            {
                "step": s.index,
                "tokens_in": c.input_tokens,
                "tokens_out": c.output_tokens,
                "latency_ms": c.latency_ms,
            }
            for s, c in zip(call_steps, calls, strict=True)
        ]
    tools: list[dict[str, Any]] | None = None
    if detail.tool_calls is not None:
        aligned = len(detail.tool_calls) == len(call_steps) and all(
            t.name == s.tool for t, s in zip(detail.tool_calls, call_steps, strict=True)
        )
        tools = [
            {
                "index": t.index,
                "step": call_steps[i].index if aligned else None,
                "name": t.name,
                "ok": t.ok,
                "duration_ms": t.duration_ms,
            }
            for i, t in enumerate(detail.tool_calls)
        ]
    return {
        "per_step": per_step,
        "tools": tools,
        "totals": {
            "model_calls": len(calls),
            "tokens_in": detail.totals.input_tokens,
            "tokens_out": detail.totals.output_tokens,
            "latency_ms": sum(c.latency_ms for c in calls),
            "wall_ms": detail.wall_ms,
            "cost_usd": detail.cost_usd,
        },
    }


# ------------------------------------------------------------------ results


def _split(score: dict[str, Any], name: str) -> dict[str, Any]:
    split = score["splits"][name]
    baseline = split["baseline"]
    strict = split["agent_with_human_review"]["strict"]
    return {
        "n": split["alerts"],
        "baseline": baseline,
        "agent_with_human_review": {"strict": strict},
        "counts": {
            "false_total": baseline["false_strict"],
            "real_total": baseline["true_strict"],
            "false_closed": strict["tn"],
            "real_closed": strict["fn"],
        },
    }


def _heldout(score: dict[str, Any]) -> dict[str, Any]:
    """Counts from the held-out eval run, in the same shape as the development block. Only
    aggregate counts: held-out alerts are never exported as replay cases."""
    every = score["splits"]["all"]
    return {
        "eval_run_id": score["run_id"],
        "dataset": score["dataset"]["name"],
        "model": score["model"]["model"],
        "prompt_version": score["prompt"]["version"],
        "late_cutoff": score["late_cutoff"],
        "headline": "early",
        "splits": {name: _split(score, name) for name in ("early", "all")},
        "human_review": every["human_review"],
        "grounding": every["grounding"],
    }


NEMOTRON_LABEL = "Nemotron 3 Ultra, free model on OpenRouter"
CLAUDE_LABEL = "Claude, answered through a Claude Code session"
GEMINI_LABEL = "Gemini 3.8 Flash, answered through a relay session"
NEMOTRON_NOTES = ["Free model, so the cost per case was $0.", "The reviewer agent was off."]
CLAUDE_NOTES = [
    "Token counts are estimates and the cost per case is not measured.",
    "This is not a paid API run of a Claude API model.",
    "The answering agents were told to use only the harness tools. That is an instruction, "
    "not a technical block.",
    "No reviewer agent was used.",
]
GEMINI_NOTES = [
    "Token counts are estimates (characters / 4) and the cost per case is not measured.",
    "This is a Gemini 3.8 Flash relay session, not a paid API run.",
    "The answering agents were told to use only the harness tools. That is an instruction, "
    "not a technical block.",
    "No reviewer agent was used.",
]


def _dev_note(score: dict[str, Any]) -> str:
    n = score["splits"]["all"]["alerts"]
    return f"The dev sample is {n} alerts drawn by a fixed hash rule and is indicative only."


PLANNED_MODELS: list[dict[str, str]] = [
    {"tag": "deepseek", "label": "DeepSeek", "status": "planned"}
]


def _model_run(
    score: dict[str, Any], *, tag: str, label: str, kind: str, notes: list[str]
) -> dict[str, Any]:
    return {**_heldout(score), "tag": tag, "label": label, "kind": kind, "notes": notes}


NEMOTRON_CHECKED_LABEL = "Nemotron 3 Ultra with a Claude Haiku checker"
CHECKER_LABEL = "Claude Haiku, answered through a Claude Code session"


def _checked_reviewer(score: dict[str, Any]) -> dict[str, Any]:
    """Checker counts from score.json splits.all.review. A missing key is left out."""
    review = score["splits"]["all"].get("review") or {}
    closes = review.get("rejected_closes") or {}
    out: dict[str, Any] = {"label": CHECKER_LABEL}
    for key, value in (
        ("reviewed", review.get("reviewed")),
        ("approved", review.get("approved")),
        ("rejected", review.get("rejected")),
        ("rejected_closes_that_were_correct", closes.get("true_negative")),
        ("rejected_closes_that_missed_a_real_case", closes.get("missed_positive")),
    ):
        if isinstance(value, int):
            out[key] = value
    return out


def _checked_notes(reviewer: dict[str, Any]) -> list[str]:
    notes = [
        "This is a second run of the same 73 held-out alerts with the same model and prompt, "
        "so the difference from the first Nemotron run includes ordinary run to run variation.",
        "The checker was a Haiku helper agent in a Claude Code session. Token counts are "
        "estimates and cost is not measured.",
        "The helper agents were told to use only the harness tools. That is an instruction, "
        "not a technical block.",
    ]
    rejected, reviewed = reviewer.get("rejected"), reviewer.get("reviewed")
    if rejected is not None and reviewed is not None:
        notes.append(
            f"The checker rejected {rejected} of {reviewed} reviewed cases and every rejected "
            "case goes to an analyst, so the analyst review rate is high."
        )
    missed = reviewer.get("rejected_closes_that_missed_a_real_case")
    correct = reviewer.get("rejected_closes_that_were_correct")
    if missed is not None and correct is not None:
        notes.append(
            f"The checker also sent back {missed} closes that were real cases the maker had "
            f"missed, and {correct} closes that were correct."
        )
    return notes


def _model_calls(path: Path) -> int | None:
    """Recorded model calls in a run's results.jsonl, or None if the file is unusable."""
    results = path.with_name("results.jsonl")
    if not results.is_file():
        return None
    total = 0
    try:
        for line in results.read_text(encoding="utf-8").splitlines():
            if line.strip():
                total += len(json.loads(line)["trace"]["model_calls"])
    except (ValueError, KeyError, TypeError):
        return None
    return total


def build_model_runs(sources: Sources) -> list[dict[str, Any]]:
    """Nemotron held-out, then Claude held-out and Claude dev sample. The Claude runs are
    optional: a missing file skips that entry. An unreadable one still raises ExportError."""
    runs: list[dict[str, Any]] = []
    try:
        held = _read_json(sources.heldout_score, "held-out score file")
        runs.append(
            _model_run(
                held,
                tag="nemotron",
                label=NEMOTRON_LABEL,
                kind="heldout",
                notes=list(NEMOTRON_NOTES),
            )
        )
        if sources.claude_heldout_score.is_file():
            claude = _read_json(sources.claude_heldout_score, "Claude held-out score file")
            runs.append(
                _model_run(
                    claude,
                    tag="claude",
                    label=CLAUDE_LABEL,
                    kind="heldout",
                    notes=list(CLAUDE_NOTES),
                )
            )
        if sources.claude_dev_score.is_file():
            dev = _read_json(sources.claude_dev_score, "Claude dev sample score file")
            runs.append(
                _model_run(
                    dev,
                    tag="claude",
                    label=CLAUDE_LABEL,
                    kind="dev_sample",
                    notes=[*CLAUDE_NOTES, _dev_note(dev)],
                )
            )
        if sources.nemotron_checked_score.is_file():
            checked = _read_json(sources.nemotron_checked_score, "Nemotron checked score file")
            reviewer = _checked_reviewer(checked)
            notes = _checked_notes(reviewer)
            calls = _model_calls(sources.nemotron_checked_score)
            if calls is not None:
                notes.append(
                    f"The Nemotron request count for this run was {calls} recorded model calls."
                )
            entry = _model_run(
                checked,
                tag="nemotron",
                label=NEMOTRON_CHECKED_LABEL,
                kind="heldout",
                notes=notes,
            )
            if len(reviewer) > 1:
                entry["reviewer"] = reviewer
            runs.insert(1, entry)
        if sources.gemini_heldout_score.is_file():
            gem_held = _read_json(sources.gemini_heldout_score, "Gemini held-out score file")
            runs.append(
                _model_run(
                    gem_held,
                    tag="gemini",
                    label=GEMINI_LABEL,
                    kind="heldout",
                    notes=[
                        *GEMINI_NOTES,
                        "Two cases hit the 1800 s wall-clock limit during a 20-minute quota "
                        "reset and were routed to analyst review.",
                    ],
                )
            )
        if sources.gemini_dev_score.is_file():
            gem_dev = _read_json(sources.gemini_dev_score, "Gemini dev sample score file")
            runs.append(
                _model_run(
                    gem_dev,
                    tag="gemini",
                    label=GEMINI_LABEL,
                    kind="dev_sample",
                    notes=[*GEMINI_NOTES, _dev_note(gem_dev)],
                )
            )
    except (KeyError, TypeError):
        raise ExportError("a model run score file is missing an expected field") from None
    return runs


def build_results(sources: Sources) -> dict[str, Any]:
    score = _read_json(sources.score, "score file")
    held_score = _read_json(sources.heldout_score, "held-out score file")
    rules = _read_json(sources.rules_baseline, "rules baseline")
    try:
        heldout = _heldout(held_score)
        cutoff = score["late_cutoff"]
        model = score["model"]["model"]
        splits = {name: _split(score, name) for name in ("early", "all")}
        human_review = score["splits"]["all"]["human_review"]
        alerts = rules["metrics"]["overall"]["alerts"]
        rules_171 = {
            "population": (
                f"All {rules['alert_total']} alerts raised by rules v1, development and held "
                "out together. A different population from the splits above."
            ),
            "alerts": rules["alert_total"],
            "raised": alerts["raised"],
            "precision_strict": alerts["precision_strict"],
            "true_strict": alerts["true_strict"],
            "false_strict": alerts["false_strict"],
        }
        reviewer_off = held_score["splits"]["all"].get("review", {}).get("reviewed") == 0
        notes = [
            "Truth is strict: an alert counts as a true positive only when at least half of its "
            "transfers are laundering.",
            "Cases routed to analyst review count as escalated, because an analyst works them.",
            "The held-out alerts were never used to tune the prompts. The development alerts "
            "were, so the development numbers may be optimistic.",
            f"The two runs used different prompt versions ({heldout['prompt_version']} on the "
            f"held-out alerts, {score['prompt']['version']} on the development alerts), so they "
            "are not a like-for-like comparison.",
            "The numbers are small: the early held-out set has "
            f"{heldout['splits']['early']['counts']['real_total']} true positives, so one case "
            "moves the result a lot.",
            *(
                [
                    "The reviewer agent was off for the held-out run, so no second agent "
                    "checked its recommendations."
                ]
                if reviewer_off
                else []
            ),
            f"The model is a free model ({model}), so the cost per case was $0.",
            f"In this synthetic dataset most transfers after {cutoff} are laundering, so late "
            "alerts are easy to call. The headline uses only alerts that end on or before "
            f"{cutoff}.",
        ]
        return {
            "eval_run_id": score["run_id"],
            "dataset": score["dataset"]["name"],
            "model": model,
            "prompt_version": score["prompt"]["version"],
            "late_cutoff": cutoff,
            "headline": "early",
            "splits": splits,
            "human_review": human_review,
            "rules_171": rules_171,
            "notes": notes,
            "heldout": heldout,
            "headline_source": "heldout",
            "model_runs": build_model_runs(sources),
            "planned_models": [dict(m) for m in PLANNED_MODELS],
        }
    except (KeyError, TypeError):
        raise ExportError(
            "a score file or the rules baseline is missing an expected field"
        ) from None


# ------------------------------------------------------------------ the bundle


def build_bundle(
    engine: Engine,
    tool_engine: Engine,
    *,
    export_date: str,
    git_commit: str,
    sources: Sources,
    curated: tuple[Curated, ...] = CURATED,
    stories: tuple[Story, ...] = STORIES,
    featured: str = FEATURED,
) -> dict[str, bytes]:
    """Every bundle file as relative path to bytes. Nothing is written here."""
    if not DATE_PATTERN.match(export_date):
        raise ExportError("export date must look like YYYY-MM-DD")
    if not COMMIT_PATTERN.match(git_commit):
        raise ExportError("git commit must be a hex sha")
    ids = [c.run_id for c in curated]
    if len(set(ids)) != len(ids) or featured not in ids:
        raise ExportError("curated runs must be unique and include the featured run")
    story_ids = {s.id for s in stories}
    if any(c.story is not None and c.story not in story_ids for c in curated):
        raise ExportError("a curated run names an unknown story")

    results = build_results(sources)
    dev = _alert_ids(sources.dev_dataset, "development dataset")
    held = _alert_ids(sources.heldout_dataset, "held-out dataset")
    facts = read_run_facts(engine, ids)
    rulesets = {rid: check_run(facts.get(rid), rid, dev, held) for rid in ids}

    by_id = showcase_items(engine, ids)
    reviewers = review_models(engine, ids)
    missing = [rid for rid in ids if rid not in by_id]
    if missing:
        raise ExportError(f"runs without stored steps: {', '.join(missing)}")

    files: dict[str, bytes] = {}
    showcase: list[dict[str, Any]] = []
    models: set[str] = set()
    prompts: set[str] = set()
    for rid in ids:
        steps: RunSteps = _call(rid, get_run_steps, engine, rid)
        detail: RunDetail = _call(rid, get_run, rid, engine, tool_engine)
        if SCRIPTED in (detail.model.profile, detail.model.provider):
            raise ExportError(f"run {rid}: scripted runs are never exported")
        if detail.tool_calls is None:
            raise ExportError(f"run {rid}: tool calls could not be read from {TRACE_FILE_NAME}")
        item = by_id[rid].model_dump(mode="json")
        item.update(badge_fields(detail.model.model, reviewers.get(rid)))
        steps_body = steps_out(steps)
        known = lookup_transfers(
            tool_engine, graph_txn_ids(item["graph"]) | graph_txn_ids(steps_body["graph"])
        )
        add_transfers(item["graph"], known)
        add_transfers(steps_body["graph"], known)
        showcase.append(item)
        run_file = dumps(
            {
                "steps": steps_body,
                "case": case_out(detail),
                "provenance": provenance(detail, rulesets[rid]),
                "effort": effort(steps, detail),
            }
        )
        if len(run_file) > MAX_RUN_BYTES:
            raise ExportError(f"run {rid}: {len(run_file)} bytes is over {MAX_RUN_BYTES}")
        files[f"runs/{rid}.json"] = run_file
        models.add(detail.model.model)
        prompts.add(detail.prompt.version)

    ruleset_versions = sorted(set(rulesets.values()))
    if len(ruleset_versions) != 1:
        raise ExportError(f"curated runs mix ruleset versions: {', '.join(ruleset_versions)}")
    manifest = {
        "format": FORMAT,
        "export_date": export_date,
        "git_commit": git_commit,
        "eval_run_id": results["eval_run_id"],
        "ruleset_version": ruleset_versions[0],
        "models": sorted(models),
        "prompt_versions": sorted(prompts),
        "featured": featured,
        "order": ids,
        "stories": [
            {
                "id": s.id,
                "title": s.title,
                "run_ids": [c.run_id for c in curated if c.story == s.id],
            }
            for s in stories
        ],
        "cases": [
            {"run_id": c.run_id, "label": c.label, "caption": c.caption, "story": c.story}
            for c in curated
        ],
    }
    files["manifest.json"] = dumps(manifest)
    files["showcase.json"] = dumps(showcase)
    files["results.json"] = dumps(results)
    total = sum(len(b) for b in files.values())
    if total > MAX_BUNDLE_BYTES:
        raise ExportError(f"bundle is {total} bytes, over {MAX_BUNDLE_BYTES}")
    return files


def write_bundle(out: Path, files: dict[str, bytes]) -> None:
    """Write the files and remove stale run files inside out/runs only."""
    runs_dir = out / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    keep = {Path(name).name for name in files if name.startswith("runs/")}
    for stale in sorted(runs_dir.glob("*.json")):
        if stale.name not in keep:
            stale.unlink()
    for name in sorted(files):
        (out / name).write_bytes(files[name])


def export(
    url: str,
    out: Path,
    *,
    export_date: str,
    git_commit: str,
    sources: Sources | None = None,
    curated: tuple[Curated, ...] = CURATED,
    stories: tuple[Story, ...] = STORIES,
    featured: str = FEATURED,
) -> dict[str, bytes]:
    engine = readonly_engine(url)
    tool_engine = build_tool_engine(url)
    try:
        files = build_bundle(
            engine,
            tool_engine,
            export_date=export_date,
            git_commit=git_commit,
            sources=sources or Sources(),
            curated=curated,
            stories=stories,
            featured=featured,
        )
    finally:
        engine.dispose()
        tool_engine.dispose()
    write_bundle(out, files)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the curated showcase bundle.")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--export-date", required=True)
    parser.add_argument("--git-commit", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        files = export(
            args.database_url, args.out, export_date=args.export_date, git_commit=args.git_commit
        )
    except ExportError as exc:
        print(f"export refused: {exc}", file=sys.stderr)
        return 1
    except DatabaseConnectionError as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    for name in sorted(files):
        print(f"{len(files[name]):>9} {name}")
    print(f"{sum(len(b) for b in files.values()):>9} total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
