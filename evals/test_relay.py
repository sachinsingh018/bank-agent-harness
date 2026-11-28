import json
from pathlib import Path

import pytest

from evals.relay import main

ALERT = "AL-0123456789ab"


@pytest.fixture
def channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HARNESS_RELAY_DIR", str(tmp_path))
    monkeypatch.setenv("HARNESS_RELAY_RUN", "run1")
    path = tmp_path / "run1" / "maker" / ALERT
    path.mkdir(parents=True)
    return path


def test_done_when_nothing(channel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["next", ALERT, "--wait", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"done": True}


def test_next_then_pending_then_again_then_reply(
    channel: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (channel / "req_1.json").write_text('{"turn": 1}')
    assert main(["next", ALERT, "--wait", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"turn": 1}
    assert main(["next", ALERT, "--wait", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"pending": True, "turn": 1}
    assert main(["next", ALERT, "--wait", "0", "--again"]) == 0
    assert json.loads(capsys.readouterr().out) == {"turn": 1}
    reply = '{"text": "hi", "tool_calls": [{"name": "t", "arguments": {}}]}'
    assert main(["reply", ALERT, reply]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "turn": 1}
    assert json.loads((channel / "resp_1.json").read_text())["text"] == "hi"
    assert main(["next", ALERT, "--wait", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"done": True}


def test_reply_without_pending(channel: Path) -> None:
    assert main(["reply", ALERT, '{"text": "x"}']) == 1


def test_reply_refused_before_printed(channel: Path) -> None:
    (channel / "req_1.json").write_text("{}")
    assert main(["reply", ALERT, '{"text": "x"}']) == 1
    assert not (channel / "resp_1.json").exists()


def test_run_required(channel: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HARNESS_RELAY_RUN")
    with pytest.raises(SystemExit):
        main(["next", ALERT, "--wait", "0"])
    with pytest.raises(SystemExit):
        main(["next", ALERT, "--run", "bad/run", "--wait", "0"])


def test_role_option(channel: Path, capsys: pytest.CaptureFixture[str]) -> None:
    checker = channel.parent.parent / "checker" / ALERT
    checker.mkdir(parents=True)
    (checker / "req_1.json").write_text('{"turn": 1}')
    assert main(["next", ALERT, "--role", "checker", "--wait", "0"]) == 0
    assert json.loads(capsys.readouterr().out) == {"turn": 1}


def test_reply_invalid(channel: Path) -> None:
    (channel / "req_1.json").write_text("{}")
    (channel / "seen_1").write_text("{}")
    assert main(["reply", ALERT, '{"tool_calls": [{"name": "t"}]}']) == 2
    assert main(["reply", ALERT, "nope"]) == 2
    assert not (channel / "resp_1.json").exists()


def test_reply_stdin(
    channel: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    (channel / "req_1.json").write_text("{}")
    (channel / "seen_1").write_text("{}")
    monkeypatch.setattr("sys.stdin", io.StringIO('{"text": "x"}'))
    assert main(["reply", ALERT, "-"]) == 0
    assert (channel / "resp_1.json").exists()


def test_bad_alert_id(channel: Path) -> None:
    with pytest.raises(SystemExit):
        main(["next", "../etc", "--wait", "0"])
