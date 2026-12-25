from pathlib import Path
from unittest.mock import patch

import pytest

from tools._build_backend import build_sdist


@pytest.mark.parametrize("existing_link", [False, True])
def test_source_build_links_returned_archive(tmp_path: Path, existing_link: bool) -> None:
    archive_name = "agent_worker-1.2.3.tar.gz"
    (tmp_path / archive_name).write_bytes(b"source archive")
    latest_link = tmp_path / "agent_worker-latest.tar.gz"
    if existing_link:
        latest_link.symlink_to("agent_worker-previous.tar.gz")
    with patch("tools._build_backend.build_meta.build_sdist", return_value=archive_name) as build:
        assert build_sdist(str(tmp_path)) == archive_name
    build.assert_called_once_with(str(tmp_path), None)
    assert latest_link.readlink() == Path(archive_name)
    assert latest_link.read_bytes() == b"source archive"


def test_failed_source_build_preserves_previous_link(tmp_path: Path) -> None:
    latest_link = tmp_path / "agent_worker-latest.tar.gz"
    previous_archive = Path("agent_worker-previous.tar.gz")
    latest_link.symlink_to(previous_archive)
    with patch("tools._build_backend.build_meta.build_sdist", side_effect=RuntimeError("build failed")), pytest.raises(RuntimeError, match="build failed"):
        build_sdist(str(tmp_path))
    assert latest_link.readlink() == previous_archive


@pytest.fixture(autouse=True)
def completion_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from tools import _build_backend

    directory = tmp_path / "completions"
    monkeypatch.setattr(_build_backend, "COMPLETIONS_DIR", directory)
    return directory


@pytest.mark.parametrize("hook", ["build_sdist", "build_wheel", "build_editable"])
def test_build_hooks_generate_completion_scripts_before_packaging(tmp_path: Path, completion_directory: Path, hook: str) -> None:
    from tools import _build_backend

    fish_script = completion_directory / "fish/agent_worker.fish"
    fish_script.parent.mkdir(parents=True)
    fish_script.write_text("obsolete script")
    arguments: tuple[object, ...] = (str(tmp_path), {"example": "value"})
    if hook != "build_sdist":
        arguments += ("metadata",)

    def package(*args: object) -> str:
        assert (completion_directory / "bash/agent_worker").is_file()
        assert (completion_directory / "zsh/_agent_worker").is_file()
        assert "complete --command agent_worker" in fish_script.read_text()
        return "agent_worker-1.2.3.tar.gz" if hook == "build_sdist" else "agent_worker-1.2.3-py3-none-any.whl"

    with patch.object(_build_backend.build_meta, hook, side_effect=package) as build:
        getattr(_build_backend, hook)(*arguments)
    build.assert_called_once_with(*arguments)


def test_distributions_ship_completion_files(tmp_path: Path) -> None:
    import subprocess
    import sys
    import tarfile
    import zipfile

    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(tmp_path)], cwd=root, capture_output=True, text=True, check=True, timeout=60
    )
    with zipfile.ZipFile(next(tmp_path.glob("*.whl"))) as wheel:
        for relative_path in ("bash-completion/completions/agent_worker", "zsh/site-functions/_agent_worker", "fish/vendor_completions.d/agent_worker.fish"):
            assert any(name.endswith(f".data/data/share/{relative_path}") for name in wheel.namelist())
    archive_path = next(path for path in tmp_path.glob("*.tar.gz") if not path.is_symlink())
    with tarfile.open(archive_path) as archive:
        for relative_path in ("bash/agent_worker", "zsh/_agent_worker", "fish/agent_worker.fish"):
            assert any(name.endswith(f"/completions/{relative_path}") for name in archive.getnames())


def test_guest_bundle_from_git_and_sdist(tmp_path: Path) -> None:
    import hashlib
    import json
    import subprocess
    import sys
    import venv
    import zipfile
    from email.parser import BytesParser
    from io import BytesIO

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    root = Path(__file__).resolve().parents[1]
    direct = tmp_path / "direct"
    source = tmp_path / "source"
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(direct)], cwd=root, check=True, capture_output=True)
    subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--outdir", str(source)], cwd=root, check=True, capture_output=True)
    wheel_paths = [next(directory.glob("*.whl")) for directory in (direct, source)]
    manifests = []
    for index, wheel_path in enumerate(wheel_paths):
        with zipfile.ZipFile(wheel_path) as host:
            host_metadata = BytesParser().parsebytes(host.read(next(name for name in host.namelist() if name.endswith(".dist-info/METADATA"))))
            manifest = json.loads(host.read("agent_worker/bundled_guest/manifest.json"))
            wheel = host.read("agent_worker/bundled_guest/" + manifest["filename"])
            assert hashlib.sha256(wheel).hexdigest() == manifest["sha256"]
            assert manifest["version"] == host_metadata["Version"]
            assert len([name for name in host.namelist() if name.endswith(".whl")]) == 1
        with zipfile.ZipFile(BytesIO(wheel)) as guest:
            metadata = BytesParser().parsebytes(guest.read(next(name for name in guest.namelist() if name.endswith(".dist-info/METADATA"))))
            assert metadata["Name"] == "agent_worker_guest"
            assert metadata["Version"] == manifest["version"]
            dependencies = {canonicalize_name(Requirement(requirement).name) for requirement in metadata.get_all("Requires-Dist") or []}
            assert {"pygithub", "simple-python-app"} <= dependencies
            assert "agent_worker_guest/project.py" not in guest.namelist()
            assert "agent_worker_guest/tmux.conf.local" in guest.namelist()
        manifests.append(manifest)
        guest_path = tmp_path / manifest["filename"]
        guest_path.write_bytes(wheel)
        environment = tmp_path / f"clean-{index}"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / "bin/python"
        subprocess.run([str(python), "-m", "pip", "install", str(guest_path)], check=True, capture_output=True)
        subprocess.run([str(python), "-m", "pip", "check"], check=True, capture_output=True)
        guest_version = subprocess.check_output([str(environment / "bin/agent_worker_guest"), "--version"], text=True)
        assert subprocess.check_output([str(environment / "bin/agent_worker_guest"), "--protocol"], text=True).strip() == "1"
        help_output = subprocess.check_output([str(environment / "bin/agent_worker_guest"), "github", "--help"], text=True)
        assert "configure" in help_output and "run" in help_output
        subprocess.run([str(python), "-m", "pip", "install", str(wheel_path)], check=True, capture_output=True)
        subprocess.run([str(python), "-m", "pip", "check"], check=True, capture_output=True)
        host_version = subprocess.check_output([str(python), "-I", "-c", "import agent_worker; print(agent_worker.__version__)"], text=True)
        assert host_version.strip() == guest_version.strip() == manifest["version"]
    assert manifests[0] == manifests[1]


def test_guest_build_refresh_reproducibility_and_dirty_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import shutil

    from tools import _build_backend

    source = tmp_path / "source"
    for relative in ("agent_worker/guest", "agent_worker/resources", "tools"):
        shutil.copytree(_build_backend.ROOT / relative, source / relative, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(_build_backend.ROOT / "LICENSE", source / "LICENSE")
    bundle = tmp_path / "bundle"
    monkeypatch.setattr(_build_backend, "ROOT", source)
    monkeypatch.setattr(_build_backend, "BUNDLE_DIR", bundle)
    version = "1.0+1.g123.dirty"
    _build_backend.build_guest(version)
    first = json.loads((bundle / "manifest.json").read_text())
    _build_backend.build_guest(version)
    assert json.loads((bundle / "manifest.json").read_text()) == first
    with (source / "agent_worker/guest/dashboard.py").open("a") as stream:
        stream.write("\n# local edit\n")
    _build_backend.build_guest(version)
    second = json.loads((bundle / "manifest.json").read_text())
    assert first["version"] == second["version"] and first["sha256"] != second["sha256"]
    _build_backend.build_guest("1.1")
    assert len(list(bundle.glob("*.whl"))) == 1
    assert not (bundle / first["filename"]).exists()
