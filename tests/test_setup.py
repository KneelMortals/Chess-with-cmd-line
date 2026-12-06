"""First-run setup tests: prompt, verification, and secure persistence."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Self

import pytest

from chess_client import main
from chess_client.credentials import Credentials, CredentialStore
from chess_client.lichess_api import AccountMismatchError, AuthenticationError
from chess_client.terminal_ui import TerminalUI

TOKEN = "secret-test-token-never-print-this"
USERNAME = "kneel_mortals"


class FakeStore(CredentialStore):
    name = "test store"

    def __init__(self) -> None:
        self.saved: Credentials | None = None

    def load(self) -> Credentials | None:
        return self.saved

    def save(self, credentials: Credentials) -> None:
        self.saved = credentials

    def clear(self) -> None:
        self.saved = None


class FakeAPI:
    def __init__(
        self,
        token: str,
        *,
        username: str = USERNAME,
        error: Exception | None = None,
    ) -> None:
        self.token = token
        self.username = username
        self.error = error

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None

    async def verify_account(self, expected_username: str) -> dict[str, str]:
        if self.error is not None:
            raise self.error
        if self.username.casefold() != expected_username.casefold():
            raise AccountMismatchError(
                f"Authenticated account is {self.username!r}, "
                f"expected {expected_username!r}."
            )
        return {"username": self.username}

    async def get_account(self) -> dict[str, str]:
        if self.error is not None:
            raise self.error
        return {"username": self.username}


def _client_factory(
    tokens: list[str],
    *,
    username: str = USERNAME,
    errors: dict[str, Exception] | None = None,
):
    """Return a client factory that answers with the given token sequence."""

    errors = errors or {}
    remaining = list(tokens)

    def factory(token: str) -> FakeAPI:
        remaining.pop(0)
        return FakeAPI(
            token,
            username=username,
            error=errors.get(token),
        )

    return factory


def _ask_returning(values: Iterator[str]) -> Callable[[str, str], str | None]:
    """Answer every setup prompt with the next value of the iterator."""

    def ask(label: str, default: str) -> str | None:
        return next(values)

    return ask


def _ask_fixed(value: str) -> Callable[[str, str], str | None]:
    """Answer every setup prompt with the same value."""

    def ask(label: str, default: str) -> str | None:
        return value

    return ask


def _token_returning(values: Iterator[str]) -> Callable[[], str | None]:
    """Return the next token of the iterator for every hidden prompt."""

    def read() -> str | None:
        return next(values)

    return read


def _token_fixed(value: str) -> Callable[[], str | None]:
    """Return the same token for every hidden prompt."""

    def read() -> str | None:
        return value

    return read


@pytest.mark.asyncio
async def test_setup_verifies_and_saves_the_token(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(main, "_ask_setup_value", _ask_fixed(USERNAME))
    monkeypatch.setattr(main, "_read_hidden_token", _token_fixed(TOKEN))
    store = FakeStore()
    ui = TerminalUI()

    credentials = await main.first_run_setup(
        ui,
        store,
        client_factory=_client_factory([TOKEN]),
    )

    assert credentials == Credentials(username=USERNAME, token=TOKEN)
    assert store.saved == credentials
    output = capsys.readouterr().out
    assert TOKEN not in output


@pytest.mark.asyncio
async def test_setup_retries_after_an_invalid_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = iter(["wrong-token", TOKEN])
    monkeypatch.setattr(main, "_ask_setup_value", _ask_fixed(USERNAME))
    monkeypatch.setattr(main, "_read_hidden_token", _token_returning(tokens))
    store = FakeStore()
    ui = TerminalUI()

    credentials = await main.first_run_setup(
        ui,
        store,
        client_factory=_client_factory(
            ["wrong-token", TOKEN],
            errors={"wrong-token": AuthenticationError("invalid token")},
        ),
    )

    assert credentials.token == TOKEN
    assert store.saved == credentials


@pytest.mark.asyncio
async def test_setup_retries_after_an_account_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usernames = iter(["someone_else", USERNAME])
    tokens = iter([TOKEN, TOKEN])
    monkeypatch.setattr(main, "_ask_setup_value", _ask_returning(usernames))
    monkeypatch.setattr(main, "_read_hidden_token", _token_returning(tokens))
    store = FakeStore()
    ui = TerminalUI()

    credentials = await main.first_run_setup(
        ui,
        store,
        client_factory=_client_factory([TOKEN, TOKEN]),
    )

    assert credentials.username == USERNAME
    assert store.saved == credentials


@pytest.mark.asyncio
async def test_setup_keeps_the_token_in_memory_when_saving_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FailingStore(FakeStore):
        def save(self, credentials: Credentials) -> None:
            raise main.CredentialError("the store is read only")

    monkeypatch.setattr(main, "_ask_setup_value", _ask_fixed(USERNAME))
    monkeypatch.setattr(main, "_read_hidden_token", _token_fixed(TOKEN))
    ui = TerminalUI()

    credentials = await main.first_run_setup(
        ui,
        FailingStore(),
        client_factory=_client_factory([TOKEN]),
    )

    assert credentials.token == TOKEN
    output = capsys.readouterr().out
    assert TOKEN not in output
