"""Secure local storage for the Lichess personal access token.

The token is never written to the repository, printed, logged, or included in
error messages. Each platform keeps it in its own native secret store:

- macOS: the login Keychain, through the official `security` command.
- Windows: Credential Manager, through the official `CredReadW`, `CredWriteW`,
  and `CredDeleteW` functions.
- Everything else: a private file inside the user configuration directory.

Resolution order:

1. `LICHESS_TOKEN` from the process environment (never persisted).
2. The saved credential store (Keychain, Credential Manager, or private file).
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

from .config import (
    DEFAULT_USERNAME,
    load_env_file,
    save_credentials,
)

KEYCHAIN_SERVICE = "chess-lichess"
KEYCHAIN_ACCOUNT = "chess"
SECURITY_BINARY = "/usr/bin/security"

# Windows Credential Manager uses a target name of its own.
WINDOWS_CREDENTIAL_TARGET = "Chess:LichessToken"

CREDENTIALS_FILE_ENV = "CHESS_CREDENTIALS_FILE"
CREDENTIAL_STORE_ENV = "CHESS_CREDENTIAL_STORE"

# macOS returns this exit code when a keychain item does not exist.
_KEYCHAIN_NOT_FOUND = 44

# Windows returns this error code when a credential does not exist.
_ERROR_NOT_FOUND = 1168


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


class WindowsCredentialStore(CredentialStore):
    """Store credentials in Windows Credential Manager.

    The official `CredReadW`, `CredWriteW`, and `CredDeleteW` functions are
    called through ctypes, so no extra dependency is required. Windows encrypts
    the stored blob with DPAPI, which ties it to the current user account.
    """

    name = "Windows Credential Manager"

    def __init__(self, target: str = WINDOWS_CREDENTIAL_TARGET) -> None:
        self._target = target

    @staticmethod
    def _library() -> Any:
        """Return the advapi32 library, or raise a readable error."""

        try:
            import ctypes
            from ctypes import wintypes
        except (ImportError, ValueError) as exc:  # pragma: no cover - Windows only
            raise CredentialError(
                "The Windows credential libraries are not available."
            ) from exc

        # `ctypes.WinDLL` only exists on Windows, so it is looked up by name.
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:  # pragma: no cover - Windows only
            raise CredentialError(
                "Windows Credential Manager is only available on Windows."
            )

        class CredentialAttribute(ctypes.Structure):
            _fields_ = [
                ("Keyword", wintypes.LPWSTR),
                ("Flags", wintypes.DWORD),
                ("ValueSize", wintypes.DWORD),
                ("Value", ctypes.POINTER(ctypes.c_ubyte)),
            ]

        class Credential(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.POINTER(CredentialAttribute)),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        try:
            library: Any = win_dll("Advapi32.dll", use_last_error=True)
        except OSError as exc:  # pragma: no cover - Windows only
            raise CredentialError(
                "Could not open the Windows credential library."
            ) from exc

        library.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(Credential)),
        ]
        library.CredReadW.restype = wintypes.BOOL
        library.CredWriteW.argtypes = [
            ctypes.POINTER(Credential),
            wintypes.DWORD,
        ]
        library.CredWriteW.restype = wintypes.BOOL
        library.CredDeleteW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        library.CredDeleteW.restype = wintypes.BOOL
        library.CredFree.argtypes = [ctypes.c_void_p]
        library.CredFree.restype = None
        return library, Credential, ctypes, wintypes

    def load(self) -> Credentials | None:
        library, credential_type, ctypes, _ = self._library()
        pointer = ctypes.POINTER(credential_type)()
        if not library.CredReadW(self._target, 1, 0, ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == _ERROR_NOT_FOUND:
                return None
            raise CredentialError(
                "Could not read the Lichess token from Windows Credential Manager."
            )
        try:
            credential = pointer.contents
            blob = credential.CredentialBlob
            size = credential.CredentialBlobSize
            raw = bytes(bytearray(blob[index] for index in range(size)))
            username = credential.UserName or DEFAULT_USERNAME
        finally:
            library.CredFree(pointer)

        # The blob is stored as UTF-16LE, so it is decoded by length.
        text = raw.decode("utf-16-le", errors="replace").rstrip("\x00")
        token = text.strip()
        if not token:
            return None
        return Credentials(username=username, token=token)

    def save(self, credentials: Credentials) -> None:
        library, credential_type, ctypes, _ = self._library()
        payload = credentials.token.encode("utf-16-le")
        blob = ctypes.create_string_buffer(payload, len(payload))
        credential = credential_type()
        credential.Type = 1  # CRED_TYPE_GENERIC
        credential.TargetName = self._target
        credential.CredentialBlobSize = len(payload)
        credential.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
        credential.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
        credential.UserName = credentials.username
        if not library.CredWriteW(ctypes.byref(credential), 0):
            raise CredentialError(
                "Could not save the Lichess token to Windows Credential Manager."
            )

    def clear(self) -> None:
        library, _, ctypes, _ = self._library()
        if not library.CredDeleteW(self._target, 1, 0):
            error = ctypes.get_last_error()
            if error != _ERROR_NOT_FOUND:
                raise CredentialError(
                    "Could not remove the Lichess token from Windows Credential "
                    "Manager."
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
    return root / "chess" / "credentials.env"


def default_store() -> CredentialStore:
    """Return the credential store that fits this machine."""

    requested = os.environ.get(CREDENTIAL_STORE_ENV, "").strip().casefold()
    if requested == "file":
        return FileCredentialStore()
    if requested == "keychain":
        return MacOSKeychainStore()
    if requested == "windows":
        return WindowsCredentialStore()
    if sys.platform == "darwin" and Path(SECURITY_BINARY).exists():
        return MacOSKeychainStore()
    if sys.platform == "win32":
        return WindowsCredentialStore()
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
