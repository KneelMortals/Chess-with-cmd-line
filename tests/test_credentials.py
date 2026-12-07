"""Tests for the local credential stores and credential resolution."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from chess_client.credentials import (
    CREDENTIALS_FILE_ENV,
    CredentialError,
    Credentials,
    FileCredentialStore,
    MacOSKeychainStore,
    default_credentials_file,
    resolve_credentials,
)

TOKEN = "secret-test-token-never-print-this"
USERNAME = "kneel_mortals"


class FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _new_calls() -> list[dict[str, Any]]:
    """Create an empty list of captured security calls."""

    return []


@dataclass
class SecurityCalls:
    """The captured security command calls and the result to return."""

    calls: list[dict[str, Any]] = field(default_factory=_new_calls)
    result: FakeCompleted = field(default_factory=FakeCompleted)


@pytest.fixture
def security_calls(monkeypatch: pytest.MonkeyPatch) -> SecurityCalls:
    """Capture the security command calls instead of touching the Keychain."""

    captured = SecurityCalls()

    def fake_run(
        args: list[str],
        *,
        input: str | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> FakeCompleted:
        captured.calls.append({"args": list(args), "input": input})
        return captured.result

    monkeypatch.setattr("chess_client.credentials.subprocess.run", fake_run)
    return captured


def test_keychain_returns_nothing_when_the_item_is_missing(
    security_calls: SecurityCalls,
) -> None:
    security_calls.result = FakeCompleted(returncode=44)
    store = MacOSKeychainStore()

    assert store.load() is None


def test_keychain_loads_the_saved_credentials(security_calls: SecurityCalls) -> None:
    payload = json.dumps({"username": USERNAME, "token": TOKEN})
    security_calls.result = FakeCompleted(stdout=payload)
    store = MacOSKeychainStore()

    credentials = store.load()

    assert credentials is not None
    assert credentials.username == USERNAME
    assert credentials.token == TOKEN


def test_keychain_save_keeps_the_token_out_of_the_arguments(
    security_calls: SecurityCalls,
) -> None:
    store = MacOSKeychainStore()

    store.save(Credentials(username=USERNAME, token=TOKEN))

    call = security_calls.calls[0]
    arguments = " ".join(call["args"])
    assert TOKEN not in arguments
    assert TOKEN in (call["input"] or "")
    assert "add-generic-password" in call["args"]
    assert "-U" in call["args"]


def test_keychain_save_reports_a_failure(security_calls: SecurityCalls) -> None:
    security_calls.result = FakeCompleted(returncode=1)
    store = MacOSKeychainStore()

    with pytest.raises(CredentialError):
        store.save(Credentials(username=USERNAME, token=TOKEN))


def test_keychain_clear_ignores_a_missing_item(security_calls: SecurityCalls) -> None:
    security_calls.result = FakeCompleted(returncode=44)
    MacOSKeychainStore().clear()


def test_file_store_round_trip_uses_owner_only_permissions(tmp_path: Path) -> None:
    path = tmp_path / "credentials.env"
    store = FileCredentialStore(path)

    store.save(Credentials(username=USERNAME, token=TOKEN))

    assert store.load() == Credentials(username=USERNAME, token=TOKEN)
    assert TOKEN not in path.read_text(encoding="utf-8").split("=", 1)[0]

    if os.name == "posix":
        # Windows has no POSIX permissions; it protects the file through the
        # user profile directory instead.
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600


def test_file_store_returns_nothing_when_the_file_is_missing(tmp_path: Path) -> None:
    store = FileCredentialStore(tmp_path / "missing.env")

    assert store.load() is None


def test_file_store_clear_removes_the_file(tmp_path: Path) -> None:
    path = tmp_path / "credentials.env"
    store = FileCredentialStore(path)
    store.save(Credentials(username=USERNAME, token=TOKEN))

    store.clear()

    assert not path.exists()
    assert store.load() is None


def test_environment_token_wins_over_the_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LICHESS_TOKEN", TOKEN)
    store = FileCredentialStore(tmp_path / "credentials.env")
    store.save(Credentials(username="someone_else", token="stored-token"))

    credentials, source = resolve_credentials(store=store)

    assert credentials is not None
    assert credentials.token == TOKEN
    assert source == "environment"


def test_saved_credentials_are_used_when_the_environment_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("LICHESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "credentials.env")
    store.save(Credentials(username=USERNAME, token=TOKEN))

    credentials, source = resolve_credentials(store=store)

    assert credentials == Credentials(username=USERNAME, token=TOKEN)
    assert source == store.name


def test_no_credentials_are_reported_when_nothing_is_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("LICHESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "missing.env")

    credentials, source = resolve_credentials(store=store)

    assert credentials is None
    assert source == ""


def test_the_credentials_file_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = tmp_path / "custom.env"
    monkeypatch.setenv(CREDENTIALS_FILE_ENV, str(target))

    assert default_credentials_file() == target


def test_the_token_is_never_contained_in_the_repr() -> None:
    credentials = Credentials(username=USERNAME, token=TOKEN)

    assert TOKEN not in repr(credentials)
    assert TOKEN not in str(credentials)
    assert USERNAME in repr(credentials)


def test_an_empty_token_is_rejected() -> None:
    with pytest.raises(CredentialError):
        Credentials(username=USERNAME, token="   ")
