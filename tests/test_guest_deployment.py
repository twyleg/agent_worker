"""Deployment, migration and restart contracts without a real VM or systemd."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from agent_worker import guest_release
from agent_worker.guest import deployment, github_workflow as workflow


def manifest(payload: bytes) -> dict[str, str | int]:
    return {
        "filename": "agent_worker_guest-1.0+1.g123.dirty-py3-none-any.whl",
        "version": "1.0+1.g123.dirty",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "protocol": 1,
    }


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(deployment.os, "geteuid", lambda: 1000)

    def create(release: Path) -> None:
        (release / "bin").mkdir(parents=True)
        (release / "bin/agent_worker_guest").touch()

    builder = Mock(side_effect=create)
    monkeypatch.setattr(deployment.venv.EnvBuilder, "create", builder)
    monkeypatch.setattr(deployment, "validate", Mock(return_value=True))
    monkeypatch.setattr(deployment.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, "", "")))
    return builder


def test_identical_and_distinct_dirty_artifacts_and_force(guest: Mock) -> None:
    first = manifest(b"first dirty build")
    other = manifest(b"second dirty build")
    assert first["version"] == other["version"]
    assert deployment.deploy(first, b"first dirty build")
    original = deployment.active_release()
    assert not deployment.deploy(first, b"first dirty build")
    assert guest.call_count == 1
    assert deployment.deploy(other, b"second dirty build")
    changed = deployment.active_release()
    assert changed["release"] != original["release"]
    assert (deployment.library() / "previous").resolve() == Path(str(original["release"]))
    assert deployment.deploy(other, b"second dirty build", force=True)
    forced = deployment.active_release()
    assert forced["sha256"] == changed["sha256"]
    assert forced["release"] != changed["release"]
    assert Path(str(original["release"])).is_dir()
    assert Path(str(changed["release"])).is_dir()
    assert guest.call_count == 3


def test_failed_transfer_installation_validation_and_rollback(guest: Mock) -> None:
    first, second = manifest(b"one"), manifest(b"two")
    deployment.deploy(first, b"one")
    original = deployment.active_release()
    with pytest.raises(RuntimeError, match="verification"):
        deployment.deploy(second, b"corrupt")
    assert guest.call_count == 1
    assert deployment.active_release() == original
    with patch.object(deployment.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["pip"])):
        with pytest.raises(subprocess.CalledProcessError):
            deployment.deploy(second, b"two")
    with patch.object(deployment, "validate", return_value=False):
        with pytest.raises(RuntimeError, match="validation"):
            deployment.deploy(second, b"two")
    assert deployment.active_release() == original
    assert len(list((deployment.library() / "releases").iterdir())) == 1
    deployment.deploy(second, b"two")
    with patch.object(deployment, "inspect", return_value={}):
        deployment.rollback()
    assert deployment.active_release() == original


def test_migration_preserves_enablement_state_and_mutable_data(guest: Mock) -> None:
    root = deployment.library()
    root.mkdir(parents=True)
    (root / "workspace.py").write_text("legacy workspace")
    (root / "codex.config.toml").write_text("custom resource")
    unit = deployment.unit_path()
    unit.parent.mkdir(parents=True)
    unit.write_text(
        f'[Service]\nExecStart="{root}/github-venv/bin/python" "{root}/github_workflow.py" run\nRestart=on-failure\nRestartSec=30\nEnvironment="CUSTOM=1"\n'
    )
    enabled = unit.parent / "default.target.wants" / unit.name
    enabled.parent.mkdir()
    enabled.symlink_to(unit)
    mutable = [
        Path.home() / ".config/agent-worker/github-token",
        Path.home() / ".config/agent-worker/github.json",
        deployment.state_dir() / "github/queue.sqlite3",
        deployment.state_dir() / "github/runs/1/result.json",
        Path.home() / "workspace-github/repo/file",
        Path.home() / ".codex/config.toml",
        Path.home() / ".tmux.conf.local",
    ]
    for path in mutable:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(path))
    assert deployment.active_release()["state"] == "legacy"
    deployment.deploy(manifest(b"wheel"), b"wheel")
    assert enabled.is_symlink() and enabled.resolve() == unit
    assert 'ExecStart="%h/.local/lib/agent-worker/launch" github run' in unit.read_text()
    assert 'Environment="CUSTOM=1"' in unit.read_text()
    assert (root / "resources/codex.config.toml").read_text() == "custom resource"
    for path in mutable:
        assert path.read_text() == str(path)
    commands = [call.args[0] for call in deployment.subprocess.run.call_args_list]  # type: ignore[attr-defined]
    assert ("systemctl", "--user", "daemon-reload") in commands
    assert all("restart" not in command and "enable" not in command for command in commands)


def test_failed_migration_keeps_previous_unit_and_release(guest: Mock) -> None:
    deployment.deploy(manifest(b"one"), b"one")
    original = deployment.active_release()
    unit = deployment.unit_path()
    unit.parent.mkdir(parents=True)
    old = f'ExecStart="python3" "{deployment.library()}/github_workflow.py" run\n'
    unit.write_text(old)
    with patch.object(deployment, "run", side_effect=[subprocess.CalledProcessError(1, ["systemctl"]), Mock()]):
        with pytest.raises(subprocess.CalledProcessError):
            deployment.deploy(manifest(b"two"), b"two")
    assert unit.read_text() == old
    assert deployment.active_release() == original


@pytest.mark.parametrize("enabled", ["enabled", "disabled"])
def test_stopped_service_untouched(guest: Mock, enabled: str) -> None:
    deployment.deploy(manifest(b"one"), b"one")
    with (
        patch.object(deployment, "service_properties", return_value={"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": enabled}),
        patch.object(deployment, "dashboard_panes", return_value=[]),
        patch.object(deployment, "run") as run,
    ):
        assert deployment.refresh() == deployment.RefreshResult([], [])
        assert deployment.service_runtime()["state"] == ("stopped" if enabled == "enabled" else "disabled")
        run.assert_not_called()


def service_record(identity: dict[str, object], active: str | None = None) -> dict[str, object]:
    record = dict(deployment.process_identity(os.getpid()), identity=identity, heartbeat=time.time(), active=active, state="working" if active else "idle")
    deployment.atomic_write(deployment.state_dir() / "github/status.json", json.dumps(record))
    return record


def test_drift_and_deferred_restart_without_reinstall(guest: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    one, two = manifest(b"one"), manifest(b"two")
    deployment.deploy(one, b"one")
    previous = deployment.active_release()
    record = service_record(previous, active="owner/repo#1")
    deployment.deploy(two, b"two")
    target = deployment.active_release()
    properties = {"LoadState": "loaded", "ActiveState": "active", "UnitFileState": "enabled", "MainPID": str(os.getpid())}
    with (
        patch.object(deployment, "service_properties", return_value=properties),
        patch.object(deployment, "dashboard_panes", return_value=[]),
        patch.object(deployment, "run") as run,
    ):
        old = deployment.service_runtime()
        assert old["sha256"] == previous["sha256"]
        assert old["busy"]
        guest_release.report(two, {"installed": target, "github": old, "dashboards": [], "codex": "1.0"})
        assert "restart required" in capsys.readouterr().out
        assert not deployment.deploy(two, b"two")
        messages = deployment.refresh().messages
        assert any("restart pending" in message for message in messages)
        assert deployment.restart_requested(record, deployment.state_dir() / "github")
        assert deployment.service_runtime()["state"] == "restart pending"
        run.assert_not_called()
        assert guest.call_count == 2

        # A fresh heartbeat from a different start is required to resolve drift.
        replacement = dict(deployment.process_identity(os.getpid()), start_time="replacement")
        with patch.object(deployment, "process_identity", return_value=replacement):
            service_record(target)
            new = deployment.service_runtime()
            assert new["state"] == "running"
            guest_release.report(two, {"installed": target, "github": new, "dashboards": [], "codex": "1.0"})
            assert "restart required" not in capsys.readouterr().out


def test_idle_restart_waits_for_verified_replacement(guest: Mock) -> None:
    deployment.deploy(manifest(b"one"), b"one")
    old = deployment.active_release()
    deployment.deploy(manifest(b"two"), b"two")
    new = deployment.active_release()
    process = deployment.process_identity(os.getpid())
    old_status = dict(old, **process, state="running", busy=False)
    pending = dict(old_status, state="restart pending")
    replacement = dict(new, **dict(process, start_time="replacement"), state="running", busy=False)
    with (
        patch.object(deployment, "service_runtime", side_effect=[old_status, old_status, pending, replacement]),
        patch.object(deployment, "dashboard_panes", return_value=[]),
        patch.object(deployment.time, "sleep"),
    ):
        assert deployment.refresh() == deployment.RefreshResult(["GitHub replacement verified."], [])


def test_stale_records_and_legacy_service_are_not_restarted(guest: Mock) -> None:
    deployment.deploy(manifest(b"one"), b"one")
    identity = deployment.active_release()
    record = service_record(identity)
    record["start_time"] = "stale"
    deployment.atomic_write(deployment.state_dir() / "github/status.json", json.dumps(record))
    props = {"LoadState": "loaded", "ActiveState": "active", "MainPID": str(os.getpid())}
    with (
        patch.object(deployment, "service_properties", return_value=props),
        patch.object(deployment, "dashboard_panes", return_value=[]),
        patch.object(deployment, "has_process_argument", return_value=False),
    ):
        assert deployment.service_runtime()["state"] == "unknown"
        assert "could not be verified" in deployment.refresh().errors[0]
        assert not (deployment.state_dir() / "github/restart-request.json").exists()
    with (
        patch.object(deployment, "service_properties", return_value=props),
        patch.object(deployment, "dashboard_panes", return_value=[]),
        patch.object(deployment, "has_process_argument", return_value=True),
    ):
        assert deployment.service_runtime()["state"] == "legacy"
        assert "cannot safely drain" in deployment.refresh().messages[0]
        assert not (deployment.state_dir() / "github/restart-request.json").exists()


def test_version_offline_shows_local_identity(capsys: pytest.CaptureFixture[str]) -> None:
    vm = Mock()
    vm.ssh.side_effect = RuntimeError("offline")
    with patch.object(guest_release, "bundle", return_value=(manifest(b"one"), b"one")):
        guest_release.version(vm)
    output = capsys.readouterr().out
    assert "Host" in output and "Bundled guest" in output and "unreachable" in output


def test_guest_entrypoint_missing_explains_upgrade(tmp_path: Path) -> None:
    result = subprocess.run(["sh", "-c", guest_release.guest_command("workspace")], env=dict(os.environ, HOME=str(tmp_path)), text=True, capture_output=True)
    assert result.returncode != 0
    assert "agent_worker vm upgrade" in result.stderr


def test_reuses_previously_installed_matching_release(guest: Mock) -> None:
    deployment.deploy(manifest(b"one"), b"one")
    original = deployment.active_release()
    deployment.deploy(manifest(b"two"), b"two")
    assert deployment.deploy(manifest(b"one"), b"one")
    assert guest.call_count == 2
    assert deployment.active_release() == original
