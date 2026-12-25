"""Entry point for the packaged VM helpers."""

from __future__ import annotations

import argparse
import curses
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

from . import codex_usage, configure_codex, dashboard, git_credential, github_workflow, workspace
from .deployment import PROTOCOL, inspect, rollback


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=version("agent_worker_guest"))
    parser.add_argument("--protocol", action="version", version=str(PROTOCOL), help=argparse.SUPPRESS)
    parser.add_argument("operation", choices=("workspace", "dashboard", "usage", "configure-codex", "github", "credential", "inspect", "rollback"))
    args = parser.parse_args(sys.argv[1:2])
    rest = sys.argv[2:]
    if os.geteuid() == 0:
        raise SystemExit("Run guest helpers as the VM user")
    sys.argv[1:] = rest
    try:
        if args.operation == "workspace":
            workspace.main()
        elif args.operation == "dashboard":
            curses.wrapper(dashboard.dashboard)
        elif args.operation == "usage":
            raise SystemExit(codex_usage.main())
        elif args.operation == "configure-codex":
            configure_codex.configure(Path(rest[0]))
        elif args.operation == "github":
            github_workflow.main(rest)
        elif args.operation == "credential":
            git_credential.main()
        elif args.operation == "rollback":
            rollback_parser = argparse.ArgumentParser(prog="agent_worker_guest rollback")
            rollback_parser.add_argument("--restart", action="store_true")
            rollback(rollback_parser.parse_args(rest).restart)
        else:
            import json

            print(json.dumps(inspect()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (RuntimeError, ValueError, OSError, IndexError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1) from None
