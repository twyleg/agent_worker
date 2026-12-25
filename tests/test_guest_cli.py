from __future__ import annotations

import io
import json
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock

import pytest
from simple_python_app.subcommand_application import SubcommandApplication

from agent_worker.guest import cli


@pytest.fixture(autouse=True)
def guest_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)


def test_guest_framework_version_protocol_and_help(capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert isinstance(cli.Application(), SubcommandApplication)
    for args, expected in ((["--version"], version("agent_worker")), (["--protocol"], str(cli.PROTOCOL))):
        assert cli.Application().start(args) == 0
        assert capsys.readouterr().out == expected + "\n"
    assert cli.Application().start(["github", "configure", "--help"]) == 0
    assert "--developer" in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_guest_commands_can_be_registered_without_parsing_process_arguments() -> None:
    application = cli.Application()
    parser = application.root_command.parser
    application.add_arguments(parser)
    args = parser.parse_args(["github", "run", "--once"])
    assert args.action == "run" and args.once is True


def test_machine_readable_guest_commands(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "inspect", lambda: {"installed": {"state": "active"}})
    monkeypatch.setattr(cli.codex_usage, "read_usage", lambda: {"rateLimits": {}})
    monkeypatch.setattr(cli.git_credential, "read_token", lambda: "token")
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("protocol=https\nhost=github.com\n\n"))
    assert cli.Application().start(["inspect"]) == 0
    assert json.loads(capsys.readouterr().out) == {"installed": {"state": "active"}}
    assert cli.Application().start(["usage", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"rateLimits": {}}
    assert cli.Application().start(["credential", "get"]) == 0
    assert capsys.readouterr().out == "username=x-access-token\npassword=token\n\n"
    assert cli.Application().start(["credential", "store"]) == 0
    assert capsys.readouterr().out == ""
    assert not list(tmp_path.iterdir())


def test_guest_github_commands_and_deferred_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = Mock(return_value=None)
    monkeypatch.setattr(cli.github_workflow, "handle_command", handler)
    assert cli.Application().start(["github", "configure", "--developer", "agent", "--manager", "owner", "--interval", "15"]) == 0
    args = handler.call_args.args[0]
    assert (args.action, args.developer, args.manager, args.interval) == ("configure", "agent", "owner", 15)
    assert (args.agent_id, args.reconciliation_interval, args.notification_overlap) == (None, 600, 60)
    assert cli.Application().start(["github", "login", "--token-stdin"]) == 0
    assert handler.call_args.args[0].token_stdin is True
    handler.side_effect = SystemExit(75)
    assert cli.Application().start(["github", "run", "--once"]) == 75
    assert handler.call_args.args[0].once is True


def test_guest_configure_and_rollback_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    configure = Mock(return_value=None)
    rollback = Mock(return_value=None)
    monkeypatch.setattr(cli.configure_codex, "configure", configure)
    monkeypatch.setattr(cli, "rollback", rollback)
    assert cli.Application().start(["configure-codex", "defaults with spaces.toml"]) == 0
    configure.assert_called_once_with(Path("defaults with spaces.toml"))
    assert cli.Application().start(["rollback", "--restart"]) == 0
    rollback.assert_called_once_with(True)


@pytest.mark.parametrize("args", [["github", "stop", "--typo"], ["github", "configure"], ["github"], ["github", "unknown"], ["rollback", "--typo"], []])
def test_guest_rejects_invalid_arguments(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    handler = Mock()
    monkeypatch.setattr(cli.github_workflow, "handle_command", handler)
    monkeypatch.setattr(cli, "rollback", handler)
    assert cli.Application().start(args) != 0
    handler.assert_not_called()


def test_guest_root_guard_and_interrupt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    handler = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(cli.workspace, "main", handler)
    assert cli.Application().start(["workspace"]) == 130
    handler.reset_mock()
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.Application().start(["workspace"]) == 1
    assert "Run guest helpers as the VM user" in capsys.readouterr().err
    handler.assert_not_called()
