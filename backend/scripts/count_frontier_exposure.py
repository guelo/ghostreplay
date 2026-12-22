"""Count how much of a frozen cohort has the shape the frontier-credit candidates act on.

Evidence tool for g-frontier-exposure / g-ratio-frontier-drag. It measures EXPOSURE only.
Magnitude, how far a row moves along a drilling path, comes from
``sign_test_opening_score.py``; a static snapshot cannot show it.

Usage (from backend/, venv active):

    python scripts/count_frontier_exposure.py --artifact /absolute/private/store/cohort.json

It reads a capture artifact through the ordinary load guard, so the artifact must match the
committed ``fixtures/cohort_provenance.json``. It opens no database, writes no file and
computes no score. Output is three aggregates pooled over every user/color pair, never a
per-pair line. They are plain sums, so the pair with the most evidence dominates them. The
weight shares are therefore also averaged with each pair counted equally. The hand-picked
release-guard pairs are included, because this counts shapes and derives no cutoff.

Population: user-turn positions with quality evidence at or below them, i.e. the user-turn
rows the scorer serves a score for. Untouched book positions are not counted.

Terms, all taken from the served scorer configuration:

- A child is PREPARED when the scorer gives it weight at a user-turn position.
- The CREDITED MASS of a user->opponent edge is the weight of the opponent's replies whose
  subtree passes the readiness gate. A position with no replies to score is credited 1.0,
  as in the scorer, and is listed separately because nothing was practised to earn it.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.opening_evidence import EvidenceOverlay  # noqa: E402
from app.opening_graph import OpeningGraph, get_opening_graph  # noqa: E402
from app.opening_rootcalc import RootCalcConfig, _SharedCalculator  # noqa: E402
from app.opening_roots import OpeningRoots, get_opening_roots  # noqa: E402
from scripts import calibrate_opening_scores_v2 as cal  # noqa: E402

ZERO = "0"
PARTIAL = "partial"
FULL = "1"
FULL_NO_REPLIES = "1 (no replies to score)"
CREDIT_CLASSES = (ZERO, PARTIAL, FULL, FULL_NO_REPLIES)


@dataclass
class Exposure:
    """Counts for one pair, or for several once added together."""

    prepared_counts: Counter[int] = field(default_factory=Counter)
    edge_credit: Counter[str] = field(default_factory=Counter)
    # Each user position's child weights sum to 1, so its uncredited weight is a share and
    # the pooled share is the mean over positions.
    uncredited_weight: float = 0.0
    uncredited_weight_multi: float = 0.0

    def __add__(self, other: Exposure) -> Exposure:
        return Exposure(
            self.prepared_counts + other.prepared_counts,
            self.edge_credit + other.edge_credit,
            self.uncredited_weight + other.uncredited_weight,
            self.uncredited_weight_multi + other.uncredited_weight_multi,
        )

    @property
    def user_positions(self) -> int:
        return sum(self.prepared_counts.values())

    @property
    def with_prepared(self) -> int:
        return self.user_positions - self.prepared_counts[0]

    @property
    def with_multiple(self) -> int:
        return self.with_prepared - self.prepared_counts[1]

    def weight_shares(self) -> tuple[tuple[str, float, int], ...]:
        """(label, uncredited weight, positions it is a share of) for each row of total 3."""
        return (
            ("1+ prepared children", self.uncredited_weight, self.with_prepared),
            ("2+ prepared children", self.uncredited_weight_multi, self.with_multiple),
        )


def _credit_class(calculator: _SharedCalculator, opponent_fen: str) -> str:
    replies = calculator._get_weights(opponent_fen)
    if not replies:
        return FULL_NO_REPLIES
    # Reply weights are all positive, so counting gates classifies the mass exactly, with
    # no float comparison against 1.0.
    passed = sum(calculator._subtree_passes_readiness_gate(reply) for reply in replies)
    if passed == 0:
        return ZERO
    return FULL if passed == len(replies) else PARTIAL


def count_overlay(
    player_color: str,
    graph: OpeningGraph,
    overlay: EvidenceOverlay,
    roots: OpeningRoots,
    *,
    as_of: datetime,
) -> Exposure:
    exposure = Exposure()
    calculator = _SharedCalculator(
        player_color, graph, overlay, roots, RootCalcConfig(), as_of
    )
    # Sorted so the float sums do not depend on set order.
    for fen in sorted(calculator._domain):
        if not calculator._is_user_turn(fen) or not calculator.has_mastery_below(fen):
            continue
        weights = calculator._get_weights(fen)
        exposure.prepared_counts[len(weights)] += 1
        uncredited = 0.0
        for child, weight in weights.items():
            credit = _credit_class(calculator, child)
            exposure.edge_credit[credit] += 1
            if credit in (ZERO, PARTIAL):
                uncredited += weight
        exposure.uncredited_weight += uncredited
        if len(weights) >= 2:
            exposure.uncredited_weight_multi += uncredited
    return exposure


def count_artifact(
    artifact_bytes: bytes,
    provenance_bytes: bytes,
    graph: OpeningGraph,
    roots: OpeningRoots,
) -> list[Exposure]:
    """One Exposure per pair. Only ``render``'s cohort-wide figures may be shown."""
    loaded = cal.load_frozen_artifact(
        artifact_bytes, provenance_bytes, cal._current_runtime_binding(graph, roots)
    )
    return [
        count_overlay(
            pair.player_color, graph, pair.overlay, roots, as_of=loaded.header.as_of
        )
        for pair in loaded.pairs
    ]


def _percent(part: float, whole: float) -> str:
    return f"{100.0 * part / whole:5.1f}%" if whole else "  n/a"


def render(pairs: list[Exposure]) -> str:
    exposure = sum(pairs, Exposure())
    positions = exposure.user_positions
    edges = sum(exposure.edge_credit.values())
    lines = [f"Pooled over {len(pairs)} user/color pairs", ""]
    lines += [f"1. Scored user positions by number of prepared children (n={positions})"]
    for count, total in sorted(exposure.prepared_counts.items()):
        lines.append(f"   {count:<24} {total:>7}  {_percent(total, positions)}")
    lines += ["", f"2. Prepared user->opponent edges by credited mass (n={edges})"]
    for credit in CREDIT_CLASSES:
        total = exposure.edge_credit[credit]
        lines.append(f"   {credit:<24} {total:>7}  {_percent(total, edges)}")
    lines += ["", "3. Weight share on children with credited mass below 1"]
    by_pair = zip(*(pair.weight_shares() for pair in pairs), strict=True)
    for (label, weight, count), rows in zip(exposure.weight_shares(), by_pair, strict=True):
        lines.append(f"   {label:<24} {_percent(weight, count)}  (n={count})")
        # A pair with no such position has no share to average.
        shares = [w / n for _, w, n in rows if n]
        lines.append(
            f"     each pair equal        {_percent(sum(shares), len(shares))}"
            f"  ({len(shares)} of {len(pairs)} pairs)"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--artifact", required=True, help="absolute path to the private artifact")
    args = parser.parse_args(argv)

    def refuse(code: int, message: str) -> int:
        print(f"[frontier-exposure] {message}", file=sys.stderr)
        return code

    # Messages never carry the path or exception text: load-guard errors quote evidence.
    try:
        artifact = cal._refuse_repo_interior_path(Path(args.artifact), option="--artifact")
        pairs = count_artifact(
            artifact.read_bytes(),
            cal.COHORT_PROVENANCE_PATH.read_bytes(),
            get_opening_graph(),
            get_opening_roots(),
        )
    except cal.CaptureGovernanceError:
        return refuse(
            2,
            "--artifact must be an absolute path outside every git worktree, or the "
            "worktrees could not be checked.",
        )
    except cal.FrozenArtifactError as exc:
        return refuse(
            4,
            "the load guard rejected the artifact and committed provenance record "
            f"({type(exc).__name__}). An older schema needs a checkout that "
            "still reads it and whose committed provenance record matches the artifact.",
        )
    except OSError as exc:
        return refuse(4, exc.strerror or "I/O error")
    except Exception as exc:  # final privacy boundary: no traceback, no message
        return refuse(6, f"unexpected {type(exc).__name__}")
    print(render(pairs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
