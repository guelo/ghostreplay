import itertools

import pytest

from app.glicko import (
    CHESSCOM_INITIAL_RATING,
    INITIAL_RD,
    INITIAL_VOLATILITY,
    LICHESS_INITIAL_RATING,
    MAX_RATING,
    MAX_RD,
    MAX_VOLATILITY,
    MIN_RATING,
    MIN_RD,
    MIN_VOLATILITY,
    GlickoState,
    compute_chesscom_glicko,
    compute_lichess_glicko2,
    limit_state,
)


def test_chesscom_glicko_win_increases_rating_and_lowers_rd():
    updated = compute_chesscom_glicko(
        GlickoState(CHESSCOM_INITIAL_RATING, INITIAL_RD),
        1200,
        "checkmate_win",
    )

    assert round(updated.rating) > CHESSCOM_INITIAL_RATING
    assert 30 <= updated.rd < INITIAL_RD
    assert updated.volatility is None


def test_lichess_glicko2_draw_against_equal_keeps_rating_near_initial():
    updated = compute_lichess_glicko2(
        GlickoState(LICHESS_INITIAL_RATING, INITIAL_RD, INITIAL_VOLATILITY),
        1500,
        "draw",
    )

    assert round(updated.rating) == LICHESS_INITIAL_RATING
    assert 30 <= updated.rd < INITIAL_RD
    assert updated.volatility is not None


def test_glicko_rejects_unrated_result():
    try:
        compute_chesscom_glicko(GlickoState(1200, 350), 1200, "abandon")
    except ValueError as exc:
        assert "Unrated result" in str(exc)
    else:
        raise AssertionError("Expected ValueError")


COMPUTE = (compute_chesscom_glicko, compute_lichess_glicko2)


@pytest.mark.parametrize("compute", COMPUTE)
def test_every_state_within_the_limits_gives_another_one(compute):
    for rating, rd, volatility, opponent, result in itertools.product(
        (MIN_RATING, 1.0, 800.0, 1500.0, 2600.0, 3999.0, MAX_RATING),
        (MIN_RD, 75.0, 200.0, MAX_RD),
        (MIN_VOLATILITY, 0.06, MAX_VOLATILITY),
        (1, 800, 1500, 2600, 4000),
        ("win", "loss", "draw"),
    ):
        updated = compute(GlickoState(rating, rd, volatility), opponent, result)
        assert limit_state(updated) == updated


@pytest.mark.parametrize("compute", COMPUTE)
@pytest.mark.parametrize("result", ["win", "loss", "draw"])
def test_a_runaway_state_can_be_scored_again(compute, result):
    updated = compute(GlickoState(2_714_000.0, 350.0, 1514.0), 1500, result)
    assert limit_state(updated) == updated


def test_limits_do_not_change_an_ordinary_history():
    chesscom = GlickoState(CHESSCOM_INITIAL_RATING, INITIAL_RD)
    lichess = GlickoState(LICHESS_INITIAL_RATING, INITIAL_RD, INITIAL_VOLATILITY)
    results = ("checkmate_win", "resign", "draw", "checkmate_loss", "checkmate_win")
    for index in range(60):
        game = (600 + 200 * (index % 11), results[index % 5])
        chesscom = compute_chesscom_glicko(chesscom, *game)
        lichess = compute_lichess_glicko2(lichess, *game)
    # Calculated before the limits existed.
    assert (chesscom.rating, chesscom.rd) == pytest.approx(
        (1539.019011483413, 82.60489076664217), rel=1e-12
    )
    assert (lichess.rating, lichess.rd, lichess.volatility) == pytest.approx(
        (1537.061542725073, 94.00903011289965, 0.06023074067816978), rel=1e-12
    )


@pytest.mark.parametrize("compute", COMPUTE)
@pytest.mark.parametrize("opponent, limit", [(-1_000_000, 1), (0, 1), (4001, 4000), (1_000_000, 4000)])
def test_opponent_rating_is_limited(compute, opponent, limit):
    state = GlickoState(1500.0, 100.0, 0.06)
    for result in ("win", "loss", "draw"):
        assert compute(state, opponent, result) == compute(state, limit, result)
