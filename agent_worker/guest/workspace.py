"""Create or reconnect to the guest's persistent Codex/tmux workspace."""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .configure_codex import configure
from .deployment import dashboard_command, library, state_dir


def run(*args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            capture_output=capture,
            text=True,
            check=check,
        )
    except subprocess.CalledProcessError as exc:
        print(f"Failed command: {exc.cmd}", file=sys.stderr)
        print(f"STDERR: {exc.stderr}", file=sys.stderr, flush=True)
        raise


def main() -> None:
    if not shutil.which("tmux"):
        print("Installing tmux in the guest...")
        run("sudo", "-n", "apt-get", "update")
        run("sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "tmux")
    helpers = Path(__file__).resolve().parent
    session = "agent-workspace"
    state_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state_dir() / "workspace.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        def resource(name: str) -> Path:
            override = library() / "resources" / name
            return override if override.is_file() else helpers / name

        codex_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        if not (codex_dir / "config.toml").exists():
            configure(resource("codex.config.toml"))
        for name in ("tmux.conf", "tmux.conf.local"):
            destination = Path.home() / f".{name}"
            if not destination.exists():
                shutil.copyfile(resource(name), destination)
                destination.chmod(0o644)
        if run("tmux", "has-session", "-t", f"={session}", capture=True, check=False).returncode == 0:
            target = session
        else:
            sessions = run("tmux", "list-sessions", "-F", "#{session_id}", capture=True, check=False)
            if sessions.returncode == 0 and sessions.stdout.strip():
                target = sessions.stdout.splitlines()[0]
            else:
                workdir = Path.home() / "workspace"
                workdir.mkdir(exist_ok=True)
                projects = [path for path in workdir.iterdir() if path.is_dir()]
                if len(projects) == 1:
                    workdir = projects[0]
                rows, columns = run("stty", "size", capture=True).stdout.split()
                left = run(
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    session,
                    "-n",
                    "work",
                    "-c",
                    str(workdir),
                    "-x",
                    columns,
                    "-y",
                    rows,
                    "-P",
                    "-F",
                    "#{pane_id}",
                    capture=True,
                ).stdout.strip()
                try:
                    right = run(
                        "tmux",
                        "split-window",
                        "-h",
                        "-l",
                        "30%",
                        "-t",
                        left,
                        "-c",
                        str(workdir),
                        "-P",
                        "-F",
                        "#{pane_id}",
                        dashboard_command(Path(sys.prefix).resolve()),
                        capture=True,
                    ).stdout.strip()
                    run("tmux", "split-window", "-v", "-l", "40%", "-t", right, "-c", str(workdir))
                    run("tmux", "select-pane", "-t", left)
                    run(
                        "tmux",
                        "respawn-pane",
                        "-k",
                        "-t",
                        left,
                        "-c",
                        str(workdir),
                        'codex --sandbox danger-full-access --ask-for-approval never; exec "${SHELL:-/bin/bash}" -l',
                    )
                except subprocess.CalledProcessError:
                    run("tmux", "kill-session", "-t", f"={session}", check=False)
                    raise RuntimeError("Could not create the workspace; enlarge the terminal and reconnect.")
                target = session
        run("tmux", "source-file", str(Path.home() / ".tmux.conf"))
        fcntl.flock(lock, fcntl.LOCK_UN)
    os.execlp("tmux", "tmux", "attach-session", "-t", target)


if __name__ == "__main__":
    main()
