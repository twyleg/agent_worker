"""Setuptools configuration for the staged guest distribution."""

import os

from setuptools import setup

setup(
    name="agent_worker_guest",
    version=os.environ["AGENT_WORKER_GUEST_VERSION"],
    packages=["agent_worker_guest"],
    package_data={"agent_worker_guest": ["*.toml", "*.conf", "*.conf.local"]},
    python_requires=">=3.11",
    install_requires=["simple-python-app==0.4.1", "PyGithub~=2.10.0"],
    entry_points={"console_scripts": ["agent_worker_guest = agent_worker_guest.cli:main"]},
    license="GPL 3.0",
)
