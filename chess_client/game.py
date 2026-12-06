"""Authoritative game state, move parsing, and live game session handling."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

import chess

from .lichess_api import BadRequestError, GameClient, ResourceNotFoundError


class InvalidMoveError(ValueError):
    """Raised when user input is not a legal move in the current position."""


class DuplicateMoveError(RuntimeError):
    """Raised when a move is submitted while the same move is pending."""


class GameStateError(RuntimeError):
    """Raised when a server state event cannot be synchronized safely."""


class NotYourTurnError(RuntimeError):
    """Raised when the local user attempts to move out of turn."""


class GameFinishedError(RuntimeError):
    """Raised when a command requires an active game."""


@dataclass(frozen=True, slots=True)
class MoveRecord:
    ply: int
    color: chess.Color
    san: str
    uci: str


class MoveParser:
    """Parse SAN and UCI input against an authoritative python-chess board."""

    @staticmethod
    def parse(board: chess.Board, text: str) -> chess.Move:
        cleaned = text.strip()
        if not cleaned:
            raise InvalidMoveError("Enter a move in SAN or UCI notation.")

        is_uci = (
            len(cleaned) in {4, 5}
            and all(char in "abcdefgh12345678qrbn" for char in cleaned)
            and cleaned[0] in "abcdefgh"
            and cleaned[1] in "12345678"
            and cleaned[2] in "abcdefgh"
            and cleaned[3] in "12345678"
            and (len(cleaned) == 4 or cleaned[4] in "qrbn")
        )

        try:
            move = chess.Move.from_uci(cleaned) if is_uci else board.parse_san(cleaned)
        except (ValueError, chess.IllegalMoveError, chess.AmbiguousMoveError) as exc:
            raise InvalidMoveError(
                f"Illegal move {cleaned!r}. Enter SAN (for example Nf3) "
                "or UCI (for example g1f3)."
            ) from exc

        if move not in board.legal_moves:
            raise InvalidMoveError(f"Illegal move {cleaned!r}.")
        return move


@dataclass(frozen=True, slots=True)
class StateChange:
    """The externally visible changes produced by one server state event."""

    new_moves: tuple[MoveRecord, ...] = ()
    full_snapshot: bool = False
    resynchronized: bool = False
    status: str = "started"
    result: str | None = None
    draw_offered_by_opponent: bool = False
    draw_offer_cleared: bool = False


class GameState:
    """One local, authoritative chess state synchronized from Lichess."""

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic
        self.board = chess.Board()
        self.initial_fen = chess.STARTING_FEN
        self.initialized = False
        self.game_id = ""
        self.variant = "standard"
        self.perf = "Unknown"
        self.rated = False
        self.my_color: chess.Color = chess.WHITE
        self.opponent_name = "Unknown"
        self.opponent_rating: int | None = None
        self.status = "created"
        self.winner: chess.Color | None = None
        self.white_time_ms = 0
        self.black_time_ms = 0
        self.white_increment_ms = 0
        self.black_increment_ms = 0
        self.clock_initial_ms = 0
        self.clock_increment_ms = 0
        self.clock_updated_at = self._monotonic()
        self.records: list[MoveRecord] = []
        self.server_moves: list[str] = []
        self.draw_offer_by: chess.Color | None = None

    @property
    def is_over(self) -> bool:
        return self.status in {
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

    @property
    def current_turn(self) -> chess.Color | None:
        if self.status != "started" or self.is_over:
            return None
        return self.board.turn

    @property
    def is_my_turn(self) -> bool:
        return self.current_turn == self.my_color

    @property
    def time_control_label(self) -> str:
        initial_minutes = self.clock_initial_ms / 60_000
        increment_seconds = self.clock_increment_ms / 1000
        if initial_minutes.is_integer():
            initial_text = str(int(initial_minutes))
        else:
            initial_text = f"{initial_minutes:g}"
        if increment_seconds.is_integer():
            increment_text = str(int(increment_seconds))
        else:
            increment_text = f"{increment_seconds:g}"
        return f"{initial_text}+{increment_text}"

    @property
    def history_lines(self) -> list[str]:
        lines: list[str] = []
        for index in range(0, len(self.records), 2):
            number = index // 2 + 1
            white_san = self.records[index].san
            black_san = (
                self.records[index + 1].san if index + 1 < len(self.records) else ""
            )
            lines.append(f"{number}. {white_san:<7}{black_san}".rstrip())
        return lines

    def remaining_ms(
        self,
        color: chess.Color,
        *,
        now: float | None = None,
    ) -> int:
        base = self.white_time_ms if color == chess.WHITE else self.black_time_ms
        if self.status == "started" and self.current_turn == color:
            elapsed_ms = max(
                0.0, (self._monotonic() if now is None else now) - self.clock_updated_at
            )
            return max(0, int(base - elapsed_ms * 1000))
        return max(0, int(base))

    def increment_ms(self, color: chess.Color) -> int:
        return (
            self.white_increment_ms if color == chess.WHITE else self.black_increment_ms
        )

    @staticmethod
    def _initial_board(initial_fen: str) -> tuple[chess.Board, str]:
        cleaned = initial_fen.strip()
        if not cleaned or cleaned.casefold() == "startpos":
            return chess.Board(), chess.STARTING_FEN
        try:
            board = chess.Board(cleaned)
        except ValueError as exc:
            raise GameStateError("Lichess supplied an invalid initial FEN.") from exc
        return board, board.fen()

    def _rebuild_board(
        self,
        board: chess.Board,
        uci_moves: list[str],
    ) -> tuple[chess.Board, list[MoveRecord]]:
        rebuilt = board.copy(stack=False)
        records: list[MoveRecord] = []
        for ply, uci in enumerate(uci_moves, start=1):
            try:
                move = chess.Move.from_uci(uci)
            except ValueError as exc:
                raise GameStateError(
                    f"Server supplied invalid UCI move {uci!r}."
                ) from exc
            if move not in rebuilt.legal_moves:
                raise GameStateError(f"Server supplied illegal move {uci!r}.")
            color = rebuilt.turn
            san = rebuilt.san(move)
            rebuilt.push(move)
            records.append(MoveRecord(ply=ply, color=color, san=san, uci=move.uci()))
        return rebuilt, records

    @staticmethod
    def _common_prefix(left: list[str], right: list[str]) -> int:
        count = 0
        for left_move, right_move in zip(left, right, strict=False):
            if left_move != right_move:
                break
            count += 1
        return count

    def _apply_snapshot(
        self, snapshot: dict[str, Any]
    ) -> tuple[tuple[MoveRecord, ...], bool]:
        moves_text = snapshot.get("moves", "")
        if not isinstance(moves_text, str):
            raise GameStateError("Lichess supplied invalid move history.")
        server_moves = moves_text.split()

        old_moves = self.server_moves
        common = self._common_prefix(old_moves, server_moves)
        extends_old = common == len(old_moves) and len(server_moves) >= len(old_moves)

        # Always rebuild from the original position so reconnect snapshots and
        # custom FEN starts remain authoritative rather than cumulative.
        initial_board, _ = self._initial_board(self.initial_fen)
        rebuilt, records = self._rebuild_board(initial_board, server_moves)

        if extends_old:
            new_records = tuple(records[len(old_moves) :])
        elif server_moves == old_moves:
            new_records = ()
        else:
            new_records = tuple(records[common:])

        self.board = rebuilt
        self.records = records
        self.server_moves = server_moves
        return new_records, extends_old

    def _read_clock(self, snapshot: dict[str, Any]) -> None:
        try:
            self.white_time_ms = int(snapshot.get("wtime", self.white_time_ms))
            self.black_time_ms = int(snapshot.get("btime", self.black_time_ms))
            self.white_increment_ms = int(snapshot.get("winc", self.white_increment_ms))
            self.black_increment_ms = int(snapshot.get("binc", self.black_increment_ms))
        except (TypeError, ValueError) as exc:
            raise GameStateError("Lichess supplied invalid clock values.") from exc
        if (
            min(
                self.white_time_ms,
                self.black_time_ms,
                self.white_increment_ms,
                self.black_increment_ms,
            )
            < 0
        ):
            raise GameStateError("Lichess supplied negative clock values.")
        self.clock_updated_at = self._monotonic()

    def _read_status(self, snapshot: dict[str, Any]) -> None:
        status = snapshot.get("status")
        if not isinstance(status, str):
            raise GameStateError("Lichess supplied no game status.")
        self.status = status
        winner = snapshot.get("winner")
        if winner == "white":
            self.winner = chess.WHITE
        elif winner == "black":
            self.winner = chess.BLACK
        else:
            self.winner = None

        white_offer = snapshot.get("wdraw") is True
        black_offer = snapshot.get("bdraw") is True
        if white_offer and not black_offer:
            self.draw_offer_by = chess.WHITE
        elif black_offer and not white_offer:
            self.draw_offer_by = chess.BLACK
        else:
            self.draw_offer_by = None

    @property
    def opponent_draw_offer(self) -> bool:
        return self.draw_offer_by is not None and self.draw_offer_by != self.my_color

    def result_text(self) -> str | None:
        if not self.is_over:
            return None
        reasons = {
            "aborted": "aborted",
            "mate": "checkmate",
            "resign": "resignation",
            "stalemate": "stalemate",
            "timeout": "time forfeiture",
            "draw": "draw agreement",
            "outoftime": "time forfeiture",
            "cheat": "cheating detection",
            "noStart": "not started",
            "unknownFinish": "unknown finish",
            "insufficientMaterialClaim": "insufficient material",
            "variantEnd": "variant end",
        }
        reason = reasons.get(self.status, self.status)
        if self.status == "aborted":
            return "Game aborted."
        if self.winner is None:
            return f"Draw - {reason}."
        if self.winner == self.my_color:
            return f"You won by {reason}."
        return f"Opponent won by {reason}."

    def apply_game_full(
        self,
        event: dict[str, Any],
        *,
        account_username: str,
    ) -> StateChange:
        """Apply the first full event or a post-reconnection full snapshot."""

        if event.get("type") != "gameFull":
            raise GameStateError("Expected a gameFull event.")
        was_initialized = self.initialized

        game_id = event.get("id")
        if not isinstance(game_id, str) or not game_id:
            raise GameStateError("gameFull did not include a game id.")

        initial_fen = event.get("initialFen", "startpos")
        if not isinstance(initial_fen, str):
            raise GameStateError("gameFull did not include a valid initial FEN.")
        initial_board, normalized_fen = self._initial_board(initial_fen)

        white = cast("dict[str, Any]", event.get("white") or {})
        black = cast("dict[str, Any]", event.get("black") or {})
        white_id = white.get("id")
        black_id = black.get("id")
        if not isinstance(white_id, str) or not isinstance(black_id, str):
            raise GameStateError("gameFull did not include both player ids.")

        account = account_username.casefold()
        white_is_me = white_id.casefold() == account
        black_is_me = black_id.casefold() == account
        if white_is_me == black_is_me:
            raise GameStateError(
                "Could not determine the authenticated player's color."
            )

        self.game_id = game_id
        self.initial_fen = normalized_fen
        self.my_color = chess.WHITE if white_is_me else chess.BLACK
        opponent = black if white_is_me else white
        self.opponent_name = str(
            opponent.get("name") or opponent.get("id") or "Unknown"
        )
        rating = opponent.get("rating")
        self.opponent_rating = int(rating) if isinstance(rating, (int, float)) else None
        variant = cast("dict[str, Any]", event.get("variant") or {})
        self.variant = str(variant.get("key") or "standard")
        perf = cast("dict[str, Any]", event.get("perf") or {})
        self.perf = str(perf.get("name") or event.get("speed") or "Unknown")
        self.rated = bool(event.get("rated", False))

        clock = cast("dict[str, Any]", event.get("clock") or {})
        try:
            self.clock_initial_ms = int(clock.get("initial", 0))
            self.clock_increment_ms = int(clock.get("increment", 0))
        except (TypeError, ValueError) as exc:
            raise GameStateError(
                "gameFull did not include valid clock values."
            ) from exc

        state = cast("dict[str, Any] | None", event.get("state"))
        if not isinstance(state, dict):
            raise GameStateError("gameFull did not include a game state.")
        self._read_clock(state)
        self._read_status(state)

        # Keep the old move list until _apply_snapshot has compared it with
        # the authoritative server list, which prevents duplicate updates.
        self.board = initial_board
        new_records, _ = self._apply_snapshot(state)
        self.initialized = True

        if not was_initialized:
            # The initial UI displays the full history once, not as new moves.
            new_records = ()

        return StateChange(
            new_moves=new_records,
            full_snapshot=True,
            resynchronized=was_initialized,
            status=self.status,
            result=self.result_text(),
            draw_offered_by_opponent=self.opponent_draw_offer,
            draw_offer_cleared=False,
        )

    def apply_game_state(self, event: dict[str, Any]) -> StateChange:
        """Apply an incremental gameState event and return visible changes."""

        if not self.initialized:
            raise GameStateError("Received gameState before gameFull.")
        previous_opponent_offer = self.opponent_draw_offer

        new_records, _ = self._apply_snapshot(event)
        self._read_clock(event)
        self._read_status(event)

        return StateChange(
            new_moves=new_records,
            full_snapshot=False,
            resynchronized=False,
            status=self.status,
            result=self.result_text(),
            draw_offered_by_opponent=self.opponent_draw_offer,
            draw_offer_cleared=previous_opponent_offer and not self.opponent_draw_offer,
        )


UpdateCallback = Callable[[dict[str, Any], StateChange], Awaitable[None]]


class GameSession:
    """Coordinate one Lichess game stream, local state, and move submission."""

    def __init__(
        self,
        api: GameClient,
        game_id: str,
        account_username: str,
        *,
        on_update: UpdateCallback,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.api = api
        self.game_id = game_id
        self.account_username = account_username
        self.state = GameState()
        self._on_update = on_update
        self._sleep = sleep
        self._pending_move: chess.Move | None = None

    @property
    def pending_move(self) -> chess.Move | None:
        return self._pending_move

    async def run(self) -> None:
        """Consume the game stream until the game ends."""

        async def notice(message: str) -> None:
            await self._on_update({"type": "notice", "message": message}, StateChange())

        attempts = 0
        while True:
            try:
                async for event in self.api.stream_game(
                    self.game_id, on_reconnect=notice
                ):
                    event_type = event.get("type")
                    if event_type == "gameFull":
                        change = self.state.apply_game_full(
                            event,
                            account_username=self.account_username,
                        )
                    elif event_type == "gameState":
                        change = self.state.apply_game_state(event)
                    else:
                        continue

                    if self._pending_move is not None:
                        if self._pending_move.uci() in self.state.server_moves:
                            self._pending_move = None
                        elif event_type == "gameFull":
                            # A fresh full snapshot is authoritative. If the
                            # pending move is absent, the server did not
                            # apply it.
                            self._pending_move = None

                    await self._on_update(event, change)
                    if self.state.is_over:
                        return
                return
            except ResourceNotFoundError:
                # A game that was just accepted may not be reachable yet.
                attempts += 1
                if attempts > 5:
                    raise
                await self._sleep(1.0)

    async def submit_move(self, text: str) -> chess.Move:
        """Validate and submit a move, updating history only on stream state."""

        if not self.state.initialized:
            raise GameFinishedError("The game state is not ready yet.")
        if self.state.is_over:
            raise GameFinishedError("The game is already over.")
        if not self.state.is_my_turn:
            raise NotYourTurnError("It is not your turn.")
        if self._pending_move is not None:
            raise DuplicateMoveError(
                f"Move {self._pending_move.uci()} is still awaiting "
                "server confirmation."
            )

        move = MoveParser.parse(self.state.board, text)
        self._pending_move = move
        try:
            await self.api.post_move(self.game_id, move.uci())
        except BadRequestError:
            self._pending_move = None
            raise
        return move
