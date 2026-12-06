"""Direct username challenges using the official Lichess challenge API.

The official flow is:

1. Open the global event stream so that the acceptance event is not missed.
2. `POST /api/challenge/{username}` with `keepAliveStream=true`. The response
   is NDJSON: the challenge object, then `{"done":"accepted"}` (or
   `"declined"` / `"canceled"`) once the opponent answers.
3. The game id is the challenge id, so the game stream can start as soon as
   the challenge is accepted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, cast

from .config import MAX_CHALLENGE_INCREMENT_SECONDS, MatchmakingConfig
from .lichess_api import ChallengeClient, LichessAPIError, ResourceNotFoundError
from .matchmaking import AcceptedGame, parse_accepted_game

NoticeCallback = Callable[[str], Awaitable[None] | None]


class ChallengeError(RuntimeError):
    """Raised when a direct challenge cannot be completed."""


class ChallengeManager:
    """Keep one direct challenge alive and detect its acceptance."""

    def __init__(
        self,
        api: ChallengeClient,
        *,
        account_username: str,
        notice: NoticeCallback | None = None,
    ) -> None:
        self.api = api
        self.account_username = account_username
        self._notice = notice
        self._lock = asyncio.Lock()
        self._active = False
        self._event_task: asyncio.Task[None] | None = None
        self._challenge_task: asyncio.Task[None] | None = None
        self._event_connected = asyncio.Event()
        self._game_found = asyncio.Event()
        self._failure = asyncio.Event()
        self._failure_error: Exception | None = None
        self._accepted: AcceptedGame | None = None
        self._challenge_id: str | None = None
        self._challenge_payload: dict[str, Any] | None = None
        self._target_username = ""
        self._cancelled = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def challenge_id(self) -> str | None:
        return self._challenge_id

    @property
    def target_username(self) -> str:
        return self._target_username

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

    def _accepted_from_payload(self) -> AcceptedGame | None:
        """Build an accepted-game record from the official challenge object."""

        payload = self._challenge_payload
        if payload is None:
            return None
        challenge_id = payload.get("id")
        if not isinstance(challenge_id, str) or not challenge_id:
            return None
        destination = cast("dict[str, Any]", payload.get("destUser") or {})
        opponent_name = str(
            destination.get("id") or destination.get("name") or self._target_username
        )
        rating = destination.get("rating")
        opponent_rating = int(rating) if isinstance(rating, (int, float)) else None
        color = str(payload.get("finalColor", "")).casefold()
        if color not in {"white", "black"}:
            color = "unknown"
        perf_data = cast("dict[str, Any]", payload.get("perf") or {})
        perf = str(perf_data.get("name") or payload.get("speed") or "Unknown")
        return AcceptedGame(
            game_id=challenge_id,
            color=color,
            opponent_name=opponent_name,
            opponent_rating=opponent_rating,
            perf=perf,
            rated=bool(payload.get("rated", False)),
        )

    def _event_matches_challenge(self, event: dict[str, Any]) -> bool:
        """Return True when a challenge event refers to this challenge."""

        challenge = cast("dict[str, Any] | None", event.get("challenge"))
        if not isinstance(challenge, dict):
            return False
        event_id = challenge.get("id")
        if self._challenge_id:
            return event_id == self._challenge_id
        challenger = cast("dict[str, Any]", challenge.get("challenger") or {})
        destination = cast("dict[str, Any]", challenge.get("destUser") or {})
        challenger_id = str(challenger.get("id", "")).casefold()
        destination_id = str(destination.get("id", "")).casefold()
        return (
            challenger_id == self.account_username.casefold()
            and destination_id == self._target_username.casefold()
        )

    def _record_challenge_payload(self, payload: dict[str, Any]) -> None:
        challenge_id = payload.get("id")
        if isinstance(challenge_id, str) and challenge_id:
            self._challenge_id = challenge_id
            self._challenge_payload = payload

    async def _consume_events(self) -> None:
        """Watch the global event stream for the acceptance of this challenge."""

        async for event in self.api.stream_events(
            on_connect=self._on_event_connected,
            on_reconnect=self._on_event_reconnect,
        ):
            event_type = event.get("type")

            if event_type == "gameStart":
                accepted = parse_accepted_game(event)
                if accepted is None:
                    continue
                if self._challenge_id and accepted.game_id != self._challenge_id:
                    continue
                if (
                    not self._challenge_id
                    and accepted.opponent_name.casefold()
                    != self._target_username.casefold()
                ):
                    continue
                self._accepted = accepted
                self._game_found.set()
                return

            if event_type == "challengeDeclined" and self._event_matches_challenge(
                event
            ):
                challenge = cast("dict[str, Any]", event.get("challenge") or {})
                reason = challenge.get("declineReason")
                detail = f": {reason}" if isinstance(reason, str) and reason else ""
                self._failure_error = ChallengeError(
                    f"{self._target_username} declined the challenge{detail}"
                )
                self._failure.set()
                return

            if event_type == "challengeCanceled" and self._event_matches_challenge(
                event
            ):
                self._failure_error = ChallengeError("The challenge was canceled.")
                self._failure.set()
                return

    async def _run_challenge(self, config: MatchmakingConfig) -> None:
        """Create the challenge and wait for the opponent's answer."""

        try:
            async with self.api.create_challenge(
                self._target_username,
                initial_minutes=config.initial_minutes,
                increment_seconds=config.increment_seconds,
                rated=config.rated,
            ) as response:
                await self._notify(
                    f"Challenge sent to {self._target_username}. "
                    "Waiting for acceptance..."
                )
                async for event in self.api.iter_ndjson(response):
                    if isinstance(event.get("id"), str):
                        self._record_challenge_payload(event)

                    done = event.get("done")
                    if done == "accepted":
                        accepted = self._accepted_from_payload()
                        if accepted is not None:
                            self._accepted = accepted
                            self._game_found.set()
                        return
                    if done in {"declined", "canceled"}:
                        self._failure_error = ChallengeError(
                            f"The challenge was {done}."
                        )
                        self._failure.set()
                        return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is reported
            if not self._game_found.is_set() and not self._cancelled:
                self._failure_error = exc
                self._failure.set()
            return

        if not self._game_found.is_set() and not self._cancelled:
            self._failure_error = ChallengeError(
                "The challenge ended before it was accepted."
            )
            self._failure.set()

    async def start(
        self,
        username: str,
        config: MatchmakingConfig,
    ) -> None:
        """Open the event stream, then create exactly one direct challenge."""

        async with self._lock:
            if self._active:
                raise ChallengeError("A challenge request is already active.")
            if config.increment_seconds > MAX_CHALLENGE_INCREMENT_SECONDS:
                raise ChallengeError(
                    "Direct challenges support an increment of at most "
                    f"{MAX_CHALLENGE_INCREMENT_SECONDS} seconds."
                )

            self._active = True
            self._cancelled = False
            self._event_connected.clear()
            self._game_found.clear()
            self._failure.clear()
            self._failure_error = None
            self._accepted = None
            self._challenge_id = None
            self._challenge_payload = None
            self._target_username = username

            self._event_task = asyncio.create_task(
                self._consume_events(),
                name="lichess-challenge-event-stream",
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
                await self._stop_tasks()
                raise ChallengeError(
                    "Timed out while opening the Lichess event stream."
                )
            if self._event_task in done and not (
                self._game_found.is_set() or self._failure.is_set()
            ):
                await self._event_task
                await self._stop_tasks()
                raise ChallengeError("The Lichess event stream stopped unexpectedly.")
            if self._failure.is_set():
                return

            self._challenge_task = asyncio.create_task(
                self._run_challenge(config),
                name="lichess-direct-challenge",
            )

    async def wait_for_game(self) -> AcceptedGame:
        """Wait until the challenged user accepts or the challenge fails."""

        failure_task = asyncio.create_task(self._failure.wait())
        game_task = asyncio.create_task(self._game_found.wait())
        try:
            await asyncio.wait(
                {failure_task, game_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._failure.is_set():
                if self._failure_error is not None:
                    raise self._failure_error
                raise ChallengeError("The challenge ended without a game.")
            if self._accepted is None:
                raise ChallengeError("The challenge ended without a game.")
            return self._accepted
        finally:
            for task in (failure_task, game_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(failure_task, game_task, return_exceptions=True)

    async def _stop_tasks(self) -> None:
        current = asyncio.current_task()
        pending = [
            task
            for task in (self._challenge_task, self._event_task)
            if task is not None and task is not current and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._challenge_task = None
        self._event_task = None

    async def cancel(self) -> None:
        """Cancel an unaccepted challenge and close all background streams."""

        self._cancelled = True
        self._active = False
        self._failure_error = ChallengeError("Challenge cancelled.")
        self._failure.set()

        if self._challenge_id and self._accepted is None:
            try:
                await self.api.cancel_challenge(self._challenge_id)
            except ResourceNotFoundError:
                pass
            except LichessAPIError as exc:
                await self._notify(f"Could not cancel the challenge: {exc}")

        await self._stop_tasks()

    async def stop(self) -> None:
        """Stop the background streams after the challenge has been accepted."""

        self._active = False
        await self._stop_tasks()
