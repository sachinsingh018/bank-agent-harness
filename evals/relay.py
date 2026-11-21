"""Command line for the human side of the relay model provider.

python -m evals.relay next ALERT_ID [--wait 90] [--again]
python -m evals.relay reply ALERT_ID [JSON | -]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from harness.models.relay_adapter import (
    ALERT_ID_PATTERN,
    RELAY_RUN_ENV,
    ROLES,
    channel_path,
    validate_run,
    write_json_atomic,
)

_ALERT_ID_FULL = re.compile(ALERT_ID_PATTERN.pattern + r"\Z")
_REQ = re.compile(r"req_(\d+)\.json\Z")


def _channel(alert_id: str, run: str | None, role: str) -> Path:
    if not _ALERT_ID_FULL.match(alert_id):
        raise SystemExit("error: ALERT_ID must look like AL-<12 hex characters>")
    try:
        validate_run(run)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from None
    assert run is not None
    return channel_path(run, role, alert_id)


def _pending_turn(channel: Path) -> int | None:
    if not channel.is_dir():
        return None
    turns = sorted(
        int(m.group(1)) for p in channel.iterdir() if (m := _REQ.match(p.name)) is not None
    )
    for n in turns:
        if not (channel / f"resp_{n}.json").exists():
            return n
    return None


def cmd_next(channel: Path, wait: float, again: bool) -> int:
    deadline = time.monotonic() + wait
    while True:
        n = _pending_turn(channel)
        if n is not None:
            break
        if time.monotonic() >= deadline:
            print(json.dumps({"done": True}))
            return 0
        time.sleep(0.5)
    seen = channel / f"seen_{n}"
    if seen.exists() and not again:
        print(json.dumps({"pending": True, "turn": n}))
        return 0
    print((channel / f"req_{n}.json").read_text(encoding="utf-8"))
    write_json_atomic(seen, {})
    return 0


def _validate_reply(data: Any) -> None:
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object")
    if "text" in data and not isinstance(data["text"], str):
        raise ValueError("text must be a string")
    calls = data.get("tool_calls", [])
    if not isinstance(calls, list):
        raise ValueError("tool_calls must be a list")
    for call in calls:
        if (
            not isinstance(call, dict)
            or not isinstance(call.get("name"), str)
            or not isinstance(call.get("arguments"), dict)
        ):
            raise ValueError("each tool call needs a name (string) and arguments (object)")


def cmd_reply(channel: Path, raw: str) -> int:
    try:
        data = json.loads(raw)
        _validate_reply(data)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    n = _pending_turn(channel)
    if n is None:
        print("error: no pending turn", file=sys.stderr)
        return 1
    if not (channel / f"req_{n}.json").exists() or not (channel / f"seen_{n}").exists():
        print("error: the pending request was not printed yet", file=sys.stderr)
        return 1
    write_json_atomic(channel / f"resp_{n}.json", data)
    print(json.dumps({"ok": True, "turn": n}))
    return 0


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--run", default=os.environ.get(RELAY_RUN_ENV), help="run id (or env)")
    p.add_argument("--role", choices=ROLES, default="maker")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.relay")
    sub = parser.add_subparsers(dest="command", required=True)
    nxt = sub.add_parser("next", help="print the next pending request")
    nxt.add_argument("alert_id")
    _common(nxt)
    nxt.add_argument("--wait", type=float, default=90.0, help="seconds to wait for a request")
    nxt.add_argument("--again", action="store_true", help="reprint an already printed request")
    rep = sub.add_parser("reply", help="answer the pending request")
    rep.add_argument("alert_id")
    _common(rep)
    rep.add_argument("json", nargs="?", default="-", help="reply JSON, or - for stdin")
    args = parser.parse_args(argv)
    channel = _channel(args.alert_id, args.run, args.role)
    if args.command == "next":
        return cmd_next(channel, args.wait, args.again)
    raw = sys.stdin.read() if args.json == "-" else args.json
    return cmd_reply(channel, raw)


if __name__ == "__main__":
    sys.exit(main())
