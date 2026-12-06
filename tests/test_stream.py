"""NDJSON stream parsing and reconnection tests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Self, cast

import aiohttp
import pytest

from chess_client.lichess_api import LichessClient, ResourceNotFoundError


class StreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def iter_any(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


class StreamResponse:
    def __init__(
        self,
        chunks: list[bytes] | None = None,
        *,
        status: int = 200,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status = status
        self.payload = payload
        self.headers: dict[str, str] = {}
        self.content = StreamContent(chunks or [])

    async def text(self) -> str:
        return "" if self.payload is None else json.dumps(self.payload)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class StreamSession:
    def __init__(self, outcomes: list[StreamResponse | Exception]) -> None:
        self.headers: dict[str, str] = {}
        self.outcomes = list(outcomes)
        self.calls = 0

    def get(self, url: str, **kwargs: Any) -> StreamResponse:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def no_sleep(_delay: float) -> None:
    return None


def game_full(status: str = "started", moves: str = "") -> bytes:
    return (
        json.dumps(
            {
                "type": "gameFull",
                "id": "abcd1234",
                "state": {
                    "type": "gameState",
                    "moves": moves,
                    "wtime": 60_000,
                    "btime": 60_000,
                    "winc": 0,
                    "binc": 0,
                    "status": status,
                },
            }
        )
        + "\n"
    ).encode()


@pytest.mark.asyncio
async def test_game_stream_reconnects_and_resynchronizes() -> None:
    session = StreamSession(
        [
            StreamResponse([game_full("started")]),
            StreamResponse([game_full("mate", "e2e4")]),
        ]
    )
    client = LichessClient(
        "test-token",
        session=cast("aiohttp.ClientSession", session),
        sleep=no_sleep,
    )
    notices: list[str] = []

    events: list[dict[str, Any]] = []
    async for event in client.stream_game(
        "abcd1234",
        on_reconnect=lambda message: notices.append(message),
    ):
        events.append(event)

    assert len(events) == 2
    assert session.calls == 2
    assert notices
    assert events[-1]["state"]["status"] == "mate"


@pytest.mark.asyncio
async def test_game_stream_handles_multiple_ndjson_events_in_one_chunk() -> None:
    chunk = (
        game_full("started")
        + json.dumps(
            {
                "type": "gameState",
                "moves": "e2e4",
                "wtime": 59_000,
                "btime": 60_000,
                "winc": 0,
                "binc": 0,
                "status": "started",
            }
        ).encode()
        + b"\n"
    )
    session = StreamSession(
        [
            StreamResponse([chunk]),
            StreamResponse([game_full("mate", "e2e4")]),
        ]
    )
    client = LichessClient(
        "test-token",
        session=cast("aiohttp.ClientSession", session),
        sleep=no_sleep,
    )
    events = [event async for event in client.stream_game("abcd1234")]
    assert [event["type"] for event in events] == ["gameFull", "gameState", "gameFull"]


@pytest.mark.asyncio
async def test_game_stream_recovers_from_network_disconnect() -> None:
    session = StreamSession(
        [
            aiohttp.ClientError("connection lost"),
            StreamResponse([game_full("resign")]),
        ]
    )
    client = LichessClient(
        "test-token",
        session=cast("aiohttp.ClientSession", session),
        sleep=no_sleep,
    )
    events = [event async for event in client.stream_game("abcd1234")]
    assert len(events) == 1
    assert session.calls == 2


@pytest.mark.asyncio
async def test_game_stream_404_is_not_retried() -> None:
    session = StreamSession(
        [StreamResponse(status=404, payload={"error": "Game not found"})]
    )
    client = LichessClient(
        "test-token",
        session=cast("aiohttp.ClientSession", session),
        sleep=no_sleep,
    )
    with pytest.raises(ResourceNotFoundError):
        _ = [event async for event in client.stream_game("missing")]


@pytest.mark.asyncio
async def test_global_event_stream_reconnects() -> None:
    first = (
        json.dumps(
            {
                "type": "gameStart",
                "game": {
                    "gameId": "abcd1234",
                    "color": "white",
                    "opponent": {
                        "id": "opponent",
                        "username": "Opponent",
                        "rating": 1500,
                    },
                },
            }
        ).encode()
        + b"\n"
    )
    second = (
        json.dumps(
            {
                "type": "gameStart",
                "game": {
                    "gameId": "efgh5678",
                    "color": "black",
                    "opponent": {
                        "id": "opponent2",
                        "username": "Other",
                        "rating": 1600,
                    },
                },
            }
        ).encode()
        + b"\n"
    )
    session = StreamSession([StreamResponse([first]), StreamResponse([second])])
    client = LichessClient(
        "test-token",
        session=cast("aiohttp.ClientSession", session),
        sleep=no_sleep,
    )
    stream = client.stream_events()
    try:
        event_one = await anext(stream)
        event_two = await anext(stream)
    finally:
        await stream.aclose()
    assert event_one["game"]["gameId"] == "abcd1234"
    assert event_two["game"]["gameId"] == "efgh5678"
    assert session.calls == 2
