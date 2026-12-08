"""Chess - a text-only Lichess terminal chess client."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Callable, Sequence
from typing import Any

from . import __version__
from .challenges import ChallengeError, ChallengeManager
from .config import (
    MAX_CHALLENGE_INCREMENT_SECONDS,
    MAX_SEEK_INCREMENT_SECONDS,
    TIME_CONTROL_PRESETS,
    ConfigurationError,
    MatchmakingConfig,
    load_local_env,
    normalize_lichess_username,
)
from .credentials import (
    CredentialError,
    Credentials,
    CredentialStore,
    default_store,
    resolve_credentials,
)
from .game import (
    DuplicateMoveError,
    GameFinishedError,
    GameSession,
    GameStateError,
    InvalidMoveError,
    NotYourTurnError,
    StateChange,
)
from .lichess_api import (
    AccountClient,
    AccountMismatchError,
    AuthenticationError,
    BadRequestError,
    ForbiddenError,
    LichessAPIError,
    LichessClient,
    NetworkError,
    RateLimitError,
    ResourceNotFoundError,
)
from .matchmaking import AcceptedGame, MatchmakingError, MatchmakingManager
from .terminal_ui import TerminalInput, TerminalUI

CONTINUE = "continue"
LEAVE = "leave"
QUIT = "quit"


async def _ask_line(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    prompt: str,
) -> str | None:
    ui.prompt(prompt)
    return await terminal_input.next_line()


async def choose_mode(
    ui: TerminalUI,
    terminal_input: TerminalInput,
) -> str:
    """Let the user choose random matchmaking, a direct challenge, or exit."""

    ui.section("MENU")
    ui.status("1) Random matchmaking")
    ui.status("2) Challenge a player by username")
    ui.status("3) Exit")
    ui.status()

    while True:
        choice_text = await _ask_line(ui, terminal_input, "Choice [1-3]: ")
        if choice_text is None:
            raise KeyboardInterrupt
        choice = choice_text.strip().casefold()
        if choice == "1":
            return "matchmaking"
        if choice == "2":
            return "challenge"
        if choice in {"3", "q", "quit", "exit"}:
            return QUIT
        if choice == "/help":
            ui.help()
        else:
            ui.error("Choose 1, 2, or 3.")


async def choose_matchmaking(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    *,
    title: str = "MATCHMAKING",
    max_increment: int = MAX_SEEK_INCREMENT_SECONDS,
) -> MatchmakingConfig:
    """Let the user choose a supported category and configure its clock."""

    ui.section(title)
    ui.status("Choose a time control:")
    for index, (_, label, _, _) in enumerate(TIME_CONTROL_PRESETS, start=1):
        ui.status(f"{index}) {label}")
    ui.status("6) Custom Rapid or Classical")
    ui.status()

    while True:
        choice_text = await _ask_line(ui, terminal_input, "Choice [1-6]: ")
        if choice_text is None:
            raise KeyboardInterrupt
        choice = choice_text.strip()
        if choice == "6":
            category_text = (
                (
                    await _ask_line(
                        ui,
                        terminal_input,
                        "Category (rapid/classical): ",
                    )
                    or ""
                )
                .strip()
                .casefold()
            )
            if category_text not in {"rapid", "classical"}:
                ui.error("Category must be rapid or classical.")
                continue
            initial_text = (
                await _ask_line(
                    ui,
                    terminal_input,
                    "Initial time in minutes: ",
                )
                or ""
            ).strip()
            increment_text = (
                await _ask_line(
                    ui,
                    terminal_input,
                    "Increment in seconds: ",
                )
                or ""
            ).strip()
            try:
                initial_minutes = int(initial_text)
                increment_seconds = int(increment_text)
                if increment_seconds > max_increment:
                    raise ConfigurationError(
                        f"The increment must be at most {max_increment} seconds."
                    )
                return MatchmakingConfig(
                    category=category_text,
                    initial_minutes=initial_minutes,
                    increment_seconds=increment_seconds,
                    rated=await _ask_rated(ui, terminal_input),
                )
            except (ValueError, ConfigurationError) as exc:
                ui.error(str(exc))
                continue

        try:
            preset_index = int(choice) - 1
            category, _, initial_minutes, increment_seconds = TIME_CONTROL_PRESETS[
                preset_index
            ]
        except (ValueError, IndexError):
            ui.error("Choose a number from 1 to 6.")
            continue

        return MatchmakingConfig(
            category=category,
            initial_minutes=initial_minutes,
            increment_seconds=increment_seconds,
            rated=await _ask_rated(ui, terminal_input),
        )


async def _ask_rated(ui: TerminalUI, terminal_input: TerminalInput) -> bool:
    while True:
        answer = (
            (
                await _ask_line(
                    ui,
                    terminal_input,
                    "Rated game? [Y/n]: ",
                )
                or ""
            )
            .strip()
            .casefold()
        )
        if answer in {"", "y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        ui.error("Answer y or n.")


async def _wait_for_matchmaking(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    manager: MatchmakingManager,
) -> tuple[AcceptedGame | None, bool]:
    """Wait for an opponent while accepting cancellation commands."""

    match_task = asyncio.create_task(manager.wait_for_game(), name="wait-for-game")
    input_task = asyncio.create_task(
        terminal_input.next_line(), name="matchmaking-input"
    )

    try:
        while True:
            ui.prompt("chess> ")
            done, _ = await asyncio.wait(
                {match_task, input_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if match_task in done:
                accepted = await match_task
                return accepted, False

            assert input_task in done
            line = input_task.result()
            if line is None:
                await manager.cancel()
                return None, True
            command = line.strip().casefold()
            if command in {"/quit", "/exit"}:
                await manager.cancel()
                return None, True
            if command in {"/cancel", "/abort-seek"}:
                await manager.cancel()
                ui.status("Matchmaking cancelled.")
                return None, False
            if command == "/help":
                ui.help()
            else:
                ui.error("Waiting for an opponent. Use /cancel to stop matchmaking.")
            input_task = asyncio.create_task(
                terminal_input.next_line(),
                name="matchmaking-input",
            )
    finally:
        for task in (match_task, input_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(match_task, input_task, return_exceptions=True)


async def _wait_for_challenge(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    manager: ChallengeManager,
) -> tuple[AcceptedGame | None, bool]:
    """Wait for the challenged player while accepting cancellation commands."""

    challenge_task = asyncio.create_task(
        manager.wait_for_game(), name="wait-for-challenge"
    )
    input_task = asyncio.create_task(terminal_input.next_line(), name="challenge-input")

    try:
        while True:
            ui.prompt("chess> ")
            done, _ = await asyncio.wait(
                {challenge_task, input_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if challenge_task in done:
                accepted = await challenge_task
                return accepted, False

            assert input_task in done
            line = input_task.result()
            if line is None:
                await manager.cancel()
                return None, True
            command = line.strip().casefold()
            if command in {"/quit", "/exit"}:
                await manager.cancel()
                return None, True
            if command in {"/cancel", "/abort-seek"}:
                await manager.cancel()
                ui.status("Challenge cancelled.")
                return None, False
            if command == "/help":
                ui.help()
            else:
                ui.error("Waiting for the opponent to accept. Use /cancel to stop.")
            input_task = asyncio.create_task(
                terminal_input.next_line(),
                name="challenge-input",
            )
    finally:
        for task in (challenge_task, input_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(challenge_task, input_task, return_exceptions=True)


class GameUIHandler:
    """Translate authoritative state changes into terminal output."""

    def __init__(self, ui: TerminalUI, session: GameSession) -> None:
        self.ui = ui
        self.session = session
        self._draw_offer_active = False
        self._result_shown = False

    async def __call__(self, event: dict[str, Any], change: StateChange) -> None:
        if event.get("type") == "notice":
            self.ui.notice(f"Connection: {event.get('message', 'update')}.")
            return

        state = self.session.state
        should_show_clocks = False
        if change.full_snapshot:
            if change.resynchronized:
                self.ui.status("Game state synchronized with Lichess.")
            else:
                self.ui.game_started(state)
                self.ui.history(state)
            if change.new_moves:
                self.ui.new_moves(change.new_moves)
            should_show_clocks = True
        elif change.new_moves:
            self.ui.new_moves(change.new_moves)
            should_show_clocks = True

        if change.draw_offered_by_opponent and not self._draw_offer_active:
            self.ui.status("Opponent offered a draw. Use /accept or /decline.")
        elif change.draw_offer_cleared:
            self.ui.status("The draw offer is no longer active.")
        self._draw_offer_active = change.draw_offered_by_opponent

        if should_show_clocks or change.result:
            self.ui.clocks(state, force=True)

        if change.result and not self._result_shown:
            self._result_shown = True
            self.ui.result(change.result)
        elif not state.is_over:
            self.ui.ensure_prompt("chess> ")


async def _handle_game_command(
    ui: TerminalUI,
    session: GameSession,
    api: LichessClient,
    line: str,
) -> str:
    """Handle one input line and report whether the game continues."""

    command = line.strip().casefold()
    if not command:
        return CONTINUE
    if command == "/help":
        ui.help()
        return CONTINUE
    if command == "/quit":
        if not session.state.is_over:
            ui.status("Leaving without resigning. The Lichess game remains active.")
        return QUIT
    if command == "/leave":
        if not session.state.is_over:
            ui.status("Leaving without resigning. The Lichess game remains active.")
        return LEAVE
    if command == "/resign":
        await api.post_resign(session.game_id)
        ui.status("Resignation submitted. Waiting for the server to confirm.")
        return CONTINUE
    if command == "/abort":
        await api.post_abort(session.game_id)
        ui.status("Abort request submitted. Waiting for the server to confirm.")
        return CONTINUE
    if command == "/draw":
        if session.state.opponent_draw_offer:
            ui.error("The opponent already offered a draw; use /accept or /decline.")
            return CONTINUE
        await api.post_draw(session.game_id, accept=True)
        ui.status("Draw offer submitted.")
        return CONTINUE
    if command == "/accept":
        if not session.state.opponent_draw_offer:
            ui.error("There is no opponent draw offer to accept.")
            return CONTINUE
        await api.post_draw(session.game_id, accept=True)
        ui.status("Draw offer accepted.")
        return CONTINUE
    if command == "/decline":
        if not session.state.opponent_draw_offer:
            ui.error("There is no opponent draw offer to decline.")
            return CONTINUE
        await api.post_draw(session.game_id, accept=False)
        ui.status("Draw offer declined.")
        return CONTINUE

    await session.submit_move(line)
    ui.status("Move accepted by Lichess. Waiting for stream confirmation.")
    return CONTINUE


async def _play_game(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    api: LichessClient,
    accepted: AcceptedGame,
    account_username: str,
    input_task: asyncio.Task[str | None],
) -> str:
    handler_holder: dict[str, GameUIHandler] = {}

    async def on_update(event: dict[str, Any], change: StateChange) -> None:
        handler = handler_holder["handler"]
        await handler(event, change)

    session = GameSession(
        api,
        accepted.game_id,
        account_username,
        on_update=on_update,
    )
    handler_holder["handler"] = GameUIHandler(ui, session)
    session_task = asyncio.create_task(session.run(), name="lichess-game-stream")
    outcome = CONTINUE

    try:
        while not session_task.done():
            ui.prompt("chess> ")
            done, _ = await asyncio.wait(
                {input_task, session_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if session_task in done:
                break
            assert input_task in done
            line = input_task.result()
            if line is None:
                ui.status("Input closed. The Lichess game remains active.")
                outcome = QUIT
                break
            try:
                result = await _handle_game_command(
                    ui,
                    session,
                    api,
                    line,
                )
                if result != CONTINUE:
                    outcome = result
                    break
            except InvalidMoveError as exc:
                ui.error(str(exc))
            except DuplicateMoveError as exc:
                ui.error(str(exc))
            except NotYourTurnError as exc:
                ui.error(str(exc))
            except GameFinishedError as exc:
                ui.error(str(exc))
            except BadRequestError as exc:
                ui.error(f"Lichess rejected the request: {exc}")
            except AuthenticationError as exc:
                ui.error(f"Lichess authentication failed: {exc}")
            except ForbiddenError as exc:
                ui.error(f"Lichess denied the request: {exc}")
            except ResourceNotFoundError as exc:
                ui.error(f"Lichess could not find the game: {exc}")
            except RateLimitError as exc:
                ui.error(
                    "Rate limited by Lichess; requests resume after "
                    f"{exc.retry_after} seconds."
                )
            except NetworkError as exc:
                ui.error(f"Network error: {exc} Reconnecting for a state sync.")
                if not session_task.done():
                    session_task.cancel()
                    await asyncio.gather(session_task, return_exceptions=True)
                session_task = asyncio.create_task(
                    session.run(),
                    name="lichess-game-stream-resync",
                )
            except LichessAPIError as exc:
                ui.error(f"Lichess API error: {exc}")
            except GameStateError as exc:
                ui.error(f"Game state error: {exc}")

            input_task = asyncio.create_task(
                terminal_input.next_line(),
                name="game-input",
            )

        if outcome == CONTINUE:
            try:
                await session_task
            except LichessAPIError as exc:
                ui.error(f"Game stream failed: {exc}")
            except GameStateError as exc:
                ui.error(f"Game state failed: {exc}")
    finally:
        if not session_task.done():
            session_task.cancel()
        await asyncio.gather(session_task, return_exceptions=True)
        if not input_task.done():
            input_task.cancel()
        await asyncio.gather(input_task, return_exceptions=True)
    return outcome


async def play_random_game(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    api: LichessClient,
    account_username: str,
) -> str:
    """Run one random matchmaking game and return the next action."""

    config = await choose_matchmaking(ui, terminal_input)
    manager = MatchmakingManager(api, notice=ui.notice)
    try:
        await manager.start(config)
        ui.matchmaking_started(
            config.time_control_label,
            config.rated,
        )
        accepted, should_exit = await _wait_for_matchmaking(
            ui,
            terminal_input,
            manager,
        )
        if should_exit:
            return QUIT
        if accepted is None:
            return CONTINUE

        await manager.stop()
        return await _play_game(
            ui,
            terminal_input,
            api,
            accepted,
            account_username,
            asyncio.create_task(
                terminal_input.next_line(),
                name="game-input",
            ),
        )
    except MatchmakingError as exc:
        ui.error(str(exc))
        return CONTINUE
    except ResourceNotFoundError as exc:
        ui.error(f"Lichess could not find the resource: {exc}")
        return CONTINUE
    except ForbiddenError as exc:
        ui.error(f"Lichess denied the request: {exc}")
        return CONTINUE
    except BadRequestError as exc:
        ui.error(f"Lichess rejected the request: {exc}")
        return CONTINUE
    except RateLimitError as exc:
        ui.error(
            f"Rate limited by Lichess; requests resume after {exc.retry_after} seconds."
        )
        return CONTINUE
    except NetworkError as exc:
        ui.error(f"Network error: {exc}")
        return CONTINUE
    finally:
        await manager.cancel()


async def play_challenge_game(
    ui: TerminalUI,
    terminal_input: TerminalInput,
    api: LichessClient,
    account_username: str,
) -> str:
    """Challenge one Lichess player and play the accepted game."""

    ui.section("DIRECT CHALLENGE")
    target_text = await _ask_line(
        ui,
        terminal_input,
        "Lichess username to challenge: ",
    )
    if target_text is None:
        raise KeyboardInterrupt
    try:
        target = normalize_lichess_username(target_text)
    except ConfigurationError as exc:
        ui.error(str(exc))
        return CONTINUE

    config = await choose_matchmaking(
        ui,
        terminal_input,
        title="CHALLENGE CLOCK",
        max_increment=MAX_CHALLENGE_INCREMENT_SECONDS,
    )
    manager = ChallengeManager(
        api,
        account_username=account_username,
        notice=ui.notice,
    )
    try:
        ui.status(f"Sending a challenge to {target} ({config.time_control_label})...")
        await manager.start(target, config)
        accepted, should_exit = await _wait_for_challenge(
            ui,
            terminal_input,
            manager,
        )
        if should_exit:
            return QUIT
        if accepted is None:
            return CONTINUE

        await manager.stop()
        return await _play_game(
            ui,
            terminal_input,
            api,
            accepted,
            account_username,
            asyncio.create_task(
                terminal_input.next_line(),
                name="game-input",
            ),
        )
    except ChallengeError as exc:
        ui.error(str(exc))
        return CONTINUE
    except ResourceNotFoundError as exc:
        ui.error(f"There is no Lichess account named {target!r}. ({exc})")
        return CONTINUE
    except ForbiddenError as exc:
        ui.error(f"Lichess denied the challenge: {exc}")
        return CONTINUE
    except BadRequestError as exc:
        ui.error(f"Lichess rejected the challenge: {exc}")
        return CONTINUE
    except RateLimitError as exc:
        ui.error(
            f"Rate limited by Lichess; requests resume after {exc.retry_after} seconds."
        )
        return CONTINUE
    except NetworkError as exc:
        ui.error(f"Network error: {exc}")
        return CONTINUE
    finally:
        await manager.cancel()


def _ask_setup_value(label: str) -> str | None:
    """Ask a plain question before the terminal enters raw input mode.

    An empty answer returns an empty string, which means "no value given".
    """

    try:
        return input(f"{label}: ").strip()
    except EOFError:
        return None


def _read_hidden_token() -> str | None:
    """Read the Lichess token without echoing it to the screen."""

    if not sys.stdin.isatty():
        print(
            "Error: no interactive terminal is available to read the token.",
            file=sys.stderr,
        )
        return None
    try:
        token = getpass.getpass("Lichess token (input hidden): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return token.strip()


async def _verify_account(
    api: AccountClient,
    expected_username: str | None,
) -> str:
    """Verify the token and return the authenticated username."""

    if expected_username:
        profile = await api.verify_account(expected_username)
    else:
        profile = await api.get_account()
    username = profile.get("username") or profile.get("id")
    if not isinstance(username, str) or not username:
        raise AuthenticationError("The account response did not include a username.")
    return username


async def first_run_setup(
    ui: TerminalUI,
    store: CredentialStore,
    *,
    client_factory: Callable[[str], AccountClient] = LichessClient,
) -> Credentials:
    """Ask for a Lichess token once, verify it, and store it securely."""

    ui.section("FIRST-RUN SETUP")
    ui.status("Chess needs a Lichess personal access token.")
    ui.status("Create one at: https://lichess.org/account/oauth/token")
    ui.status("Grant the 'Play games' (board:play) permission.")
    ui.status("Direct challenges also work with 'Challenge others' (challenge:write).")
    ui.status()

    while True:
        username_text = _ask_setup_value(
            "Lichess username (press Enter to use the token's account)"
        )
        if username_text is None:
            raise KeyboardInterrupt
        try:
            username = (
                normalize_lichess_username(username_text) if username_text else ""
            )
        except ConfigurationError as exc:
            ui.error(str(exc))
            continue

        token = _read_hidden_token()
        if not token:
            ui.error("The token cannot be empty.")
            continue

        try:
            async with client_factory(token) as api:
                account = await _verify_account(api, username)
        except AuthenticationError:
            ui.error("Lichess rejected that token. Create a new one and try again.")
            continue
        except AccountMismatchError as exc:
            ui.error(str(exc))
            continue
        except RateLimitError as exc:
            ui.error(
                "Rate limited by Lichess; requests resume after "
                f"{exc.retry_after} seconds."
            )
            continue
        except NetworkError:
            ui.error("Could not reach Lichess. Check the connection and try again.")
            continue
        except LichessAPIError as exc:
            ui.error(f"Lichess API error: {exc}")
            continue

        credentials = Credentials(username=account, token=token)
        try:
            store.save(credentials)
        except CredentialError as exc:
            ui.error(f"Could not save the token: {exc}")
            ui.status("The token stays available for this session only.")
        else:
            ui.success(f"Saved the token for {account} in the {store.name}.")
        return credentials


async def run_app() -> int:
    ui = TerminalUI()
    ui.banner()
    load_local_env()

    store = default_store()
    credentials, source = resolve_credentials(store=store)
    if credentials is None:
        credentials = await first_run_setup(ui, store)
    else:
        ui.status(f"Loaded the Lichess credentials from the {source}.")

    terminal_input = TerminalInput()
    terminal_input.start()

    try:
        async with LichessClient(credentials.token) as api:
            try:
                account = await _verify_account(
                    api,
                    credentials.username or None,
                )
            except AccountMismatchError as exc:
                raise AccountMismatchError(
                    f"{exc} Remove the saved token and start Chess again "
                    "to set up the other account."
                ) from exc
            ui.account_connected(account)
            while True:
                mode = await choose_mode(ui, terminal_input)
                if mode == QUIT:
                    return 0
                if mode == "challenge":
                    outcome = await play_challenge_game(
                        ui,
                        terminal_input,
                        api,
                        account,
                    )
                else:
                    outcome = await play_random_game(
                        ui,
                        terminal_input,
                        api,
                        account,
                    )
                if outcome == QUIT:
                    return 0
    finally:
        terminal_input.close()


def build_parser() -> argparse.ArgumentParser:
    """Build the command line parser for the client."""

    parser = argparse.ArgumentParser(
        prog="chess",
        description=(
            "Play real human chess games on Lichess from the terminal. "
            "The client uses the official Lichess Board API with a personal "
            "access token."
        ),
        epilog=(
            "Run without arguments for the interactive menu: random "
            "matchmaking, a direct challenge by username, or exit."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"Chess {__version__}",
    )
    parser.add_argument(
        "--username",
        metavar="NAME",
        help=(
            "Lichess username to verify the token against. Defaults to the "
            "username entered during first-run setup."
        ),
    )
    parser.add_argument(
        "--clear-token",
        action="store_true",
        help="Remove the stored Lichess token and exit.",
    )
    return parser


def _clear_stored_token() -> int:
    """Delete the saved token from the local credential store."""

    store = default_store()
    try:
        store.clear()
    except CredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 6
    print(f"Removed the saved token from the {store.name}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the client and return the process exit code."""

    parser = build_parser()
    arguments = parser.parse_args(argv)

    if arguments.clear_token:
        return _clear_stored_token()

    if arguments.username:
        try:
            username = normalize_lichess_username(arguments.username)
        except ConfigurationError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        os.environ["LICHESS_USERNAME"] = username

    try:
        return asyncio.run(run_app())
    except ConfigurationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except AccountMismatchError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 3
    except AuthenticationError as exc:
        print(f"Error: Lichess authentication failed: {exc}", file=sys.stderr)
        return 4
    except (MatchmakingError, ChallengeError, LichessAPIError, NetworkError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 5
    except CredentialError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 6
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
