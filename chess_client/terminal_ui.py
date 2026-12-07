"""Text-only terminal rendering and non-blocking line input."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
from typing import Any, cast

import chess

from .config import EXPECTED_USERNAME
from .game import GameState

# How often the Windows console is checked for new characters.
_POLL_INTERVAL_SECONDS = 0.03


class TerminalInput:
    """Read complete lines without blocking the asyncio event loop.

    Unix terminals support file-descriptor readiness callbacks, so input can
    arrive while API streams and clock interpolation continue to run. A
    Windows console offers no equivalent callback, so it is polled instead.
    Every other configuration reads whole lines on a background thread.
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._buffer = bytearray()
        self._fd: int | None = None
        self._old_blocking: bool | None = None
        self._mode = "unstarted"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._interrupt = False
        self._console_task: asyncio.Task[None] | None = None
        self._msvcrt: Any = None

    # -- lifecycle ---------------------------------------------------

    def start(self) -> None:
        """Begin reading input with the best method this platform offers."""

        if self._mode != "unstarted":
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

        if self._start_fd_reader():
            self._mode = "fd"
            return
        if self._loop is not None and self._start_console_reader():
            self._mode = "console"
            self._console_task = asyncio.create_task(
                self._console_loop(),
                name="terminal-input",
            )
            return
        if self._loop is not None and self._start_thread_reader():
            self._mode = "thread"
            return
        self._mode = "none"

    def close(self) -> None:
        """Stop reading input and release the terminal."""

        self._stop.set()
        if self._console_task is not None and not self._console_task.done():
            self._console_task.cancel()
        if self._mode == "fd" and self._fd is not None:
            with contextlib.suppress(RuntimeError, OSError):
                asyncio.get_running_loop().remove_reader(self._fd)
        self._mode = "closed"
        self._restore_fd()

    async def next_line(self) -> str | None:
        """Wait for the next line of input, or None once input ends."""

        if self._mode == "unstarted":
            self.start()
        line = await self._queue.get()
        if self._interrupt:
            self._interrupt = False
            raise KeyboardInterrupt
        return line

    # -- Unix file-descriptor reader ---------------------------------

    def _start_fd_reader(self) -> bool:
        """Use readiness callbacks, which Unix terminals provide."""

        # `os.get_blocking` and `os.set_blocking` are not declared on every
        # platform, so they are looked up by name. On Windows they only work
        # for pipes, so a console handle raises and the reader is skipped.
        get_blocking = cast("Any", getattr(os, "get_blocking", None))
        set_blocking = cast("Any", getattr(os, "set_blocking", None))
        if get_blocking is None or set_blocking is None:
            return False

        try:
            fd = sys.stdin.fileno()
            old_blocking = get_blocking(fd)
            set_blocking(fd, False)
        except (AttributeError, OSError, NotImplementedError, ValueError):
            self._restore_fd()
            return False

        self._fd = fd
        self._old_blocking = old_blocking
        try:
            asyncio.get_running_loop().add_reader(fd, self._read_ready)
        except (AttributeError, NotImplementedError, RuntimeError, ValueError):
            self._restore_fd()
            return False
        return True

    def _restore_fd(self) -> None:
        if self._fd is not None and self._old_blocking is not None:
            set_blocking = cast("Any", getattr(os, "set_blocking", None))
            if set_blocking is not None:
                with contextlib.suppress(OSError):
                    set_blocking(self._fd, self._old_blocking)
        self._fd = None
        self._old_blocking = None

    def _read_ready(self) -> None:
        if self._fd is None:
            return
        try:
            data = os.read(self._fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            self.close()
            self._queue.put_nowait(None)
            return

        if not data:
            self.close()
            self._queue.put_nowait(None)
            return

        self._buffer.extend(data)
        while b"\n" in self._buffer:
            raw, _, remainder = self._buffer.partition(b"\n")
            self._buffer = bytearray(remainder)
            line = raw.rstrip(b"\r").decode("utf-8", errors="replace")
            self._queue.put_nowait(line)

    # -- Windows console reader --------------------------------------

    def _start_console_reader(self) -> bool:
        """Poll the Windows console, which has no readiness callback."""

        if os.name != "nt":
            return False
        try:
            import msvcrt
        except ImportError:
            return False
        if not sys.stdin.isatty():
            return False
        self._msvcrt = msvcrt
        return True

    async def _console_loop(self) -> None:
        """Turn console characters into complete lines."""

        msvcrt = self._msvcrt
        characters: list[str] = []
        while True:
            if not msvcrt.kbhit():
                await asyncio.sleep(_POLL_INTERVAL_SECONDS)
                continue

            try:
                character = msvcrt.getwch()
            except KeyboardInterrupt:
                self._interrupt = True
                self._queue.put_nowait("")
                return
            if character in ("\x00", "\xe0"):
                # A function or arrow key: two characters, both discarded.
                with contextlib.suppress(EOFError, OSError):
                    msvcrt.getwch()
                continue
            if character == "\x03":
                self._interrupt = True
                self._queue.put_nowait("")
                return
            if character == "\x08":
                if characters:
                    characters.pop()
                continue
            if character in ("\r", "\n"):
                self._queue.put_nowait("".join(characters))
                characters.clear()
                continue
            characters.append(character)

    # -- background thread reader ------------------------------------

    def _start_thread_reader(self) -> bool:
        """Read whole lines on a background thread."""

        self._stop.clear()
        thread = threading.Thread(
            target=self._thread_reader,
            name="terminal-input",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return True

    def _thread_reader(self) -> None:
        while not self._stop.is_set():
            try:
                line = sys.stdin.readline()
            except (OSError, ValueError):
                line = ""
            if line == "":
                # Standard input reached end of file.
                if not self._stop.is_set():
                    self._submit(None)
                return
            self._submit(line.rstrip("\r\n"))

    def _submit(self, value: str | None) -> None:
        """Hand a line to the event loop from the reader thread."""

        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._queue.put_nowait, value)


class TerminalUI:
    """Render chess information as plain text; no board or GUI is included."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._prompt_pending = False
        self._prompt_text = ""
        self._last_clock_line = ""

    def _write(self, text: str = "", *, end: str = "\n") -> None:
        with self._lock:
            if self._prompt_pending and text:
                print()
                self._prompt_pending = False
                self._prompt_text = ""
            print(text, end=end, flush=True)

    def prompt(self, text: str = "chess> ") -> None:
        with self._lock:
            if self._prompt_pending and sys.stdout.isatty():
                # Erase the previous prompt without ANSI escapes, so the
                # output looks the same in every terminal.
                sys.stdout.write("\r" + " " * len(self._prompt_text) + "\r")
            elif self._prompt_pending:
                print()
            sys.stdout.write(text)
            sys.stdout.flush()
            self._prompt_pending = True
            self._prompt_text = text

    def ensure_prompt(self, text: str = "chess> ") -> None:
        with self._lock:
            if self._prompt_pending:
                return
            sys.stdout.write(text)
            sys.stdout.flush()
            self._prompt_pending = True
            self._prompt_text = text

    def banner(self) -> None:
        self._write("=========================================")
        self._write("               CHESS")
        self._write("=========================================")

    def account_connected(self, username: str = EXPECTED_USERNAME) -> None:
        self._write(f"Account: {username}")
        self._write("Status: Connected")

    def section(self, title: str) -> None:
        self._write("-" * 41)
        self._write(title.center(41))
        self._write("-" * 41)

    def matchmaking_started(self, time_control: str, rated: bool) -> None:
        mode = "rated" if rated else "unrated"
        self._write(f"Searching for a random {mode} opponent ({time_control})...")

    def game_started(self, state: GameState) -> None:
        self.section("GAME")
        rating = (
            str(state.opponent_rating)
            if state.opponent_rating is not None
            else "unrated"
        )
        color = "White" if state.my_color == chess.WHITE else "Black"
        self._write(f"Opponent: {state.opponent_name}")
        self._write(f"Opponent rating: {rating}")
        self._write(f"Your color: {color}")
        self._write(f"Time control: {state.time_control_label}")
        self._write(
            f"Game type: {'Rated' if state.rated else 'Unrated'} ({state.perf})"
        )
        self._write()

    def history(self, state: GameState) -> None:
        self._write("White                  Black")
        if not state.history_lines:
            self._write("(no moves yet)")
        for line in state.history_lines:
            self._write(line)
        self._write()

    def new_moves(self, records: tuple[Any, ...]) -> None:
        for record in records:
            self._write(f"{record.ply // 2 + 1}. {record.san}")

    @staticmethod
    def _format_time(milliseconds: int) -> str:
        total_seconds = max(0, milliseconds) // 1000
        minutes, seconds = divmod(total_seconds, 60)
        if minutes >= 60:
            hours, minutes = divmod(minutes, 60)
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def clocks(self, state: GameState, *, force: bool = False) -> None:
        own = state.remaining_ms(state.my_color)
        opponent = state.remaining_ms(not state.my_color)
        turn = state.current_turn
        if turn is None:
            turn_text = "Game over"
        elif turn == state.my_color:
            turn_text = "Your turn"
        else:
            turn_text = "Opponent's turn"
        line = (
            f"Clocks: You {self._format_time(own)} | "
            f"Opponent {self._format_time(opponent)} | {turn_text} | "
            f"Increment {state.increment_ms(state.my_color) // 1000}s"
        )
        if not force and line == self._last_clock_line:
            return
        self._last_clock_line = line

        with self._lock:
            pending = self._prompt_pending
            prompt_text = self._prompt_text
            if pending:
                print()
                self._prompt_pending = False
            print(line, flush=True)
            if pending:
                sys.stdout.write(prompt_text)
                sys.stdout.flush()
                self._prompt_pending = True

    def status(self, message: str = "") -> None:
        self._write(message)

    def success(self, message: str) -> None:
        self._write(message)

    def error(self, message: str) -> None:
        self._write(f"Error: {message}")

    def notice(self, message: str) -> None:
        self._write(message)

    def result(self, text: str) -> None:
        self.section("RESULT")
        self._write(text)

    def help(self) -> None:
        self.section("COMMANDS")
        self._write("/resign   Resign the current game")
        self._write("/draw     Offer a draw to the opponent")
        self._write("/accept   Accept the opponent's draw offer")
        self._write("/decline  Decline the opponent's draw offer")
        self._write("/abort    Abort the game")
        self._write("/cancel   Cancel matchmaking or a pending challenge")
        self._write("/leave    Leave the game and return to the menu")
        self._write("/quit     Exit the client without resigning")
        self._write("/help     Show this command list")
        self._write("Moves may be entered in SAN (Nf3) or UCI (g1f3).")
