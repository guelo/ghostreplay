"""The book replies below an opening, and what the player has achieved on each (g-drill-reply-api).

One read after a drill, for choosing the next one. It follows only moves the player knows
and lists every book reply they can meet there. A row is one *occurrence* of a reply, named
by the moves that lead to it from the opening, because the same position can be reached in
several ways. Progress is shared by position, as everywhere else.

Nothing here plans a drill. A listed line is a book line that repeats no position and stays
inside the length limit. ``/start`` alone decides whether it can be drilled, because
checking one route costs milliseconds and a tree has hundreds.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.drill_practice import PracticeHistory, accepted_plies, load_practice_history
from app.drill_scheduler import Anchor, Focus, _line_to_anchor, build_reply_pool
from app.drill_steering import (
    MAX_DRILL_LINE_PLY,
    DrillStructuralMove,
    book_moves_at,
    validate_drill_line,
)
from app.drill_variations import (
    NO_HISTORY,
    START_POSITION_FEN,
    VariationHistory,
    position_key,
)
from app.fen import active_color
from app.models import GameSession, SessionMove
from app.opening_densify import RoutingView
from app.ply_coordinates import ply_after

# Bump when the response stops being compatible with older browsers.
REPLY_TREE_VERSION = 1
# Following 1.e4 through the whole book would list thousands.
MAX_REPLIES = 256

PracticeGap = Literal["no_book_replies", "no_known_move"]
EmptyReason = Literal[
    "anchor_off_book", "anchor_unavailable", "no_book_replies", "no_known_move"
]


@dataclass(frozen=True)
class TreeReply:
    id: str
    uci: str
    # With its move number, such as "7.f4".
    san: str
    position_fen: str
    parent_fen: str
    # From the standard start to ``parent_fen``.
    parent_line: tuple[str, ...]
    # Both sides' numbered moves, from the opening through the reply.
    preview: str
    history: VariationHistory
    # The focus lies between the opening and the position before the reply.
    within_focus: bool
    # Why no drill can be chosen below this reply. None when one can.
    practice_gap: PracticeGap | None
    child_group_ids: tuple[str, ...]
    children_truncated: bool


@dataclass(frozen=True)
class TreeGroup:
    """One decision by the opponent, with every eligible reply."""

    id: str
    parent_reply_id: str | None
    decision_fen: str
    # The player's move that led here, such as "6...e6". None at the opening itself.
    player_move: str | None
    replies: tuple[TreeReply, ...]


@dataclass(frozen=True)
class ReplyTree:
    # The line to the opening, or None when it has no usable one.
    prefix: list[str] | None
    # The groups at the opening first, then level by level.
    groups: tuple[TreeGroup, ...] = ()
    played_group_ids: tuple[str, ...] = ()
    root_truncated: bool = False
    empty_reason: EmptyReason | None = None

    @property
    def truncated(self) -> bool:
        return self.root_truncated or any(
            reply.children_truncated for group in self.groups for reply in group.replies
        )


@dataclass(frozen=True)
class _Place:
    """One way to a position. ``seen`` holds every position passed since the start."""

    fen: str
    seen: frozenset[str]
    # Since the opening.
    ucis: tuple[str, ...] = ()
    sans: tuple[str, ...] = ()
    past_focus: bool = False

    @property
    def path(self) -> str:
        return ".".join(self.ucis)


@dataclass(frozen=True)
class _Group:
    place: _Place
    parent_reply_id: str | None
    moves: tuple[DrillStructuralMove, ...]

    @property
    def id(self) -> str:
        return f"g:{self.place.path}"


@dataclass(frozen=True)
class _Reply:
    move: DrillStructuralMove
    place: _Place
    # Every group below it, whether or not the response has room for them.
    children: tuple[_Group, ...]
    gap: PracticeGap | None

    @property
    def id(self) -> str:
        return f"r:{self.place.path}"


def numbered_moves(sans: Sequence[str], plies_before: int) -> str:
    """``6.Bg5 e6 7.f4``, or ``6...e6 7.f4`` when Black moves first."""
    parts = []
    for ply, san in enumerate(sans, plies_before + 1):
        if ply % 2:
            parts.append(f"{(ply + 1) // 2}.{san}")
        else:
            parts.append(san if parts else f"{ply // 2}...{san}")
    return " ".join(parts)


class _Builder:
    """Adds whole groups, most wanted first, until one no longer fits."""

    def __init__(
        self,
        routing: RoutingView,
        practice: PracticeHistory,
        *,
        player_color: str,
        prefix: list[str],
        opening: _Place,
        focus_fen: str | None,
    ) -> None:
        self._routing = routing
        self._practice = practice
        self._prefix = prefix
        self._opening = opening
        self._focus_fen = focus_fen
        self._opponent_first = active_color(opening.fen) != player_color
        self._added: dict[str, tuple[_Reply, ...]] = {}
        self._size = 0
        self._full = False
        self.gap: PracticeGap | None = None
        if self._opponent_first:
            moves = self._moves(opening)
            self.roots = (_Group(opening, None, moves),) if moves else ()
            self.gap = None if moves else "no_book_replies"
        else:
            self.roots, self.gap = self._groups_after(opening, None)

    def _moves(self, place: _Place) -> tuple[DrillStructuralMove, ...]:
        if len(self._prefix) + len(place.ucis) >= MAX_DRILL_LINE_PLY:
            return ()
        return tuple(
            move
            for move in book_moves_at(self._routing, place.fen)
            if move.resulting_fen not in place.seen
        )

    def _after(self, place: _Place, move: DrillStructuralMove) -> _Place:
        return _Place(
            fen=move.resulting_fen,
            seen=place.seen | {move.resulting_fen},
            ucis=(*place.ucis, move.uci),
            sans=(*place.sans, move.san),
            past_focus=place.past_focus or move.resulting_fen == self._focus_fen,
        )

    def _groups_after(
        self, place: _Place, parent_reply_id: str | None
    ) -> tuple[tuple[_Group, ...], PracticeGap | None]:
        """The groups behind the player's known moves, or why there are none."""
        known: list[tuple[int, str, _Group]] = []
        unknown: list[DrillStructuralMove] = []
        for move in self._moves(place):
            sessions = self._practice.known_moves.get((place.fen, move.resulting_fen), 0)
            if not sessions:
                unknown.append(move)
                continue
            after = self._after(place, move)
            replies = self._moves(after)
            if replies:
                known.append((-sessions, move.uci, _Group(after, parent_reply_id, replies)))
        if known:
            known.sort(key=lambda item: item[:2])
            return tuple(group for _sessions, _uci, group in known), None
        if any(self._moves(self._after(place, move)) for move in unknown):
            return (), "no_known_move"
        return (), "no_book_replies"

    def _add(self, group: _Group) -> bool:
        if group.id in self._added:
            return True
        # Stop for good, so that what is left out never depends on the size of a group.
        self._full = self._full or self._size + len(group.moves) > MAX_REPLIES
        if self._full:
            return False
        replies = []
        for move in group.moves:
            place = self._after(group.place, move)
            children, gap = self._groups_after(place, f"r:{place.path}")
            replies.append(_Reply(move, place, children, gap))
        self._added[group.id] = tuple(replies)
        self._size += len(replies)
        return True

    def follow(self, positions: Sequence[str]) -> tuple[list[_Group], list[_Group]]:
        """Add the groups a line passes, given its positions after the opening.

        Stops where the line leaves the tree. Also returns the groups of the player's
        other known moves along the way.
        """
        rest = iter(positions)
        fen = self._opening.fen if self._opponent_first else next(rest, None)
        options: tuple[_Group, ...] = self.roots
        passed: list[_Group] = []
        beside: list[_Group] = []
        while True:
            group = next((g for g in options if g.place.fen == fen), None)
            if group is None or not self._add(group):
                return passed, beside
            passed.append(group)
            beside.extend(other for other in options if other is not group)
            played = next(rest, None)
            reply = next(
                (r for r in self._added[group.id] if r.place.fen == played), None
            )
            if reply is None:
                return passed, beside
            options = reply.children
            fen = next(rest, None)

    def add_all(self, groups: Iterable[_Group]) -> None:
        for group in groups:
            if not self._add(group):
                return

    def add_by_level(self) -> None:
        waiting = deque(self.roots)
        while waiting:
            group = waiting.popleft()
            if not self._add(group):
                return
            for reply in self._added[group.id]:
                waiting.extend(reply.children)

    def groups(self) -> tuple[TreeGroup, ...]:
        """What was added, level by level whatever order it was added in."""
        found: list[TreeGroup] = []
        waiting = deque(self.roots)
        while waiting:
            group = waiting.popleft()
            if group.id not in self._added:
                continue
            found.append(self._view(group))
            for reply in self._added[group.id]:
                waiting.extend(reply.children)
        return tuple(found)

    def _view(self, group: _Group) -> TreeGroup:
        place = group.place
        opening_ply = len(self._prefix)
        ply = opening_ply + len(place.ucis)
        return TreeGroup(
            id=group.id,
            parent_reply_id=group.parent_reply_id,
            decision_fen=place.fen,
            player_move=numbered_moves(place.sans[-1:], ply - 1) or None,
            replies=tuple(
                TreeReply(
                    id=reply.id,
                    uci=reply.move.uci,
                    san=numbered_moves([reply.move.san], ply),
                    position_fen=reply.place.fen,
                    parent_fen=place.fen,
                    parent_line=(*self._prefix, *place.ucis),
                    preview=numbered_moves(reply.place.sans, opening_ply),
                    history=self._practice.variations.get(reply.place.fen, NO_HISTORY),
                    within_focus=place.past_focus,
                    practice_gap=reply.gap,
                    child_group_ids=tuple(
                        child.id for child in reply.children if child.id in self._added
                    ),
                    children_truncated=any(
                        child.id not in self._added for child in reply.children
                    ),
                )
                for reply in self._added[group.id]
            ),
        )

    @property
    def root_truncated(self) -> bool:
        return any(group.id not in self._added for group in self.roots)


def load_reply_tree(
    db: Session,
    routing: RoutingView,
    session: GameSession,
    anchor: Anchor,
    focus: Focus | None,
) -> ReplyTree:
    """The replies below ``anchor`` after ``session``, with its own results included.

    Reads the player's practice once and writes nothing.
    """
    prefix: list[str] | None
    seen = [START_POSITION_FEN]
    try:
        prefix = _line_to_anchor(routing, anchor)
        # Only the starting position may have an empty line.
        if prefix or anchor.fen != START_POSITION_FEN:
            seen = _positions(prefix, anchor.fen)
        if anchor.route_mode == "auto" and any(
            uci not in routing.routing_children(fen) for fen, uci in zip(seen, prefix)
        ):
            # Such a drill may reach its opening by book moves alone. Every pick here would
            # follow this line, and ``/start`` would refuse it.
            prefix = None
    except ValueError:
        prefix = None
    if not routing.has_position(anchor.fen):
        return ReplyTree(prefix, empty_reason="anchor_off_book")
    if prefix is None:
        return ReplyTree(prefix, empty_reason="anchor_unavailable")
    pool = build_reply_pool(routing, anchor.fen, session.player_color)
    if not pool.candidates:
        return ReplyTree(prefix, empty_reason="no_book_replies")
    practice = load_practice_history(
        db,
        routing,
        user_id=session.user_id,
        player_color=session.player_color,
        edges=pool.edges,
    )
    focus_fen = focus.fen if focus is not None else None
    builder = _Builder(
        routing,
        practice,
        player_color=session.player_color,
        prefix=prefix,
        opening=_Place(anchor.fen, frozenset(seen), past_focus=anchor.fen == focus_fen),
        focus_fen=focus_fen,
    )
    if not builder.roots:
        return ReplyTree(prefix, empty_reason=builder.gap)

    played: list[_Group] = []
    drilled = _drilled_line(db, session, anchor.fen)
    if drilled is not None:
        line, played_plies = drilled
        passed, beside = builder.follow(line)
        played = [group for group in passed if len(group.place.ucis) <= played_plies]
        builder.add_all(beside)
    if focus is not None:
        builder.follow(_line_below(focus, anchor.fen))
    builder.add_by_level()
    return ReplyTree(
        prefix,
        groups=builder.groups(),
        played_group_ids=tuple(group.id for group in played),
        root_truncated=builder.root_truncated,
    )


def _positions(line: list[str], end_fen: str) -> list[str]:
    """Every position of a legal line that repeats none, from the start to ``end_fen``."""
    return list(validate_drill_line(line, end_fen).plies_by_fen)


def _line_below(focus: Focus, anchor_fen: str) -> list[str]:
    try:
        positions = _positions(focus.line, focus.fen)
        return positions[positions.index(anchor_fen) + 1 :]
    except ValueError:
        # The opening book changed since the drill started.
        return []


def _drilled_line(
    db: Session, session: GameSession, anchor_fen: str
) -> tuple[list[str], int] | None:
    """The positions this drill passed below the opening, and how many count as played.

    The line goes to the last accepted move, or to the target when there is none, so that
    the reply just missed is never what a large tree leaves out. The played part then stops
    at the opening, except that a guided first move by the player still says which of the
    opening's groups was drilled.

    None when the drill never reached its target or its saved moves miss the opening.
    """
    target_ply = session.drill_root_reached_ply
    if target_ply is None:
        return None
    positions: dict[int, str | None] = {
        ply_after(move_number, color): position_key(fen)
        for move_number, color, fen in db.execute(
            select(SessionMove.move_number, SessionMove.color, SessionMove.fen_after).where(
                SessionMove.session_id == session.id
            )
        )
    }
    accepted = accepted_plies(session, set(positions))
    positions[0] = START_POSITION_FEN
    # The opening's actual ply. The line it was chosen by may be longer or shorter.
    opening_ply = max(
        (ply for ply, fen in positions.items() if fen == anchor_fen and ply <= target_ply),
        default=None,
    )
    if opening_ply is None:
        return None
    if accepted:
        last_ply = max(accepted)
    elif active_color(anchor_fen) == session.player_color:
        last_ply = min(opening_ply + 1, target_ply)
    else:
        last_ply = opening_ply
    line: list[str] = []
    for ply in range(opening_ply + 1, max(last_ply, target_ply) + 1):
        fen = positions.get(ply)
        if fen is None:
            break
        line.append(fen)
    return line, last_ply - opening_ply
