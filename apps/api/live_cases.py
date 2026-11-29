"""Curated allowlist of vetted synthetic alerts for the live streaming AML demo.

Only alert IDs in LIVE_CASES may be investigated through POST /api/live/investigate.
Metadata matches the public synthetic alert cards and never includes outcomes or labels.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class LiveCaseCard(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_id: str
    detector: str
    detector_label: str
    summary: str
    anchor: str
    txn_count: int
    account_count: int
    window_start: str
    window_end: str


LIVE_CASES: tuple[LiveCaseCard, ...] = (
    LiveCaseCard(
        alert_id="AL-0679023ed0bc",
        detector="fan-out",
        detector_label="One account paid many different accounts in a short time",
        summary=(
            "Account 7675/8093BA230 sent to 8 different accounts in 8 transfers "
            "between 2022-09-06 17:24 and 2022-09-08 19:48."
        ),
        anchor="7675/8093BA230",
        txn_count=8,
        account_count=9,
        window_start="2022-09-06T17:24:00",
        window_end="2022-09-08T19:48:00",
    ),
    LiveCaseCard(
        alert_id="AL-833c795ec18e",
        detector="scatter-gather",
        detector_label="Money was split across several accounts, then gathered back together",
        summary=(
            "Account 7675/8093BA230 sent money through 8 middle accounts that all paid "
            "account 210261/803B8BFC0, in 18 transfers between 2022-09-06 17:24 and "
            "2022-09-10 15:43."
        ),
        anchor="7675/8093BA230",
        txn_count=18,
        account_count=10,
        window_start="2022-09-06T17:24:00",
        window_end="2022-09-10T15:43:00",
    ),
    LiveCaseCard(
        alert_id="AL-986d0280c6ee",
        detector="fan-in",
        detector_label="Many different accounts paid one account in a short time",
        summary=(
            "Account 21749/801F05EF0 received from 10 different accounts in 10 transfers "
            "between 2022-09-05 18:12 and 2022-09-09 10:44."
        ),
        anchor="21749/801F05EF0",
        txn_count=10,
        account_count=11,
        window_start="2022-09-05T18:12:00",
        window_end="2022-09-09T10:44:00",
    ),
    LiveCaseCard(
        alert_id="AL-01cf1e794cc7",
        detector="cycle",
        detector_label="Money went round in a circle and came back to where it started",
        summary=(
            "Money went around a loop of 2 accounts that includes 50528/812D0C600 "
            "in 4 transfers between 2022-09-03 02:36 and 2022-09-08 12:57."
        ),
        anchor="50528/812D0C600",
        txn_count=4,
        account_count=2,
        window_start="2022-09-03T02:36:00",
        window_end="2022-09-08T12:57:00",
    ),
    LiveCaseCard(
        alert_id="AL-3332102d5f16",
        detector="gather-scatter",
        detector_label="Money pooled in one account, then was spread out again",
        summary=(
            "Account 10709/80692A790 received from 4 different accounts and paid 3 "
            "different accounts in 31 transfers between 2022-09-02 06:04 and "
            "2022-09-10 03:01."
        ),
        anchor="10709/80692A790",
        txn_count=31,
        account_count=8,
        window_start="2022-09-02T06:04:00",
        window_end="2022-09-10T03:01:00",
    ),
    LiveCaseCard(
        alert_id="AL-d6cc244f14e3",
        detector="scatter-gather",
        detector_label="Money was split across several accounts, then gathered back together",
        summary=(
            "Account 20/8010CDC50 sent money through 3 middle accounts that all paid "
            "account 1490/800B65420, in 7 transfers between 2022-09-09 07:08 and "
            "2022-09-12 10:33."
        ),
        anchor="20/8010CDC50",
        txn_count=7,
        account_count=5,
        window_start="2022-09-09T07:08:00",
        window_end="2022-09-12T10:33:00",
    ),
    LiveCaseCard(
        alert_id="AL-70962617aa6d",
        detector="fan-out",
        detector_label="One account paid many different accounts in a short time",
        summary=(
            "Account 222/800051110 sent to 8 different accounts in 91 transfers "
            "between 2022-09-01 10:43 and 2022-09-10 22:00."
        ),
        anchor="222/800051110",
        txn_count=91,
        account_count=9,
        window_start="2022-09-01T10:43:00",
        window_end="2022-09-10T22:00:00",
    ),
    LiveCaseCard(
        alert_id="AL-81f230878896",
        detector="gather-scatter",
        detector_label="Money pooled in one account, then was spread out again",
        summary=(
            "Account 12/80026DD70 received from 3 different accounts and paid 6 "
            "different accounts in 84 transfers between 2022-09-01 18:54 and "
            "2022-09-10 15:55."
        ),
        anchor="12/80026DD70",
        txn_count=84,
        account_count=10,
        window_start="2022-09-01T18:54:00",
        window_end="2022-09-10T15:55:00",
    ),
)

_LIVE_CASES_BY_ID: dict[str, LiveCaseCard] = {case.alert_id: case for case in LIVE_CASES}


def is_allowed_live_case(alert_id: str) -> bool:
    """Return True when alert_id is in the curated live demo allowlist."""
    return alert_id in _LIVE_CASES_BY_ID


def get_live_case(alert_id: str) -> LiveCaseCard | None:
    """Return the curated LiveCaseCard for alert_id, or None when not allowed."""
    return _LIVE_CASES_BY_ID.get(alert_id)
