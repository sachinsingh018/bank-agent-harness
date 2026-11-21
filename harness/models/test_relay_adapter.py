import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from harness.models.config import ModelProfile, Prices
from harness.models.relay_adapter import RelayAdapter
from harness.models.types import (
    Message,
    ModelRequest,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

ALERT = "AL-0123456789ab"
_Z = "0"


def _profile() -> ModelProfile:
    return ModelProfile(
        name="s",
        provider="relay",
        model="any-model",
        max_output_tokens=100,
        prices=Prices(input=_Z, output=_Z, cache_read=_Z, cache_write=_Z),  # type: ignore[arg-type]
    )


def _req(messages: list[Message]) -> ModelRequest:
    tools = [ToolSpec(name="t", description="d", input_schema={"type": "object"})]
    return ModelRequest(system="sys", messages=messages, tools=tools, max_output_tokens=100)


def _user(text: str) -> Message:
    return Message(role="user", blocks=[TextBlock(text=text)])


@pytest.fixture
def relay_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HARNESS_RELAY_DIR", str(tmp_path))
    monkeypatch.setenv("HARNESS_RELAY_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("HARNESS_RELAY_RUN", "run1")
    return tmp_path / "run1" / "maker" / ALERT


def _respond(channel: Path, n: int, body: str) -> threading.Thread:
    def run() -> None:
        deadline = time.time() + 5
        while not (channel / f"req_{n}.json").exists() and time.time() < deadline:
            time.sleep(0.05)
        (channel / f"resp_{n}.json").write_text(body, encoding="utf-8")

    t = threading.Thread(target=run)
    t.start()
    return t


def test_two_turns(relay_dir: Path) -> None:
    adapter = RelayAdapter(_profile())
    first = [_user(f"Investigate {ALERT}")]
    t = _respond(
        relay_dir,
        1,
        json.dumps({"text": "go", "tool_calls": [{"name": "t", "arguments": {"a": 1}}]}),
    )
    r1 = asyncio.run(adapter.complete(_req(first)))
    t.join()
    req1 = json.loads((relay_dir / "req_1.json").read_text())
    assert req1["turn"] == 1
    assert req1["system"] == "sys"
    assert req1["tools"][0]["name"] == "t"
    assert ALERT in req1["new_results"]
    assert r1.stop_reason == "tool_use"
    assert r1.provider == "relay"
    assert r1.model == "any-model"
    call = r1.message.tool_calls()[0]
    assert call.id == "relay-1-1"
    assert call.arguments == {"a": 1}
    assert r1.usage.input_tokens > 0

    second = [
        *first,
        Message(role="assistant", blocks=[ToolCallBlock(id="relay-1-1", name="t", arguments={})]),
        Message(role="user", blocks=[ToolResultBlock(tool_call_id="relay-1-1", content="ok")]),
    ]
    t = _respond(relay_dir, 2, json.dumps({"text": "done"}))
    r2 = asyncio.run(adapter.complete(_req(second)))
    t.join()
    req2 = json.loads((relay_dir / "req_2.json").read_text())
    assert "system" not in req2
    assert "tools" not in req2
    assert req2["new_results"] == [
        {"tool_call_id": "relay-1-1", "name": "t", "content": "ok", "is_error": False}
    ]
    assert r2.stop_reason == "end_turn"
    assert r2.message.text() == "done"


def test_timeout(relay_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_RELAY_TIMEOUT_SECONDS", "0.2")
    with pytest.raises(TimeoutError):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))


@pytest.mark.parametrize(
    "body",
    ["not json", "[]", '{"text": 3}', '{"tool_calls": [{"name": "t"}]}', '{"tool_calls": 1}'],
)
def test_bad_response(relay_dir: Path, body: str) -> None:
    t = _respond(relay_dir, 1, body)
    with pytest.raises(ValueError, match="malformed"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))
    t.join()


def test_alert_id_missing(relay_dir: Path) -> None:
    with pytest.raises(ValueError, match="alert id"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user("nothing here")])))


def test_empty_response(relay_dir: Path) -> None:
    t = _respond(relay_dir, 1, "{}")
    with pytest.raises(ValueError, match="empty"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))
    t.join()


def test_run_required_and_validated(relay_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARNESS_RELAY_RUN")
    with pytest.raises(ValueError, match="run id"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))
    monkeypatch.setenv("HARNESS_RELAY_RUN", "../x")
    with pytest.raises(ValueError, match="run id"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))


def test_stale_files_refused(relay_dir: Path) -> None:
    relay_dir.mkdir(parents=True)
    (relay_dir / "resp_1.json").write_text("{}")
    with pytest.raises(ValueError, match="already"):
        asyncio.run(RelayAdapter(_profile()).complete(_req([_user(ALERT)])))


def test_checker_role_dir(relay_dir: Path) -> None:
    tools = [ToolSpec(name="submit_review", description="d", input_schema={})]
    req = ModelRequest(system="s", messages=[_user(ALERT)], tools=tools, max_output_tokens=10)
    checker = relay_dir.parent.parent / "checker" / ALERT
    t = _respond(checker, 1, '{"text": "x"}')
    asyncio.run(RelayAdapter(_profile()).complete(req))
    t.join()
    assert (checker / "req_1.json").exists()
