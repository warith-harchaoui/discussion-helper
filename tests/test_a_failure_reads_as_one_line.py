"""
A failure the world causes reads as one line, and a bug keeps its traceback.

An unreachable model server, a missing microphone or a refused extra used to
end ``talk`` on a raw stack. Failures that come from a device, the network, a
missing extra or the input now print one line on stderr (``Error: <type>:
<message>``) and exit 1. Ctrl-C exits 130, the shell convention. Any other
exception is a bug in this package and still surfaces whole, so that it gets
reported. ``rehearse`` stands in for ``talk``: same group, no hardware.

Author
------
Warith HARCHAOUI — https://linkedin.com/in/warith-harchaoui
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

import discussion_helper.testing as testing
from discussion_helper.cli import cli


def _failing(exc: BaseException):
    def build(*_args, **_kwargs):
        raise exc

    return build


def test_a_refused_adapter_is_one_line_on_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(testing, "EchoResponder", _failing(RuntimeError("model server refused")))
    result = CliRunner().invoke(cli, ["rehearse", "--json", "bonjour"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert result.stdout == ""
    assert result.stderr.strip() == "Error: RuntimeError: model server refused"


def test_ctrl_c_exits_130(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(testing, "EchoResponder", _failing(KeyboardInterrupt()))
    assert CliRunner().invoke(cli, ["rehearse", "bonjour"]).exit_code == 130


def test_a_bug_keeps_its_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(testing, "EchoResponder", _failing(TypeError("a bug in this package")))
    result = CliRunner().invoke(cli, ["rehearse", "bonjour"])
    assert isinstance(result.exception, TypeError)
