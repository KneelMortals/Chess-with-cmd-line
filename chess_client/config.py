"""Configuration, local credential helpers, and validated game settings."""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_USERNAME = "kneel_mortals"
EXPECTED_USERNAME = DEFAULT_USERNAME
LICHESS_BASE_URL = "https://lichess.org"
USER_AGENT = "chess/1.0 (terminal chess client)"

PACKAGE_ROOT = Path(__file__).resolve().parent
SOURCE_ROOT = PACKAGE_ROOT.parent
_LOCAL_ENV_KEYS = {"LICHESS_TOKEN", "LICHESS_USERNAME"}

# Lichess speed boundaries, in seconds of initial clock plus increment.
BLITZ_LIMIT_SECONDS = 600
RAPID_LIMIT_SECONDS = 1800
MAX_CLOCK_SECONDS = 10800

# Official request limits.
MAX_SEEK_INCREMENT_SECONDS = 180
MAX_CHALLENGE_INCREMENT_SECONDS = 60


def _locate_env_file() -> Path:
    """Return the optional local dotenv file.

    A source checkout keeps it beside `pyproject.toml`. An installed copy has
    no checkout around it, so the current working directory is used instead.
    """

    if (SOURCE_ROOT / "pyproject.toml").is_file():
        return SOURCE_ROOT / ".env"
    return Path.cwd() / ".env"


ENV_FILE = _locate_env_file()


class ConfigurationError(RuntimeError):
    """Raised when required local configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class MatchmakingConfig:
    """Validated parameters for one real-time Lichess game."""

    category: str
    initial_minutes: int
    increment_seconds: int
    rated: bool = True

    def __post_init__(self) -> None:
        if self.category not in {"rapid", "classical"}:
            raise ConfigurationError("Time control must be Rapid or Classical.")
        if not 3 <= self.initial_minutes <= 180:
            raise ConfigurationError("Initial time must be between 3 and 180 minutes.")
        if not 0 <= self.increment_seconds <= MAX_SEEK_INCREMENT_SECONDS:
            raise ConfigurationError(
                f"Increment must be between 0 and {MAX_SEEK_INCREMENT_SECONDS} seconds."
            )
        if self.total_seconds > MAX_CLOCK_SECONDS:
            raise ConfigurationError("The clock cannot be longer than 3 hours.")
        if self.speed != self.category:
            raise ConfigurationError(
                f"{self.time_control_label} is a {self.speed} game on Lichess, "
                f"not {self.category}."
            )

    @property
    def total_seconds(self) -> int:
        """Return the initial clock plus increment, as Lichess classifies it."""

        return self.initial_minutes * 60 + self.increment_seconds

    @property
    def speed(self) -> str:
        """Return the Lichess speed category for this clock."""

        if self.total_seconds < BLITZ_LIMIT_SECONDS:
            return "blitz"
        if self.total_seconds < RAPID_LIMIT_SECONDS:
            return "rapid"
        return "classical"

    @property
    def time_control_label(self) -> str:
        return f"{self.initial_minutes}+{self.increment_seconds}"


TIME_CONTROL_PRESETS: tuple[tuple[str, str, int, int], ...] = (
    ("rapid", "Rapid 10+0", 10, 0),
    ("rapid", "Rapid 15+10", 15, 10),
    ("classical", "Classical 30+0", 30, 0),
    ("classical", "Classical 30+20", 30, 20),
    ("classical", "Classical 60+30", 60, 30),
)


def _parse_env_value(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        return cleaned[1:-1]
    return cleaned


def load_env_file(path: Path = ENV_FILE) -> dict[str, str]:
    """Read known settings from a local dotenv file without executing it."""

    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return values
    except OSError as exc:
        raise ConfigurationError(f"Could not read {path.name}.") from exc

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, raw_value = line.partition("=")
        key = key.strip()
        if not separator or key not in _LOCAL_ENV_KEYS:
            continue
        values[key] = _parse_env_value(raw_value)
    return values


def load_local_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Load local settings without overriding values already in the environment."""

    values = load_env_file(path)
    for key, value in values.items():
        os.environ.setdefault(key, value)
    return values


def token_from_environment() -> str | None:
    """Return the configured token, or None when first-run setup is needed."""

    token = os.environ.get("LICHESS_TOKEN", "").strip()
    return token or None


def configured_username() -> str:
    """Return the account username to verify, defaulting to the project account."""

    return os.environ.get("LICHESS_USERNAME", "").strip() or DEFAULT_USERNAME


def normalize_lichess_username(value: str) -> str:
    """Normalize a user-entered username and reject path-unsafe input."""

    username = value.strip().lstrip("@")
    if not username:
        raise ConfigurationError("Enter a Lichess username.")
    if len(username) > 64:
        raise ConfigurationError("That username is too long.")
    if any(character.isspace() or ord(character) < 32 for character in username):
        raise ConfigurationError("A Lichess username cannot contain whitespace.")
    if any(character in "/\\?#" for character in username):
        raise ConfigurationError("That is not a valid Lichess username.")
    return username


def save_credentials(
    token: str,
    username: str,
    path: Path,
) -> Path:
    """Persist credentials in a private, Git-ignored dotenv file."""

    cleaned_token = token.strip()
    cleaned_username = normalize_lichess_username(username)
    if not cleaned_token:
        raise ConfigurationError("The Lichess token cannot be empty.")
    if any(character in cleaned_token for character in "\r\n="):
        raise ConfigurationError("The Lichess token format is invalid.")

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f".{path.name}.tmp")
    payload = f"LICHESS_USERNAME={cleaned_username}\nLICHESS_TOKEN={cleaned_token}\n"
    try:
        descriptor = os.open(
            temporary_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(temporary_path, path)
        if os.name == "posix":
            # Windows has no POSIX permissions; it protects the file through
            # the user profile directory instead.
            os.chmod(path, 0o600)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary_path.unlink()
    return path
