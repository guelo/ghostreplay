"""Best streak per opening: the walk, the per-player fold and the endpoint."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models import GameSession, SessionMove
from app.opening_roots import OpeningRoot, OpeningRoots, _normalize_opening_key
from app.opening_streaks import (
    _opening_key_at,
    _opening_prefixes,
    load_opening_streak_records,
    opening_streaks_for_line,
)

_FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "src"
        / "openings"
        / "__fixtures__"
        / "openingStreakParity.json"
    ).read_text()
)
_CASES = {case["name"]: case for case in _FIXTURE["cases"]}
_KEYS = {o["opening_name"]: o["opening_key"] for o in _FIXTURE["openings"]}

LATER_STREAK = "run ends at the first non-best move and a later streak is ignored"
NESTED = "nested openings keep different results in one game"
BLACK = "black counts only black moves"

USER = 123


@pytest.fixture(scope="module")
def roots() -> OpeningRoots:
    return OpeningRoots(
        {
            key: OpeningRoot(
                opening_key=key,
                opening_name=name,
                opening_family=name,
                eco=None,
                depth=1,
                parent_keys=frozenset(),
                child_keys=frozenset(),
            )
            for name, key in _KEYS.items()
        },
        {},
    )


def _line(case: dict) -> list[tuple]:
    return [(m["color"], m["fen_after"], m["classification"]) for m in case["moves"]]


@pytest.mark.parametrize("case", _FIXTURE["cases"], ids=list(_CASES))
def test_walk_matches_shared_fixture(case, roots):
    assert (
        opening_streaks_for_line(_line(case), case["player_color"], roots)
        == case["expected"]
    )


def test_unusable_fens_are_skipped_but_their_moves_still_count(roots):
    line = _line(_CASES[LATER_STREAK])
    bad = [None, "", "not-a-fen", " ".join(_KEYS["Open Game"].split(" ")[:3])]
    for index, fen in enumerate(bad, start=1):
        line[index] = (line[index][0], fen, line[index][2])

    assert opening_streaks_for_line(line, "white", roots) == {_KEYS["King's Pawn"]: 2}


def test_prefilter_agrees_with_normalizing_every_position(roots):
    fens = [m["fen_after"] for case in _FIXTURE["cases"] for m in case["moves"]]
    # Libraries differ on writing an en passant square nobody can capture on, so
    # cover the variant that only normalization removes.
    fens += [fen.replace(" - ", " e3 ", 1) for fen in fens if " b " in fen]
    prefixes = _opening_prefixes(roots)

    matched = 0
    for fen in fens:
        root = roots.get_root(_normalize_opening_key(fen) or "")
        expected = root.opening_key if root else None
        assert _opening_key_at(fen, roots, prefixes) == expected
        matched += expected is not None
    assert matched


def _save_game(
    db_session,
    create_game_session,
    case_name: str,
    *,
    user_id: int = USER,
    drill_state: str | None = None,
    reverse_insert: bool = False,
) -> None:
    case = _CASES[case_name]
    session_id = uuid.UUID(
        create_game_session(user_id=user_id, player_color=case["player_color"])
    )
    if drill_state is not None:
        session = db_session.get(GameSession, session_id)
        session.session_mode = "drill"
        session.drill_state = drill_state
        session.is_rated = drill_state == "converted"
        if session.is_rated:
            session.normal_started_at = session.converted_at = session.started_at
            session.rated_start_ply = 2
    numbered = list(enumerate(case["moves"]))
    for index, move in reversed(numbered) if reverse_insert else numbered:
        db_session.add(
            SessionMove(
                session_id=session_id,
                move_number=index // 2 + 1,
                color=move["color"],
                move_san=move["san"],
                fen_after=move["fen_after"],
                classification=move["classification"],
            )
        )
        db_session.flush()
    db_session.commit()


def test_records_are_the_best_single_game_and_never_joined(
    create_game_session, db_session, roots
):
    _save_game(db_session, create_game_session, NESTED)
    _save_game(db_session, create_game_session, LATER_STREAK)

    assert load_opening_streak_records(db_session, USER, "white", roots) == {
        _KEYS["King's Pawn"]: 2,  # 1 in one game, 2 in the other
        _KEYS["Open Game"]: 1,
        _KEYS["Two Knights Setup"]: 0,
        _KEYS["Ruy Lopez"]: 3,
    }


def test_records_use_played_order_not_insert_order(
    create_game_session, db_session, roots
):
    _save_game(db_session, create_game_session, NESTED, reverse_insert=True)

    assert (
        load_opening_streak_records(db_session, USER, "white", roots)
        == _CASES[NESTED]["expected"]
    )


def test_records_exclude_other_players_colours_and_drills(
    create_game_session, db_session, roots
):
    _save_game(db_session, create_game_session, NESTED, user_id=999)
    _save_game(db_session, create_game_session, BLACK)
    for state in ("active", "root_reached", "failed", "abandoned"):
        _save_game(db_session, create_game_session, NESTED, drill_state=state)

    assert load_opening_streak_records(db_session, USER, "white", roots) == {}
    assert (
        load_opening_streak_records(db_session, USER, "black", roots)
        == _CASES[BLACK]["expected"]
    )


def test_records_include_legacy_converted_drills(
    create_game_session, db_session, roots
):
    _save_game(db_session, create_game_session, NESTED, drill_state="converted")

    assert (
        load_opening_streak_records(db_session, USER, "white", roots)
        == _CASES[NESTED]["expected"]
    )


def _get(client, headers, player_color="white"):
    return client.get(
        f"/api/openings/streak-records?player_color={player_color}", headers=headers
    )


def test_endpoint_returns_records_for_the_requested_colour(
    client, auth_headers, db_session, create_game_session, roots
):
    _save_game(db_session, create_game_session, NESTED)

    with patch("app.api.openings.get_opening_roots", return_value=roots):
        white = _get(client, auth_headers(user_id=USER))
        black = _get(client, auth_headers(user_id=USER), "black")

    assert white.status_code == 200
    assert white.json() == {
        "player_color": "white",
        "records": _CASES[NESTED]["expected"],
    }
    assert black.json() == {"player_color": "black", "records": {}}


def test_endpoint_rejects_an_invalid_colour(client, auth_headers):
    assert _get(client, auth_headers(user_id=USER), "green").status_code == 422


def test_endpoint_requires_authentication(client):
    assert _get(client, {}).status_code == 401
