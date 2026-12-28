"""Generate the shared opening-streak fixture (g-h4md8).

Pins the walk that counts best moves in a row from each opening
(app/opening_streaks.py::opening_streaks_for_line). The planned client-side walk
(g-opening-streak-toast) must reproduce the same cases.

Run from backend/ with the venv active:

    python -m scripts.gen_opening_streak_parity_fixture

Writes src/openings/__fixtures__/openingStreakParity.json.

Every expected length below is written by hand from the rules. Do not compute it
with the code under test.
"""

from __future__ import annotations

import json
from pathlib import Path

import chess

from app.opening_graph import _fen_from_board

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = REPO_ROOT / "src" / "openings" / "__fixtures__" / "openingStreakParity.json"

# A small synthetic registry, so the fixture does not depend on the real one.
OPENINGS = {
    "King's Pawn": "e4",
    "Open Game": "e4 e5",
    "Two Knights Setup": "e4 e5 Nf3 Nc6",
    "Ruy Lopez": "e4 e5 Nf3 Nc6 Bb5",
    "Queen's Gambit": "d4 d5 c4",
    "Indian Defense": "d4 Nf6 c4",
    "Zukertort": "Nf3",
    "Zukertort Symmetrical": "Nf3 Nf6",
    # White can capture en passant here, so the key contains the square d6.
    "Alekhine En Passant": "e4 Nf6 e5 d5",
}

# Moves are "SAN" (no classification) or "SAN:classification", in played order.
CASES = [
    {
        "name": "run ends at the first non-best move and a later streak is ignored",
        "player_color": "white",
        "moves": "e4:best d6 d4:best Nf6 Nc3:best g6 Be3:good Bg7 Qd2:best O-O f3:best c6 O-O-O:best",
        "expected": {"King's Pawn": 2},
    },
    {
        "name": "a non-best player move that reaches the opening does not count",
        "player_color": "white",
        "moves": "d4:best d5 c4:inaccuracy e6 Nc3:best Nf6 Nf3:best Be7",
        "expected": {"Queen's Gambit": 2},
    },
    {
        "name": "opponent classifications never count, including the move that reaches the opening",
        "player_color": "white",
        "moves": "e4:best e5:blunder Nf3:best d6:best d4:best exd4:mistake Nxd4:good",
        "expected": {"King's Pawn": 2, "Open Game": 2},
    },
    {
        "name": "nested openings keep different results in one game",
        "player_color": "white",
        "moves": "e4:best e5 Nf3:best Nc6 Bb5:good a6 Ba4:best Nf6 O-O:best Be7 Re1:best b5 Bb3:mistake",
        "expected": {
            "King's Pawn": 1,
            "Open Game": 1,
            "Two Knights Setup": 0,
            "Ruy Lopez": 3,
        },
    },
    {
        "name": "unclassified player moves are skipped",
        "player_color": "white",
        "moves": "e4 c5 Nf3:best d6 d4 cxd4 Nxd4:best Nf6 Nc3:good",
        "expected": {"King's Pawn": 2},
    },
    {
        "name": "an opening with no classified player move after it is omitted",
        "player_color": "white",
        "moves": "d4:best d5 c4:best e6 Nc3 Nf6:best",
        "expected": {},
    },
    {
        "name": "reaching the opening again does not restart a live run",
        "player_color": "white",
        "moves": "Nf3:best Nf6 Ng1:best Ng8 Nf3:best d5 d4:best c6 c4:inaccuracy",
        "expected": {"Zukertort": 3, "Zukertort Symmetrical": 3},
    },
    {
        "name": "reaching the opening again after the run ended starts a new one",
        "player_color": "white",
        "moves": "Nf3:best Nf6 Ng1:mistake Ng8 Nf3:best d5 d4:best c6 c4:best e6 Nc3:good",
        "expected": {"Zukertort": 2, "Zukertort Symmetrical": 0},
    },
    {
        "name": "a shorter second run does not replace a longer first one",
        "player_color": "white",
        "moves": "Nf3:best Nf6 Ng1:best Ng8 Nf3:best Nf6 Ng1:mistake Ng8 Nf3:best d5 d4:best c6 c4:good",
        "expected": {"Zukertort": 2, "Zukertort Symmetrical": 2},
    },
    {
        "name": "a transposition reaches the same opening",
        "player_color": "white",
        "moves": "c4:best Nf6 d4:best e6 Nc3:best Bb4 e3:good",
        "expected": {"Indian Defense": 1},
    },
    {
        "name": "black counts only black moves",
        "player_color": "black",
        "moves": "e4:blunder e5:best Nf3:best Nc6:good Bb5:mistake a6:best Ba4:best Nf6:best O-O:best Be7:inaccuracy",
        "expected": {
            "King's Pawn": 1,
            "Open Game": 0,
            "Two Knights Setup": 2,
            "Ruy Lopez": 2,
        },
    },
    {
        "name": "an opening whose key has an en passant square is recognized",
        "player_color": "white",
        "moves": "e4:best Nf6 e5:best d5 d4:best Bf5 Bd3:good",
        "expected": {"King's Pawn": 2, "Alekhine En Passant": 1},
    },
    {
        "name": "the same pieces without the en passant right are not that opening",
        "player_color": "white",
        "moves": "e3:best Nf6 e4:best d6 e5:best d5 d4:best",
        "expected": {},
    },
    {
        "name": "no registered opening",
        "player_color": "white",
        "moves": "a3:best h6 a4:best h5 b3:best",
        "expected": {},
    },
]


def _positions(sans: list[str]) -> list[chess.Board]:
    board = chess.Board()
    out = []
    for san in sans:
        board.push_san(san)
        out.append(board.copy(stack=False))
    return out


def build_payload() -> dict:
    keys = {
        name: _fen_from_board(_positions(line.split())[-1])
        for name, line in OPENINGS.items()
    }
    cases = []
    for case in CASES:
        parsed = [move.partition(":") for move in case["moves"].split()]
        boards = _positions([san for san, _, _ in parsed])
        cases.append(
            {
                "name": case["name"],
                "player_color": case["player_color"],
                "moves": [
                    {
                        "color": "white" if index % 2 == 0 else "black",
                        "san": san,
                        "fen_after": board.fen(),
                        "classification": classification or None,
                    }
                    for index, ((san, _, classification), board) in enumerate(
                        zip(parsed, boards, strict=True)
                    )
                ],
                "expected": {keys[name]: run for name, run in case["expected"].items()},
            }
        )
    return {
        "_comment": (
            "GENERATED by backend/scripts/gen_opening_streak_parity_fixture.py — "
            "do not hand-edit. Expected lengths are written by hand in that script."
        ),
        "openings": [
            {"opening_key": key, "opening_name": name} for name, key in keys.items()
        ],
        "cases": cases,
    }


def main() -> None:
    payload = build_payload()
    OUT_PATH.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"wrote {OUT_PATH} ({len(payload['cases'])} cases)")


if __name__ == "__main__":
    main()
