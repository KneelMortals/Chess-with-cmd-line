"""Direct challenge request, acceptance, decline, and cancellation tests."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
import pytest

from chess_client.challenges import ChallengeError, ChallengeManager
from chess_client.config import MatchmakingConfig
from chess_client.lichess_api import ConnectCallback, NoticeCallback

CONFIG = MatchmakingConfig(
    category="rapid",
    initial_minutes=15,
    increment_seconds=10,
    rated=True,
)


class FakeResponse:
    def __init__(self) -> None:
        self.status = 200


class FakeChallengeAPI:
    """Minimal fake of the official challenge and event stream endpoints."""

    def __init__(
        self,
        challenge_events: list[dict[str, Any]] | None = None,
        event_stream_events: list[dict[str, Any]] | None = None,
    ) -> None:
        self.challenge_events = challenge_events or []
        self.event_stream_events = event_stream_events or []
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.cancelled: list[str] = []

    async def stream_events(
        self,
        *,
        on_connect: ConnectCallback | None = None,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if on_connect is not None:
            result = on_connect()
            if inspect.isawaitable(result):
                await result
        for event in self.event_stream_events:
            yield event
        await asyncio.Future()

    @asynccontextmanager
    async def create_challenge(
        self,
        username: str,
        **kwargs: Any,
    ) -> AsyncGenerator[FakeResponse, None]:
        self.created.append((username, kwargs))
        yield FakeResponse()

    async def iter_ndjson(
        self,
        response: aiohttp.ClientResponse,
    ) -> AsyncIterator[dict[str, Any]]:
        for event in self.challenge_events:
            yield event

    async def cancel_challenge(self, challenge_id: str) -> None:
        self.cancelled.append(challenge_id)


CHALLENGE_PAYLOAD: dict[str, Any] = {
    "id": "RkKmi9nN",
    "url": "https://lichess.org/game/RkKmi9nN",
    "status": "created",
    "challenger": {"id": "kneel_mortals", "name": "Kneel_Mortals"},
    "destUser": {"id": "mary", "name": "Mary", "rating": 999},
    "variant": {"key": "standard", "name": "Standard"},
    "rated": True,
    "speed": "rapid",
    "timeControl": {"type": "clock", "limit": 900, "increment": 10},
    "color": "random",
    "finalColor": "black",
    "perf": {"icon": "?", "name": "Rapid"},
    "direction": "out",
}


@pytest.mark.asyncio
async def test_challenge_is_accepted_and_reports_the_game() -> None:
    api = FakeChallengeAPI(
        challenge_events=[CHALLENGE_PAYLOAD, {"done": "accepted"}],
    )
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    accepted = await manager.wait_for_game()

    assert accepted.game_id == "RkKmi9nN"
    assert accepted.opponent_name == "mary"
    assert accepted.opponent_rating == 999
    assert accepted.color == "black"
    assert accepted.rated is True
    assert api.created == [
        (
            "mary",
            {
                "initial_minutes": 15,
                "increment_seconds": 10,
                "rated": True,
            },
        )
    ]
    await manager.cancel()


@pytest.mark.asyncio
async def test_game_start_event_reports_the_accepted_game() -> None:
    api = FakeChallengeAPI(
        challenge_events=[CHALLENGE_PAYLOAD],
        event_stream_events=[
            {
                "type": "gameStart",
                "game": {
                    "fullId": "RkKmi9nN",
                    "gameId": "RkKmi9nN",
                    "color": "black",
                    "perf": "rapid",
                    "rated": True,
                    "opponent": {"id": "mary", "username": "Mary", "rating": 999},
                },
            }
        ],
    )
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    accepted = await manager.wait_for_game()

    assert accepted.game_id == "RkKmi9nN"
    assert accepted.opponent_name == "Mary"
    assert accepted.color == "black"
    await manager.cancel()


@pytest.mark.asyncio
async def test_declined_challenge_reports_the_decline_reason() -> None:
    api = FakeChallengeAPI(
        challenge_events=[CHALLENGE_PAYLOAD, {"done": "declined"}],
    )
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    with pytest.raises(ChallengeError) as error:
        await manager.wait_for_game()
    assert "declined" in str(error.value)
    await manager.cancel()


@pytest.mark.asyncio
async def test_declined_event_reports_the_decline_reason() -> None:
    api = FakeChallengeAPI(
        challenge_events=[CHALLENGE_PAYLOAD],
        event_stream_events=[
            {
                "type": "challengeDeclined",
                "challenge": {
                    "id": "RkKmi9nN",
                    "status": "declined",
                    "challenger": {"id": "kneel_mortals", "name": "Kneel_Mortals"},
                    "destUser": {"id": "mary", "name": "Mary"},
                    "declineReason": "I'm not accepting challenges at the moment.",
                },
            }
        ],
    )
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    with pytest.raises(ChallengeError) as error:
        await manager.wait_for_game()
    assert "declined" in str(error.value)
    await manager.cancel()


@pytest.mark.asyncio
async def test_cancelling_a_pending_challenge_calls_the_official_endpoint() -> None:
    api = FakeChallengeAPI(challenge_events=[CHALLENGE_PAYLOAD])
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    await asyncio.sleep(0)
    await manager.cancel()

    assert api.cancelled == ["RkKmi9nN"]


@pytest.mark.asyncio
async def test_only_one_challenge_can_be_active() -> None:
    api = FakeChallengeAPI(challenge_events=[CHALLENGE_PAYLOAD])
    manager = ChallengeManager(api, account_username="kneel_mortals")

    await manager.start("mary", CONFIG)
    with pytest.raises(ChallengeError):
        await manager.start("mary", CONFIG)
    await manager.cancel()


@pytest.mark.asyncio
async def test_challenge_increment_is_limited_to_the_official_maximum() -> None:
    api = FakeChallengeAPI()
    manager = ChallengeManager(api, account_username="kneel_mortals")
    config = MatchmakingConfig(
        category="classical",
        initial_minutes=30,
        increment_seconds=90,
        rated=False,
    )

    with pytest.raises(ChallengeError):
        await manager.start("mary", config)
    assert api.created == []
