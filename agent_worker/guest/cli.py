"""Entry point for the packaged VM helpers."""

from __future__ import annotations

import argparse
import curses
import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import cast

from simple_python_app.subcommand_application import Command, SubcommandApplication

from . import codex_usage, configure_codex, dashboard, git_credential, github_workflow, workspace
from .deployment import PROTOCOL, inspect, rollback


class Application(SubcommandApplication):
    def __init__(self) -> None:
        super().__init__(
            application_name="agent_worker_guest",
            version=version("agent_worker" if __package__ == "agent_worker.guest" else "agent_worker_guest"),
            shell_enabled=False,
            application_config_init_enabled=False,
            logging_init_custom_logging_enabled=False,
            logging_init_default_logging_enabled=False,
        )
        self._argv: list[str] | None = None
        self._argument_exit_status = 0

    def start(self, argv: list[str] | None = None) -> int:
        self._argv = sys.argv[1:] if argv is None else argv
        result = super().start(self._argv)
        return self._argument_exit_status or result

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.description = __doc__
        parser.add_argument("--protocol", action=self.CustomVersionAction, version=str(PROTOCOL), help=argparse.SUPPRESS)
        self.add_subcommand(
            "workspace",
            "Attach to the persistent workspace",
            "Create or reconnect to the guest's Codex/tmux workspace.",
            cast(Command.Handler, lambda args: workspace.main()),
        )
        self.add_subcommand(
            "dashboard",
            "Run the dashboard",
            "Display the guest dashboard in a terminal.",
            cast(Command.Handler, lambda args: curses.wrapper(dashboard.dashboard)),
        )
        usage = self.add_subcommand(
            "usage",
            "Read Codex account rate limits",
            "Query rate limits without starting a turn.",
            lambda args: codex_usage.main(["--json"] if args.json else []),
        )
        usage.parser.add_argument("--json", action="store_true", help="Output JSON")
        configure = self.add_subcommand(
            "configure-codex",
            "Configure Codex",
            "Apply Codex configuration defaults from a file.",
            cast(Command.Handler, lambda args: configure_codex.configure(args.defaults)),
        )
        configure.parser.add_argument("defaults", type=Path)
        credential = self.add_subcommand(
            "credential",
            "Serve Git credentials",
            "Handle Git's HTTPS credential protocol.",
            cast(Command.Handler, lambda args: git_credential.main(args.operation)),
        )
        credential.parser.add_argument("operation", nargs=argparse.REMAINDER)
        self.add_subcommand(
            "inspect",
            "Inspect installed and running versions",
            "Output guest runtime information as JSON.",
            cast(Command.Handler, lambda args: print(json.dumps(inspect()))),
        )
        restore = self.add_subcommand(
            "rollback",
            "Activate the previous release",
            "Restore the previous guest release and optionally refresh running components.",
            cast(Command.Handler, lambda args: rollback(args.restart)),
        )
        restore.parser.add_argument("--restart", action="store_true", help="Refresh running components")
        self._setup_github_commands()

        # The framework uses parse_known_args and treats parser exits as success.
        # Reject invalid input before running guest operations and retain its exit status.
        if self._argv is None:
            return
        try:
            parser.parse_args(self._argv)
        except argparse.ArgumentError as error:
            parser.print_usage(sys.stderr)
            print(f"{parser.prog}: error: {error}", file=sys.stderr)
            self._argument_exit_status = 2
            raise SystemExit(2) from None
        except SystemExit as error:
            self._argument_exit_status = error.code if isinstance(error.code, int) else 1
            raise

    def _setup_github_commands(self) -> None:
        self.root_command.add_subcommand("github", help="Manage the guest GitHub workflow")
        for action, help_text in (
            ("configure", "Configure the developer and manager identities"),
            ("add", "Register a repository"),
            ("remove", "Unregister a repository"),
            ("login", "Save the developer's GitHub token"),
            ("check", "Verify repository access and protection"),
            ("config", "Show workflow configuration as JSON"),
            ("status", "Show workflow state and queue as JSON"),
            ("run", "Run the worker"),
            ("retry", "Retry a failed job"),
            ("start", "Enable and start the user service"),
            ("stop", "Disable and stop the user service"),
            ("install", "Install the user service"),
        ):
            command = self.add_subcommand(f"github {action}", help_text, help_text, cast(Command.Handler, github_workflow.handle_command))
            command.parser.set_defaults(action=action)
            if action == "configure":
                command.parser.add_argument("--developer", required=True)
                command.parser.add_argument("--manager", required=True)
                command.parser.add_argument("--interval", type=int, default=10)
                command.parser.add_argument("--agent-id")
                command.parser.add_argument("--reconciliation-interval", type=int, default=600)
                command.parser.add_argument("--notification-overlap", type=int, default=60)
            elif action in ("add", "remove"):
                command.parser.add_argument("repository")
            elif action == "login":
                command.parser.add_argument("--token-stdin", action="store_true")
            elif action == "run":
                command.parser.add_argument("--once", action="store_true")
            elif action == "retry":
                command.parser.add_argument("job", type=int)

    def run(self, args: argparse.Namespace) -> int:
        try:
            if os.geteuid() == 0:
                raise RuntimeError("Run guest helpers as the VM user")
            return super().run(args) or 0
        except KeyboardInterrupt:
            return 130
        except (RuntimeError, ValueError, OSError, KeyError, IndexError, subprocess.SubprocessError) as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(Application().start(argv))
