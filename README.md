# Chess - Lichess Terminal Chess Client

[![CI](https://github.com/KneelMortals/Chess-with-cmd-line/actions/workflows/ci.yml/badge.svg)](https://github.com/KneelMortals/Chess-with-cmd-line/actions/workflows/ci.yml)

Chess is a text-only terminal client for playing real human games on
Lichess with a regular account and a personal access token. There is no
chessboard, ASCII board, browser, GUI, engine, evaluation, or move
suggestion.

The client uses the **official Lichess Board API** and the official
challenge endpoints. It does not use the Bot API and does not require
`bot:play`.

It runs on **macOS, Linux, and Windows**.

## Features

- One-time first-run setup: the client asks for a Lichess token once and
  stores it in the operating system's secret store
- Random human matchmaking through an official real-time seek
- Direct challenges by Lichess username, with the official challenge endpoint
- Rapid and Classical time controls, with configurable clock and increment
- Live NDJSON game-state streaming with automatic reconnect and resynchronization
- SAN and UCI move entry, including castling, en passant, and all promotions
- One authoritative local position rebuilt from the server's UCI move list
- Move history updated only after server confirmation
- Clocks synchronized to Lichess updates and printed with game events, not every second
- Draw offer, accept, decline, resign, and abort commands
- Explicit handling for HTTP 400, 401, 403, 404, and 429 responses
- Non-blocking terminal input: opponent moves continue to arrive while you type
- Installs as a normal command called `chess`

## Requirements

- macOS, Linux, or Windows
- Python 3.11 or newer
- A Lichess regular account
- A Lichess personal access token (the client helps you create one)
- Network access to `https://lichess.org`

## Quick start

### macOS and Linux

```sh
git clone https://github.com/KneelMortals/Chess-with-cmd-line.git
cd chess
./run
```

### Windows

```bat
git clone https://github.com/KneelMortals/Chess-with-cmd-line.git
cd chess
run.cmd
```

The launcher creates `venv`, installs the dependencies, and starts the
client. The first launch asks for your Lichess username and token,
verifies them against `GET /api/account`, saves them, and never asks
again.

If you prefer to manage the environment yourself:

```sh
# macOS and Linux
python3 -m venv venv
source venv/bin/activate
pip install -e .
chess
```

```bat
rem Windows
python -m venv venv
venv\Scripts\activate
pip install -e .
chess
```

The client also runs as a module, which is handy when the `chess` command
is not on your PATH:

```sh
python -m chess_client
```

The command is called `chess`. The installed Python distribution is named
`chess-lichess-client`, because `chess` is already the name of the
python-chess library on PyPI and the two must not overwrite each other.

## Command line

| Command | Effect |
| --- | --- |
| `chess` | Start the interactive client |
| `chess --username NAME` | Verify the token against a specific Lichess account |
| `chess --clear-token` | Remove the stored token and exit |
| `chess --version` | Print the version |
| `chess --help` | Print the full option list |

## First-run setup

1. Open <https://lichess.org/account/oauth/token> and create a personal access
   token.
2. Grant the **Play games / `board:play`** permission. It is enough for random
   matchmaking and for direct challenges. The **Challenge others /
   `challenge:write`** permission is accepted as well, and is useful if you
   want to manage incoming challenges from other tools.
3. Start the client. It asks for your Lichess username and for the token. The
   token is read without echo, verified immediately, and only then stored.

Where the token is stored:

| Platform | Store | Notes |
| --- | --- | --- |
| macOS | Login Keychain (`chess-lichess`) | Written through `/usr/bin/security`; the value never appears in the process list |
| Windows | Credential Manager (`Chess:LichessToken`) | Written through the official `CredWriteW` function; Windows encrypts it with DPAPI |
| Linux and others | `~/.config/chess/credentials.env` | Owner-only file (`0600`) outside the repository |

The token is never printed, logged, committed, or included in an error
message. Override the store with `CHESS_CREDENTIAL_STORE=file`,
`CHESS_CREDENTIAL_STORE=keychain`, or `CHESS_CREDENTIAL_STORE=windows`, and
the fallback file location with `CHESS_CREDENTIALS_FILE=/path/to/file`.

To sign in as a different account, remove the stored entry and start the
client again:

```sh
# macOS
security delete-generic-password -a chess -s chess-lichess
```

```bat
rem Windows
chess --clear-token
```

```sh
# Linux and others
chess --clear-token
```

## Playing

The menu offers:

1. **Random matchmaking** - Rapid 10+0, Rapid 15+10, Classical 30+0,
   Classical 30+20, Classical 60+30, or a custom Rapid or Classical clock.
2. **Challenge a player by username** - the same clock choices, sent to the
   named Lichess account with the official challenge endpoint.
3. **Exit**

A rated or unrated game can be selected. The color is assigned by Lichess.

Rapid and Classical follow the Lichess speed rules: the initial clock plus the
increment must be between 10 and 30 minutes for Rapid, and at least 30 minutes
for Classical. A shorter custom clock is rejected with a clear message instead
of being mislabeled.

### Direct challenges

Choose option 2 and enter the target Lichess username (a leading `@` is
ignored). The client then:

1. Opens the global event stream so that the answer cannot be missed.
2. Sends `POST /api/challenge/{username}` with `keepAliveStream=true`.
3. Waits for the opponent to accept or decline. The challenge is kept alive
   while the connection is open.
4. Starts the game stream as soon as the challenge is accepted. The game id is
   the challenge id.

Use `/cancel` while waiting to cancel the challenge. Declines, cancellations,
and unknown accounts are reported without ending the client.

### Move and command reference

Normal moves can be entered in either notation:

| Notation | Examples |
| --- | --- |
| SAN | `e4`, `Nf3`, `Bb5`, `O-O`, `O-O-O`, `exd6`, `a8=Q` |
| UCI | `e2e4`, `g1f3`, `f1b5`, `e1g1`, `e1c1`, `e5d6`, `a7a8q` |

Promotions accept all four choices: queen, rook, bishop, and knight.

| Command | Official Board API operation |
| --- | --- |
| `/resign` | `POST /api/board/game/{gameId}/resign` |
| `/draw` | `POST /api/board/game/{gameId}/draw/yes` |
| `/accept` | `POST /api/board/game/{gameId}/draw/yes` |
| `/decline` | `POST /api/board/game/{gameId}/draw/no` |
| `/abort` | `POST /api/board/game/{gameId}/abort` |
| `/cancel` | Close the active seek, or `POST /api/challenge/{id}/cancel` |
| `/leave` | Leave the game and return to the menu without resigning |
| `/quit` | Exit the client without resigning |
| `/help` | Show the local command list |

The official draw endpoint combines offering and accepting in the `yes`
operation, while `no` declines. The client keeps `/draw`, `/accept`, and
`/decline` distinct so that an opponent's offer is never accepted by accident.

## Configuration

| Variable | Purpose |
| --- | --- |
| `LICHESS_TOKEN` | Use this token instead of the saved one. It is never written to disk. |
| `LICHESS_USERNAME` | Pin the account the token must belong to. |
| `CHESS_CREDENTIAL_STORE` | `keychain`, `windows`, or `file` to force a credential store. |
| `CHESS_CREDENTIALS_FILE` | Path of the fallback credentials file. |

A local `.env` file in the project directory is also read (see
`.env.example`). It is ignored by Git and never committed.

## Architecture

```text
chess_client/
  main.py           Async application orchestration, setup, menu, commands
  config.py         Username, clock validation, and local dotenv handling
  credentials.py    Keychain, Credential Manager, and private-file stores
  lichess_api.py    Official API client, NDJSON parsing, errors, 429 handling
  matchmaking.py    Global event stream plus one long-lived random seek
  challenges.py     Direct challenges, acceptance, and cancellation
  game.py           SAN/UCI parser, authoritative state, clocks, game session
  terminal_ui.py    Plain-text rendering and non-blocking terminal line input
tests/              Mocked unit and integration-style component tests
run.py              Cross-platform bootstrapper used by run and run.cmd
```

The runtime flow is:

```text
terminal input --> main.py --> game.py --> lichess_api.py --> Lichess
      ^                               |
      |                               v
      +------- terminal_ui.py <-- game state / clocks / events
```

- `asyncio` keeps API streams and input handling concurrent. Clock values are
  calculated locally but printed only when an authoritative game event arrives.
- Ordinary API writes are serialized with an async lock.
- The event and seek streams are concurrent only because Lichess explicitly
  requires the event stream to be open before and during a seek.
- A submitted move is held as pending. The board and history change only when
  the game stream reports the move in the authoritative server move list.
- After a disconnect, the next `gameFull` snapshot rebuilds the board and
  history from the original FEN and complete UCI list, which both prevents
  duplicates and catches moves missed during the outage.
- Clock values are anchored to the latest server update and the active clock is
  interpolated locally until the next event.

### Terminal input on each platform

| Platform | Method |
| --- | --- |
| macOS and Linux | File-descriptor readiness callbacks, so typed characters arrive immediately |
| Windows | The console is polled, because Windows has no equivalent readiness callback for a console handle |
| Any platform, piped input | A background reader thread reads whole lines |

## Official API verification

The implementation was checked against the official OpenAPI source at
[lichess-org/api](https://github.com/lichess-org/api), release **v2.0.185**,
commit `294bdb446c5a395edd0468cf55d94ed09b68423b` (2026-12-04), and the live
official reference at [lichess.org/api](https://lichess.org/api).

| Purpose | Official request |
| --- | --- |
| Verify identity | `GET /api/account` |
| Discover a paired game | `GET /api/stream/event` (NDJSON) |
| Start random real-time matchmaking | `POST /api/board/seek` (form body; keep response open) |
| Challenge one user | `POST /api/challenge/{username}` (form body; `keepAliveStream=true`) |
| Cancel a pending challenge | `POST /api/challenge/{challengeId}/cancel` |
| Stream game state | `GET /api/board/game/stream/{gameId}` (NDJSON) |
| Play a move | `POST /api/board/game/{gameId}/move/{uciMove}` |
| Offer/accept/decline draw | `POST /api/board/game/{gameId}/draw/{yes|no}` |
| Resign | `POST /api/board/game/{gameId}/resign` |
| Abort | `POST /api/board/game/{gameId}/abort` |

The seek request sends only documented form fields:

```text
rated=true|false
variant=standard
time=<minutes>
increment=<seconds>
```

The color field is omitted so Lichess can assign either color.

The challenge request sends only documented form fields:

```text
rated=true|false
color=random
variant=standard
clock.limit=<seconds>
clock.increment=<seconds>
keepAliveStream=true
```

Lichess streams newline-delimited JSON. The client parses arbitrary HTTP chunk
boundaries rather than assuming one event per network read. No WebSocket is
used.

Lichess asks clients to make one request at a time and to wait about one minute
after HTTP 429. The client serializes normal requests, applies a global
rate-limit pause after 429, and resumes stream requests only after the required
wait.

## Reliability behavior

- **400:** treated as a rejected operation, such as an illegal move.
- **401:** reported as an authentication error.
- **403:** reported as a missing permission, such as absent `board:play`.
- **404:** reported as a missing game, challenge, or account and is not retried.
- **429:** the API client pauses for at least 60 seconds before later requests.
- **Network loss:** active streams reconnect with bounded exponential backoff.
- **Resynchronization:** a reconnect's first `gameFull` event replaces local
  move and clock state with the server snapshot.
- **Rejected moves:** the pending move is cleared and the local position is not
  changed.
- **Duplicate moves:** a second submission is blocked while the first awaits
  confirmation, and duplicate server move lists produce no duplicate history.
- **Completion:** mate, resignation, timeout, draw, abort, and other terminal
  Lichess statuses end the game and produce a final result.
- **Shutdown:** event, seek, challenge, game-stream, and input tasks are
  cancelled and closed cleanly.

## Testing

```sh
python3 -m venv venv
source venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
ruff format --check .
pyright
```

To check the code for a platform other than the one you are running on:

```sh
pyright --pythonplatform Windows
pyright --pythonplatform Linux
pyright --pythonplatform Darwin
```

The CI runs the whole matrix on Linux, macOS, and Windows with Python 3.11,
3.12, and 3.13, and type checks the project for all three platforms on every
runner.

The repository ships two Pyright configurations:

| File | Mode | Used by |
| --- | --- | --- |
| `pyrightconfig.json` | `standard` | VS Code / Pylance and the default `pyright` run |
| `pyrightconfig.strict.json` | `strict` | The stricter CI check (`pyright --project pyrightconfig.strict.json`) |

Both point Pyright at the repository's `venv`, so the editor checks the same
packages the client actually runs against.

Both files also promote the `reportUnknown*` rules to `error`. Pylance applies
those rules even in `standard` mode, while the `pyright` command-line tool
leaves them off there. Enabling them explicitly keeps the editor and the
command line in agreement, so a problem cannot appear in VS Code while the
command line still reports success.

The mocked test suite covers:

- SAN and UCI parsing, castling, en passant, and all four promotion choices
- Move-history synchronization and duplicate suppression
- Duplicate move-submission prevention and rejected move handling
- Clock synchronization and local interpolation
- Game completion and result formatting
- Account verification and username mismatch
- HTTP 400, 401, 403, 404, and 429 behavior
- Official seek, challenge, cancel, draw, resign, and abort paths and parameters
- NDJSON chunk handling and game/global-event stream reconnection
- Matchmaking and challenge duplicate-request prevention
- Challenge acceptance, decline, cancellation, and event handling
- Credential storage, resolution order, and token secrecy
- The command line interface and the platform credential-store selection

External HTTP responses are mocked. No live Lichess game is started by the test
suite.

## Security notes

- The token is read with echo disabled and is never written to the repository.
- On macOS the token is stored in the login Keychain; the value is passed to
  `security` through standard input, so it never appears in the process list.
- On Windows the token is stored in Credential Manager, encrypted with DPAPI and
  tied to the current user account.
- The fallback credential file is created with owner-only permissions.
- Error messages and the client representation never contain the token.
- The client only talks to `https://lichess.org`.

## Known limitations

- Random matchmaking is intentionally limited to Rapid and Classical. The
  client does not expose random Blitz.
- Random seeks use the standard variant. Custom initial FEN handling exists for
  server-provided game snapshots, but random matchmaking cannot request a
  custom FEN through the documented seek parameters.
- Lichess may reject rated play for account-specific eligibility or rating
  restrictions. The client reports the server's 400 response.
- `/abort` follows Lichess server rules; the server may reject an abort after
  the game has progressed too far.
- `/quit` and `/leave` intentionally do not resign. Use `/resign` before
  leaving if the game should end as a loss.
- The official global event stream permits only one active stream per token.
  The client opens it only while matchmaking or challenging and closes it
  afterwards.
