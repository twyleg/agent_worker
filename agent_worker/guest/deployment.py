"""Standard-library installer and runtime inspection, also usable before installation."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import venv
from pathlib import Path
from typing import Any, Iterator, NamedTuple

PROTOCOL = 1
SERVICE = "agent-worker-github.service"
UPGRADE = "agent_worker vm upgrade"
LAUNCHER = """#!/bin/sh
release=$(readlink -f "$HOME/.local/lib/agent-worker/current") || exit 1
if [ ! -x "$release/bin/agent_worker_guest" ] || [ "$("$release/bin/python" -I "$release/bin/agent_worker_guest" --protocol)" != 1 ]; then
    echo 'Guest installation missing or incompatible. Run agent_worker vm upgrade on the host.' >&2
    exit 1
fi
exec "$release/bin/python" -I "$release/bin/agent_worker_guest" "$@"
"""


class RefreshResult(NamedTuple):
    messages: list[str]
    errors: list[str]


def library() -> Path:
    return Path.home() / ".local/lib/agent-worker"


def state_dir() -> Path:
    return Path.home() / ".local/state/agent-worker"


def unit_path() -> Path:
    return Path.home() / ".config/systemd/user" / SERVICE


def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, text=True, capture_output=True, check=check, timeout=30)


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as output:
        temporary = Path(output.name)
        os.fchmod(output.fileno(), mode)
        output.write(content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def switch(name: str, release: Path) -> None:
    temporary = library() / (".link-" + uuid.uuid4().hex)
    try:
        temporary.symlink_to(release)
        temporary.replace(library() / name)
    finally:
        temporary.unlink(missing_ok=True)


def valid_manifest(identity: dict[str, Any]) -> bool:
    if not isinstance(identity, dict):
        return False
    filename = identity.get("filename")
    version = identity.get("version")
    sha = identity.get("sha256")
    return (
        identity.get("protocol") == PROTOCOL
        and isinstance(filename, str)
        and isinstance(version, str)
        and bool(re.fullmatch(r"agent_worker_guest-[A-Za-z0-9.+!_]+-py3-none-any\.whl", filename))
        and isinstance(sha, str)
        and bool(re.fullmatch(r"[a-f0-9]{64}", sha))
    )


def release_identity(release: Path) -> dict[str, Any]:
    identity = read_json(release / "identity.json")
    if valid_manifest(identity):
        return dict(identity, release=str(release))
    return {}


def startup_identity() -> dict[str, Any]:
    # The console script's shebang names the final venv path. Never resolve
    # sys.executable (the venv's Python may be a symlink to system Python).
    return release_identity(Path(sys.prefix).resolve())


def process_identity(pid: int) -> dict[str, Any]:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return {}
        return {"pid": pid, "start_time": fields[19], "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    except (OSError, IndexError, ValueError):
        return {}


def live(record: dict[str, Any], pid: int | None = None) -> bool:
    actual = record.get("pid")
    if type(actual) is not int or actual <= 0 or (pid is not None and actual != pid):
        return False
    process = process_identity(actual)
    return bool(process) and all(record.get(key) == value for key, value in process.items())


def heartbeat_fresh(record: dict[str, Any]) -> bool:
    heartbeat = record.get("heartbeat")
    return isinstance(heartbeat, (int, float)) and 0 <= time.time() - heartbeat <= 30


def same_release(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return bool(left.get("sha256")) and all(left.get(key) == right.get(key) for key in ("version", "sha256", "release"))


def active_release() -> dict[str, Any]:
    current = library() / "current"
    if not current.is_symlink():
        legacy = any((library() / name).exists() for name in ("workspace.py", "github_workflow.py", "github-venv"))
        return {"state": "legacy" if legacy else "missing"}
    release = current.resolve()
    identity = release_identity(release)
    if not release.is_relative_to(library() / "releases") or not identity or not (release / "bin/agent_worker_guest").is_file():
        return {"state": "unknown"}
    return dict(identity, state="installed")


def service_properties() -> dict[str, str]:
    try:
        result = run("systemctl", "--user", "show", SERVICE, "--property=LoadState,ActiveState,SubState,UnitFileState,MainPID", check=False)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    except (OSError, subprocess.SubprocessError):
        return {}


def restart_requested(record: dict[str, Any], directory: Path) -> bool:
    request = read_json(directory / "restart-request.json")
    return all(key in request and request[key] == record.get(key) for key in ("pid", "start_time", "boot_id"))


def service_runtime() -> dict[str, Any]:
    properties = service_properties()
    state = properties.get("ActiveState", "unknown")
    enabled = properties.get("UnitFileState", "unknown")
    result: dict[str, Any] = {"state": state, "enablement": enabled}
    directory = state_dir() / "github"
    record = read_json(directory / "status.json")
    if properties.get("LoadState") == "not-found" or (not properties and not unit_path().exists() and not record):
        return dict(result, state="disabled")
    if state == "inactive":
        return dict(result, state="disabled" if enabled == "disabled" else "stopped")
    if state != "active":
        if state == "activating" and restart_requested(record, directory):
            return dict(result, state="restart pending")
        return result
    pid = int(properties.get("MainPID") or 0)
    if record.get("state") == "stopped" and live(record, pid) and restart_requested(record, directory):
        return dict(result, state="restart pending")
    if not live(record, pid) or not heartbeat_fresh(record) or record.get("state") == "stopped":
        # Old service scripts cannot advertise a trustworthy build identity.
        legacy = has_process_argument(pid, library() / "github_workflow.py")
        return dict(result, state="legacy" if legacy else "unknown")
    identity = record.get("identity") or {}
    if not valid_manifest(identity):
        return dict(result, state="unknown")
    return dict(
        result | identity,
        pid=pid,
        start_time=record["start_time"],
        boot_id=record["boot_id"],
        busy=bool(record.get("active")),
        state="restart pending" if restart_requested(record, directory) else "running",
    )


def dashboard_command(release: Path) -> str:
    return shlex.join(["exec", str(release / "bin/python"), "-I", str(release / "bin/agent_worker_guest"), "dashboard"])


def has_process_argument(pid: int, argument: Path) -> bool:
    if pid <= 0:
        return False
    try:
        actual = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if os.fsencode(argument) in actual:
            return True
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except OSError:
        return False
    return any(has_process_argument(int(child), argument) for child in children)


def dashboard_panes() -> list[dict[str, Any]]:
    try:
        result = run(
            "tmux",
            "list-panes",
            "-a",
            "-F",
            "#{pane_id}\t#{pane_pid}\t#{pane_start_command}\t#{pane_current_command}\t#{pane_dead}\t#{pane_current_path}",
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    dashboards = []
    for line in result.stdout.splitlines():
        fields = line.split("\t", 5)
        if len(fields) != 6:
            continue
        pane, pid_text, start, current, dead, directory = fields
        try:
            args = shlex.split(start)
            if len(args) == 1:
                args = shlex.split(args[0])
            if args and args[0] == "exec":
                args = args[1:]
            pid = int(pid_text)
        except ValueError:
            continue
        legacy = len(args) == 2 and Path(args[0]).name.startswith("python") and Path(args[1]) == library() / "dashboard.py"
        packaged = (
            len(args) == 4
            and args[1] == "-I"
            and args[3] == "dashboard"
            and Path(args[2]).name == "agent_worker_guest"
            and Path(args[2]).is_relative_to(library() / "releases")
            and Path(args[0]) == Path(args[2]).with_name("python")
        )
        if not (legacy or packaged):
            continue
        record = read_json(state_dir() / "dashboards" / f"{pid}.json")
        details: dict[str, Any] = {"pane": pane, "directory": directory, "pid": pid}
        if dead == "1":
            dashboards.append(dict(details, state="stopped"))
        elif packaged and live(record, pid) and valid_manifest(record.get("identity") or {}):
            dashboards.append(dict(details | record["identity"], state="running", start_time=record["start_time"]))
        elif legacy:
            # Require the actual old Python command, not a shell that replaced it.
            if current.startswith("python") and has_process_argument(pid, library() / "dashboard.py"):
                dashboards.append(dict(details, state="legacy"))
        elif packaged:
            dashboards.append(dict(details, state="unknown"))
    return dashboards


def inspect() -> dict[str, Any]:
    try:
        codex = run("codex", "--version", check=False)
        version = codex.stdout.strip() if codex.returncode == 0 else "unknown"
    except OSError:
        version = "missing"
    except subprocess.SubprocessError:
        version = "unknown"
    installed = active_release()
    if installed.get("state") == "installed":
        release = Path(installed["release"])
        try:
            actual = run(str(release / "bin/python"), "-I", str(release / "bin/agent_worker_guest"), "--version").stdout.strip()
            if actual != installed["version"]:
                installed = {"state": f"unknown (reported {actual})"}
            elif run(str(release / "bin/python"), "-I", str(release / "bin/agent_worker_guest"), "--protocol").stdout.strip() != str(PROTOCOL):
                installed = {"state": "incompatible"}
        except (OSError, subprocess.SubprocessError):
            installed = {"state": "unknown (entry point failed)"}
    return {"installed": installed, "github": service_runtime(), "dashboards": dashboard_panes(), "codex": version}


def validate(release: Path, identity: dict[str, Any]) -> bool:
    python = str(release / "bin/python")
    try:
        run(python, "-I", "-m", "pip", "check")
        run(
            python,
            "-I",
            "-c",
            "import github, agent_worker_guest.workspace, agent_worker_guest.dashboard, agent_worker_guest.github_workflow, agent_worker_guest.git_credential",
        )
        return run(python, "-I", str(release / "bin/agent_worker_guest"), "--version").stdout.strip() == identity["version"] and run(
            python, "-I", str(release / "bin/agent_worker_guest"), "--protocol"
        ).stdout.strip() == str(PROTOCOL)
    except (OSError, subprocess.SubprocessError):
        return False


def install_unit() -> None:
    unit = unit_path()
    atomic_write(library() / "launch", LAUNCHER, 0o700)
    atomic_write(
        unit,
        "[Unit]\nDescription=Agent Worker GitHub workflow\nAfter=network-online.target\n\n[Service]\nType=simple\n"
        'ExecStart="%h/.local/lib/agent-worker/launch" github run\n'
        "Restart=on-failure\nRestartSec=1\nKillMode=control-group\nTimeoutStopSec=20\nUMask=0077\n\n[Install]\nWantedBy=default.target\n",
    )
    run("systemctl", "--user", "daemon-reload")


def migrate() -> str | None:
    # Keep mutable overrides from the legacy helper directory and never touch
    # the user's installed tmux/Codex configuration during deployment.
    for name in ("tmux.conf", "tmux.conf.local", "codex.config.toml"):
        old = library() / name
        override = library() / "resources" / name
        if old.is_file() and not override.exists():
            override.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.copyfile(old, override)
    atomic_write(library() / "launch", LAUNCHER, 0o700)
    unit = unit_path()
    if not unit.is_file():
        return None
    original = unit.read_text()
    if 'ExecStart="%h/.local/lib/agent-worker/launch" github run' in original:
        return None
    lines = original.splitlines(keepends=True)
    starts = [line for line in lines if line.startswith("ExecStart=")]
    if len(starts) != 1 or str(library() / "github_workflow.py") not in starts[0]:
        raise RuntimeError("Unrecognized GitHub service ExecStart. Update the user unit to use ~/.local/lib/agent-worker/launch github run.")
    updated = original.replace(starts[0], 'ExecStart="%h/.local/lib/agent-worker/launch" github run\n')
    updated = re.sub(r"(?m)^RestartSec=30$", "RestartSec=1", updated)
    atomic_write(unit, updated)
    try:
        run("systemctl", "--user", "daemon-reload")
    except (OSError, subprocess.SubprocessError):
        atomic_write(unit, original)
        run("systemctl", "--user", "daemon-reload", check=False)
        raise
    return original


def activate(release: Path, current: dict[str, Any]) -> None:
    """Activate a validated release and retain the last healthy environment."""
    previous = library() / "previous"
    saved = previous.readlink() if previous.is_symlink() else None
    original_unit = migrate()
    updated_previous = False
    try:
        if current.get("release") and validate(Path(current["release"]), current):
            switch("previous", Path(current["release"]))
            updated_previous = True
        switch("current", release)
    except BaseException:
        if updated_previous:
            if saved is not None:
                switch("previous", saved)
            else:
                previous.unlink(missing_ok=True)
        if original_unit is not None:
            atomic_write(unit_path(), original_unit)
            run("systemctl", "--user", "daemon-reload", check=False)
        raise


def deploy(identity: dict[str, Any], payload: bytes, force: bool = False) -> bool:
    if os.geteuid() == 0:
        raise RuntimeError("Guest releases must be installed as the VM user")
    if not valid_manifest(identity) or hashlib.sha256(payload).hexdigest() != identity.get("sha256"):
        raise RuntimeError("Guest wheel verification failed")
    root = library()
    with lock(root / "deployment.lock"):
        current = active_release()
        if not force and current.get("sha256") == identity["sha256"] and validate(Path(current["release"]), identity):
            migrate()
            return False
        releases = root / "releases"
        releases.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not force:
            for candidate in sorted(releases.glob(identity["sha256"] + "-*")):
                if str(candidate) == current.get("release") or candidate.is_symlink():
                    continue
                installed = release_identity(candidate)
                if installed.get("sha256") == identity["sha256"] and validate(candidate, identity):
                    activate(candidate, current)
                    return True
        release = releases / (identity["sha256"] + "-" + uuid.uuid4().hex)
        try:
            with tempfile.TemporaryDirectory(dir=root) as staging:
                wheel = Path(staging) / identity["filename"]
                wheel.write_bytes(payload)
                venv.EnvBuilder(with_pip=True).create(release)
                subprocess.run([str(release / "bin/python"), "-I", "-m", "pip", "install", "--disable-pip-version-check", str(wheel)], check=True)
            atomic_write(release / "identity.json", json.dumps(identity))
            if not validate(release, identity):
                raise RuntimeError("Guest release validation failed")
            activate(release, current)
        except BaseException:
            # The environment is never moved, and no active environment is overwritten.
            if (root / "current").resolve() != release:
                shutil.rmtree(release, ignore_errors=True)
            raise
        return True


def refresh() -> RefreshResult:
    messages: list[str] = []
    errors: list[str] = []
    target = active_release()
    if target.get("state") != "installed":
        raise RuntimeError(f"No active guest release. Run {UPGRADE}.")
    service = service_runtime()
    requested = service["state"] == "restart pending"
    if service["state"] == "legacy":
        messages.append(
            "Legacy GitHub service cannot safely drain. Wait for its current job to finish, then explicitly restart it with agent_worker github restart-service."
        )
    elif service["state"] in ("unknown", "failed"):
        errors.append("GitHub service could not be verified. Check agent_worker github log.")
    elif service["state"] == "running" and not same_release(service, target):
        directory = state_dir() / "github"
        with lock(directory / "restart.lock"):
            # Recheck the process under the same lock used at job claim.
            service = service_runtime()
            if service["state"] == "running" and not same_release(service, target):
                atomic_write(directory / "restart-request.json", json.dumps({key: service[key] for key in ("pid", "start_time", "boot_id")}))
                requested = True

    expected = {}
    for pane in dashboard_panes():
        if pane["state"] == "unknown":
            errors.append(f"Dashboard {pane['pane']} could not be verified safely.")
        if pane["state"] in ("running", "legacy") and not same_release(pane, target):
            # Recheck before respawning. A pane may have exited or been reused.
            current = next((p for p in dashboard_panes() if p["pane"] == pane["pane"] and p["pid"] == pane["pid"]), None)
            if current and current["state"] in ("running", "legacy"):
                try:
                    run("tmux", "respawn-pane", "-k", "-t", pane["pane"], "-c", current["directory"], dashboard_command(Path(target["release"])))
                    expected[pane["pane"]] = pane
                except (OSError, subprocess.SubprocessError):
                    errors.append(f"Dashboard {pane['pane']} refresh failed.")
    # Verify live identities, allowing the service a short window to drain an
    # idle loop and systemd to start the replacement.
    for _ in range(20):
        status = service_runtime()
        dashboards = {pane["pane"]: pane for pane in dashboard_panes()}
        remaining = [
            pane
            for pane, old in expected.items()
            if pane not in dashboards
            or dashboards[pane]["state"] != "running"
            or not same_release(dashboards[pane], target)
            or (dashboards[pane]["pid"], dashboards[pane].get("start_time")) == (old["pid"], old.get("start_time"))
        ]
        waiting_service = (
            requested
            and not (status["state"] == "running" and same_release(status, target))
            and (status["state"] in ("restart pending", "unknown", "activating") and not status.get("busy"))
        )
        if not waiting_service and not remaining:
            break
        time.sleep(0.5)
    for pane in remaining:
        errors.append(f"Dashboard {pane} refresh failed verification. Inspect the tmux pane.")
    if requested:
        if status["state"] == "running" and same_release(status, target):
            messages.append("GitHub replacement verified.")
        elif status["state"] == "restart pending":
            messages.append("GitHub restart pending. Run agent_worker version to verify the replacement after the current work finishes.")
        else:
            errors.append("GitHub restart failed verification. Check agent_worker github log.")
    return RefreshResult(messages, errors)


def rollback(restart: bool = False) -> None:
    with lock(library() / "deployment.lock"):
        previous = library() / "previous"
        if not previous.is_symlink():
            raise RuntimeError("No previous guest release is available")
        release = previous.resolve()
        identity = release_identity(release)
        if not identity or not validate(release, identity):
            raise RuntimeError("Previous guest release failed validation")
        activate(release, active_release())
        refreshed = refresh() if restart else RefreshResult([], [])
        for message in refreshed.messages + refreshed.errors:
            print(message)
        print(json.dumps(inspect(), indent=2))
        if refreshed.errors:
            raise RuntimeError("Rollback activated, but one or more running components failed verification")


def main() -> None:
    action = sys.argv[1]
    if action == "inspect":
        print(json.dumps(inspect()))
        return
    if action == "deploy":
        identity = json.loads(sys.argv[2])
        changed = deploy(identity, sys.stdin.buffer.read(), "--force" in sys.argv[3:])
        print("Activated guest release." if changed else "Guest release already installed.")
        refreshed = RefreshResult([], [])
        if "--restart" in sys.argv[3:]:
            with lock(library() / "deployment.lock"):
                refreshed = refresh()
                for message in refreshed.messages + refreshed.errors:
                    print(message)
        print(json.dumps(dict(inspect(), refresh_errors=refreshed.errors)))
        return
    raise ValueError(f"Unknown deployment operation: {action}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"Guest deployment failed: {error}", file=sys.stderr)
        sys.exit(1)
