"""Authoritative game-state synchronization tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import chess
import pytest

from chess_client.game import DuplicateMoveError, GameSession, GameState, StateChange
from chess_client.lichess_api import (
    BadRequestError,
    NoticeCallback,
    ResourceNotFoundError,
)
from chess_client.main import GameUIHandler
from chess_client.terminal_ui import TerminalUI


def full_event(
    moves: str = "",
    *,
    status: str = "started",
    initial_fen: str = "startpos",
    winner: str | None = None,
    wtime: int = 60_000,
    btime: int = 60_000,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "type": "gameState",
        "moves": moves,
        "wtime": wtime,
        "btime": btime,
        "winc": 1_000,
        "binc": 1_000,
        "status": status,
    }
    if winner is not None:
        state["winner"] = winner
    return {
        "type": "gameFull",
        "id": "abcd1234",
        "variant": {"key": "standard", "name": "Standard"},
        "clock": {"initial": 60_000, "increment": 1_000},
        "speed": "rapid",
        "perf": {"name": "Rapid"},
        "rated": True,
        "createdAt": 1,
        "white": {"id": "kneel_mortals", "name": "Kneel Mortals", "rating": 1500},
        "black": {"id": "opponent", "name": "Opponent", "rating": 1520},
        "initialFen": initial_fen,
        "state": state,
    }


class FakeGameAPI:
    def __init__(self, reject: bool = False) -> None:
        self.posted: list[str] = []
        self.reject = reject

    async def post_move(self, game_id: str, move_uci: str) -> None:
        self.posted.append(move_uci)
        if self.reject:
            raise BadRequestError("Not a legal move")

    async def stream_game(
        self,
        game_id: str,
        *,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        if False:
            yield {}


def test_move_history_synchronizes_without_duplicates() -> None:
    state = GameState()
    first = state.apply_game_full(full_event(), account_username="kneel_mortals")
    assert first.new_moves == ()
    assert state.history_lines == []

    white_move = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "e2e4",
            "wtime": 59_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "started",
        }
    )
    assert [record.san for record in white_move.new_moves] == ["e4"]

    duplicate = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "e2e4",
            "wtime": 58_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "started",
        }
    )
    assert duplicate.new_moves == ()
    assert state.history_lines == ["1. e4"]


def test_reconnect_full_snapshot_does_not_repeat_moves() -> None:
    state = GameState()
    state.apply_game_full(full_event(), account_username="kneel_mortals")
    state.apply_game_state(
        {
            "type": "gameState",
            "moves": "e2e4",
            "wtime": 59_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "started",
        }
    )

    change = state.apply_game_full(
        full_event("e2e4 e7e5"),
        account_username="kneel_mortals",
    )
    assert change.resynchronized is True
    assert [record.san for record in change.new_moves] == ["e5"]
    assert state.history_lines == ["1. e4     e5"]


def test_custom_initial_fen_is_supported() -> None:
    custom = "8/8/8/8/4k3/8/4K3/7R w - - 0 1"
    state = GameState()
    state.apply_game_full(
        full_event(initial_fen=custom),
        account_username="kneel_mortals",
    )
    change = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "h1h2",
            "wtime": 60_000,
            "btime": 60_000,
            "winc": 0,
            "binc": 0,
            "status": "started",
        }
    )
    assert [record.san for record in change.new_moves] == ["Rh2"]
    assert isinstance(state.board, chess.Board)


def test_clock_is_synchronized_and_interpolated() -> None:
    now = [100.0]
    state = GameState(monotonic=lambda: now[0])
    state.apply_game_full(
        full_event(wtime=60_000, btime=59_000),
        account_username="kneel_mortals",
    )
    now[0] += 2.5
    assert state.remaining_ms(chess.WHITE) == 57_500
    assert state.remaining_ms(chess.BLACK) == 59_000


def test_game_completion_and_result_are_detected() -> None:
    state = GameState()
    state.apply_game_full(full_event(), account_username="kneel_mortals")
    change = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "e2e4 e7e5 f1c4 b8c6 d1h5 g8f6 h5f7",
            "wtime": 40_000,
            "btime": 40_000,
            "winc": 0,
            "binc": 0,
            "status": "mate",
            "winner": "white",
        }
    )
    assert state.is_over is True
    assert change.result == "You won by checkmate."


def test_draw_offer_resignation_and_draw_results_are_detected() -> None:
    state = GameState()
    state.apply_game_full(full_event(), account_username="kneel_mortals")

    offer = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "",
            "wtime": 59_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "started",
            "bdraw": True,
        }
    )
    assert offer.draw_offered_by_opponent is True
    assert state.opponent_draw_offer is True

    resigned = state.apply_game_state(
        {
            "type": "gameState",
            "moves": "",
            "wtime": 59_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "resign",
            "winner": "black",
        }
    )
    assert resigned.result == "Opponent won by resignation."

    drawn = GameState()
    drawn.apply_game_full(full_event(), account_username="kneel_mortals")
    draw_change = drawn.apply_game_state(
        {
            "type": "gameState",
            "moves": "",
            "wtime": 59_000,
            "btime": 60_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "draw",
        }
    )
    assert draw_change.result == "Draw - draw agreement."


class FakeStreamingAPI:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events

    async def stream_game(
        self,
        game_id: str,
        *,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        for event in self.events:
            yield event

    async def post_move(self, game_id: str, move_uci: str) -> None:
        raise NotImplementedError


class FakeLateGameAPI:
    """Answer the first stream attempt with 404, like a fresh challenge."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.attempts = 0

    async def stream_game(
        self,
        game_id: str,
        *,
        on_reconnect: NoticeCallback | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        self.attempts += 1
        if self.attempts == 1:
            raise ResourceNotFoundError("Lichess returned HTTP 404")
        for event in self.events:
            yield event

    async def post_move(self, game_id: str, move_uci: str) -> None:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_game_session_waits_for_a_game_that_is_not_reachable_yet() -> None:
    api = FakeLateGameAPI([full_event()])
    updates: list[dict[str, Any]] = []

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        updates.append(event)

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    session = GameSession(
        api,
        "abcd1234",
        "kneel_mortals",
        on_update=on_update,
        sleep=fake_sleep,
    )

    await session.run()

    assert api.attempts == 2
    assert delays == [1.0]
    assert session.state.initialized


@pytest.mark.asyncio
async def test_terminal_prints_clocks_with_moves_not_periodically(
    capsys: pytest.CaptureFixture[str],
) -> None:
    api = FakeStreamingAPI([])

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        return None

    session = GameSession(api, "abcd1234", "kneel_mortals", on_update=on_update)
    handler = GameUIHandler(TerminalUI(), session)

    full = full_event()
    change = session.state.apply_game_full(
        full,
        account_username="kneel_mortals",
    )
    await handler(full, change)
    capsys.readouterr()

    state_event: dict[str, Any] = {
        "type": "gameState",
        "moves": "e2e4",
        "wtime": 890_000,
        "btime": 900_000,
        "winc": 1_000,
        "binc": 1_000,
        "status": "started",
    }
    change = session.state.apply_game_state(state_event)
    await handler(state_event, change)
    output = capsys.readouterr().out

    assert "1. e4" in output
    assert output.count("Clocks:") == 1


@pytest.mark.asyncio
async def test_game_session_applies_live_stream_events() -> None:
    events: list[dict[str, Any]] = [
        full_event(),
        {
            "type": "gameState",
            "moves": "e2e4 e7e5 f1c4 b8c6 d1h5 g8f6 h5f7",
            "wtime": 40_000,
            "btime": 40_000,
            "winc": 1_000,
            "binc": 1_000,
            "status": "mate",
            "winner": "white",
        },
    ]
    api = FakeStreamingAPI(events)
    updates: list[tuple[dict[str, Any], StateChange]] = []

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        updates.append((event, change))

    session = GameSession(api, "abcd1234", "kneel_mortals", on_update=on_update)
    await session.run()
    assert len(updates) == 2
    assert session.state.history_lines == [
        "1. e4     e5",
        "2. Bc4    Nc6",
        "3. Qh5    Nf6",
        "4. Qxf7#",
    ]
    assert session.state.result_text() == "You won by checkmate."


@pytest.mark.asyncio
async def test_duplicate_submission_is_prevented_while_pending() -> None:
    api = FakeGameAPI()
    state_events: list[tuple[dict[str, Any], StateChange]] = []

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        state_events.append((event, change))

    session = GameSession(api, "abcd1234", "kneel_mortals", on_update=on_update)
    session.state.apply_game_full(full_event(), account_username="kneel_mortals")

    await session.submit_move("e4")
    with pytest.raises(DuplicateMoveError):
        await session.submit_move("e4")
    assert api.posted == ["e2e4"]


@pytest.mark.asyncio
async def test_rejected_move_clears_pending_state() -> None:
    api = FakeGameAPI(reject=True)

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        return None

    session = GameSession(api, "abcd1234", "kneel_mortals", on_update=on_update)
    session.state.apply_game_full(full_event(), account_username="kneel_mortals")
    with pytest.raises(BadRequestError):
        await session.submit_move("e4")
    assert session.pending_move is None
