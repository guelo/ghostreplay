"""FEN normalization and hashing utilities.

These functions ensure positions reached via different move orders
are recognized as identical by normalizing FEN strings before hashing.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache

import chess

# Parsing a board costs tens of microseconds, and one opening-score run normalizes
# the same few thousand positions every time. The result depends only on the string,
# so it never goes stale. Bounded: at capacity this holds roughly 10 MB. Invalid
# FENs raise and are not cached.
_NORMALIZE_CACHE_SIZE = 32_768

# ``lru_cache`` bounds entries, not bytes, and ``chess.Board`` accepts a FEN with
# unlimited whitespace padding. Clients supply FENs, so longer strings are computed
# but never retained. A real six-field FEN stays well under this length.
MAX_CACHED_FEN_LENGTH = 128


def _normalize_fen(fen: str) -> str:
    parts = fen.split(" ")
    board = chess.Board(fen)
    # Only include EP square if a legal en passant capture exists
    if board.has_legal_en_passant():
        parts[3] = chess.square_name(board.ep_square)
    else:
        parts[3] = "-"
    return " ".join(parts[:4])


_normalize_fen_cached = lru_cache(maxsize=_NORMALIZE_CACHE_SIZE)(_normalize_fen)


def normalize_fen(fen: str) -> str:
    """Strip move clocks from FEN for position hashing.

    Keeps fields 1-4 (piece placement, active color, castling rights, en passant).
    Strips fields 5-6 (halfmove clock, fullmove number).

    The en passant square is canonicalized: only kept when an actual
    en passant capture is legal (using python-chess validation).
    """
    if isinstance(fen, str) and len(fen) <= MAX_CACHED_FEN_LENGTH:
        return _normalize_fen_cached(fen)
    return _normalize_fen(fen)


def fen_hash(fen: str) -> str:
    """Generate SHA256 hash of normalized FEN."""
    normalized = normalize_fen(fen)
    return hashlib.sha256(normalized.encode()).hexdigest()


def active_color(fen: str) -> str:
    """Return 'white' or 'black' from the FEN active color field."""
    parts = fen.split(" ")
    return "white" if parts[1] == "w" else "black"
