"""Tests for the validated clock settings and username normalization."""

from __future__ import annotations

import pytest

from chess_client.config import (
    TIME_CONTROL_PRESETS,
    ConfigurationError,
    MatchmakingConfig,
    normalize_lichess_username,
)


@pytest.mark.parametrize(
    ("category", "minutes", "increment"),
    [
        ("rapid", 10, 0),
        ("rapid", 15, 10),
        ("classical", 30, 0),
        ("classical", 60, 30),
    ],
)
def test_valid_time_controls_are_accepted(
    category: str, minutes: int, increment: int
) -> None:
    config = MatchmakingConfig(
        category=category,
        initial_minutes=minutes,
        increment_seconds=increment,
    )

    assert config.time_control_label == f"{minutes}+{increment}"
    assert config.speed == category


def test_a_blitz_clock_is_not_called_rapid() -> None:
    with pytest.raises(ConfigurationError):
        MatchmakingConfig(
            category="rapid",
            initial_minutes=5,
            increment_seconds=0,
        )


def test_a_classical_clock_is_not_called_rapid() -> None:
    with pytest.raises(ConfigurationError):
        MatchmakingConfig(
            category="rapid",
            initial_minutes=30,
            increment_seconds=0,
        )


def test_a_rapid_clock_is_not_called_classical() -> None:
    with pytest.raises(ConfigurationError):
        MatchmakingConfig(
            category="classical",
            initial_minutes=15,
            increment_seconds=10,
        )


def test_an_unknown_category_is_rejected() -> None:
    with pytest.raises(ConfigurationError):
        MatchmakingConfig(
            category="bullet",
            initial_minutes=10,
            increment_seconds=0,
        )


def test_every_preset_matches_its_own_category() -> None:
    for category, _, minutes, increment in TIME_CONTROL_PRESETS:
        config = MatchmakingConfig(
            category=category,
            initial_minutes=minutes,
            increment_seconds=increment,
        )
        assert config.speed == category


def test_usernames_are_normalized() -> None:
    assert normalize_lichess_username("  @Kneel_Mortals ") == "Kneel_Mortals"


@pytest.mark.parametrize(
    "value",
    ["", "   ", "two words", "name/with/slash", "question?", "hash#"],
)
def test_invalid_usernames_are_rejected(value: str) -> None:
    with pytest.raises(ConfigurationError):
        normalize_lichess_username(value)
