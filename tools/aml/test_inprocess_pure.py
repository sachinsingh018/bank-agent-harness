"""Pure unit tests for InProcessAmlTools (no database required)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

import tools.aml.inprocess as inprocess_module
from tools.aml.descriptions import load_descriptions
from tools.aml.inprocess import InProcessAmlTools
from tools.aml.query_registry import QUERY_REGISTRY


def test_exposes_all_registered_tools_and_supports_allowed_tools_filter() -> None:
    full = InProcessAmlTools(engine=None)
    assert [t.name for t in full.tools] == [e.name for e in QUERY_REGISTRY]

    subset = frozenset({"describe_detector", "get_account"})
    scoped = full.scoped(subset)
    assert {t.name for t in scoped.tools} == subset

    with pytest.raises(ValueError, match="unknown allowed_tools"):
        InProcessAmlTools(engine=None, allowed_tools=frozenset({"no_such_tool"}))


def test_describe_detector_runs_in_process_and_enforces_allowed_tools() -> None:
    session = InProcessAmlTools(engine=None)
    outcome = asyncio.run(session.call("describe_detector", {"detector": "fan-out"}))
    assert outcome.ok and outcome.error_code is None and not outcome.truncated
    data = json.loads(outcome.content)
    assert data["detector"] == "fan-out"

    bad = asyncio.run(session.call("describe_detector", {"detector": ""}))
    assert not bad.ok and bad.error_code == "invalid_argument"

    hidden = session.scoped(frozenset({"get_account"}))
    refused = asyncio.run(hidden.call("describe_detector", {"detector": "fan-out"}))
    assert not refused.ok and refused.error_code == "invalid_argument"
    assert json.loads(refused.content)["message"] == "unknown tool"


def test_db_tool_without_engine_and_closed_session_behavior() -> None:
    session = InProcessAmlTools(engine=None)
    no_db = asyncio.run(session.call("get_account", {"bank": 1, "acct": "A1"}))
    assert not no_db.ok and no_db.error_code == "internal" and not no_db.session_dead

    session.close()
    after_close = asyncio.run(session.call("describe_detector", {"detector": "fan-out"}))
    assert not after_close.ok and after_close.error_code == "internal"
    assert after_close.session_dead is True


def test_read_timeout_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow_execute(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.3)
        raise AssertionError("should have timed out")

    monkeypatch.setattr(inprocess_module, "_execute", slow_execute)
    session = InProcessAmlTools(engine=None, read_timeout_seconds=0.05)
    outcome = asyncio.run(session.call("describe_detector", {"detector": "fan-out"}))
    assert not outcome.ok and outcome.error_code == "timeout"


def test_scoped_inherits_parent_closed_state_and_reuses_prebuilt_specs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_load = load_descriptions

    def counting_load(names: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_load(names)

    monkeypatch.setattr(inprocess_module, "load_descriptions", counting_load)

    root = InProcessAmlTools(engine=None)
    assert calls == 1

    # Creating scoped views reuses prebuilt specs without touching disk again.
    view_a = root.scoped(frozenset({"describe_detector"}))
    view_b = view_a.scoped(frozenset({"describe_detector"}))
    assert calls == 1

    # Closing a child view does not close the parent.
    view_b.close()
    assert view_b.closed and not view_a.closed and not root.closed
    child_closed = asyncio.run(view_b.call("describe_detector", {"detector": "fan-out"}))
    assert not child_closed.ok and child_closed.session_dead is True
    parent_still_ok = asyncio.run(view_a.call("describe_detector", {"detector": "fan-out"}))
    assert parent_still_ok.ok

    # Closing the root immediately marks existing and newly created scoped views closed.
    root.close()
    assert root.closed and view_a.closed
    after_root_close = asyncio.run(view_a.call("describe_detector", {"detector": "fan-out"}))
    assert not after_root_close.ok and after_root_close.error_code == "internal"
    assert after_root_close.session_dead is True

    post_close_view = root.scoped(frozenset({"describe_detector"}))
    assert calls == 1
    assert post_close_view.closed
    post_close_call = asyncio.run(
        post_close_view.call("describe_detector", {"detector": "fan-out"})
    )
    assert not post_close_call.ok and post_close_call.error_code == "internal"
    assert post_close_call.session_dead is True
