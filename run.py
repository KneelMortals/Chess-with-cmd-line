#!/usr/bin/env python3
"""Create a virtual environment, install the client, and start it.

This bootstrapper works the same way on macOS, Linux, and Windows. It only
needs a Python 3.11 or newer interpreter on the PATH.

The virtual environment lives in ./venv, and the dependencies are only
reinstalled when the project files change.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
VENV_DIR = PROJECT_DIR / "venv"
STAMP_FILE = VENV_DIR / ".install-stamp"

# The oldest interpreter the client supports.
MINIMUM_PYTHON = (3, 11)

# Files whose contents decide whether the dependencies need reinstalling.
WATCHED_FILES = (
    "pyproject.toml",
    "requirements.txt",
    "requirements-dev.txt",
)


def venv_python(venv_dir: Path, *, windows: bool | None = None) -> Path:
    """Return the interpreter inside the project virtual environment.

    Windows puts it in `Scripts`, every other platform in `bin`.
    """

    if windows is None:
        windows = os.name == "nt"
    if windows:
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def fingerprint() -> str:
    """Return a short digest of the files that define the dependencies."""

    digest = hashlib.sha256()
    for name in WATCHED_FILES:
        path = PROJECT_DIR / name
        digest.update(name.encode("utf-8"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"missing")
    return digest.hexdigest()


def run(command: list[str]) -> int:
    """Run a command and return its exit code."""

    print(f"+ {' '.join(command)}")
    return subprocess.call(command, cwd=PROJECT_DIR)


def main() -> int:
    # This bootstrapper may run before the virtual environment exists, so it
    # still checks the interpreter even though the project targets 3.11.
    if sys.version_info[:2] < MINIMUM_PYTHON:
        print("Chess needs Python 3.11 or newer.", file=sys.stderr)
        return 1

    interpreter = os.environ.get("PYTHON", "").strip() or sys.executable
    python = venv_python(VENV_DIR)

    if not python.exists():
        print(f"Creating a virtual environment in {VENV_DIR}")
        try:
            completed = subprocess.run(
                [interpreter, "-m", "venv", str(VENV_DIR)],
                cwd=PROJECT_DIR,
                check=False,
            )
        except OSError as exc:
            print(f"Could not create the virtual environment: {exc}", file=sys.stderr)
            return 1
        if completed.returncode != 0:
            return completed.returncode

    stamp = ""
    if STAMP_FILE.is_file():
        try:
            stamp = STAMP_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            stamp = ""

    if stamp != fingerprint():
        print("Installing dependencies")
        if run([str(python), "-m", "pip", "install", "--upgrade", "pip"]) != 0:
            return 1
        if run([str(python), "-m", "pip", "install", "-e", str(PROJECT_DIR)]) != 0:
            return 1
        with contextlib.suppress(OSError):
            STAMP_FILE.write_text(fingerprint(), encoding="utf-8")

    return run([str(python), "-m", "chess_client", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
