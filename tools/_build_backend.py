"""Build the guest artifact and shell integration before packaging the host."""

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import argcomplete
from packaging.version import Version
from setuptools import build_meta

ROOT = Path(__file__).resolve().parent.parent
COMPLETIONS_DIR = ROOT / "completions"
BUNDLE_DIR = ROOT / "agent_worker/bundled_guest"
ConfigSettings = dict[str, str | list[str]] | None

get_requires_for_build_wheel = build_meta.get_requires_for_build_wheel
get_requires_for_build_editable = build_meta.get_requires_for_build_editable
get_requires_for_build_sdist = build_meta.get_requires_for_build_sdist
prepare_metadata_for_build_wheel = build_meta.prepare_metadata_for_build_wheel
prepare_metadata_for_build_editable = build_meta.prepare_metadata_for_build_editable


@contextmanager
def build_version() -> Iterator[str]:
    versioneer = importlib.import_module("versioneer")
    versions = versioneer.get_versions()
    versions["version"] = str(Version(versions["version"]))
    previous = os.environ.get("AGENT_WORKER_BUILD_VERSIONS")
    os.environ["AGENT_WORKER_BUILD_VERSIONS"] = json.dumps(versions)
    try:
        yield versions["version"]
    finally:
        if previous is None:
            os.environ.pop("AGENT_WORKER_BUILD_VERSIONS", None)
        else:
            os.environ["AGENT_WORKER_BUILD_VERSIONS"] = previous


def build_guest(version: str) -> None:
    """Stage shared sources under the guest's standalone import namespace."""
    with tempfile.TemporaryDirectory(prefix="agent-worker-guest-") as directory:
        stage = Path(directory)
        package = stage / "agent_worker_guest"
        package.mkdir()
        for source in (ROOT / "agent_worker/guest").glob("*.py"):
            if source.name not in ("project.py", "setup.py"):
                shutil.copyfile(source, package / source.name)
        for name in ("tmux.conf", "tmux.conf.local", "codex.config.toml"):
            shutil.copyfile(ROOT / "agent_worker/resources" / name, package / name)
        shutil.copyfile(ROOT / "tools/guest_setup.py", stage / "setup.py")
        shutil.copyfile(ROOT / "LICENSE", stage / "LICENSE")
        # A fixed ZIP timestamp makes unchanged guest inputs reproducible.
        environment = dict(os.environ, AGENT_WORKER_GUEST_VERSION=version, SOURCE_DATE_EPOCH="315532800")
        subprocess.run([sys.executable, "setup.py", "bdist_wheel"], cwd=stage, env=environment, check=True)
        (wheel,) = (stage / "dist").glob("*.whl")
        manifest = {"filename": wheel.name, "version": version, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "protocol": 1}
        BUNDLE_DIR.mkdir(exist_ok=True)
        for obsolete in BUNDLE_DIR.glob("*.whl"):
            obsolete.unlink()
        shutil.copyfile(wheel, BUNDLE_DIR / wheel.name)
        (BUNDLE_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def _generate_completions() -> None:
    for shell, filename in (("bash", "agent_worker"), ("zsh", "_agent_worker"), ("fish", "agent_worker.fish")):
        path = COMPLETIONS_DIR / shell / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(argcomplete.shellcode(["agent_worker"], shell=shell), encoding="utf-8")


def build_wheel(wheel_directory: str, config_settings: ConfigSettings = None, metadata_directory: str | None = None) -> str:
    with build_version() as version:
        build_guest(version)
        _generate_completions()
        return build_meta.build_wheel(wheel_directory, config_settings, metadata_directory)


def build_editable(wheel_directory: str, config_settings: ConfigSettings = None, metadata_directory: str | None = None) -> str:
    with build_version() as version:
        build_guest(version)
        _generate_completions()
        return build_meta.build_editable(wheel_directory, config_settings, metadata_directory)


def build_sdist(sdist_directory: str, config_settings: ConfigSettings = None) -> str:
    with build_version():
        _generate_completions()
        archive_name = build_meta.build_sdist(sdist_directory, config_settings)
    latest_link = Path(sdist_directory) / "agent_worker-latest.tar.gz"
    latest_link.unlink(missing_ok=True)
    latest_link.symlink_to(archive_name)
    return archive_name


if __name__ == "__main__":
    with build_version() as version:
        build_guest(version)
