"""Move parsing and legal-move validation tests."""

import chess
import pytest

from chess_client.game import InvalidMoveError, MoveParser


def test_parse_san_pawn_and_knight_moves() -> None:
    board = chess.Board()
    assert MoveParser.parse(board, "e4").uci() == "e2e4"
    assert MoveParser.parse(board, "Nf3").uci() == "g1f3"


def test_parse_uci_notation() -> None:
    board = chess.Board()
    assert MoveParser.parse(board, "e2e4").uci() == "e2e4"
    assert MoveParser.parse(board, "g1f3").uci() == "g1f3"


def test_illegal_san_and_uci_are_rejected() -> None:
    board = chess.Board()
    with pytest.raises(InvalidMoveError):
        MoveParser.parse(board, "e5")
    with pytest.raises(InvalidMoveError):
        MoveParser.parse(board, "e2e5")
    with pytest.raises(InvalidMoveError):
        MoveParser.parse(board, "0000")


def test_castling_in_san_and_uci() -> None:
    board = chess.Board("4k3/8/8/8/8/8/8/R3K2R w KQ - 0 1")
    kingside = MoveParser.parse(board, "O-O")
    queenside = MoveParser.parse(board, "O-O-O")
    assert kingside.uci() == "e1g1"
    assert queenside.uci() == "e1c1"

    board.push(kingside)
    with pytest.raises(InvalidMoveError):
        MoveParser.parse(board, "e1c1")

    fresh_board = chess.Board("4k3/8/8/8/8/8/8/R3K2R w KQ - 0 1")
    assert MoveParser.parse(fresh_board, "e1g1").uci() == "e1g1"
    assert MoveParser.parse(fresh_board, "e1c1").uci() == "e1c1"


def test_en_passant_capture() -> None:
    board = chess.Board()
    for uci in ("e2e4", "a7a6", "e4e5", "d7d5"):
        board.push_uci(uci)
    en_passant = MoveParser.parse(board, "exd6")
    assert en_passant.uci() == "e5d6"
    assert board.is_en_passant(en_passant)


def test_all_four_promotion_choices_are_legal() -> None:
    choices = (
        ("q", chess.QUEEN, "Q"),
        ("r", chess.ROOK, "R"),
        ("b", chess.BISHOP, "B"),
        ("n", chess.KNIGHT, "N"),
    )
    for suffix, expected, san_piece in choices:
        board = chess.Board("7k/P7/8/8/8/8/8/7K w - - 0 1")
        move = MoveParser.parse(board, f"a7a8{suffix}")
        assert move.promotion == expected

        board = chess.Board("7k/P7/8/8/8/8/8/7K w - - 0 1")
        san_move = MoveParser.parse(board, f"a8={san_piece}")
        assert san_move.promotion == expected
