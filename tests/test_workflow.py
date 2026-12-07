"""Guard the GitHub Actions workflow against syntax errors.

GitHub rejects a workflow file with invalid YAML before any job starts,
so the failure never shows up in the test suite. Parsing the file here
turns that invisible failure into a normal test failure.
"""

from __future__ import annotations

from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"


def load_workflow() -> dict[str, object]:
    """Return the parsed workflow file."""

    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_workflow_is_valid_yaml() -> None:
    assert load_workflow()


def test_workflow_covers_every_supported_platform() -> None:
    workflow = load_workflow()
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)

    job = jobs["test"]
    assert isinstance(job, dict)
    strategy = job["strategy"]
    assert isinstance(strategy, dict)
    matrix = strategy["matrix"]
    assert isinstance(matrix, dict)

    assert set(matrix["os"]) == {
        "ubuntu-latest",
        "macos-latest",
        "windows-latest",
    }
    assert matrix["python-version"] == ["3.11", "3.12", "3.13"]


def test_every_workflow_step_is_well_formed() -> None:
    workflow = load_workflow()
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)

    job = jobs["test"]
    assert isinstance(job, dict)
    steps = job["steps"]
    assert isinstance(steps, list)
    assert steps

    for step in steps:
        assert isinstance(step, dict)
        assert "uses" in step or "run" in step
        script = step.get("run")
        if script is not None:
            # A quoted YAML scalar followed by more text is a syntax
            # error, so every script must be a plain string.
            assert isinstance(script, str)
            assert script.strip()
