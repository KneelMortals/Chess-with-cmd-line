"""Secure local storage for the Lichess personal access token.

The token is never written to the repository, printed, logged, or included in
error messages. On macOS it is stored in the login Keychain through the
official `security` command line tool. On every other platform it is stored in
a private file inside the user configuration directory.

Resolution order:

1. `LICHESS_TOKEN` from the process environment (never persisted).
2. The saved credential store (Keychain or private file).
3. Nothing, which triggers the first-run setup prompt.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from config import (
    DEFAULT_USERNAME,
    load_env_file,
    save_credentials,
)

KEYCHAIN_SERVICE = "kneel-mortals-lichess"
KEYCHAIN_ACCOUNT = "kneel-mortals"
SECURITY_BINARY = "/usr/bin/security"

CREDENTIALS_FILE_ENV = "KNEEL_MORTALS_CREDENTIALS_FILE"
CREDENTIAL_STORE_ENV = "KNEEL_MORTALS_CREDENTIAL_STORE"

# macOS returns this exit code when a keychain item does not exist.
_KEYCHAIN_NOT_FOUND = 44


class CredentialError(RuntimeError):
    """Raised when credentials cannot be read from or written to the store."""


@dataclass(frozen=True, slots=True)
class Credentials:
    """A Lichess account name and its personal access token."""

    username: str
    token: str

    def __post_init__(self) -> None:
        if not self.token.strip():
            raise CredentialError("The Lichess token cannot be empty.")

    def __repr__(self) -> str:
        return f"Credentials(username={self.username!r}, token='<hidden>')"


class CredentialStore:
    """Interface for a persistent local credential store."""

    name = "credential store"

    def load(self) -> Credentials | None:
        raise NotImplementedError

    def save(self, credentials: Credentials) -> None:
        raise NotImplementedError

    def clear(self) -> None:
        raise NotImplementedError


class MacOSKeychainStore(CredentialStore):
    """Store credentials in the macOS login Keychain."""

    name = "macOS Keychain"

    def __init__(
        self,
        *,
        service: str = KEYCHAIN_SERVICE,
        account: str = KEYCHAIN_ACCOUNT,
        security_path: str = SECURITY_BINARY,
    ) -> None:
        self._service = service
        self._account = account
        self._security = security_path

    def _run(
        self,
        arguments: list[str],
        *,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [self._security, *arguments],
                input=stdin_text,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise CredentialError("Could not run the macOS security command.") from exc

    @staticmethod
    def _encode(credentials: Credentials) -> str:
        return json.dumps(
            {"username": credentials.username, "token": credentials.token},
            separators=(",", ":"),
        )

    @staticmethod
    def _decode(payload: str) -> Credentials | None:
        text = payload.strip()
        if not text:
            return None
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(decoded, dict):
            return None
        data = cast("dict[str, Any]", decoded)
        token = data.get("token")
        username = data.get("username")
        if not isinstance(token, str) or not token.strip():
            return None
        if not isinstance(username, str) or not username.strip():
            username = DEFAULT_USERNAME
        return Credentials(username=username, token=token.strip())

    def load(self) -> Credentials | None:
        result = self._run(
            [
                "find-generic-password",
                "-a",
                self._account,
                "-s",
                self._service,
                "-w",
            ]
        )
        if result.returncode == _KEYCHAIN_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise CredentialError(
                "Could not read the Lichess token from the macOS Keychain."
            )
        return self._decode(result.stdout)

    def save(self, credentials: Credentials) -> None:
        payload = self._encode(credentials)
        # The value is passed through standard input so that it never appears
        # in the process list. The security tool asks for it twice.
        result = self._run(
            [
                "add-generic-password",
                "-U",
                "-a",
                self._account,
                "-s",
                self._service,
                "-w",
            ],
            stdin_text=f"{payload}\n{payload}\n",
        )
        if result.returncode != 0:
            raise CredentialError("Could not save the Lichess token to the Keychain.")

    def clear(self) -> None:
        result = self._run(
            [
                "delete-generic-password",
                "-a",
                self._account,
                "-s",
                self._service,
            ]
        )
        if result.returncode not in (0, _KEYCHAIN_NOT_FOUND):
            raise CredentialError(
                "Could not remove the Lichess token from the macOS Keychain."
            )


class FileCredentialStore(CredentialStore):
    """Store credentials in a private file with owner-only permissions."""

    name = "private credentials file"

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_credentials_file()

    def load(self) -> Credentials | None:
        values = load_env_file(self.path)
        token = values.get("LICHESS_TOKEN", "").strip()
        if not token:
            return None
        username = values.get("LICHESS_USERNAME", "").strip() or DEFAULT_USERNAME
        return Credentials(username=username, token=token)

    def save(self, credentials: Credentials) -> None:
        save_credentials(credentials.token, credentials.username, self.path)

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CredentialError("Could not remove the credentials file.") from exc


def default_credentials_file() -> Path:
    """Return the path of the fallback credentials file."""

    override = os.environ.get(CREDENTIALS_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "kneel-mortals" / "credentials.env"


def default_store() -> CredentialStore:
    """Return the credential store that fits this machine."""

    requested = os.environ.get(CREDENTIAL_STORE_ENV, "").strip().casefold()
    if requested == "file":
        return FileCredentialStore()
    if requested == "keychain":
        return MacOSKeychainStore()
    if sys.platform == "darwin" and Path(SECURITY_BINARY).exists():
        return MacOSKeychainStore()
    return FileCredentialStore()


def resolve_credentials(
    store: CredentialStore | None = None,
) -> tuple[Credentials | None, str]:
    """Return the credentials to use and a short description of their source."""

    token = os.environ.get("LICHESS_TOKEN", "").strip()
    if token:
        username = os.environ.get("LICHESS_USERNAME", "").strip()
        return Credentials(username=username, token=token), "environment"

    active_store = store if store is not None else default_store()
    credentials = active_store.load()
    if credentials is None:
        return None, ""
    return credentials, active_store.name
