"""Async client for the official Lichess Board API.

Only credentials are kept in this module's headers. They are never included in
errors, logs, or the client's repr.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Protocol, Self, cast
from urllib.parse import quote

import aiohttp

from .config import LICHESS_BASE_URL, USER_AGENT


class LichessAPIError(RuntimeError):
    """Base class for errors returned by or while using Lichess."""


class AuthenticationError(LichessAPIError):
    """The token is missing, invalid, or expired."""


class ForbiddenError(LichessAPIError):
    """The authenticated token lacks permission for the operation."""


class BadRequestError(LichessAPIError):
    """Lichess rejected a request, often because a move is illegal."""


class ResourceNotFoundError(LichessAPIError):
    """The requested game or resource does not exist."""


class RateLimitError(LichessAPIError):
    """Lichess returned HTTP 429."""

    def __init__(self, message: str, retry_after: int = 60) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NetworkError(LichessAPIError):
    """A request failed because of a timeout or disconnected network."""


class APIProtocolError(LichessAPIError):
    """Lichess returned an unexpected successful response."""


class AccountMismatchError(LichessAPIError):
    """The token belongs to a different Lichess account."""


NoticeCallback = Callable[[str], Awaitable[None] | None]
ConnectCallback = Callable[[], Awaitable[None] | None]


def _json_object(value: Any) -> dict[str, Any] | None:
    """Return a decoded JSON value as an object, or None when it is not one."""

    if not isinstance(value, dict):
        return None
    return cast("dict[str, Any]", value)


class EventStreamClient(Protocol):
    """The global event stream that reports paired games and challenges."""

    def stream_events(
        self,
        *,
        on_connect: ConnectCallback | None = None,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]: ...


class SeekClient(EventStreamClient, Protocol):
    """The API surface used by the random matchmaking manager."""

    def create_seek(
        self,
        *,
        initial_minutes: int,
        increment_seconds: int,
        rated: bool,
    ) -> AbstractAsyncContextManager[Any]: ...


class ChallengeClient(EventStreamClient, Protocol):
    """The API surface used by the direct challenge manager."""

    def create_challenge(
        self,
        username: str,
        *,
        initial_minutes: int,
        increment_seconds: int,
        rated: bool,
    ) -> AbstractAsyncContextManager[Any]: ...

    def iter_ndjson(
        self,
        response: aiohttp.ClientResponse,
    ) -> AsyncIterator[dict[str, Any]]: ...

    async def cancel_challenge(self, challenge_id: str) -> None: ...


class GameClient(Protocol):
    """The API surface used by one live game."""

    def stream_game(
        self,
        game_id: str,
        *,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]: ...

    async def post_move(self, game_id: str, move_uci: str) -> None: ...


class AccountClient(Protocol):
    """The API surface used to verify the authenticated account."""

    async def __aenter__(self) -> AccountClient: ...

    async def __aexit__(self, *_exc_info: object) -> None: ...

    async def get_account(self) -> dict[str, Any]: ...

    async def verify_account(self, expected_username: str) -> dict[str, Any]: ...


_TERMINAL_STATUSES = {
    "aborted",
    "mate",
    "resign",
    "stalemate",
    "timeout",
    "draw",
    "outoftime",
    "cheat",
    "noStart",
    "unknownFinish",
    "insufficientMaterialClaim",
    "variantEnd",
}


async def _maybe_await(callback: Callable[..., Any] | None, *args: Any) -> None:
    if callback is None:
        return
    result = callback(*args)
    if inspect.isawaitable(result):
        await result


class LichessClient:
    """Small, rate-conscious async wrapper around official Lichess endpoints."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = LICHESS_BASE_URL,
        session: aiohttp.ClientSession | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if not token.strip():
            raise ValueError("A non-empty Lichess token is required.")
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._sleep = sleep
        self._monotonic = monotonic
        self._request_lock = asyncio.Lock()
        self._rate_limit_until = 0.0

    def __repr__(self) -> str:
        return f"LichessClient(base_url={self._base_url!r}, authenticated=True)"

    async def __aenter__(self) -> Self:
        self._ensure_session()
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.close()

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
                timeout=aiohttp.ClientTimeout(total=30),
            )
            self._owns_session = True
        elif hasattr(self._session, "headers"):
            headers = self._session.headers
            headers["Authorization"] = f"Bearer {self._token}"
            headers["User-Agent"] = USER_AGENT
        return self._session

    async def close(self) -> None:
        if self._session is not None and self._owns_session:
            await self._session.close()
        self._session = None

    async def _wait_for_rate_limit(self) -> None:
        remaining = self._rate_limit_until - self._monotonic()
        if remaining > 0:
            await self._sleep(remaining)

    def _defer_after_rate_limit(self, retry_after: int) -> None:
        self._rate_limit_until = max(
            self._rate_limit_until,
            self._monotonic() + retry_after,
        )

    @staticmethod
    def _stream_timeout() -> aiohttp.ClientTimeout:
        # Lichess emits keep-alive lines while these streams are open.
        return aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=30)

    @staticmethod
    def _challenge_stream_timeout() -> aiohttp.ClientTimeout:
        # The kept-alive challenge stream stays silent until the opponent
        # answers, so it must not use a socket read timeout.
        return aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=None)

    @staticmethod
    def _status_for_exception(status: int) -> type[LichessAPIError]:
        if status == 401:
            return AuthenticationError
        if status == 403:
            return ForbiddenError
        if status == 400:
            return BadRequestError
        if status == 404:
            return ResourceNotFoundError
        return LichessAPIError

    async def _response_error(
        self, response: aiohttp.ClientResponse
    ) -> LichessAPIError:
        try:
            body = await response.text()
        except (aiohttp.ClientError, TimeoutError):
            body = ""

        message = f"Lichess returned HTTP {response.status}"
        if body:
            try:
                payload = _json_object(json.loads(body))
            except json.JSONDecodeError:
                payload = None
            if payload is not None and isinstance(payload.get("error"), str):
                message = payload["error"]
            elif "<html" in body[:200].casefold():
                # Some errors answer with an HTML page. Keep it out of the UI.
                message = f"Lichess returned HTTP {response.status}"
            else:
                message = f"{message}: {body[:300]}"

        if response.status == 429:
            retry_after = 60
            header = response.headers.get("Retry-After")
            if header and header.isdigit():
                retry_after = max(retry_after, int(header))
            self._defer_after_rate_limit(retry_after)
            return RateLimitError(message, retry_after=retry_after)

        return self._status_for_exception(response.status)(message)

    async def _json_request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        session = self._ensure_session()
        url = f"{self._base_url}{path}"

        async with self._request_lock:
            await self._wait_for_rate_limit()
            try:
                context = session.request(
                    method,
                    url,
                    data=data,
                    params=params,
                    headers={"Accept": "application/json"},
                )
                if inspect.isawaitable(context):
                    context = await context
                async with context as response:
                    if response.status < 200 or response.status >= 300:
                        raise await self._response_error(response)
                    text = await response.text()
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                raise NetworkError("The Lichess connection failed.") from exc

        if not text:
            return {}
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            raise APIProtocolError("Lichess returned invalid JSON.") from exc
        payload = _json_object(decoded)
        if payload is None:
            raise APIProtocolError("Lichess returned an unexpected JSON response.")
        return payload

    async def _post_ok(self, path: str) -> None:
        payload = await self._json_request("POST", path)
        if payload.get("ok") is not True:
            raise APIProtocolError("Lichess did not confirm the operation.")

    async def get_account(self) -> dict[str, Any]:
        """Return the authenticated account's public profile."""

        return await self._json_request("GET", "/api/account")

    async def verify_account(self, expected_username: str) -> dict[str, Any]:
        """Verify that the token belongs to exactly the expected account."""

        profile = await self.get_account()
        actual = profile.get("username") or profile.get("id")
        if not isinstance(actual, str):
            raise APIProtocolError("The account response did not include a username.")
        if actual.casefold() != expected_username.casefold():
            raise AccountMismatchError(
                f"Authenticated account is {actual!r}, expected {expected_username!r}."
            )
        return profile

    @asynccontextmanager
    async def create_seek(
        self,
        *,
        initial_minutes: int,
        increment_seconds: int,
        rated: bool,
    ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
        """Open a real-time random seek and keep its HTTP connection alive."""

        session = self._ensure_session()
        url = f"{self._base_url}/api/board/seek"
        form = {
            "rated": str(rated).lower(),
            "variant": "standard",
            "time": str(initial_minutes),
            "increment": str(increment_seconds),
        }

        await self._wait_for_rate_limit()
        try:
            context = session.post(
                url,
                data=form,
                headers={"Accept": "application/x-ndjson"},
                timeout=self._stream_timeout(),
            )
            if inspect.isawaitable(context):
                context = await context
            async with context as response:
                if response.status < 200 or response.status >= 300:
                    raise await self._response_error(response)
                yield response
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise NetworkError("The Lichess seek connection failed.") from exc

    @asynccontextmanager
    async def create_challenge(
        self,
        username: str,
        *,
        initial_minutes: int,
        increment_seconds: int,
        rated: bool,
    ) -> AsyncGenerator[aiohttp.ClientResponse, None]:
        """Create a kept-alive direct challenge for one Lichess user."""

        if not 3 <= initial_minutes <= 180:
            raise ValueError("Challenge clock limit must be 3 to 180 minutes.")
        if not 0 <= increment_seconds <= 60:
            raise ValueError("Challenge increment must be 0 to 60 seconds.")
        if not username.strip():
            raise ValueError("A Lichess username is required.")

        session = self._ensure_session()
        encoded_username = quote(username, safe="")
        url = f"{self._base_url}/api/challenge/{encoded_username}"
        form = {
            "rated": str(rated).lower(),
            "color": "random",
            "variant": "standard",
            "clock.limit": str(initial_minutes * 60),
            "clock.increment": str(increment_seconds),
            "keepAliveStream": "true",
        }

        await self._wait_for_rate_limit()
        try:
            context = session.post(
                url,
                data=form,
                headers={"Accept": "application/x-ndjson"},
                timeout=self._challenge_stream_timeout(),
            )
            if inspect.isawaitable(context):
                context = await context
            async with context as response:
                if response.status < 200 or response.status >= 300:
                    raise await self._response_error(response)
                yield response
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            raise NetworkError("The Lichess challenge connection failed.") from exc

    async def cancel_challenge(self, challenge_id: str) -> None:
        """Cancel a challenge that was sent but not yet played."""

        encoded_challenge = quote(challenge_id, safe="")
        await self._post_ok(f"/api/challenge/{encoded_challenge}/cancel")

    async def post_move(self, game_id: str, move_uci: str) -> None:
        """Submit a legal UCI move and require an explicit ok response."""

        encoded_game = quote(game_id, safe="")
        encoded_move = quote(move_uci, safe="")
        await self._post_ok(f"/api/board/game/{encoded_game}/move/{encoded_move}")

    async def post_draw(self, game_id: str, accept: bool) -> None:
        """Offer/accept a draw (yes) or decline an opponent's offer (no)."""

        decision = "yes" if accept else "no"
        encoded_game = quote(game_id, safe="")
        await self._post_ok(f"/api/board/game/{encoded_game}/draw/{decision}")

    async def post_abort(self, game_id: str) -> None:
        """Abort the game through the official Board API."""

        encoded_game = quote(game_id, safe="")
        await self._post_ok(f"/api/board/game/{encoded_game}/abort")

    async def post_resign(self, game_id: str) -> None:
        """Resign the game through the official Board API."""

        encoded_game = quote(game_id, safe="")
        await self._post_ok(f"/api/board/game/{encoded_game}/resign")

    async def iter_ndjson(
        self,
        response: aiohttp.ClientResponse,
    ) -> AsyncIterator[dict[str, Any]]:
        buffer = ""
        async for chunk in response.content.iter_any():
            if not chunk:
                continue
            buffer += chunk.decode("utf-8", errors="replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise APIProtocolError("Lichess sent invalid NDJSON.") from exc
                payload = _json_object(decoded)
                if payload is None:
                    raise APIProtocolError("Lichess sent an invalid NDJSON event.")
                yield payload

        stripped = buffer.strip()
        if stripped:
            try:
                decoded = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise APIProtocolError("Lichess sent invalid NDJSON.") from exc
            payload = _json_object(decoded)
            if payload is None:
                raise APIProtocolError("Lichess sent an invalid NDJSON event.")
            yield payload

    @staticmethod
    def _event_status(event: dict[str, Any]) -> str | None:
        event_type = event.get("type")
        if event_type == "gameFull":
            state = _json_object(event.get("state"))
            if state is not None:
                status = state.get("status")
                return status if isinstance(status, str) else None
        if event_type == "gameState":
            status = event.get("status")
            return status if isinstance(status, str) else None
        return None

    async def stream_events(
        self,
        *,
        on_connect: ConnectCallback | None = None,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream global Board API events, reconnecting until cancelled."""

        session = self._ensure_session()
        url = f"{self._base_url}/api/stream/event"
        attempt = 0

        while True:
            await self._wait_for_rate_limit()
            try:
                context = session.get(
                    url,
                    headers={"Accept": "application/x-ndjson"},
                    timeout=self._stream_timeout(),
                )
                if inspect.isawaitable(context):
                    context = await context
                async with context as response:
                    if response.status < 200 or response.status >= 300:
                        raise await self._response_error(response)
                    attempt = 0
                    await _maybe_await(on_connect)
                    async for event in self.iter_ndjson(response):
                        yield event
            except RateLimitError as exc:
                await _maybe_await(on_reconnect, "rate limited")
                await self._sleep(max(1.0, float(exc.retry_after)))
                continue
            except (aiohttp.ClientError, TimeoutError, OSError):
                await _maybe_await(on_reconnect, "network disconnected")
            except LichessAPIError:
                raise

            attempt += 1
            delay = min(30.0, float(2 ** min(attempt - 1, 5)))
            await _maybe_await(on_reconnect, f"reconnecting in {delay:.0f}s")
            await self._sleep(delay)

    async def stream_game(
        self,
        game_id: str,
        *,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Stream one game, resynchronizing via gameFull after disconnects."""

        session = self._ensure_session()
        encoded_game = quote(game_id, safe="")
        url = f"{self._base_url}/api/board/game/stream/{encoded_game}"
        attempt = 0

        while True:
            await self._wait_for_rate_limit()
            try:
                context = session.get(
                    url,
                    headers={"Accept": "application/x-ndjson"},
                    timeout=self._stream_timeout(),
                )
                if inspect.isawaitable(context):
                    context = await context
                async with context as response:
                    if response.status < 200 or response.status >= 300:
                        raise await self._response_error(response)
                    attempt = 0
                    async for event in self.iter_ndjson(response):
                        yield event
                        status = self._event_status(event)
                        if status in _TERMINAL_STATUSES:
                            return
            except RateLimitError as exc:
                await _maybe_await(on_reconnect, "rate limited")
                await self._sleep(max(1.0, float(exc.retry_after)))
                continue
            except (aiohttp.ClientError, TimeoutError, OSError):
                await _maybe_await(on_reconnect, "network disconnected")
            except LichessAPIError:
                raise

            attempt += 1
            delay = min(30.0, float(2 ** min(attempt - 1, 5)))
            await _maybe_await(on_reconnect, f"reconnecting in {delay:.0f}s")
            await self._sleep(delay)
