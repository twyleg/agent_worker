# Copyright (C) 2024 twyleg
from __future__ import annotations
from pathlib import Path
import json
import os
import shutil

from setuptools.command.build_py import build_py

from setuptools import find_packages, setup

import versioneer

FILE_DIR = Path(__file__).parent


def read(relative_filepath: str) -> str:
    return (FILE_DIR / relative_filepath).read_text(encoding="utf-8")


# Keep Versioneer's distribution metadata and generated version file on the
# same snapshot, including when its command classes run later in the build.
versions = json.loads(os.environ["AGENT_WORKER_BUILD_VERSIONS"]) if "AGENT_WORKER_BUILD_VERSIONS" in os.environ else versioneer.get_versions()
versioneer.get_versions = lambda verbose=False: versions


class BuildPy(build_py):
    def run(self):
        if not self.editable_mode:
            shutil.rmtree(Path(self.build_lib) / "agent_worker/bundled_guest", ignore_errors=True)
        super().run()


# fmt: off
setup(
    name="agent_worker",
    version=versioneer.get_version(),
    cmdclass=versioneer.get_cmdclass({"build_py": BuildPy}),
    author="Torsten Wylegala",
    author_email="mail@twyleg.de",
    description="Manage an isolated Xubuntu development VM for coding agents",
    license="GPL 3.0",
    keywords="codex vm qemu libvirt development",
    url="https://github.com/twyleg/agent_worker",
    packages=find_packages(include=["agent_worker", "agent_worker.*"]),
    python_requires=">=3.11",
    long_description=read("README.md"),
    long_description_content_type="text/markdown",
    include_package_data=True,
    package_data={"agent_worker": ["bundled_guest/*.whl", "bundled_guest/manifest.json"]},
    data_files=[
        ("share/bash-completion/completions", ["completions/bash/agent_worker"]),
        ("share/zsh/site-functions", ["completions/zsh/_agent_worker"]),
        ("share/fish/vendor_completions.d", ["completions/fish/agent_worker.fish"]),
    ],
    install_requires=[
        "simple-python-app==0.4.1",
        "PyYAML~=6.0.2",
        "argcomplete~=3.7.2",
        "PyGithub~=2.10.0",
    ],
    entry_points={
        "console_scripts": [
            "agent_worker = agent_worker.main:main"
        ]
    },
)
