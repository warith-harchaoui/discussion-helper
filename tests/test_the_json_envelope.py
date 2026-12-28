"""
Every JSON the CLI prints is one envelope, ``{ok, data, error}``.

The suite settled the contract on 2026-12-28 (see
:mod:`discussion_helper.envelope`). ``talk --json`` and ``rehearse --json``
print the transcript inside it. A failure while JSON was asked for prints
``ok`` false with the exception in ``error``, so a program never has to tell
an empty transcript from a crash.

Author
------
Warith HARCHAOUI — https://linkedin.com/in/warith-harchaoui
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import discussion_helper.testing as testing
from discussion_helper.cli import cli


def test_rehearse_prints_the_transcript_in_the_envelope() -> None:
    result = CliRunner().invoke(cli, ["rehearse", "--json", "bonjour"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["error"] is None
    assert payload["data"]["utterances"][0]["text"] == "bonjour"


def test_a_failure_in_json_mode_is_a_failed_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_args, **_kwargs):
        raise RuntimeError("model server refused")

    monkeypatch.setattr(testing, "EchoResponder", refused)
    result = CliRunner().invoke(cli, ["rehearse", "--json", "bonjour"])
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "ok": False,
        "data": None,
        "error": {"type": "RuntimeError", "message": "model server refused"},
    }


def _talk_ready(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    """Let ``talk`` past its extras check, then fail its conversation with *exc*."""
    import discussion_helper.adapters as adapters
    import discussion_helper.cli as cli_module

    def failing_run(coro):
        coro.close()
        raise exc

    monkeypatch.setattr(adapters, "missing_talk_extras", lambda: [])
    monkeypatch.setattr(cli_module.asyncio, "run", failing_run)


def test_ctrl_c_on_talk_exits_130(monkeypatch: pytest.MonkeyPatch) -> None:
    """An interrupted conversation did not finish: it never exits 0 (lot 7.5)."""
    _talk_ready(monkeypatch, KeyboardInterrupt())
    assert CliRunner().invoke(cli, ["talk"]).exit_code == 130


def test_a_refused_adapter_on_talk_is_a_failed_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _talk_ready(monkeypatch, RuntimeError("pip install 'discussion-helper[speak]'"))
    result = CliRunner().invoke(cli, ["talk", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["type"] == "RuntimeError"
