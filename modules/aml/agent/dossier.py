"""Deterministic read-only case dossier prefetch for AML investigations.

Fetches the alert first, then fetches detector metadata, anchor account summary, and anchor
counterparties concurrently through the read-only ToolSessionLike. Collects every transfer id
returned so the agent loop can seed seen_txn_ids before the first model call.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.loop import ToolSessionLike, txn_ids_in_content
from harness.mcp_client import OutcomeCode, ToolOutcome
from harness.prompts import PromptRef, load_prompt

PROMPTS = Path("modules/aml/prompts")
CASE_DOSSIER_PROMPT = PromptRef(PROMPTS / "case_dossier_v1.md", "v1")
REVIEW_DOSSIER_PROMPT = PromptRef(PROMPTS / "review_dossier_v1.md", "v1")

_CASE_PLACEHOLDER_RE = re.compile(
    r"\{alert_id\}|\{alert_json\}|\{detector_json\}"
    r"|\{anchor_account_json\}|\{anchor_counterparties_json\}"
)
_REVIEW_PLACEHOLDER_RE = re.compile(r"\{alert_id\}|\{findings_json\}|\{dossier_text\}")


@dataclass(frozen=True)
class PrefetchedDossier:
    alert_id: str
    alert_json: str
    detector_json: str
    anchor_account_json: str
    anchor_counterparties_json: str
    seen_txn_ids: frozenset[int]
    dossier_text: str
    ok: bool = True
    error_code: OutcomeCode | None = None
    session_dead: bool = False


def render_case_dossier(
    alert_id: str,
    *,
    alert_json: str,
    detector_json: str,
    anchor_account_json: str,
    anchor_counterparties_json: str,
) -> str:
    """Render the prefetched dossier user message from the versioned template."""
    template = load_prompt(CASE_DOSSIER_PROMPT).text
    replacements = {
        "{alert_id}": alert_id,
        "{alert_json}": alert_json,
        "{detector_json}": detector_json,
        "{anchor_account_json}": anchor_account_json,
        "{anchor_counterparties_json}": anchor_counterparties_json,
    }
    return _CASE_PLACEHOLDER_RE.sub(lambda m: replacements[m.group(0)], template).strip()


def render_review_dossier(
    alert_id: str,
    findings: dict[str, Any],
    dossier_text: str,
) -> str:
    """Render the checker's user message containing both findings and prefetched dossier."""
    template = load_prompt(REVIEW_DOSSIER_PROMPT).text
    body = json.dumps(findings, indent=2, sort_keys=True, ensure_ascii=False)
    replacements = {
        "{alert_id}": alert_id,
        "{findings_json}": body,
        "{dossier_text}": dossier_text,
    }
    return _REVIEW_PLACEHOLDER_RE.sub(lambda m: replacements[m.group(0)], template).strip()


def _parse_alert_fields(content: str) -> tuple[str | None, tuple[int, str] | None]:
    try:
        parsed = json.loads(content)
    except ValueError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    raw_detector = parsed.get("detector")
    detector = raw_detector if isinstance(raw_detector, str) and raw_detector else None
    raw_anchor = parsed.get("anchor")
    anchor: tuple[int, str] | None = None
    if (
        isinstance(raw_anchor, dict)
        and isinstance(raw_anchor.get("bank"), int)
        and not isinstance(raw_anchor.get("bank"), bool)
        and isinstance(raw_anchor.get("acct"), str)
        and raw_anchor["acct"]
    ):
        anchor = (raw_anchor["bank"], raw_anchor["acct"])
    return detector, anchor


async def prefetch_aml_dossier(alert_id: str, tools: ToolSessionLike) -> PrefetchedDossier:
    """Fetch get_alert, then fetch describe_detector, anchor get_account, and anchor
    get_counterparties concurrently through tools.

    If get_alert fails (or any follow-up reports a dead session), skips remaining work and
    returns a failed dossier with ok=False and empty seen_txn_ids so callers fail fast."""
    alert_outcome = await tools.call("get_alert", {"alert_id": alert_id})
    if not alert_outcome.ok:
        return PrefetchedDossier(
            alert_id=alert_id,
            alert_json=alert_outcome.content,
            detector_json="null",
            anchor_account_json="null",
            anchor_counterparties_json="null",
            seen_txn_ids=frozenset(),
            dossier_text="",
            ok=False,
            error_code=alert_outcome.error_code,
            session_dead=alert_outcome.session_dead,
        )

    seen: set[int] = txn_ids_in_content(alert_outcome.content)
    detector, anchor = _parse_alert_fields(alert_outcome.content)

    tasks: list[tuple[str, Coroutine[Any, Any, ToolOutcome]]] = []
    if detector is not None:
        tasks.append(("detector", tools.call("describe_detector", {"detector": detector})))
    if anchor is not None:
        bank, acct = anchor
        account_args: dict[str, Any] = {"bank": bank, "acct": acct}
        tasks.append(("account", tools.call("get_account", account_args)))
        tasks.append(("counterparties", tools.call("get_counterparties", account_args)))

    outcomes: dict[str, ToolOutcome] = {}
    if tasks:
        results = await asyncio.gather(*(coro for _, coro in tasks))
        for (slot, _), outcome in zip(tasks, results, strict=True):
            outcomes[slot] = outcome
            if outcome.ok:
                seen |= txn_ids_in_content(outcome.content)

    dead_followup = next((o for o in outcomes.values() if o.session_dead), None)
    if dead_followup is not None:
        return PrefetchedDossier(
            alert_id=alert_id,
            alert_json=alert_outcome.content,
            detector_json="null",
            anchor_account_json="null",
            anchor_counterparties_json="null",
            seen_txn_ids=frozenset(),
            dossier_text="",
            ok=False,
            error_code=dead_followup.error_code or "internal",
            session_dead=True,
        )

    detector_json = outcomes["detector"].content if "detector" in outcomes else "null"
    anchor_account_json = outcomes["account"].content if "account" in outcomes else "null"
    anchor_counterparties_json = (
        outcomes["counterparties"].content if "counterparties" in outcomes else "null"
    )
    dossier_text = render_case_dossier(
        alert_id,
        alert_json=alert_outcome.content,
        detector_json=detector_json,
        anchor_account_json=anchor_account_json,
        anchor_counterparties_json=anchor_counterparties_json,
    )
    return PrefetchedDossier(
        alert_id=alert_id,
        alert_json=alert_outcome.content,
        detector_json=detector_json,
        anchor_account_json=anchor_account_json,
        anchor_counterparties_json=anchor_counterparties_json,
        seen_txn_ids=frozenset(seen),
        dossier_text=dossier_text,
        ok=True,
        error_code=None,
        session_dead=False,
    )
