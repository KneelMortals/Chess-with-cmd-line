"""Allow ``python -m chess_client`` to start the interactive client."""

from __future__ import annotations

from .main import main

if __name__ == "__main__":
    raise SystemExit(main())
