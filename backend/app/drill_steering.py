from __future__ import annotations

from dataclasses import dataclass

import chess

from app.fen import normalize_fen
from app.game_phase import is_middlegame_position
from app.opening_densify import RoutingView
from app.opening_limits import MAX_OPENING_LINE_PLY as MAX_DRILL_LINE_PLY
from app.opening_transposition_artifact import coverage_structural_edge_is_eligible


@dataclass(frozen=True)
class DrillRouteMove:
    uci: str
    san: str
    resulting_fen: str
    plies_to_target: int


@dataclass(frozen=True)
class DrillStructuralMove:
    """A score-relevant opponent continuation after the drill root."""

    uci: str
    san: str
    resulting_fen: str


@dataclass(frozen=True)
class DrillRouteMap:
    target_fen: str
    plies_by_fen: dict[str, int]
    # None  → book BFS map (transposition-tolerant; routing reads the view).
    # dict  → strict played-line map (off-book target). Keyed by normalized FEN
    #         to the single on-route next move; routing ignores the view entirely.
    forward_moves: dict[str, list[DrillRouteMove]] | None = None
    # Request-local additions for prefer_line; never written into the graph/cache.
    supplemental_children: dict[str, dict[str, str]] | None = None
    preferred_ucis: dict[str, str] | None = None
    # True for a scheduled drill: what counts is the move, not only where it lands. A
    # move can jump past a required position even when both its ends are on the route.
    constrained: bool = False

    def plies_to_target(self, fen: str) -> int | None:
        return self.plies_by_fen.get(normalize_fen(fen))

    def is_on_route(self, fen: str) -> bool:
        return self.plies_to_target(fen) is not None

    def is_target(self, fen: str) -> bool:
        return normalize_fen(fen) == self.target_fen


# Keyed by (graph fingerprint, overlay fingerprint, target). The overlay
# fingerprint is not redundant: the transposition artifact can change without
# graph.fingerprint changing, and a stale map would then route over dead edges.
_ROUTE_CACHE: dict[tuple[str, str, str], DrillRouteMap] = {}

# Scheduled routes are read on every move before the target. Bounded, because the
# assigned edge makes the key space much larger than the one above.
_ASSIGNED_ROUTE_CACHE: dict[tuple, DrillRouteMap] = {}
_ASSIGNED_ROUTE_CACHE_SIZE = 256

# Book moves by position, per graph fingerprint. Testing the whole book takes seconds,
# so it fills as positions are asked for and in the background after startup.
_BOOK_MOVES: dict[str, dict[str, tuple[DrillStructuralMove, ...]]] = {}


def _board_for_fen(fen: str) -> chess.Board:
    if len(fen.split()) == 4:
        return chess.Board(f"{fen} 0 1")
    return chess.Board(fen)


def _san_for_uci(fen: str, uci: str) -> str:
    board = _board_for_fen(fen)
    move = chess.Move.from_uci(uci)
    if move not in board.legal_moves:
        raise ValueError(f"Route move {uci} is illegal for FEN {fen}")
    return board.san(move)


def _resulting_fen(fen: str, uci: str) -> str:
    board = _board_for_fen(fen)
    move = chess.Move.from_uci(uci)
    if move not in board.legal_moves:
        raise ValueError(f"Route move {uci} is illegal for FEN {fen}")
    board.push(move)
    return normalize_fen(board.fen())


def _distances_to(routing: RoutingView, target_fen: str) -> dict[str, int]:
    """Plies to ``target_fen`` from every position that can reach it."""
    plies_by_fen = {target_fen: 0}
    queue = [target_fen]
    for fen in queue:
        current_distance = plies_by_fen[fen]
        # Routing parents, not graph parents: a densified edge is exactly how a
        # position only reachable by a transposed move order reads as on-route.
        for parent_node, _uci in routing.routing_parents(fen):
            if parent_node.fen in plies_by_fen:
                continue
            plies_by_fen[parent_node.fen] = current_distance + 1
            queue.append(parent_node.fen)
    return plies_by_fen


def get_drill_route_map(routing: RoutingView, target_fen: str) -> DrillRouteMap:
    normalized_target = normalize_fen(target_fen)
    cache_key = (
        routing.graph_fingerprint,
        routing.overlay_fingerprint,
        normalized_target,
    )
    cached = _ROUTE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    if not routing.has_position(normalized_target):
        route_map = DrillRouteMap(target_fen=normalized_target, plies_by_fen={})
        _ROUTE_CACHE[cache_key] = route_map
        return route_map

    route_map = DrillRouteMap(
        target_fen=normalized_target,
        plies_by_fen=_distances_to(routing, normalized_target),
    )
    _ROUTE_CACHE[cache_key] = route_map
    return route_map


def build_line_route_map(line_ucis: list[str]) -> DrillRouteMap:
    """Strict route map for an exact played line (off-book targets).

    Unlike the BFS book map, "on route" means *following this exact line*: each
    position maps to the single next move that continues it, and success is
    reaching the line's final position. Positions are normalized so the keys
    match route-check FENs. Lines are short (≤ MAX_DRILL_LINE_PLY) and built fresh, so
    these maps are NOT cached.

    Duplicate-position policy: a position is keyed only on its first occurrence,
    keeping the route deterministic from the top if a line revisits a square.
    """
    board = chess.Board()
    fens = [normalize_fen(board.fen())]
    sans: list[str] = []
    for uci in line_ucis:
        move = chess.Move.from_uci(uci)
        sans.append(board.san(move))
        board.push(move)
        fens.append(normalize_fen(board.fen()))

    n = len(line_ucis)
    target_fen = fens[n]
    plies_by_fen: dict[str, int] = {}
    forward_moves: dict[str, list[DrillRouteMove]] = {}
    for i in range(n):
        fen_i = fens[i]
        if fen_i in plies_by_fen:
            continue  # first-occurrence policy keeps the line deterministic
        plies_by_fen[fen_i] = n - i
        forward_moves[fen_i] = [
            DrillRouteMove(
                uci=line_ucis[i],
                san=sans[i],
                resulting_fen=fens[i + 1],
                plies_to_target=n - (i + 1),
            )
        ]
    # The target itself is on route at distance 0 with no forward move.
    if target_fen not in plies_by_fen:
        plies_by_fen[target_fen] = 0
        forward_moves[target_fen] = []
    return DrillRouteMap(
        target_fen=target_fen,
        plies_by_fen=plies_by_fen,
        forward_moves=forward_moves,
    )


def replay_line_move(line: list[str] | None, fen: str) -> DrillRouteMove | None:
    """The move a saved line played from ``fen``, or None when it never stood there."""
    if not line:
        return None
    try:
        forward_moves = build_line_route_map(line).forward_moves or {}
        moves = forward_moves.get(normalize_fen(fen), [])
    except ValueError:
        return None
    return moves[0] if moves else None


def validate_drill_line(line: list[str] | None, target_fen: str) -> DrillRouteMap:
    """Validate a saved preference or strict line before using its position keys."""
    if not line:
        raise ValueError("Drill line is required")
    if len(line) > MAX_DRILL_LINE_PLY:
        raise ValueError("Drill line is too long")
    board = chess.Board()
    seen = {normalize_fen(board.fen())}
    for uci in line:
        if not isinstance(uci, str):
            raise ValueError("Invalid move in drill line")
        try:
            move = chess.Move.from_uci(uci)
        except ValueError as exc:
            raise ValueError(f"Invalid move in drill line: {uci}") from exc
        if move not in board.legal_moves:
            raise ValueError(f"Illegal move in drill line: {uci}")
        board.push(move)
        fen = normalize_fen(board.fen())
        if fen in seen:
            raise ValueError("Drill line revisits a position")
        seen.add(fen)
    try:
        target = normalize_fen(target_fen)
    except (IndexError, ValueError) as exc:
        raise ValueError("Invalid target position") from exc
    if normalize_fen(board.fen()) != target:
        raise ValueError("Drill line does not reach the target position")
    return build_line_route_map(line)


def _preferred_route_map(
    routing: RoutingView, target_fen: str, line: list[str] | None,
) -> DrillRouteMap:
    saved = validate_drill_line(line, target_fen)
    children: dict[str, dict[str, str]] = {}
    parents: dict[str, list[str]] = {}
    preferred: dict[str, str] = {}
    for parent, moves in (saved.forward_moves or {}).items():
        for move in moves:
            children.setdefault(parent, {})[move.uci] = move.resulting_fen
            parents.setdefault(move.resulting_fen, []).append(parent)
            preferred[parent] = move.uci

    distances = {saved.target_fen: 0}
    queue = [saved.target_fen]
    for fen in queue:
        combined_parents = list(parents.get(fen, ()))
        if routing.has_position(fen):
            combined_parents.extend(node.fen for node, _ in routing.routing_parents(fen))
        for parent in combined_parents:
            if parent not in distances:
                distances[parent] = distances[fen] + 1
                queue.append(parent)
    return DrillRouteMap(
        target_fen=saved.target_fen, plies_by_fen=distances,
        supplemental_children=children, preferred_ucis=preferred,
    )


def route_map_for_target(
    routing: RoutingView,
    target_fen: str,
    drill_line: list[str] | None,
    route_mode: str = "auto",
) -> DrillRouteMap:
    """Build the accepted-route context shared by route-check and opponent play.

    Auto keeps book BFS for in-graph targets and a strict line off graph.
    Prefer_line combines saved edges with the graph, retaining alternate routes
    and indexing a separate position-based opponent preference.
    """
    if route_mode == "prefer_line":
        return _preferred_route_map(routing, target_fen, drill_line)
    if route_mode != "auto":
        raise ValueError("Unknown drill route mode")
    normalized_target = normalize_fen(target_fen)
    if routing.has_position(normalized_target):
        return get_drill_route_map(routing, normalized_target)
    if not drill_line:
        # Caller raises 400 on the resulting empty plies_by_fen.
        return DrillRouteMap(target_fen=normalized_target, plies_by_fen={})
    return build_line_route_map(drill_line)


def assigned_route_map(
    routing: RoutingView,
    *,
    anchor_fen: str,
    anchor_line: list[str] | None,
    anchor_route_mode: str,
    focus_fen: str | None,
    parent_fen: str | None,
    reply_uci: str | None,
    route: list[str],
) -> DrillRouteMap:
    """The route of a scheduled drill, through every position it must pass.

    Built in stages: start to anchor (today's map, with today's tolerance for other move
    orders), anchor to focus, on to the parent, then the assigned reply alone. A move is
    allowed only when it stays inside its stage or lands on that stage's end, so no
    transposition can skip the anchor, the focus or the assigned edge. ``parent_fen`` and
    ``reply_uci`` are None when the drill ends at the focus.

    ``route`` is the saved line and the opponent's preference. Raises ValueError when it
    is not allowed by the map, or when two stages share a position.
    """
    cache_key = (
        routing.graph_fingerprint,
        routing.overlay_fingerprint,
        anchor_fen,
        tuple(anchor_line or ()),
        anchor_route_mode,
        focus_fen,
        parent_fen,
        reply_uci,
        tuple(route),
    )
    cached = _ASSIGNED_ROUTE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    stops = [anchor_fen]
    for stop in (focus_fen, parent_fen):
        if stop is not None and stop != stops[-1]:
            stops.append(stop)

    plies: dict[str, int] = {}
    forward: dict[str, list[DrillRouteMove]] = {}

    def add_stage(end: str, distances: dict[str, int], inside: set[str], moves_from) -> None:
        """Positions of one stage, without its end, which belongs to the next one."""
        for fen in inside:
            if fen == end:
                continue
            if fen in plies:
                raise ValueError("Drill route visits a required position twice")
            plies[fen] = distances[fen] + plies[end]
            forward[fen] = sorted(
                (
                    DrillRouteMove(
                        uci=uci,
                        san=san,
                        resulting_fen=child,
                        plies_to_target=distances[child] + plies[end],
                    )
                    for uci, san, child in moves_from(fen)
                    if child in inside
                ),
                key=lambda move: (move.plies_to_target, move.uci),
            )

    if parent_fen is not None and reply_uci is not None:
        reply = reference_opening_reply(routing, parent_fen, reply_uci)
        if reply is None:
            raise ValueError("The assigned move is not a book reply")
        target = reply.resulting_fen
        plies[target] = 0
        forward[target] = []
        plies[parent_fen] = 1
        forward[parent_fen] = [
            DrillRouteMove(
                uci=reply.uci, san=reply.san, resulting_fen=target, plies_to_target=0
            )
        ]
    else:
        target = stops[-1]
        plies[target] = 0
        forward[target] = []

    def graph_moves(fen: str):
        for uci, child in routing.routing_children(fen).items():
            try:
                yield uci, _san_for_uci(fen, uci), child
            except ValueError:
                continue

    for begin, end in reversed(list(zip(stops, stops[1:]))):
        distances = _distances_to(routing, end) if routing.has_position(end) else {}
        if begin not in distances:
            raise ValueError("Drill route does not pass a required position")
        inside = {begin}
        queue = [begin]
        for fen in queue:
            for child in routing.routing_children(fen).values():
                if child in distances and child not in inside:
                    inside.add(child)
                    queue.append(child)
        add_stage(end, distances, inside, graph_moves)

    to_anchor = route_map_for_target(routing, anchor_fen, anchor_line, anchor_route_mode)
    add_stage(
        anchor_fen,
        to_anchor.plies_by_fen,
        set(to_anchor.plies_by_fen),
        lambda fen: (
            (move.uci, move.san, move.resulting_fen)
            for move in route_preserving_moves(routing, to_anchor, fen)
        ),
    )

    saved = validate_drill_line(route, target).forward_moves or {}
    preferred = {fen: moves[0].uci for fen, moves in saved.items() if moves}
    for fen, uci in preferred.items():
        if all(move.uci != uci for move in forward.get(fen, ())):
            raise ValueError("Drill line skips a required position")

    route_map = DrillRouteMap(
        target_fen=target,
        plies_by_fen=plies,
        forward_moves=forward,
        preferred_ucis=preferred,
        constrained=True,
    )
    if len(_ASSIGNED_ROUTE_CACHE) >= _ASSIGNED_ROUTE_CACHE_SIZE:
        _ASSIGNED_ROUTE_CACHE.clear()
    _ASSIGNED_ROUTE_CACHE[cache_key] = route_map
    return route_map


def route_allows_history(
    routing: RoutingView, route_map: DrillRouteMap, moves: list[str]
) -> bool:
    """Whether every move of a legal history from the start is allowed by the route."""
    fen = normalize_fen(chess.Board().fen())
    for uci in moves:
        move = route_move_for_uci(routing, route_map, fen, uci)
        if move is None:
            return False
        fen = move.resulting_fen
    return True


def guide_sans(routing: RoutingView, route_map: DrillRouteMap, fen: str) -> list[str]:
    """The moves still needed from ``fen``, both sides, ending at the target.

    Follows the same choice as the opponent, so what it shows is what will be played.
    """
    sans: list[str] = []
    fen = normalize_fen(fen)
    while fen != route_map.target_fen and len(sans) < MAX_DRILL_LINE_PLY:
        move = opponent_route_move(routing, route_map, fen)
        if move is None:
            break
        sans.append(move.san)
        fen = move.resulting_fen
    return sans


def route_preserving_moves(
    routing: RoutingView,
    route_map: DrillRouteMap,
    fen: str,
) -> list[DrillRouteMove]:
    if route_map.forward_moves is not None:
        # Strict line map: the single on-route continuation (no graph node). Scheduled
        # route: every allowed one.
        return list(route_map.forward_moves.get(normalize_fen(fen), []))
    normalized_fen = normalize_fen(fen)
    current_distance = route_map.plies_by_fen.get(normalized_fen)
    if current_distance is None:
        return []

    children = dict(routing.routing_children(normalized_fen)) if routing.has_position(normalized_fen) else {}
    children.update((route_map.supplemental_children or {}).get(normalized_fen, {}))
    moves: list[DrillRouteMove] = []
    for uci, child_fen in children.items():
        child_distance = route_map.plies_by_fen.get(child_fen)
        if child_distance is None:
            continue
        try:
            san = _san_for_uci(normalized_fen, uci)
        except ValueError:
            continue
        moves.append(
            DrillRouteMove(
                uci=uci,
                san=san,
                resulting_fen=child_fen,
                plies_to_target=child_distance,
            )
        )

    return sorted(moves, key=lambda move: (move.plies_to_target, move.uci))


def opponent_route_move(
    routing: RoutingView, route_map: DrillRouteMap, fen: str,
) -> DrillRouteMove | None:
    moves = route_preserving_moves(routing, route_map, fen)
    preferred = (route_map.preferred_ucis or {}).get(normalize_fen(fen))
    return next((move for move in moves if move.uci == preferred), moves[0] if moves else None)


def reference_opening_reply(
    routing: RoutingView,
    fen: str,
    uci: str,
) -> DrillStructuralMove | None:
    """``uci`` as a book reply that keeps the game in the opening, else None.

    The one definition of the reference tier: a legal reference-book edge from ``fen``
    whose recorded child is what the move really produces and is not yet a middlegame
    position. Steering offers these replies and drill clears are recorded against them,
    so the two cannot disagree about which variations exist. Never raises: an illegal,
    malformed or unknown reply is simply not one.
    """
    try:
        normalized_fen = normalize_fen(fen)
        node = routing.get_node(normalized_fen)
        if node is None or uci not in node.children:
            return None
        resulting_fen = _resulting_fen(normalized_fen, uci)
        if resulting_fen != normalize_fen(node.children[uci]):
            return None
        if is_middlegame_position(resulting_fen):
            return None
        return DrillStructuralMove(
            uci=uci,
            san=_san_for_uci(normalized_fen, uci),
            resulting_fen=resulting_fen,
        )
    except (IndexError, ValueError):
        return None


def book_moves_at(routing: RoutingView, fen: str) -> tuple[DrillStructuralMove, ...]:
    """Every reference-book move from ``fen`` that stays in the opening, by UCI.

    The rule is ``reference_opening_reply``'s, for either side to move.
    """
    known = _BOOK_MOVES.setdefault(routing.graph_fingerprint, {})
    moves = known.get(fen)
    if moves is None:
        node = routing.get_node(fen)
        found = (
            reference_opening_reply(routing, fen, uci)
            for uci in sorted(node.children if node is not None else ())
        )
        moves = tuple(move for move in found if move is not None)
        if node is not None:
            known[fen] = moves
    return moves


def warm_book_moves(routing: RoutingView) -> int:
    """Fill the book-move cache for the whole graph. Returns the number of positions."""
    fens = tuple(routing.graph._nodes)
    for fen in fens:
        book_moves_at(routing, fen)
    return len(fens)


def post_root_structural_moves(
    routing: RoutingView,
    fen: str,
) -> list[DrillStructuralMove]:
    """Return the preferred score-relevant opponent tier at ``fen``.

    Base reference children have priority and use the quality scorer's exact
    child-only middlegame boundary. Routing-overlay-only children are the fallback
    tier and use Coverage's stricter parent-and-child boundary. Only routing edges
    are considered; malformed, illegal, or topology-inconsistent edges are skipped.
    """

    normalized_fen = normalize_fen(fen)
    node = routing.get_node(normalized_fen)
    if node is None:
        return []

    reference_moves: list[DrillStructuralMove] = []
    overlay_moves: list[DrillStructuralMove] = []
    for uci, child_fen in sorted(routing.routing_children(normalized_fen).items()):
        if uci in node.children:
            reference_move = reference_opening_reply(routing, normalized_fen, uci)
            if reference_move is not None:
                reference_moves.append(reference_move)
            continue
        try:
            resulting_fen = _resulting_fen(normalized_fen, uci)
            if resulting_fen != normalize_fen(child_fen):
                continue
            san = _san_for_uci(normalized_fen, uci)
            move = DrillStructuralMove(
                uci=uci,
                san=san,
                resulting_fen=resulting_fen,
            )
            if coverage_structural_edge_is_eligible(
                normalized_fen,
                resulting_fen,
                is_middlegame=is_middlegame_position,
            ):
                overlay_moves.append(move)
        except (IndexError, ValueError):
            continue

    return reference_moves or overlay_moves


def route_move_for_uci(
    routing: RoutingView,
    route_map: DrillRouteMap,
    fen: str,
    uci: str,
) -> DrillRouteMove | None:
    """Describe `uci` as a route move, or None if it does not preserve the route.

    This never accepts or rejects a move: the off-route branch in drills.py has
    already decided the session failed by the time it calls here, and only uses
    the result to label played_move_san. It reads routing children purely so it
    cannot disagree with route_preserving_moves about which edges exist.
    """
    return next((move for move in route_preserving_moves(routing, route_map, fen) if move.uci == uci), None)


def safe_san_for_uci(fen: str, uci: str) -> str | None:
    """Return SAN for uci from fen, or None if the move is illegal or the FEN is invalid."""
    try:
        return _san_for_uci(fen, uci)
    except ValueError:
        return None


def apply_uci_normalized(fen: str, uci: str) -> str:
    return _resulting_fen(fen, uci)


def replay_history_fen(moves: list[str]) -> str | None:
    """Normalized FEN reached by replaying ``moves`` from the initial position.

    ``None`` when any entry is not a legal move there — including a malformed string, a
    non-string, or a null move.

    This is what makes a move history EVIDENCE rather than an assertion. The opponent
    endpoint records ``ply_before = len(request.moves)`` and drill root confirmation
    treats that number as authoritative, so without a replay a client could pair a
    genuine on-route FEN with a truncated history, be served the real route move, and
    then confirm a boundary several plies too low — readmitting exactly the scripted
    prefix the boundary exists to exclude.

    Every drill starts from the standard position, which is why replaying from
    ``chess.Board()`` is a complete proof for the drill branch that uses it.
    """
    board = chess.Board()
    for uci in moves:
        if not isinstance(uci, str):
            return None
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            return None
        if move not in board.legal_moves:
            return None
        board.push(move)
    return normalize_fen(board.fen())


def _reset_drill_route_cache_for_testing() -> None:
    _ROUTE_CACHE.clear()
    _ASSIGNED_ROUTE_CACHE.clear()
    _BOOK_MOVES.clear()
