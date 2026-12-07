"""Guard the GitHub Actions workflow against syntax errors.

GitHub rejects a workflow file with invalid YAML before any job starts,
so the failure never shows up in the test suite. Parsing the file here
turns that invisible failure into a normal test failure.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"


def load_workflow() -> dict[str, Any]:
    """Return the parsed workflow file."""

    # PyYAML ships no type information, so the parsed value is typed here.
    return cast(
        "dict[str, Any]",
        yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8")),
    )


def load_test_job() -> dict[str, Any]:
    """Return the definition of the test job."""

    workflow = load_workflow()
    jobs = cast("dict[str, Any]", workflow["jobs"])
    return cast("dict[str, Any]", jobs["test"])


def test_workflow_is_valid_yaml() -> None:
    assert load_workflow()


def test_workflow_covers_every_supported_platform() -> None:
    job = load_test_job()
    strategy = cast("dict[str, Any]", job["strategy"])
    matrix = cast("dict[str, Any]", strategy["matrix"])

    systems = cast("list[str]", matrix["os"])
    versions = cast("list[str]", matrix["python-version"])

    assert set(systems) == {
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    }
    assert versions == ["3.11", "3.12", "3.13"]


def test_every_workflow_step_is_well_formed() -> None:
    job = load_test_job()
    steps = cast("list[dict[str, Any]]", job["steps"])
    assert steps

    scripts: list[str] = []
    for step in steps:
        assert "uses" in step or "run" in step
        script = step.get("run")
        if script is None:
            continue
        # A quoted YAML scalar followed by more text is a syntax error, so
        # every script must be a plain string.
        assert isinstance(script, str)
        assert script.strip()
        scripts.append(script)

    assert any("pytest" in script for script in scripts)
    assert any("pyright" in script for script in scripts)
