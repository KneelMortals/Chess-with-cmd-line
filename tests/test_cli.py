from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import chess_client
from chess_client import config, credentials, main

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_version_is_exposed() -> None:
    assert chess_client.__version__


def test_distribution_name_does_not_shadow_the_chess_library() -> None:
    """The name "chess" belongs to python-chess, so it must not be reused."""

    metadata = tomllib.loads(
        (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    project = metadata["project"]

    assert project["name"] != "chess"
    assert project["scripts"] == {"chess": "chess_client.main:main"}


def test_the_chess_library_is_still_importable() -> None:
    import chess

    assert hasattr(chess, "Board")
    # The project must not contain a top-level "chess" package, which would
    # shadow the python-chess library.
    assert not (PROJECT_ROOT / "chess").exists()


def test_parser_accepts_the_documented_options() -> None:
    parser = main.build_parser()

    arguments = parser.parse_args([])
    assert arguments.username is None
    assert arguments.clear_token is False

    arguments = parser.parse_args(["--username", "someone", "--clear-token"])
    assert arguments.username == "someone"
    assert arguments.clear_token is True


def test_parser_rejects_an_unknown_option() -> None:
    parser = main.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["--not-an-option"])


def test_username_option_normalizes_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LICHESS_USERNAME", raising=False)
    monkeypatch.setattr(main, "run_app", _fake_run_app)

    assert main.main(["--username", "@someone"]) == 0
    assert os.environ["LICHESS_USERNAME"] == "someone"


def test_username_option_rejects_an_invalid_name() -> None:
    assert main.main(["--username", "bad name"]) == 2


def test_clear_token_removes_the_stored_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "credentials.env"
    target.write_text("LICHESS_USERNAME=someone\nLICHESS_TOKEN=secret\n")
    monkeypatch.setenv(credentials.CREDENTIAL_STORE_ENV, "file")
    monkeypatch.setenv(credentials.CREDENTIALS_FILE_ENV, str(target))

    assert main.main(["--clear-token"]) == 0
    assert not target.exists()
    assert "Removed the saved token" in capsys.readouterr().out


def test_module_entry_point_prints_the_version() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "chess_client", "--version"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert chess_client.__version__ in completed.stdout


def test_credential_store_selection_per_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(credentials.CREDENTIAL_STORE_ENV, "")

    monkeypatch.setattr(sys, "platform", "win32")
    assert isinstance(
        credentials.default_store(),
        credentials.WindowsCredentialStore,
    )

    monkeypatch.setattr(sys, "platform", "linux")
    assert isinstance(
        credentials.default_store(),
        credentials.FileCredentialStore,
    )


def test_credential_store_can_be_forced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(credentials.CREDENTIAL_STORE_ENV, "windows")
    assert isinstance(
        credentials.default_store(),
        credentials.WindowsCredentialStore,
    )

    monkeypatch.setenv(credentials.CREDENTIAL_STORE_ENV, "file")
    assert isinstance(
        credentials.default_store(),
        credentials.FileCredentialStore,
    )


def test_windows_store_is_unavailable_off_windows() -> None:
    store = credentials.WindowsCredentialStore()

    if sys.platform == "win32":
        pytest.skip("Windows Credential Manager exists on this platform.")

    with pytest.raises(credentials.CredentialError):
        store.load()


def test_env_file_is_found_next_to_the_project_metadata() -> None:
    assert config.SOURCE_ROOT == PROJECT_ROOT
    assert config.ENV_FILE == PROJECT_ROOT / ".env"


def test_windows_launcher_finds_a_python_interpreter() -> None:
    script = (PROJECT_ROOT / "run.cmd").read_text(encoding="utf-8")

    assert "run.py" in script
    assert ":use_py" in script
    assert ":use_python_path" in script
    assert "if not errorlevel 1" in script
    assert "exit /b %ERRORLEVEL%" in script
    # Inside a parenthesised block the exit code is expanded before the
    # command runs, so the launcher must not use blocks at all.
    assert "(" not in script
    assert ")" not in script


def test_bootstrapper_uses_the_platform_venv_layout() -> None:
    sys.path.insert(0, str(PROJECT_ROOT))
    try:
        import run as bootstrap
    finally:
        sys.path.remove(str(PROJECT_ROOT))

    root = Path("/tmp/example")

    windows = bootstrap.venv_python(root, windows=True)
    assert windows.parts[-2:] == ("Scripts", "python.exe")

    other = bootstrap.venv_python(root, windows=False)
    assert other.parts[-2:] == ("bin", "python")

    # Without an explicit choice the current platform decides.
    assert bootstrap.venv_python(root).parts[-1] in {"python", "python.exe"}


async def _fake_run_app() -> int:
    return 0
