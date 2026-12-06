"""Mocked official Lichess API behavior and failure tests."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Self, cast

import aiohttp
import pytest

from chess_client.config import MatchmakingConfig
from chess_client.lichess_api import (
    AccountMismatchError,
    AuthenticationError,
    BadRequestError,
    ConnectCallback,
    ForbiddenError,
    LichessAPIError,
    LichessClient,
    NoticeCallback,
    RateLimitError,
    ResourceNotFoundError,
)
from chess_client.matchmaking import MatchmakingError, MatchmakingManager

TOKEN = "secret-test-token-never-print-this"


class FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def iter_any(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        payload: dict[str, Any] | None = None,
        *,
        text: str | None = None,
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.payload = payload
        self._text = text
        self.headers = headers or {}
        self.content = FakeContent(chunks or [])

    async def text(self) -> str:
        if self._text is not None:
            return self._text
        if self.payload is None:
            return ""
        return json.dumps(self.payload)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


class FakeSession:
    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self.headers: dict[str, str] = {}
        self.responses = deque(responses or [])
        self.requests: list[dict[str, Any]] = []

    def _next(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append({"method": method, "url": url, **kwargs})
        if not self.responses:
            raise AssertionError(f"No fake response left for {method} {url}")
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        return response

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        return self._next(method, url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._next("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._next("GET", url, **kwargs)


@pytest.mark.asyncio
async def test_verify_account_matches_expected_username() -> None:
    session = FakeSession(
        [FakeResponse(payload={"id": "kneel_mortals", "username": "Kneel_Mortals"})]
    )
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    profile = await client.verify_account("kneel_mortals")
    assert profile["id"] == "kneel_mortals"
    assert session.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_verify_account_rejects_wrong_account() -> None:
    session = FakeSession([FakeResponse(payload={"id": "someone_else"})])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    with pytest.raises(AccountMismatchError):
        await client.verify_account("kneel_mortals")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exception_type"),
    [
        (400, BadRequestError),
        (401, AuthenticationError),
        (403, ForbiddenError),
        (404, ResourceNotFoundError),
        (500, LichessAPIError),
    ],
)
async def test_http_failures_are_classified(
    status: int, exception_type: type[Exception]
) -> None:
    session = FakeSession(
        [FakeResponse(status=status, payload={"error": f"HTTP {status} failure"})]
    )
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    with pytest.raises(exception_type):
        await client.get_account()


@pytest.mark.asyncio
async def test_rate_limit_uses_lichess_recommended_wait() -> None:
    session = FakeSession(
        [FakeResponse(status=429, payload={"error": "Too many requests"})]
    )
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    with pytest.raises(RateLimitError) as caught:
        await client.get_account()
    assert caught.value.retry_after >= 60


@pytest.mark.asyncio
async def test_rate_limit_pauses_the_next_api_request() -> None:
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    session = FakeSession(
        [
            FakeResponse(status=429, payload={"error": "Too many requests"}),
            FakeResponse(payload={"id": "kneel_mortals", "username": "kneel_mortals"}),
        ]
    )
    client = LichessClient(
        TOKEN,
        session=cast("aiohttp.ClientSession", session),
        sleep=fake_sleep,
        monotonic=lambda: now[0],
    )
    with pytest.raises(RateLimitError):
        await client.get_account()

    await client.get_account()
    assert sleeps == [60.0]


@pytest.mark.asyncio
async def test_move_requires_explicit_ok_response() -> None:
    session = FakeSession([FakeResponse(payload={"ok": True})])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    await client.post_move("abcd1234", "e2e4")
    assert session.requests[0]["method"] == "POST"
    assert session.requests[0]["url"].endswith("/api/board/game/abcd1234/move/e2e4")


@pytest.mark.asyncio
async def test_successful_status_without_ok_is_not_assumed_success() -> None:
    session = FakeSession([FakeResponse(payload={"ok": False})])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    with pytest.raises(LichessAPIError):
        await client.post_move("abcd1234", "e2e4")


@pytest.mark.asyncio
async def test_official_draw_resign_and_abort_endpoints() -> None:
    session = FakeSession(
        [
            FakeResponse(payload={"ok": True}),
            FakeResponse(payload={"ok": True}),
            FakeResponse(payload={"ok": True}),
            FakeResponse(payload={"ok": True}),
        ]
    )
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    await client.post_draw("game1", accept=True)
    await client.post_draw("game1", accept=False)
    await client.post_resign("game2")
    await client.post_abort("game3")
    urls = [request["url"] for request in session.requests]
    assert urls[0].endswith("/api/board/game/game1/draw/yes")
    assert urls[1].endswith("/api/board/game/game1/draw/no")
    assert urls[2].endswith("/api/board/game/game2/resign")
    assert urls[3].endswith("/api/board/game/game3/abort")


@pytest.mark.asyncio
async def test_seek_uses_official_form_parameters_and_stays_open() -> None:
    session = FakeSession([FakeResponse(chunks=[b"\n", b"\n"])])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    async with client.create_seek(
        initial_minutes=15,
        increment_seconds=10,
        rated=True,
    ) as response:
        assert response.status == 200
        request = session.requests[0]
        assert request["method"] == "POST"
        assert request["url"].endswith("/api/board/seek")
        assert request["data"] == {
            "rated": "true",
            "variant": "standard",
            "time": "15",
            "increment": "10",
        }


@pytest.mark.asyncio
async def test_challenge_uses_official_form_parameters_and_stays_open() -> None:
    session = FakeSession([FakeResponse(chunks=[b"\n"])])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))
    async with client.create_challenge(
        "Opponent Name",
        initial_minutes=15,
        increment_seconds=10,
        rated=True,
    ) as response:
        assert response.status == 200
        request = session.requests[0]
        assert request["method"] == "POST"
        assert request["url"].endswith("/api/challenge/Opponent%20Name")
        assert request["data"] == {
            "rated": "true",
            "color": "random",
            "variant": "standard",
            "clock.limit": "900",
            "clock.increment": "10",
            "keepAliveStream": "true",
        }


@pytest.mark.asyncio
async def test_cancelling_a_challenge_uses_the_official_endpoint() -> None:
    session = FakeSession([FakeResponse(payload={"ok": True})])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))

    await client.cancel_challenge("RkKmi9nN")

    request = session.requests[0]
    assert request["method"] == "POST"
    assert request["url"].endswith("/api/challenge/RkKmi9nN/cancel")


@pytest.mark.asyncio
async def test_a_challenge_for_an_unknown_user_is_not_found() -> None:
    session = FakeSession([FakeResponse(status=404, payload={"error": "No such user"})])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))

    with pytest.raises(ResourceNotFoundError):
        async with client.create_challenge(
            "ghost",
            initial_minutes=15,
            increment_seconds=10,
            rated=False,
        ):
            pass


@pytest.mark.asyncio
async def test_html_error_pages_are_not_shown_to_the_user() -> None:
    html = '<!DOCTYPE html><html lang="en"><body>Not found</body></html>'
    session = FakeSession([FakeResponse(status=404, text=html)])
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", session))

    with pytest.raises(ResourceNotFoundError) as error:
        await client.get_account()

    assert "DOCTYPE" not in str(error.value)
    assert str(error.value) == "Lichess returned HTTP 404"


def test_token_is_never_contained_in_repr() -> None:
    client = LichessClient(TOKEN, session=cast("aiohttp.ClientSession", FakeSession()))
    assert TOKEN not in repr(client)
    assert TOKEN not in str(client)


class FakeSeekResponse:
    class Content:
        async def iter_any(self) -> AsyncIterator[bytes]:
            if False:
                yield b""

    content = Content()


class FakeMatchmakingAPI:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.seek_count = 0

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
        await self.started.wait()
        yield {
            "type": "gameStart",
            "game": {
                "gameId": "abcd1234",
                "color": "white",
                "perf": "rapid",
                "rated": True,
                "opponent": {
                    "id": "opponent",
                    "username": "Opponent",
                    "rating": 1520,
                },
            },
        }
        await asyncio.Future()

    @asynccontextmanager
    async def create_seek(
        self, **kwargs: Any
    ) -> AsyncGenerator[FakeSeekResponse, None]:
        self.seek_count += 1
        self.started.set()
        yield FakeSeekResponse()


@pytest.mark.asyncio
async def test_matchmaking_creates_one_seek_and_detects_opponent() -> None:
    api = FakeMatchmakingAPI()
    manager = MatchmakingManager(api)
    config = MatchmakingConfig(
        category="rapid",
        initial_minutes=15,
        increment_seconds=10,
        rated=True,
    )

    await manager.start(config)
    with pytest.raises(MatchmakingError):
        await manager.start(config)

    accepted = await manager.wait_for_game()
    assert accepted.game_id == "abcd1234"
    assert accepted.opponent_name == "Opponent"
    assert accepted.opponent_rating == 1520
    assert api.seek_count == 1
    await manager.cancel()
