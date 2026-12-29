"""The replies below an opening after a drill, and what they cost to read (g-drill-reply-api)."""
from __future__ import annotations

import uuid
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from sqlalchemy import event

from app import drill_reply_tree, drill_steering
from app.drill_practice import PracticeHistory, load_practice_history
from app.drill_reply_tree import MAX_REPLIES, load_reply_tree, numbered_moves
from app.drill_scheduler import Anchor, Focus, _line_to_anchor, build_reply_pool
from app.drill_steering import apply_uci_normalized, book_moves_at
from app.drill_variations import load_variation_histories
from app.models import DrillAssignment, DrillVariationClear, GameSession, SessionMove
from app.opening_densify import RoutingView
from app.opening_roots import get_opening_roots
from app.ply_coordinates import ply_after
from test_drill_scheduler import (
    BG5,
    NAJDORF,
    START,
    USER,
    _fen,
    _leaf_opening,
    _routing,
    _save,
    _start,
    _tiny_graph,
    _ucis,
)

MAIN = _ucis(
    "e4", "c5", "Nf3", "d6", "d4", "cxd4", "Nxd4", "Nf6", "Nc3", "a6",
    "Bg5", "e6", "f4", "Qc7", "Qf3", "b5", "f5",
)
F4 = MAIN[:13]
TO_BG5 = "6.Bg5"
TO_F4 = "6.Bg5 e6 7.f4"
TO_QF3 = "6.Bg5 e6 7.f4 Qc7 8.Qf3"
DRILL = dict(root=10, target=_fen(NAJDORF))
MISSED = dict(state="failed", reason="accuracy")

# Building one assigned route costs milliseconds, and its cache is small enough for one
# tree to empty. Nothing may reach any of these while a tree is read.
FORBIDDEN = (
    "app.drill_scheduler.plan_next_drill",
    "app.drill_scheduler.plan_explicit_drill",
    "app.drill_scheduler._checked_focus",
    "app.drill_scheduler._route_map",
    "app.drill_scheduler._lock_assignments",
    "app.drill_scheduler.choose_candidate",
    "app.drill_scheduler.assigned_route_map",
    "app.drill_steering.assigned_route_map",
    "app.drill_scheduler.route_map_for_session",
    "app.api.drills.plan_next_drill",
    "app.api.drills.plan_explicit_drill",
    "app.api.drills.route_map_for_session",
)


@pytest.fixture
def read(client, auth_headers, db_session):
    """Read one tree, checking that it plans nothing, writes nothing and reads history once."""

    def read_tree(session, *, user=USER, status=200):
        session_id = getattr(session, "id", session)
        headers = auth_headers(user_id=user)  # Seeds the user, so before recording.
        statements: list[str] = []

        def record(_conn, _cursor, statement, *_rest):
            statements.append(statement)

        routes = drill_steering._ASSIGNED_ROUTE_CACHE
        routes.clear()
        routes["seeded",] = seeded = object()
        bind = db_session.get_bind()
        event.listen(bind, "before_cursor_execute", record)
        try:
            with ExitStack() as patches:
                for name in FORBIDDEN:
                    patches.enter_context(patch(name, side_effect=AssertionError(name)))
                prefixes = patches.enter_context(
                    patch.object(drill_reply_tree, "_line_to_anchor", wraps=_line_to_anchor)
                )
                history = patches.enter_context(
                    patch.object(
                        drill_reply_tree, "load_practice_history",
                        wraps=drill_reply_tree.load_practice_history,
                    )
                )
                response = client.get(f"/api/drills/{session_id}/reply-tree", headers=headers)
            assert routes == {("seeded",): seeded}
        finally:
            event.remove(bind, "before_cursor_execute", record)
            routes.clear()
        assert response.status_code == status, response.text
        assert [s for s in statements if not s.lstrip().startswith("SELECT")] == []
        assert history.call_count <= 1
        if status != 200:
            return None
        assert prefixes.call_count == 1
        body = response.json()
        assert history.call_count == (body["empty_reason"] not in EARLY_REASONS)
        _check_shape(body)
        return body

    return read_tree


EARLY_REASONS = {"anchor_off_book", "anchor_unavailable", "no_book_replies"}


def _check_shape(body) -> None:
    """What every response must satisfy, whatever is in it."""
    assert (body["groups"] == []) == (body["empty_reason"] is not None)
    groups = {group["id"]: group for group in body["groups"]}
    replies = _replies(body)
    assert len(groups) == len(body["groups"])
    assert len(replies) == sum(group["total"] for group in body["groups"]) <= MAX_REPLIES
    assert set(body["played_group_ids"]) <= set(groups)
    assert body["truncated"] == (
        body["root_truncated"] or any(r["children_truncated"] for r in replies.values())
    )
    listed = [child for reply in replies.values() for child in reply["child_group_ids"]]
    roots = [group["id"] for group in body["groups"] if group["parent_reply_id"] is None]
    assert Counter([*listed, *roots]) == Counter(groups.keys())
    replayed: dict[tuple[str, ...], list[str]] = {(): [START]}

    def positions(line: tuple[str, ...]) -> list[str]:
        if line not in replayed:
            before = positions(line[:-1])
            replayed[line] = [*before, apply_uci_normalized(before[-1], line[-1])]
        return replayed[line]

    for group in body["groups"]:
        assert group["replies"] and group["total"] == len(group["replies"])
        assert group["cleared"] == sum(r["progress"]["clear_count"] > 0 for r in group["replies"])
        for reply in group["replies"]:
            pick = reply["pick"]
            line = [*pick["line"], pick["uci"]]
            passed = positions(tuple(line))
            assert pick["parent_fen"] == group["decision_fen"] == passed[-2]
            assert reply["position_fen"] == passed[-1]
            assert len(set(passed)) == len(passed)
            assert (reply["focus_option"] is None) == (
                reply["focus_unavailable_reason"] is not None
            )
            if reply["focus_option"] is not None:
                assert reply["focus_option"] == {"fen": reply["position_fen"], "line": line}
            for child in reply["child_group_ids"]:
                assert groups[child]["parent_reply_id"] == reply["id"]
                assert groups[child]["replies"][0]["pick"]["line"][: len(line)] == line


def _replies(body) -> dict[str, dict]:
    return {reply["id"]: reply for group in body["groups"] for reply in group["replies"]}


def _rows(body) -> dict[str, dict]:
    """By the moves from the opening, such as ``6.Bg5 e6 7.f4``."""
    return {reply["preview"]: reply for reply in _replies(body).values()}


def _played(body) -> list[tuple[str | None, int, int]]:
    groups = {group["id"]: group for group in body["groups"]}
    return [
        (groups[i]["player_move"], groups[i]["cleared"], groups[i]["total"])
        for i in body["played_group_ids"]
    ]


def _assign(db, session, *, focus=None, reply=None, **values):
    """Mark a saved drill as scheduled under the Najdorf unless told otherwise."""
    edge = {}
    if reply is not None:
        edge = dict(
            parent_fen=_fen(reply[:-1]), reply_uci=reply[-1], position_fen=_fen(reply)
        )
        session.drill_line, session.drill_route_mode = " ".join(reply), "prefer_line"
    db.add(DrillAssignment(**{
        **dict(
            session_id=session.id, user_id=USER, player_color=session.player_color,
            kind="explicit" if reply is not None else "next",
            draw=None if reply is not None else "fallback",
            fallback_reason=None if reply is not None else "no_known_move",
            anchor_fen=_fen(NAJDORF), anchor_route_mode="auto",
            focus_fen=_fen(focus) if focus else None,
            focus_line=" ".join(focus) if focus else None,
            scheduler_version=1, created_at=session.started_at,
        ),
        **edge, **values,
    }))
    db.commit()
    return session


# --- who can read it, and when --------------------------------------------------------


def test_only_the_owner_of_a_finished_drill_can_read_it(read, db_session):
    drill = _save(db_session, MAIN[:12], **DRILL, accepted=12)
    read(uuid.uuid4(), status=404)
    read(drill, user=USER + 1, status=403)
    read(_save(db_session, MAIN[:12], mode="normal"), status=400)
    read(_save(db_session, MAIN[:12], **DRILL, state="converted", rated_ply=10), status=400)
    for state in ("active", "root_reached"):
        live = _save(db_session, MAIN[:12], **DRILL, state=state, status="active")
        read(live, status=409)
    assert read(drill)["version"] == 1


@pytest.mark.parametrize("ending", [
    dict(**MISSED, status="active"),
    dict(state="failed", reason="off_route", status="active", root=None),
    dict(**MISSED),
    dict(state="failed", reason="natural_end"),
    dict(state="abandoned"),
])
def test_every_way_of_stopping_is_accepted(read, db_session, ending):
    drill = _save(db_session, MAIN[:12], **{**DRILL, **ending})
    assert read(drill)["groups"][0]["total"] == 11


def test_start_says_that_trees_are_available(client, auth_headers):
    body = _start(client, auth_headers, schedule={"kind": "next"}).json()
    assert body["reply_tree_version"] == 1


# --- the tree -------------------------------------------------------------------------


def test_the_najdorf_has_a_total_at_each_decision(read, db_session):
    drill = _save(db_session, MAIN, **DRILL, accepted=16)
    body = read(drill)
    assert _played(body) == [
        (None, 1, 11), ("6...e6", 0, 7), ("7...Qc7", 0, 2), ("8...b5", 0, 3)
    ]
    rows = _rows(body)
    assert rows["6.Bg5 e6 7.f4 Qc7 8.Qf3 b5 9.f5"]["san"] == "9.f5"
    # A leaf can still be picked; there is only nothing to explore below it.
    leaf = rows["6.Bg5 e6 7.f4 Qc7 8.Bxf6"]
    assert (leaf["san"], leaf["focus_unavailable_reason"]) == ("8.Bxf6", "no_book_replies")
    assert (body["anchor"]["opening_key"], body["anchor"]["line"]) == (_fen(NAJDORF), None)
    assert not body["truncated"] and body["focus"] is None


def test_replies_nobody_has_faced_are_listed(read, db_session):
    body = read(_save(db_session, MAIN[:16], **DRILL, accepted=16))
    root = body["groups"][0]
    assert {r["pick"]["uci"] for r in root["replies"]} == {
        move.uci for move in book_moves_at(_routing(), _fen(NAJDORF))
    }
    assert sum(r["progress"]["best_run"] == 0 for r in root["replies"]) == 10


def test_learning_a_move_opens_the_way_below_it(read, db_session):
    drill = _save(db_session, MAIN[:15], **DRILL, accepted=14)
    qf3 = _rows(read(drill))[TO_QF3]
    assert (qf3["focus_unavailable_reason"], qf3["child_group_ids"]) == ("no_known_move", [])
    _save(db_session, MAIN[:16], mode="normal")
    body = read(drill)
    qf3 = _rows(body)[TO_QF3]
    assert qf3["focus_option"] is not None and len(qf3["child_group_ids"]) == 1
    # The move was learned elsewhere, so this drill's own path still stops before it.
    assert [move for move, *_ in _played(body)] == [None, "6...e6", "7...Qc7"]


def test_the_players_choices_are_separate_and_most_played_first(read, db_session):
    sicilian = _ucis("e4", "c5")
    white = dict(root=2, target=_fen(sicilian), color="white")
    drill = _save(db_session, sicilian, **white)
    assert read(drill)["empty_reason"] == "no_known_move"
    _save(db_session, _ucis("e4", "c5", "Nf3", "d6"), mode="normal", color="white")
    assert [g["player_move"] for g in read(drill)["groups"]] == ["2.Nf3"]
    for san, games in (("Nc3", 2), ("c3", 1)):
        for _ in range(games):
            _save(db_session, _ucis("e4", "c5", san, "Nc6"), mode="normal", color="white")
    body = read(drill)
    # Nc3 has two games. The others tie, and c2c3 sorts before g1f3.
    assert [g["player_move"] for g in body["groups"]] == ["2.Nc3", "2.c3", "2.Nf3"]
    assert [g["parent_reply_id"] for g in body["groups"]] == [None] * 3
    assert body["groups"][0]["replies"][0]["preview"].startswith("2.Nc3 ")
    assert body["played_group_ids"] == []


def test_a_guided_first_move_names_the_group_it_was_drilled_in(read, db_session):
    line = _ucis("e4", "c5", "Nf3", "d6", "d4")
    _save(db_session, line[:4], mode="normal", color="white")
    drill = _save(
        db_session, line, root=4, target=_fen(line[:4]), color="white", **MISSED
    )
    _assign(db_session, drill, reply=line[:4], anchor_fen=_fen(line[:2]))
    body = read(drill)
    assert [move for move, *_ in _played(body)] == ["2.Nf3"]
    assert _rows(body)["2.Nf3 d6"]["progress"]["missed_last_time"]


def test_transpositions_share_progress_and_keep_their_own_rows(read, db_session):
    """5.O-O and 5.Nf3 in either order reach one position with the same clears."""
    line = _ucis("d4", "Nf6", "c4", "e6", "g3")
    everything = _everything(_fen(line), "white")
    drill = _save(db_session, line, root=5, target=_fen(line), color="white")
    with patch.object(drill_reply_tree, "load_practice_history", return_value=everything):
        tree = load_reply_tree(
            db_session, _routing(), drill, Anchor(_fen(line), None, "auto"), None
        )
    rows = [reply for group in tree.groups for reply in group.replies]
    shared = {
        position for position, count in Counter(r.position_fen for r in rows).items() if count > 1
    }
    assert shared
    assert len({row.id for row in rows}) == len(rows)
    for position in shared:
        same = [row for row in rows if row.position_fen == position]
        assert len({(*row.parent_line, row.uci) for row in same}) == len(same)


# --- the results of the drill that just ended ------------------------------------------


def test_the_finished_drill_counts_and_progress_before_it_does_not(
    read, client, auth_headers, db_session
):
    drill = _save(db_session, MAIN[:16], **DRILL, accepted=14, **MISSED)
    rows = _rows(read(drill))
    states = [tuple(rows[row]["progress"].values()) for row in (TO_BG5, TO_F4, TO_QF3)]
    # best_run, clear_count, missed_last_time
    assert states == [(2, 0, False), (1, 0, False), (0, 0, True)]
    earlier = client.get(
        f"/api/drills/{drill.id}/progress", headers=auth_headers(user_id=USER)
    ).json()
    assert earlier["variations"] == {}


def test_a_miss_beside_a_best_or_a_clear_never_lowers_a_count(read, db_session):
    _save(db_session, MAIN[:16], hours=0, **DRILL, accepted=16)  # Clears 6.Bg5.
    miss_best = _save(db_session, MAIN[:14], hours=1, **DRILL, accepted=12, **MISSED)
    rows = _rows(read(miss_best))
    assert tuple(rows[TO_F4]["progress"].values()) == (2, 0, True)
    miss_clear = _save(db_session, MAIN[:12], hours=2, **DRILL, **MISSED)
    body = read(miss_clear)
    assert tuple(_rows(body)[TO_BG5]["progress"].values()) == (3, 1, True)
    assert _played(body) == [(None, 1, 11)]


def test_a_clear_in_passing_survives_its_deleted_moves(read, db_session):
    drill = _save(db_session, MAIN[:12], **DRILL, accepted=12)
    db_session.add(DrillVariationClear(
        session_id=drill.id, user_id=USER, player_color="black", position_fen=_fen(F4),
        cleared_ply=18,
    ))
    db_session.commit()
    body = read(drill)
    assert _rows(body)[TO_F4]["progress"]["clear_count"] == 1
    assert _played(body) == [(None, 0, 11), ("6...e6", 1, 7)]


def test_progress_is_the_shared_history_and_only_this_colours(read, db_session):
    """Strictness, recovery, repeats and time away are decided in one place."""
    _save(db_session, MAIN[:16], hours=0, **DRILL, accepted=16, cp=20)
    _save(db_session, MAIN[:12], hours=1, **DRILL, **MISSED, cp=0)  # Tighter: no flag.
    _save(db_session, MAIN[:14], hours=2, **DRILL, accepted=12, **MISSED)
    _save(db_session, MAIN[:16], hours=40, **DRILL, accepted=16)
    _save(db_session, MAIN[:12], hours=41, **DRILL, **MISSED, cp=50)
    _save(db_session, MAIN[:15], hours=42, **DRILL, accepted=15, color="white")
    last = _save(db_session, MAIN[:15], hours=43, **DRILL, accepted=14)
    body = read(last)
    shared = load_variation_histories(
        db_session, _routing(), user_id=USER, player_color="black"
    )
    faced = 0
    for reply in _replies(body).values():
        history = shared.get(reply["position_fen"])
        faced += history is not None
        assert tuple(reply["progress"].values()) == (
            (history.best_run, history.clear_count, history.missed_last_time)
            if history is not None else (0, 0, False)
        )
    assert faced >= 3
    assert _rows(body)[TO_BG5]["progress"]["clear_count"] == 2


# --- the played path ------------------------------------------------------------------


@pytest.mark.parametrize("known_before", [False, True])
def test_a_missed_move_never_opens_its_own_group(read, db_session, known_before):
    if known_before:
        _save(db_session, MAIN, mode="normal")
    drill = _save(db_session, MAIN[:16], **DRILL, accepted=14, **MISSED)
    assert [move for move, *_ in _played(read(drill))] == [None, "6...e6", "7...Qc7"]


@pytest.mark.parametrize("change,moves", [
    ({}, [None, "6...e6", "7...Qc7", "8...b5"]),
    # Older drills saved no accepted ply. The opponent's answer is the evidence.
    ({"accepted": None}, [None, "6...e6", "7...Qc7", "8...b5"]),
    ({"accepted": None, "plies": 16}, [None, "6...e6", "7...Qc7"]),
    ({"accepted": None, "plies": 12}, [None]),
    # A takeback left fewer moves than were once accepted.
    ({"plies": 13}, [None, "6...e6"]),
    ({"without": 13}, [None, "6...e6"]),
    ({"root": None}, []),
])
def test_the_played_path_needs_accepted_moves_without_a_gap(read, db_session, change, moves):
    options = {**DRILL, "accepted": 16, "plies": 17, "without": None, **change}
    plies, without = options.pop("plies"), options.pop("without")
    # Known from elsewhere, so only this drill's evidence can shorten its path.
    _save(db_session, MAIN, mode="normal")
    drill = _save(db_session, MAIN[:plies], hours=1, **options)
    for move in db_session.query(SessionMove).filter_by(session_id=drill.id):
        if ply_after(move.move_number, move.color) == without:
            db_session.delete(move)
    db_session.commit()
    assert [move for move, *_ in _played(read(drill))] == moves


def test_the_opening_is_found_where_it_was_really_reached(read, db_session):
    """Another move order can reach the opening earlier than its preferred line does."""
    slow = _ucis("e4", "c5", "Nf3", "Nc6", "d4", "cxd4", "Nxd4", "e6", "Nc3")
    quick = _ucis("e4", "c5", "Nf3", "e6", "d4", "cxd4", "Nxd4", "Nc6", "Nc3")
    assert _fen(slow) == _fen(quick)
    played = [*quick, *_ucis(*"e4 c5 Nf3 e6 d4 cxd4 Nxd4 Nc6 Nc3 Qc7 Be3 a6".split())[9:]]
    drill = _save(db_session, played, root=9, target=_fen(slow), accepted=12)
    drill.drill_line, drill.drill_route_mode = " ".join(slow), "prefer_line"
    db_session.commit()
    body = read(drill)
    assert body["groups"] and body["groups"][0]["player_move"] == "5...Qc7"
    # Picks always use the preferred line, never the order this drill happened to take.
    assert body["groups"][0]["replies"][0]["pick"]["line"][: len(slow)] == slow
    assert [move for move, *_ in _played(body)][:1] == ["5...Qc7"]


def _tree(db, routing, session, anchor, focus=None):
    return load_reply_tree(db, routing, session, anchor, focus)


def test_a_detour_outside_the_book_ends_the_played_path(db_session):
    book = _ucis("e4", "e5", "Nf3", "Nc6", "Bc4", "Nf6")
    routing = RoutingView(_tiny_graph([book]))
    opening = book[:1]
    # 2.Bc4 is not in this book, and the same position comes back three plies later.
    detour = _ucis("e4", "e5", "Bc4", "Nc6", "Nf3", "Nf6")
    assert _fen(detour) == _fen(book)
    drill = _save(db_session, detour, root=1, target=_fen(opening), accepted=6)
    _save(db_session, book, mode="normal")
    tree = _tree(db_session, routing, drill, Anchor(_fen(opening), None, "auto"))
    moves = {group.id: group.player_move for group in tree.groups}
    assert [moves[i] for i in tree.played_group_ids] == ["1...e5"]
    # The later position is still there, by its own line.
    assert "2...Nc6" in moves.values()


def test_a_line_never_repeats_a_position(db_session):
    # A book that shuffles back to the opening, and one that shuffles back to the start.
    shuffle = _ucis("e4", "e5", "Nf3", "Nf6", "Ng1", "Ng8", "Nc3", "Nc6")
    routing = RoutingView(_tiny_graph([shuffle]))
    opening = shuffle[:2]
    assert _fen(shuffle[:6]) == _fen(opening)
    for hours in range(2):
        _save(db_session, shuffle, hours=hours, mode="normal", color="white")
    drill = _save(db_session, shuffle, root=2, target=_fen(opening), color="white", accepted=7)
    tree = _tree(db_session, routing, drill, Anchor(_fen(opening), None, "auto"))
    lines = [(*r.parent_line, r.uci) for group in tree.groups for r in group.replies]
    assert tuple(shuffle[:4]) in lines and tuple([*opening, *shuffle[6:]]) in lines
    assert max(map(len, lines)) == 4
    after_nf6 = next(
        r for group in tree.groups for r in group.replies if r.san == "2...Nf6"
    )
    assert after_nf6.practice_gap == "no_book_replies"


@pytest.mark.parametrize("limit,totals,gap", [
    (10, [], None),
    (11, [11], "no_book_replies"),
    # The player's move fits, and the reply to it does not.
    (12, [11], "no_book_replies"),
    (13, [11, 7], None),
])
def test_the_length_limit_counts_the_reply(db_session, monkeypatch, limit, totals, gap):
    drill = _save(db_session, MAIN, **DRILL, accepted=16)
    monkeypatch.setattr(drill_reply_tree, "MAX_DRILL_LINE_PLY", limit)
    tree = _tree(db_session, _routing(), drill, Anchor(_fen(NAJDORF), None, "auto"))
    assert [len(group.replies) for group in tree.groups] == totals
    if totals:
        bg5 = next(r for r in tree.groups[0].replies if r.uci == BG5[-1])
        assert bg5.practice_gap == gap
    else:
        assert tree.empty_reason == "no_book_replies"


# --- nothing to show ------------------------------------------------------------------


def test_an_empty_tree_says_why(read, db_session):
    off_book = _ucis("h4", "h5", "Rh3")
    drill = _save(db_session, off_book, root=3, target=_fen(off_book), color="black")
    drill.drill_line = " ".join(off_book)
    leaf = _save(db_session, MAIN[:2], root=2, target=_leaf_opening(), color="white")
    broken = _save(db_session, MAIN[:12], **DRILL, accepted=12)
    _assign(db_session, broken, anchor_line="e2e4 e7e5", anchor_route_mode="prefer_line")
    assert [read(d)["empty_reason"] for d in (drill, leaf, broken)] == [
        "anchor_off_book", "no_book_replies", "anchor_unavailable"
    ]


def test_an_opening_dropped_from_the_book_is_named_by_the_drills_line(
    read, client, auth_headers, db_session
):
    """Only the route is left to name it: not registered any more, and no line of its own."""
    dropped = _ucis("h4", "h5", "Rh3")
    route = [*dropped, *_ucis("h4", "h5", "Rh3", "d5", "Nf3")[3:]]
    drill = _save(db_session, route, root=5, target=_fen(route), color="black", **MISSED)
    _assign(db_session, drill, reply=route, anchor_fen=_fen(dropped))
    body = read(drill)
    assert body["empty_reason"] == "anchor_off_book"
    assert (body["anchor"]["opening_key"], body["anchor"]["line"]) == (_fen(dropped), None)
    # The opening's own depth, not that of the reply the route goes on to.
    assert body["anchor"]["depth"] == len(dropped)
    contract = client.get(f"/api/drills/{drill.id}", headers=auth_headers(user_id=USER)).json()
    assert contract["assignment"]["anchor"] == body["anchor"]


def test_an_opening_line_that_cannot_be_drilled_offers_nothing(
    read, client, auth_headers, db_session
):
    """``auto`` allows only book moves on the way there, so picks along this line are refused."""
    book = MAIN[:12]
    order = _ucis(
        "e4", "c5", "Nf3", "a6", "d4", "cxd4", "Nxd4", "d6", "Nc3", "Nf6", "Bg5", "e6"
    )
    opening = _fen(book)
    # ``/start`` keeps the line only because this opening is not a registered one.
    assert _fen(order) == opening and get_opening_roots().get_root(opening) is None

    def start(mode, **extra):
        return _start(
            client, auth_headers, target=opening, line=order, route_mode=mode, **extra
        )

    trees = {}
    for mode in ("auto", "prefer_line"):
        drill = db_session.get(GameSession, uuid.UUID(start(mode).json()["session_id"]))
        assert (drill.drill_line, drill.drill_route_mode) == (" ".join(order), mode)
        drill.status, drill.drill_state = "ended", "abandoned"
        db_session.commit()
        trees[mode] = read(drill)
    assert trees["auto"]["empty_reason"] == "anchor_unavailable"
    pick = trees["prefer_line"]["groups"][0]["replies"][0]["pick"]
    assert pick["line"] == order

    def explicit(mode, line):
        schedule = {"kind": "explicit", "reply": {**pick, "line": line}}
        return start(mode, schedule=schedule).status_code

    assert (explicit("auto", order), explicit("prefer_line", order)) == (422, 201)
    # The line is what is refused, not the reply.
    assert explicit("auto", book) == 201


def test_only_the_starting_position_needs_no_line_to_it(db_session):
    # This small book has no names, and lists its replies all the same.
    routing = RoutingView(_tiny_graph([MAIN]))
    drill = _save(db_session, MAIN[:3], root=0, target=START, color="white", accepted=3)
    tree = _tree(db_session, routing, drill, Anchor(START, None, "auto"))
    assert (tree.prefix, tree.groups[0].player_move) == ([], "1.e4")
    assert tree.groups[0].replies[0].preview.startswith("1.e4 ")
    assert len(tree.played_group_ids) == 2
    with patch.object(drill_reply_tree, "_line_to_anchor", return_value=[]):
        tree = _tree(db_session, routing, drill, Anchor(_fen(NAJDORF), None, "auto"))
    assert tree.empty_reason == "anchor_unavailable"


def test_moves_are_numbered_from_either_side():
    assert numbered_moves(["Bg5", "e6", "f4"], 10) == "6.Bg5 e6 7.f4"
    assert numbered_moves(["e6", "f4"], 11) == "6...e6 7.f4"
    assert numbered_moves([], 3) == ""


# --- focus ----------------------------------------------------------------------------


def test_picks_know_whether_they_keep_the_focus(read, db_session):
    drill = _assign(db_session, _save(db_session, MAIN, **DRILL, accepted=16), focus=F4)
    body = read(drill)
    assert body["focus"] == {"fen": _fen(F4), "line": F4}
    rows = _rows(body)
    inside = {row for row, reply in rows.items() if reply["within_focus"]}
    assert inside == {row for row in rows if row.startswith(f"{TO_F4} ")}
    assert TO_QF3 in inside
    # The reply that leads to the focus is not below it.
    assert not rows[TO_F4]["within_focus"]


def test_another_way_to_the_focus_also_keeps_it(db_session):
    """The focus is a position, so a transposition into it is inside as well."""
    first = _ucis("e4", "e5", "Nf3", "Nc6", "Nc3", "Nf6", "Bb5")
    second = _ucis("e4", "e5", "Nc3", "Nf6", "Nf3", "Nc6", "Bb5")
    # 3...Nf6 and 3...Nc6 reach the four knights, where White is to move.
    line = [*first, "a7a6"]
    routing = RoutingView(_tiny_graph([line, second]))
    for moves in (line, second):
        _save(db_session, moves, mode="normal", color="white")
    drill = _save(db_session, line, root=2, target=_fen(line[:2]), color="white", accepted=7)
    focus = Focus(_fen(first[:6]), first[:6])
    tree = _tree(db_session, routing, drill, Anchor(_fen(line[:2]), None, "auto"), focus)
    below = [r for g in tree.groups for r in g.replies if r.san == "4...a6"]
    assert len(below) == 2 and all(r.within_focus for r in below)
    into = [r for g in tree.groups for r in g.replies if r.position_fen == focus.fen]
    assert len(into) == 2 and not any(r.within_focus for r in into)


# --- the limit ------------------------------------------------------------------------


def _everything(fen: str, color: str, routing: RoutingView | None = None) -> PracticeHistory:
    """A player who knows every book move below ``fen``."""
    pool = build_reply_pool(routing or _routing(), fen, color)
    return PracticeHistory(
        variations={}, known_moves=dict.fromkeys(pool.edges, 1), faced={}, last_faced={},
        last_faced_edge={}, drills=(),
    )


def test_a_large_opening_is_cut_at_whole_groups(read, db_session):
    opening = _ucis("e4")
    line = MAIN[:15]
    pool = build_reply_pool(_routing(), _fen(opening), "black")
    assert len(pool.candidates) > 3000
    drill = _save(db_session, line, root=1, target=_fen(opening), accepted=14)
    # Beside the played path and deep enough that a breadth-first cut would lose it.
    focus = _ucis("e4", "e5", "Nf3", "Nc6", "Bb5", "a6", "Ba4", "Nf6", "O-O")
    _assign(db_session, drill, anchor_fen=_fen(opening), focus=focus)
    with patch.object(
        drill_reply_tree, "load_practice_history",
        return_value=_everything(_fen(opening), "black"),
    ):
        body = read(drill)
        again = read(drill)
    assert body == again
    assert body["truncated"] and not body["root_truncated"]
    assert MAX_REPLIES - 30 < len(_replies(body)) <= MAX_REPLIES
    assert [move for move, *_ in _played(body)] == [
        "1...c5", "2...d6", "3...cxd4", "4...Nf6", "5...a6", "6...e6", "7...Qc7"
    ]
    rows = _rows(body)
    assert "1...e5 2.Nf3 Nc6 3.Bb5 a6 4.Ba4 Nf6 5.O-O" in rows
    routing = _routing()
    for group in body["groups"]:
        # Totals are the book's, never what happened to fit.
        assert group["total"] == len(book_moves_at(routing, group["decision_fen"]))
    cut = [r for r in rows.values() if r["children_truncated"]]
    assert cut and all(r["focus_option"] is not None for r in cut)
    # What was left out is not mistaken for the end of the book.
    ends = [r for r in rows.values() if not r["child_group_ids"] and not r["children_truncated"]]
    assert all(r["focus_unavailable_reason"] == "no_book_replies" for r in ends)


@pytest.mark.parametrize("opening,played", [
    (MAIN[:1], ["1...c5"]),  # The player moves first there, and the first move was guided.
    (MAIN[:2], [None]),
])
def test_a_miss_on_the_first_move_keeps_the_drilled_reply(read, db_session, opening, played):
    """Nothing was accepted, so the played path stops at the opening. The reply still shows."""
    reply = MAIN[:11]
    drill = _save(db_session, MAIN[:12], root=11, target=_fen(reply), **MISSED)
    _assign(db_session, drill, reply=reply, anchor_fen=_fen(opening))
    with patch.object(
        drill_reply_tree, "load_practice_history",
        return_value=_everything(_fen(opening), "black"),
    ):
        body = read(drill)
    assert body["truncated"]
    assert f"r:{'.'.join(reply[len(opening):])}" in _replies(body)
    assert [move for move, *_ in _played(body)] == played


def test_groups_left_out_at_the_opening_are_marked_there(db_session, monkeypatch):
    routing = RoutingView(_tiny_graph([
        _ucis("d4", "d5"), _ucis("d4", "Nf6"), _ucis("e4", "e5"), _ucis("e4", "c5"),
        _ucis("g3", "d5"),
    ]))
    drill = _save(db_session, MAIN[:2], root=0, target=START, color="white")
    knows_all = _everything(START, "white", routing)

    def moves(limit):
        monkeypatch.setattr(drill_reply_tree, "MAX_REPLIES", limit)
        with patch.object(drill_reply_tree, "load_practice_history", return_value=knows_all):
            tree = _tree(db_session, routing, drill, Anchor(START, None, "auto"))
        assert tree.truncated == tree.root_truncated
        return [group.player_move for group in tree.groups], tree.root_truncated

    assert moves(5) == (["1.d4", "1.e4", "1.g3"], False)
    assert moves(4) == (["1.d4", "1.e4"], True)
    # The drilled move comes first. 1.g3 would still fit after it, but skipping 1.d4 would
    # make what is shown depend on the size of a group.
    assert moves(3) == (["1.e4"], True)


def test_history_is_loaded_for_the_whole_opening_at_once(db_session):
    drill = _save(db_session, MAIN, **DRILL, accepted=16)
    with patch.object(
        drill_reply_tree, "load_practice_history", wraps=load_practice_history
    ) as history:
        _tree(db_session, _routing(), drill, Anchor(_fen(NAJDORF), None, "auto"))
    (call,) = history.call_args_list
    assert call.kwargs["edges"] == build_reply_pool(_routing(), _fen(NAJDORF), "black").edges
