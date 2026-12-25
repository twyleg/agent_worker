"""Host-side guest artifact and deployment commands."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_worker import __version__
from agent_worker.guest.deployment import PROTOCOL, same_release, valid_manifest

if TYPE_CHECKING:
    from agent_worker.vm import VM

BUNDLE = Path(__file__).parent / "bundled_guest"
BOOTSTRAP = Path(__file__).parent / "guest/deployment.py"
UPGRADE = "agent_worker vm upgrade"


def bundle() -> tuple[dict[str, Any], bytes]:
    try:
        manifest = json.loads((BUNDLE / "manifest.json").read_text())
        if not valid_manifest(manifest):
            raise ValueError("Invalid manifest")
        wheel = (BUNDLE / manifest["filename"]).read_bytes()
        if hashlib.sha256(wheel).hexdigest() != manifest["sha256"]:
            raise ValueError("Wheel checksum mismatch")
        if manifest["version"] != __version__:
            raise ValueError("Guest and host versions differ")
        return manifest, wheel
    except (OSError, ValueError, TypeError) as error:
        raise RuntimeError(f"Bundled guest unavailable: {error}. Reinstall the host or rebuild with python -m tools._build_backend.") from error


def guest_command(*args: str) -> str:
    # Keep one resolved release for the compatibility check and the command.
    return (
        'release=$(readlink -f "$HOME/.local/lib/agent-worker/current"); '
        'guest="$release/bin/agent_worker_guest"; '
        f'if [ -z "$release" ] || [ ! -x "$guest" ] || [ "$("$release/bin/python" -I "$guest" --protocol)" != {PROTOCOL} ]; then '
        f'echo "Guest installation missing or incompatible. Run {UPGRADE} on the host." >&2; exit 1; fi; '
        'exec "$release/bin/python" -I "$guest" ' + shlex.join(args)
    )


def bootstrap_command(*args: str) -> str:
    return shlex.join(["python3", "-I", "-c", BOOTSTRAP.read_text(), *args])


def display_identity(identity: dict[str, Any]) -> str:
    return f"{identity['version']}  {identity['sha256'][:12]}" if identity.get("sha256") else identity.get("state", "unknown")


def report(manifest: dict[str, Any], details: dict[str, Any]) -> None:
    installed = details["installed"]
    installed_text = display_identity(installed)
    if installed.get("sha256"):
        installed_text += "  up to date" if installed["sha256"] == manifest.get("sha256") else "  upgrade required"
    print(f"{'Installed guest':20} {installed_text}")
    restart = False
    components = [("GitHub service", details["github"])]
    components.extend((f"Dashboard {pane['pane']}", pane) for pane in details["dashboards"])
    if not details["dashboards"]:
        components.append(("Dashboard", {"state": "stopped"}))
    for label, component in components:
        info = display_identity(component)
        mismatch = bool(component.get("sha256")) and not same_release(component, installed)
        if component["state"] == "restart pending" and component.get("sha256"):
            info += "  restart pending"
        elif mismatch:
            info += "  restart required"
        elif component["state"] == "legacy":
            info += "  upgrade/restart required"
        if component.get("enablement") == "disabled" and component["state"] != "disabled":
            info += "  (disabled)"
        restart |= mismatch or component["state"] in ("legacy", "restart pending")
        print(f"{label:20} {info}")
    print(f"{'Codex CLI':20} {details['codex'].removeprefix('codex-cli ')}")
    if installed.get("sha256") != manifest.get("sha256"):
        print(f"\nRun {UPGRADE}")
    if restart:
        print(f"\nRun {UPGRADE} --restart")


def version(vm: VM) -> None:
    print(f"{'Host':20} {__version__}")
    try:
        manifest, _ = bundle()
        print(f"{'Bundled guest':20} {display_identity(manifest)}")
    except RuntimeError as error:
        manifest = {}
        print(f"{'Bundled guest':20} {error}")
    try:
        result = vm.ssh(bootstrap_command("inspect"), capture=True)
        details = json.loads(result.stdout)
    except (OSError, RuntimeError, ValueError):
        for label in ("Installed guest", "GitHub service", "Dashboard", "Codex CLI"):
            print(f"{label:20} unreachable")
        return
    report(manifest, details)


def upgrade(vm: VM, force: bool = False, restart: bool = False, ip: str | None = None) -> None:
    manifest, payload = bundle()
    flags = (["--force"] if force else []) + (["--restart"] if restart else [])
    result = vm.ssh(bootstrap_command("deploy", json.dumps(manifest), *flags), input=payload, ip=ip, capture=True, check=False)
    if result.stderr:
        detail = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
    else:
        detail = ""
    if result.returncode:
        raise RuntimeError(detail.strip() or "Guest installation failed")
    output = result.stdout.decode() if isinstance(result.stdout, bytes) else result.stdout
    lines = output.splitlines()
    for line in lines[:-1]:
        print(line)
    details = json.loads(lines[-1])
    report(manifest, details)
    if details.get("refresh_errors"):
        raise RuntimeError("Guest activated, but one or more running components failed verification")
