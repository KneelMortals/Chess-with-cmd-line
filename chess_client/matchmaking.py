"""Random real-time matchmaking using the official Lichess Board API."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

from .config import MatchmakingConfig
from .lichess_api import SeekClient


class MatchmakingError(RuntimeError):
    """Raised when a seek cannot be completed."""


@dataclass(frozen=True, slots=True)
class AcceptedGame:
    game_id: str
    color: str
    opponent_name: str
    opponent_rating: int | None
    perf: str
    rated: bool


NoticeCallback = Callable[[str], Awaitable[None] | None]


def parse_accepted_game(event: dict[str, Any]) -> AcceptedGame | None:
    """Convert a Lichess gameStart event into the local accepted-game record."""

    game = cast("dict[str, Any] | None", event.get("game"))
    if not isinstance(game, dict):
        return None
    game_id = game.get("gameId") or game.get("id")
    if not isinstance(game_id, str) or not game_id:
        return None
    color = str(game.get("color", "")).casefold()
    if color not in {"white", "black"}:
        # Some event variants omit color; the authoritative gameFull event
        # later determines it from the two player ids.
        color = "unknown"
    opponent = cast("dict[str, Any]", game.get("opponent") or {})
    opponent_name = str(opponent.get("username") or opponent.get("id") or "Unknown")
    rating = opponent.get("rating")
    opponent_rating = int(rating) if isinstance(rating, (int, float)) else None
    perf = str(game.get("perf") or game.get("speed") or "Unknown")
    return AcceptedGame(
        game_id=game_id,
        color=color,
        opponent_name=opponent_name,
        opponent_rating=opponent_rating,
        perf=perf,
        rated=bool(game.get("rated", False)),
    )


class MatchmakingManager:
    """Coordinate the global event stream and one long-lived random seek."""

    def __init__(
        self,
        api: SeekClient,
        *,
        notice: NoticeCallback | None = None,
    ) -> None:
        self.api = api
        self._notice = notice
        self._lock = asyncio.Lock()
        self._active = False
        self._accept_new_games = False
        self._event_task: asyncio.Task[None] | None = None
        self._seek_task: asyncio.Task[None] | None = None
        self._event_connected = asyncio.Event()
        self._game_found = asyncio.Event()
        self._failure = asyncio.Event()
        self._failure_error: Exception | None = None
        self._accepted: AcceptedGame | None = None
        self._baseline_game_ids: set[str] = set()
        self._seen_game_ids: set[str] = set()
        self._cancelled = False

    @property
    def active(self) -> bool:
        return self._active

    async def _notify(self, message: str) -> None:
        if self._notice is None:
            return
        result = self._notice(message)
        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
            await result

    async def _on_event_connected(self) -> None:
        self._event_connected.set()

    async def _on_event_reconnect(self, message: str) -> None:
        await self._notify(f"Event stream: {message}.")

    def _parse_game_start(self, event: dict[str, Any]) -> AcceptedGame | None:
        return parse_accepted_game(event)

    async def _consume_events(self) -> None:
        async for event in self.api.stream_events(
            on_connect=self._on_event_connected,
            on_reconnect=self._on_event_reconnect,
        ):
            if event.get("type") != "gameStart":
                continue
            accepted = self._parse_game_start(event)
            if accepted is None:
                continue
            if accepted.game_id in self._seen_game_ids:
                continue
            self._seen_game_ids.add(accepted.game_id)

            if not self._accept_new_games:
                self._baseline_game_ids.add(accepted.game_id)
                continue

            self._accepted = accepted
            self._game_found.set()
            return

    async def _run_seek(self, config: MatchmakingConfig) -> None:
        try:
            async with self.api.create_seek(
                initial_minutes=config.initial_minutes,
                increment_seconds=config.increment_seconds,
                rated=config.rated,
            ) as response:
                # The seek endpoint sends periodic blank keep-alive lines. Read
                # them until Lichess closes the stream after pairing or expiry.
                async for _ in response.content.iter_any():
                    pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report every seek failure
            if not self._game_found.is_set():
                self._failure_error = exc
                self._failure.set()
            return

        # A paired seek closes immediately; allow the parallel event stream a
        # brief moment to deliver gameStart before reporting an expired seek.
        await asyncio.sleep(2)
        if not self._game_found.is_set() and not self._cancelled:
            self._failure_error = MatchmakingError(
                "The seek ended before an opponent joined."
            )
            self._failure.set()

    async def start(self, config: MatchmakingConfig) -> None:
        """Open the event stream first, then create exactly one seek."""

        async with self._lock:
            if self._active:
                raise MatchmakingError("A matchmaking request is already active.")

            self._active = True
            self._cancelled = False
            self._accept_new_games = False
            self._event_connected.clear()
            self._game_found.clear()
            self._failure.clear()
            self._failure_error = None
            self._accepted = None
            self._baseline_game_ids.clear()
            self._seen_game_ids.clear()

            self._event_task = asyncio.create_task(
                self._consume_events(),
                name="lichess-event-stream",
            )

            connect_task = asyncio.create_task(self._event_connected.wait())
            done, _ = await asyncio.wait(
                {connect_task, self._event_task},
                timeout=15,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not connect_task.done():
                connect_task.cancel()
                await asyncio.gather(connect_task, return_exceptions=True)
                if not self._event_task.done():
                    self._event_task.cancel()
                await asyncio.gather(self._event_task, return_exceptions=True)
                raise MatchmakingError(
                    "Timed out while opening the Lichess event stream."
                )
            if self._event_task in done:
                # Propagate an authentication or other immediate stream failure.
                await self._event_task
                raise MatchmakingError("The Lichess event stream stopped unexpectedly.")

            # Let initial current-game events become the baseline. Only games
            # started after this point can be the random seek we created.
            await asyncio.sleep(0.75)
            self._accept_new_games = True

            self._seek_task = asyncio.create_task(
                self._run_seek(config),
                name="lichess-random-seek",
            )

    async def wait_for_game(self) -> AcceptedGame:
        """Wait until a human opponent accepts or matchmaking fails."""

        failure_task = asyncio.create_task(self._failure.wait())
        game_task = asyncio.create_task(self._game_found.wait())
        try:
            _done, _ = await asyncio.wait(
                {failure_task, game_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._failure.is_set():
                if self._failure_error is not None:
                    raise self._failure_error
                raise MatchmakingError("Matchmaking ended without a game.")
            if self._accepted is None:
                raise MatchmakingError("Matchmaking ended without a game.")
            return self._accepted
        finally:
            for task in (failure_task, game_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(failure_task, game_task, return_exceptions=True)

    async def cancel(self) -> None:
        """Cancel matchmaking and close the seek connection cleanly."""

        self._cancelled = True
        self._accept_new_games = False
        self._active = False
        self._failure_error = MatchmakingError("Matchmaking cancelled.")
        self._failure.set()

        current = asyncio.current_task()
        for task in (self._seek_task, self._event_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        pending = [
            task
            for task in (self._seek_task, self._event_task)
            if task is not None and task is not current
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._seek_task = None
        self._event_task = None

    async def stop(self) -> None:
        """Stop background streams after a game has been accepted."""

        self._active = False
        current = asyncio.current_task()
        pending = [
            task
            for task in (self._seek_task, self._event_task)
            if task is not None and task is not current and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._seek_task = None
        self._event_task = None
