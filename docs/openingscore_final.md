# Opening Score Final Specification

> **Status:** detailed score-model and calibration reference. The product overview is
> in [SPEC.md](../SPEC.md); implementation, API, and test contracts are authoritative
> for the current behavior. The player-facing surface includes the readiness score and
> Coverage; Confidence remains a companion diagnostic in the API and scorer.

## Recommendation

Adopt a side-specific, repertoire-aware readiness score with companion diagnostics:

- `Opening Score`: how prepared the user is to play the opening in real games,
  including sample sufficiency and opponent-response breadth
- `Confidence`: backend/API evidence freshness and sparsity telemetry
- `Coverage`: how much depth-weighted opening-position breadth has been visited

This final plan keeps the best product framing from v7 and the better recursion model from v8, with one important refinement:

> On user turns, aggregate across the user's prepared repertoire, but weight branches by actual repertoire usage, not by successful plays.

That avoids the main failure mode in v8's draft weighting: a weak but frequently chosen line should not disappear just because the user keeps failing it.

## What This Plan Keeps

### Keep from v7

- companion Opening Score, Confidence, and Coverage diagnostics, with score now carrying
  the readiness-critical confidence/coverage signals
- opponent-turn breadth weighting
- normalized recursive scoring with a stable `0-100` output
- `weighted_depth` as a concrete companion to the abstract score

### Keep from v8

- side-specific identity via `player_color`
- repertoire-aware aggregation on user turns instead of `max(child)`
- opening-book-first architecture using `eco.json` and `eco.byPosition.json`
- confidence based on unified evidence volume plus recency
- `underexposed_branch` as a first-class opening-page output

### Reject from both

- treating opening knowledge as ever "complete"
- using observed engine frequency as the primary opponent-importance weight
- letting `blunders` alone define mastery
- letting one lucky pass look like mastery

## Product Meaning

The headline score should mean:

> If this opening appears again from this side, how reliably can the user stay on track through the important opponent replies in the repertoire they have actually trained?

It should not mean:

- the user knows every legal sideline
- the user has "finished" the opening
- the engine has fairly exposed every off-beat reply

That is why `Confidence`, `Coverage`, and `underexposed_branch` are part of the product, not optional extras.

## Scope and Identity

Opening scores are side-specific.

The system should distinguish at minimum:

- `Sicilian Defense as White`
- `Sicilian Defense as Black`

Each score record is keyed by:

- `user_id`
- `player_color`
- `opening_key`

Where:

- `opening_key` = normalized FEN of the named subtree root
- `opening_name` = display label for that root
- `opening_family` = shallow family label used for top-level opening-page grouping

The active player at a node is determined by comparing the position's side to move with `player_color`:

- user turn: position side to move equals `player_color`
- opponent turn: otherwise

## Tree Definition

### 1. Reference tree

Build the reference opening graph from:

- `public/data/openings/eco.json`
- `public/data/openings/eco.byPosition.json`

Use the same canonical FEN normalization already implemented in the repo:

- frontend: `src/openings/openingBook.ts`
- backend: `backend/app/fen.py`

Normalization rules:

- keep FEN fields 1-4 only
- canonicalize en passant using actual legal EP availability

The score implementation should use the backend normalization so the service and database agree on position identity.

### 2. Named roots

Every score is computed for a named subtree root from the opening book.

The system should precompute named roots by walking the book graph and identifying positions where the deepest opening label changes. Those roots become:

- top-level opening-page family cards
- variation drill-down entries
- branch summary anchors

Use normalized FEN roots, not ECO code alone, as the durable identity.

### 3. User evidence overlay

Overlay evidence from:

- `session_moves`
- `game_sessions`
- `blunders`
- `blunder_reviews`
- optionally `positions` and `moves` for extension/debugging

For each node and edge, collect:

- live attempts
- live passes
- live fails
- edge traversal count
- last live attempt timestamp
- review attempts
- review passes
- review fails
- last review timestamp
- whether the subtree contains an explicit ghost target

`session_moves` is the primary mastery source. `blunders` and `blunder_reviews` mainly provide:

- extra evidence for confidence
- training-intent signals
- drill-down and debugging context

### 4. Phase horizon (shipped: exact Lichess divider)

> **v2 — replaces the v1 "book-exit extension".** The earlier two-decision
> book-exit rule (`book_exit_extension_user_decisions = 2`) is **removed**. There
> is no fixed user-decision cutoff and no per-extension depth discount tied to it.

The opening horizon is the **opening / middlegame boundary** computed by the
exact Lichess phase divider — a faithful static port of `Divider.scala` from
`lichess-org/scalachess` (`backend/app/game_phase.py`; upstream verified
2026-06-06:
<https://github.com/lichess-org/scalachess/blob/master/core/src/main/scala/Divider.scala>).
Per session we reconstruct the board line, call `divide(boards)`, and keep only
opening-interval premoves (everything at or beyond the first middlegame board is
dropped from opening evidence).

Consequences:

- The horizon is **position-driven**, not count-driven: deeper personal prep is
  scored as long as it is still the opening phase, and the score cannot silently
  turn into a middlegame score.
- A named root whose own board already satisfies the middlegame predicate is a
  **raw-middlegame root**. It may *still* be scored when observed off-book moves
  reach quality observations, so "raw-middlegame root" and "unscored root" are
  reported as two distinct counts (see the calibration script).
- `DIVIDER_VERSION` is part of the score fingerprint, so a divider change
  invalidates cached snapshots.

### 4.1 Active boundary publication

The browser sends an explicit closed protocol version on session-move uploads.
For an active versioned session, the backend examines only that request's raw
postmove FENs and may retain one qualifying ply as a scheduling hint. The hint is
not assumed monotone and is never treated as the boundary. Ordinary uploads do
not reconstruct the whole session or advance the opening-evidence cursor because
of the hint.

The analysis coordinator waits until every move index in the hinted prefix is in
its server-acknowledged set on the same `UploadState`, client line epoch, and
server `move_line_revision`. It then makes one bounded proof request. Under the
session row lock, the backend requires canonical rows at every ply from the
standard start, proves SAN/FEN adjacency with the shared complete-line proof, and
runs the unchanged Lichess divider over the proven premove boards plus the final
postmove board. Gaps, discontinuities, nonstandard starts, cap refusals, and
simultaneous middle/end boundaries fail closed with typed verdicts.

An exact candidate is publishable only after the before-session score baseline
is durable. One canonical database-state helper is used by boundary proof,
baseline workers, push-fill, and move-upload recovery. It derives readiness from
current locked columns with conditional SQL rather than trusting a previously
loaded ORM object; this closes both baseline-first and candidate-first orderings.
The transaction order is candidate/baseline write, locked readiness/marker
decision, commit, then best-effort scoped enqueue. Candidate, readiness, and
marker writes never advance global opening evidence.

`OPENING_BOUNDARY_PUBLICATION_ENABLED` is read once at backend startup, defaults
to false, and accepts only an explicit true/false allowlist; invalid values fail
closed. When enabled, the locked helper may copy the exact candidate to
`opening_middle_ply` only while the session is active, the baseline exists, and
the revision is not exhausted. Disabling the switch requires a restart and stops
new markers. It does not revoke an already-published marker, which remains
readable until takeback or terminalization.

The marker schedules the existing immediate scoped-delta lane, but the live
calculation does **not** admit an active session to durable whole-repertoire
evidence. Each active request gets a private overlay:

- the current durable historical evidence for the user and color; plus
- exactly this active session's proven move rows through `opening_middle_ply`.

The active prefix is not written to the shared evidence graph, replay cache,
phase-sample/calibration basis, or whole-graph score batch. Historical ghost and
review evidence is collected after the ephemeral prefix has introduced its
reachable off-book nodes, matching terminal collection order; ghost targets from
the still-active session and post-boundary moves remain excluded. Terminal
reconciliation is the full-line, target-aware authority. No evidence-input
version, replay-payload migration, or global invalidation is required.

The provisional publication and opaque client token bind the user/color/session,
active status, exact marker, move-line revision, digest of every prefix field
consumed by scoring, before-session baseline, registry fingerprint, durable
evidence cursor, cache epoch, and shared-scope digest. Those facts are re-read
before serving. Marker/revision/status/prefix/token drift rejects the result;
evidence or shared-cache drift rejects or safely re-arms it only after the scoped
digest still matches. Missing roots, missing player evaluation, or any failed
proof stays pending and falls back to terminal behavior instead of exposing a
partial number. A process-local cache miss may re-enqueue the durable marker, so
a restart loses latency rather than correctness. Exact-token pending/in-flight
work coalesces, and completed misses are cooldown-limited so an unpublishable
prefix cannot drive one full overlay rebuild per browser poll.

The frontend polls only after receiving a marker and reconciliation token. A
newer boundary token replaces an older boundary loop, while any terminal trigger
preempts boundary ownership. Source/token checks guard every fulfilled
continuation and cleanup, so stale boundary work cannot overwrite or clear a
terminal value. The existing `GameOpeningLineage` cards render the first fresh
live result with no new panel or layout. Boundary-to-terminal numeric changes
settle in place under one per-session/card reveal identity, and only the first
truthy delta triggers the existing lineage refetch.

Boundary state remains scoped to the acknowledged move-line revision. An accepted
takeback clears the hint, proof, candidate, readiness, marker, poll, and
boundary-owned UI while advancing the revision; a replacement branch must prove
itself again. An unknown takeback result disables live publication for that
mounted session, and terminalization never waits for boundary work.

The existing once-per-session `opening_boundary_shadow_terminal` event remains
aggregate-only and content-free. A diagnostic checkpoint after at least 400
protocol-v1 delta-bearing terminal sessions across 14 days should report proof,
readiness, would/did-publish, fresh-result, fallback, latency, takeback, load, and
terminal-takeover rates. This observation window diagnoses rollout quality; it is
not a go/no-go gate for the product requirement.

## Core Metrics

### Metric 1: Opening Score

`Opening Score` is the normalized recursive readiness score on a `0-100` scale.
Local mastery uses a lower-confidence bound, and opponent replies only contribute
score credit when their subtree is locally covered.

It should reward:

- surviving deeper into the tree without mistakes
- handling multiple important opponent replies
- knowing multiple prepared self-lines

It should not penalize:

- not learning every legal move on your own turn

### Metric 2: Confidence

`Confidence` is the backend/API trust level of the evidence on a `0-100` scale.

It rises with:

- more evidence
- more recent evidence
- intentional review evidence

Sample sufficiency is now folded into the score through the mastery LCB; the
remaining confidence metric is telemetry for evidence age/sparsity and is not
surfaced as a separate opening-card tile.

### Metric 3: Coverage

`Coverage` is the depth-weighted fraction of eligible opening positions visited
in live opening evidence. It follows chosen user routes, retains opponent
breadth, and shares normalized-FEN credit across transpositions.

It exists to separate:

- "you fail here"
- "you have barely been shown this branch"

The score-readiness gate remains separate: a traversed terminal opponent reply
earns exposure, but it does not fabricate user mastery or recursive score credit.

## Local Statistics

### User-node mastery (shipped: continuous win-chance quality)

> **v2 — replaces the v1 binary pass/fail mastery.** Local mastery is no longer a
> Beta posterior over `pass`/`fail` counts. Each user move contributes a
> **continuous quality** value in `[0, 1]`, and mastery is the skeptical-prior
> mean of those qualities.

At a user-to-move node `n` (`backend/app/opening_rootcalc.py:_mastery`):

```text
p_n = (quality_sum_n + alpha) / (quality_count_n + alpha + beta)
```

where `quality_sum_n` / `quality_count_n` aggregate the per-move quality
observations at `n`. Starting values are unchanged:

- `alpha = 1`
- `beta = 2`

so the prior is still skeptical (one clean observation does not look mastered),
but a near-best move now scores near `1.0` and a small inaccuracy degrades the
term smoothly instead of flipping it to `0`.

### Move quality (shipped: win-chance loss, replaces the eval_delta < 50 rule)

> **v2 — replaces the binary `eval_delta < 50` pass/fail rule.** Quality is a
> continuous function of **win-chance loss**, not a centipawn threshold.

For a user move (`backend/app/opening_quality.py`):

```text
W(cp)      = 2 / (1 + exp(-0.00368208 * cp)) - 1          # Lichess win-chance, clamped to [-1, 1]
wc_loss    = W(best) - W(played)                          # mover perspective, >= 0
quality    = exp(-wc_loss / tau_wc)                       # in (0, 1], 1.0 = best move
```

Quality is resolved from the best available evidence in a fixed
**source-precedence ladder**, recorded per observation for calibration:

1. `session_eval` — primary `(played, best)` evals stored on the move,
2. `analysis_cache` — reconstructed `(played, best)` from a matching
   `analysis_cache` row when the primary evals are absent,
3. `eval_delta` — deterministic centipawn-delta fallback when neither is
   available.

A move is **exact-best** when its replay-proven UCI equals the best-move UCI
recorded by the source being used. Its quality is `1.0` even if that source's
`best` and `played` evals disagree, which happens when they come from separate
searches. A `best` label or a zero delta alone is not enough.

`QUALITY_VERSION`, `TAU_WC`, and `TAU_CP` are part of the score fingerprint, so a
curve change invalidates cached snapshots.

### Prepared repertoire children

At a user node, define `prepared_children(n)` as child edges that satisfy at least one of:

- `edge_live_attempts >= 2`
- `edge_live_passes >= 1`
- the child subtree contains a `blunder` target
- a future explicit manual training marker exists

This is intentionally more permissive than "passed once" and more conservative than "seen once." It captures actual repertoire choices without letting one accidental trial define the repertoire.

### Repertoire weights

For each prepared user child edge `e`, define:

```text
basis_e = edge_live_attempts_e + rho

r_e = basis_e / sum over prepared children j of basis_j
```

Recommended starting value:

- `rho = 1`

Use attempt count, not successful-play count, for the weight basis.

Reason:

- a real repertoire line should still matter if it is weak
- repeated failures should lower the score, not remove the branch from the average
- the score should reflect chosen repertoire breadth, not only the polished part of it

### Opponent reply weights

At opponent nodes, breadth matters.

For MVP:

- split `1.0` equally across known book replies

Do not use observed engine frequency as the primary weight definition. That would bake engine-sampling bias into the score.

If reliable popularity data is added later, use it only for opponent replies.

Future option:

- if tuning shows the known-book tree is too optimistic, add a small `unknown_reply` budget for coverage only, not for the mastery denominator

## Recursive Score

Let `S(n)` be the raw recursive score before normalization.

The formulas below are the sm-v2-6 form. sm-v2-7 keeps the same terms and changes three:
each user node is normalized on its own (`branch_norm = "ratio"`), `branch_covered_e` ramps
from 0 to 1 with sessions, and a user node with no prepared move is charged when its book
continues. sm-v2-8 also pools the replies at an opponent node the book lists none for. Each
is described after *Perfect normalization*.

Use:

- `gamma = 0.8`

### Opponent node

```text
branch_covered_e = 1 if child subtree is locally covered, else 0
S_opp(n) = sum over known children e of w_e * branch_covered_e * S(child_e)
```

Where `w_e` are opponent reply weights over known book replies. In the perfect
normalization pass, `branch_covered_e = 1` so coverage shortfalls affect only the
real numerator.

### User node

```text
S_user(n) = p_n * (1 + gamma * sum over prepared children e of r_e * S(child_e))
```

If there are no prepared children:

```text
S_user(n) = p_n
```

This is the key final choice:

- deeper knowledge matters
- multiple prepared self-lines matter
- unprepared self-lines do not drag the score down

### Perfect normalization

Compute `PerfectS(n)` on the same rooted tree with:

- every user mastery term set to `1`
- the same opponent weights
- the same prepared-child set
- the same repertoire weights
- the same depth discount

Then:

```text
OpeningScore = 100 * S(root) / PerfectS(root)
```

Using the same prepared-child set in the denominator preserves the intended semantics:

- the score judges how well the user knows the repertoire they have actually trained
- `Coverage` remains a separate diagnostic for how much of the important
  opponent tree they have faced

**Where the ratio is formed is itself a choice**, and it is the
`RootCalcConfig.branch_norm` axis (`backend/app/opening_rootcalc.py`, `_calc`).

#### `branch_norm = "sums"` — a ratio of sums at the root (served through sm-v2-6)

Every node's score channel is an un-normalised **mass** and the division happens once,
at the root. That makes an opponent reply's influence proportional to its perfect-score
mass rather than to its weight:

```text
S_opp / P_opp = sum_j w_j S_j / sum_j w_j P_j
              = sum_j [ w_j P_j / sum w P ] * (S_j / P_j)
                 \______ effective weight ______/
```

Deepening a branch grows `P_j`, so the branch votes louder. If its own ratio is below
its siblings', an ancestor row **falls with no change in how anything is played** —
measured at -6.2 points for deepening a branch nobody played worse
(`backend/scripts/sign_test_opening_score.py mass`). This is the P1 defect recorded as
`g-branch-ratio-norm`.

#### `branch_norm = "ratio"` — per-node normalization (served from sm-v2-7)

Divide each user non-leaf by its own perfect value `(1 + gamma)`. Equivalently, and this
is the form the code uses:

```text
S_user(n) = p_n * ( (1 - lambda) + lambda * sum over prepared children e of w_e * S(child_e) )
S_opp(n)  = sum over known children j of w_j * branch_cov_j * S(child_j)     # unchanged

lambda = branch_share, defaulting to gamma / (1 + gamma)
```

a convex combination of the node's own mastery and its continuation. By induction every
node's score channel is a ratio in `[0, 1]`, and

```text
PerfectS(n) = 1  at every node
```

(leaf -> `1`; user -> `(1 - lambda) + lambda = 1`; opponent -> `sum w = 1`). A reply's
influence is then its **weight alone**, and the opponent arm needs no edit — its
children simply stop being masses.

`branch_share` is the score channel's **own** depth-sensitivity parameter, deliberately
separate from `gamma`: see *Weighted depth* below.

#### The leaf-credit asymmetry

A user **leaf** returns its mastery with no continuation term, and its perfect pass
returns `1.0` — it is credited **as if its continuation were perfect**. The moment the
same node admits a prepared child it is scored `p * ((1 - lambda) + lambda * r)` while
its perfect pass stays pinned at `1.0`. At the served `gamma = 0.8`
(`lambda = 0.444`), with `r` the mean ratio of the newly reachable territory:

| newly reachable territory | `r` | admission factor `(1 - lambda) + lambda * r` |
| --- | --- | --- |
| gated unready replies (`coverage_fold` gates them to 0) | 0.000 | **0.5556** |
| ungated, evidence-free replies | ~0.098 | **0.5991** |
| fully prepared, perfectly played | 1.000 | 1.0000 |

Two consequences:

1. Every **admission** costs — a new prepared move and a leaf -> non-leaf flip are the
   same event.
2. The cost is **not** a one-step charge. The `live_attempts + rho` weight mix keeps
   growing the new move's weight as the user drills it correctly, and each prepared ply
   lengthens the yardstick again, so the decline continues for as long as the prepared
   frontier expands.

The readiness gate is a minor term here: `branch_cov` is in `[0, 1]`, so
`coverage_fold="off"` is the **ceiling** of any gate-smoothing design and recovers under
a fifth of the effect (`sign_test_opening_score.py mix --coverage-fold off`). What is
left is a semantics question about leaf credit, decided in `g-ratio-frontier-drag`; see the
decision below.

The claim above — **unprepared self-lines do not drag the score down** — still holds
under both modes, since unprepared children stay out of the weight set entirely. The
caveat is the frontier one: once a self-line **is** prepared, its own unmet
continuations do count against it. `frontier_credit`, next, changes both halves of that:
`"neutral"` stops counting unmet continuations, and `"unprepared_charged"` charges a
position that has no prepared move.

#### Frontier credit and the readiness ramp — **served from sm-v2-7**

Two axes offer alternatives to that charge. Both need `branch_norm="ratio"`, and both
change only the natural score channel: confidence, Coverage, `weighted_depth` and the
perfect pass stay bit-identical.

- **`frontier_credit`** sets how a user position scores a continuation it has not met.
  - `"charge"` (sm-v2-6) is the behaviour described above.
  - `"neutral"` averages over **met** replies only.
  - `"unprepared_charged"` charges a position that has no prepared move although its book
    continues, down to `frontier_unprepared_credit` (`u`) of its continuation:
    `S = p * ((1 - lambda) + lambda * u)`. Preparing the first move then costs less, or
    nothing. A finished book line is never charged, so a perfectly played one still
    scores 100. This is the "asymmetric leaf charge" of older notes, renamed because it
    does not touch leaves.
- **`readiness_ramp="sessions"`** replaces the 0/1 readiness gate with
  `1 - exp(-n / readiness_ramp_k)`, over the `n` distinct sessions with user-move evidence
  at or below the reply. A closed gate still gives 0, so reviews alone earn nothing.

`"neutral"` is a pooled mean:

```text
S_user(n)   = p_n * ( (1 - lambda) + lambda * sum_e w_e * S(child_e) / sum_e w_e * credited_e )
credited_e  = sum_j w_j * branch_cov_j      # 1 if the move ends the book
S_user(n)   = p_n                           # if no reply below any prepared move is met
```

`credited` is in the denominator **only**, because `S(child_e)` already contains it: the
opponent node multiplied each reply by `branch_cov_j`. Putting it in the numerator too
applies it twice. On the "multi-reply" shape that turns 15 correct drills from +1.807 with
no falling step into -0.250 with 15 of 15 falling, and with one prepared move it is just
`"charge"` again.

**No candidate meets the contract "a strong drill never lowers a row".** All figures in
this section are points on synthetic fixtures, with `branch_share` at its default and the
ramp at `k = 1.96`. They come from the named mode of `sign_test_opening_score.py`, with
these exceptions: the credit applied twice, the damped mix and partial credit were measured
with throwaway subclasses of the calculator, and stop counts other than 8 vary the schedule
of a `phase` shape. The main limits are pinned at the end of `test_opening_rootcalc.py`.

| | second move at a position: total over 15 correct drills (`phase`) | new reply, 384 row steps per sibling: falls / worst (`sweep`) |
| --- | --- | --- |
| `charge` | -4.065, all 15 fall | 0 |
| `unprepared_charged`, credit 0.0 | -4.065, all 15 fall | 0 |
| `neutral` | +1.599, none fall | 7 / -11.564 |
| `neutral` + ramp | +1.599, none fall | 14 / -6.540 |

`sweep` never gives a position two prepared moves, so read both columns together.
`"neutral"` does not remove the drag on every shape either: on a new line four user moves
deep its admission costs -0.829 against -0.624 under `"charge"` (`phase`, "new line (4 user
plies)").

##### What `neutral` trades

Its pooled mean is also an average of per-child means:

```text
sum_e w_e * S(child_e) / sum_e w_e * credited_e
  = sum_e (w_e * credited_e) * ( S(child_e) / credited_e ) / sum_e w_e * credited_e
```

Credited mass is no longer a charge but a **mixing weight**: gaining credit moves share
between branches. Three defects follow.

1. **Breadth inverts.** Meeting a new reply adds its own low mean to an average instead of
   adding credit, so repeating a known reply scores higher than covering all three.
2. **The ramp reopens a fall of the starting row.** A correcting attempt takes a branch
   from one session to two and its ramp credit from 0.40 to 0.64. A below-average branch
   gains share, and the row above falls.
3. **The ramp cannot repair the inversion**, because it scales the same credit that became
   the weight. With one prepared move and equally drilled replies it cancels exactly.

The same share shift makes **sudden drops** when a reply is first met, which is what
`sweep` counts. Both cases here are `phase`, "stop-then-meet, lone". With `1.e4 c5` drilled
40 times, the first game to reach `1...e5` lowers the starting row by 7.945 (4.477 with the
ramp), where `"charge"` raises it by 2.632. A position with a single prepared move is worse:
it keeps its full mastery until a reply is met, then takes the whole charge at once. **The
drop grows with practice**, and the ramp does not change it:

| drills that stopped at the move | 2 | 8 | 16 | 40 | 400 |
| --- | --- | --- | --- | --- | --- |
| `neutral`, ramp or not | -6.843 | -19.283 | -23.551 | -26.773 | -29.285 |
| `charge` | +5.094 | +2.430 | +1.922 | +1.768 | +1.826 |

Breadth (`breadth`): the same number of drills spent on one of three replies, or spread
over all three. Row = the position after `1.e4 e5`. `"unprepared_charged"` equals
`"charge"` here.

One prepared move:

| | 3 drills: one / spread / difference | 24 drills: one / spread / difference |
| --- | --- | --- |
| `charge` | 25.592 / 26.740 / **+1.148** | 47.469 / 54.364 / **+6.895** |
| `charge` + ramp | 25.259 / 25.125 / **-0.134** | 47.469 / 54.166 / **+6.697** |
| `charge`, `coverage_fold="off"` | 26.965 / 26.950 / **-0.015** | 50.067 / 55.281 / **+5.214** |
| `neutral`, ramp or not | 32.379 / 28.892 / **-3.487** | 68.787 / 63.756 / **-5.031** |

Beside a second move drilled 40 times:

| | 3 drills: one / spread / difference | 24 drills: one / spread / difference |
| --- | --- | --- |
| `charge` | 65.508 / 65.699 / **+0.192** | 62.416 / 65.257 / **+2.841** |
| `charge` + ramp | 65.452 / 65.430 / **-0.022** | 62.416 / 65.175 / **+2.759** |
| `neutral` | 71.524 / 70.306 / **-1.217** | 73.955 / 72.099 / **-1.855** |
| `neutral` + ramp | 71.597 / 71.211 / **-0.386** | 73.955 / 72.117 / **-1.838** |

**The ramp costs `"charge"` breadth too.** At 3 drills it turns both margins negative, so
repeating one reply beats covering all three. By 24 drills covering all three wins again.
`"unprepared_charged"` shares this cost.

##### One correcting attempt after a failed one

`flip`, starting row: smallest change, and how many of 72 grid points fall, by the quality
of the failed attempt.

| | 0.2 | 0.5 | 0.7 |
| --- | --- | --- | --- |
| `charge` | +0.473 / 0 | -0.094 / 25 | -0.516 / 35 |
| `charge` + ramp | +0.603 / 0 | +0.069 / 0 | -0.326 / 10 |
| `neutral` | +1.339 / 0 | +0.993 / 0 | +0.727 / 0 |
| `neutral` + ramp | **-0.553 / 25** | **-0.396 / 25** | **-0.300 / 25** |
| `unprepared_charged`, 0.9 | +0.549 / 0 | +0.034 / 0 | -0.351 / 32 |
| `unprepared_charged`, 0.5 | +0.852 / 0 | +0.540 / 0 | +0.305 / 0 |
| `unprepared_charged`, 0.0 | +1.232 / 0 | +1.173 / 0 | +1.119 / 0 |

`"charge"` has a fall of about the same size, but only after a marginal fail; `"neutral"`
plus the ramp also falls after a hard one. The ramp helps `"charge"` on this row, and only
`"neutral"` starts to fall because of it. It can still cost `"unprepared_charged"`: at credit
0.0 and fail quality 0.2 it cuts the smallest gain from +1.232 to +1.015.

`flip`, the position holding the attempt: score before / smallest / largest change.

| | 0.2 | 0.5 | 0.7 |
| --- | --- | --- | --- |
| `charge` | 9.506 / +2.633 / +7.151 | 15.849 / -0.514 / +5.194 | 20.392 / -2.835 / +3.700 |
| `neutral`, ramp or not | 9.506 / +7.354 / +12.344 | 15.849 / +5.450 / +11.755 | 20.392 / +3.993 / +11.212 |
| `unprepared_charged`, 0.9 | 9.084 / +3.056 / +7.574 | 15.145 / +0.191 / +5.898 | 19.486 / -1.928 / +4.606 |
| `unprepared_charged`, 0.5 | 7.394 / +4.746 / +9.264 | 12.327 / +3.008 / +8.716 | 15.861 / +1.697 / +8.232 |
| `unprepared_charged`, 0.0 | 5.281 / +6.858 / +11.376 | 8.805 / +6.530 / +12.238 | 11.329 / +6.229 / +12.763 |

Every candidate makes the largest one-attempt swing **bigger**, even where it fixes the
sign. `"unprepared_charged"` does it by lowering the score before the attempt, `"neutral"`
by landing higher after it.

This table covers one correcting attempt only. Over all the shapes measured, `"neutral"` has
the largest swings: the first drill of an unplayed position moves it by +15.404, against
+8.558 for `"unprepared_charged"` at 0.0 and +4.219 for `"charge"` (`phase`,
"stop-then-meet, lone"), and it has the sudden drops above.

##### Rejected: damping the weight mix

Replacing the `live_attempts` part of `basis_e` with the saturating
`d * (1 - exp(-live_attempts / d))` was meant to slow the new move's growing weight. It
compresses the established move's 40 attempts far more than the new move's one, so it tends
to uniform weights and makes the total decline worse at every `d`. "New move only", same
row, `"charge"`:

| `d` | admission | 15 drills after it | total | new move's share, drill 1 / 16 | `weighted_depth`, drill 16 |
| --- | --- | --- | --- | --- | --- |
| none (served basis) | -0.888 | -4.065 | -4.953 | 4.7% / 29.3% | 1.4891 |
| 16 | -2.316 | -5.367 | -7.683 | 11.2% / 41.5% | 1.3865 |
| 4 | -5.880 | -3.637 | -9.516 | 27.4% / 49.6% | 1.3176 |
| 1 | -9.737 | +0.138 | -9.599 | 44.9% / 50.0% | 1.3145 |

The same weights feed confidence and `weighted_depth`, which is served, so it would not
have been a score-only change. No axis was landed.

##### Rejected: partial credit

`den = (1 - alpha) + alpha * sum_e w_e * credited_e` runs from `"charge"` (`alpha = 0`) to
`"neutral"` (`alpha = 1`), damping the share shift. **No `alpha` avoids both the drag and the
sudden drops**: the drops start near `alpha` 0.35, and the second move keeps losing on some
correct drills until about 0.84. Ramp off, same shapes as above:

| `alpha` | second move, 15 correct drills | `sweep`, deep sibling: falls / worst | breadth beside a second move, 3 / 24 drills | `flip`, position: worst |
| --- | --- | --- | --- | --- |
| 0 (`charge`) | -4.065, all 15 fall | 0 | +0.192 / +2.841 | -2.835 |
| 0.25 | -3.056, all 15 fall | 0 | -0.114 / +1.759 | -2.835 |
| 0.5 | -1.838, all 15 fall | 7 / -1.560 | -0.430 / +0.520 | -2.835 |
| 0.75 | -0.349, all 15 fall | 7 / -4.914 | -0.755 / -0.911 | -2.835 |
| 0.9 | +0.708, none fall | 7 / -7.658 | -0.955 / -1.882 | -2.835 |
| 1 (`neutral`) | +1.599, none fall | 7 / -9.641 | -1.217 / -1.855 | +3.993 |

Below `alpha = 1` it does not touch the `flip` fall either, because a position with nothing
met is still charged in full. The ramp does not open a gap between the two limits. No axis
was landed.

##### Decision: `unprepared_charged` at credit 0.0

Decided 2026-12-22 in `g-ratio-frontier-drag`. A position whose book continues and that has
no prepared move earns no continuation credit, the same as a prepared move whose replies are
all unmet. **The drag of a second move is accepted as a known limit**: drilling a further
move at a position that already has a prepared one still lowers a row. It is one of the two
exceptions to "a strong drill never lowers a row"; the other is *Playing on past the book*
below. sm-v2-7 turned it on.

Credit 0.0 was chosen over 0.5 because 0.5 fixes `flip` only at the inherited
`branch_share`, and the release sweeps it. `flip`, the position holding the attempt, ramp
off: smallest change, and how many of 216 grid points fall.

| `branch_share` | `charge` | credit 0.5 | credit 0.0 |
| --- | --- | --- | --- |
| 0.444 (inherited) | -2.835 / 60 | +1.697 / 0 | +6.229 / 0 |
| 0.583 | -7.224 / 155 | -1.276 / 27 | +4.672 / 0 |
| 0.667 | -9.858 / 185 | -3.060 / 71 | +3.737 / 0 |
| 0.75 | -12.491 / 215 | -4.844 / 134 | +2.803 / 0 |
| 0.8 | -14.072 / 216 | -5.915 / 176 | +2.242 / 0 |

The starting row does not fall at 0.0 either, and the ramp at `k = 1.96` adds no fall. With
`p` the mastery before and after the attempt that admits the move, the change is
`(1 - lambda) * (p_after - p_before) + lambda * (p_after * r - p_before * u)`. At `u = 0` the
only negative term is gone, so the row cannot fall if the attempt does not lower mastery.

Credit 0.0 also orders a first visit by quality. Score with nothing below the move met, at
the inherited `branch_share`:

| first attempt | `charge` | credit 0.5 | credit 0.0 |
| --- | --- | --- | --- |
| pass, quality 1.0 | 15.355 | 15.355 | 15.355 |
| fail, quality 0.70 | 20.392 | 15.861 | 11.329 |
| pass, quality 0.638 | 10.533 | 10.533 | 10.533 |
| fail, quality 0.632 | 18.821 | 14.639 | 10.456 |

What it costs, compared with 0.5: lower scores at positions without a prepared move, and a
largest one-attempt change of +12.763 instead of +9.264. That maximum needs lines below the
move, or its sibling replies, to be drilled already; otherwise the change is +6.229 to
+6.858. The second-move drag and `breadth` are identical at both credits. `sweep` has no
falls at either, though its step sizes differ.

##### Known limit: playing on past the book

**Mostly fixed in sm-v2-8** by the pooling described next. This is what it fixed.

Up to sm-v2-7 a perfect game could lower rows when the opponent played a reply at a position
where the book has none, even with one prepared move at every position. Where the book lists
replies, only those are averaged. Where it lists none, every reply met so far got an equal
share, so a reply met once counted as much as one met 40 times. If it was the first reply
there, it replaced the full credit of a finished line, so playing the same line further was
enough.

The `Petrov's Defense: Millennium Attack` row (`1.e4 e5 2.Nf3 Nf6 3.Nxe5 d6 4.Nf3 Nxe4
5.Bd3`, where the book ends), after one more perfect game. Earlier games all went
`5...d5 6.O-O`:

| the extra game | earlier games | sm-v2-6 | sm-v2-7 | sm-v2-8 |
| --- | --- | --- | --- | --- |
| meets `5...Nc5` | 10 | 75.0 -> 51.3 | 75.0 -> 46.2 | 75.0 -> 76.7 |
| meets `5...Nc5` | 40 | 92.2 -> 59.9 | 92.2 -> 54.8 | 92.2 -> 92.3 |
| same moves, then `6...Be7 7.Re1` | 40 | 92.2 -> 52.9 | 92.2 -> 58.5 | 92.2 -> 82.8 |

- **It reached displayed grades.** In the 40-game `5...Nc5` case the row after `3.Nxe5` went
  from 29.2 to 27.2, B to C, and needed six more games against `5...Nc5` to get back. Under
  sm-v2-8 it goes to 29.3.
- **The last row still falls**, by 9.4 points instead of 33.7. See *What is left* below.
- **`sweep` and `flip` cannot see it**, because their lines stop where the book does. In a
  simulation of one-move-per-position players playing only perfect games under sm-v2-7, no
  row fell in 522 games that stopped with the book. In 1,044 that could play on, 214 lowered
  a row, and each of them had just met a new reply where the book has none.

Pinned by `test_a_perfect_game_past_the_book_barely_moves_rows` in
`backend/test_opening_cache.py`.

##### Pooling the replies past the book — **served from sm-v2-8**

`past_book_replies="pooled"` (`"uniform"` up to sm-v2-7) replaces the score of an opponent
position the book lists no reply for. The book does not say which replies matter there, so they are
scored as one thing, playing on from this position. With `n_j` sessions through reply `j` and
`e` clean finishes at the position, at most `past_book_finished_cap` of them:

```text
S = ramp(all those sessions, uncapped)
    * mastery(the replies' observations together, plus e clean ones)
    * (e + sum_j n_j * continuation_j) / (e + sum_j n_j)

continuation_j = S(child_j) / mastery(child_j)
```

- **A clean finish** is a session that ended there after a move that passed. A session whose last
  move lost 50 centipawns or more, such as a game resigned right after a blunder, ends there too
  but counts for nothing. A move graded only by shared analysis has no pass or fail, so its
  quality is held to roughly the same limit. Quality follows win chance, so the limit is about 55
  centipawns in an equal position and about 100 when already five pawns up.
- **A reply's observations** are taken per move the player made there, each by the share of that
  move's sessions that came through this position. The rest reached it by another move order.

Only the score channel changes. With one reply, no finished game and no other move order it
equals `"uniform"`, and positions where the book lists replies are untouched. The book-end row
above, 40 earlier games, cap 10, after each of five more (`sign_test_opening_score.py
past-book`):

| the extra games | `"uniform"` | `"pooled"` |
| --- | --- | --- |
| perfect, new reply | 92.2 -> 54.8 / 63.4 / 69.3 / 73.3 / 76.2 | 92.2 -> 92.3 / 92.5 / 92.7 / 92.8 / 93.0 |
| perfect, same line further | 92.2 -> 58.5 / 65.6 / 70.6 / 74.0 / 76.5 | 92.2 -> 82.8 / 83.5 / 84.2 / 84.8 / 85.4 |
| perfect, new reply, both lines further | 89.0 -> 50.0 / 56.7 / 62.2 / 66.2 / 69.2 | 89.0 -> 88.4 / 88.2 / 88.1 / 88.2 / 88.3 |
| perfect, where 20 games by another move order played a different move badly | 92.2 -> 54.3 / 55.7 / 57.0 / 58.3 / 59.5 | 92.2 -> 92.3 / 92.5 / 92.7 / 92.8 / 93.0 |
| perfect, where those 20 games played the same move badly | 92.2 -> 54.3 / 55.7 / 57.0 / 58.3 / 59.5 | 92.2 -> 90.1 / 88.4 / 87.0 / 85.8 / 84.7 |
| bad (quality 0.2), new reply | 92.2 -> 49.1 / 50.3 / 50.8 / 51.1 / 51.3 | 92.2 -> 90.0 / 88.0 / 86.1 / 84.4 / 82.8 |

The last line is a second fault of `"uniform"`: after the first bad game, more bad games
against the same reply raise the row, because each one opens the readiness ramp further.

**The cap is a trade-off, decided at 10** (2026-12-28, `g-pool-past-book`). On the frozen
cohort caps 5, 10 and 20 regrade the same share of rows, so the choice rests on the tables
below. Finished games keep the first perfect game
past them cheap, but they also hide a player who handles what comes next badly. Book-end row,
40 earlier games:

| `past_book_finished_cap` | same line further, 1 perfect game | games ended at 5.Bd3, then 1 perfect past it | ended at 5.Bd3, then 1 / 10 bad past it |
| --- | --- | --- | --- |
| 5 | 92.2 -> 77.8 | 64.6 | 54.2 / 33.0 |
| 10 | 92.2 -> 82.8 | 76.7 | 69.7 / 46.4 |
| 20 | 92.2 -> 86.7 | 86.1 | 81.9 / 61.8 |
| no limit | 92.2 -> 89.2 | 92.3 | 90.0 / 75.8 |
| `"uniform"` | 92.2 -> 58.5 | 17.5 | 6.0 / 11.8 |

With a cap, the cost of the first perfect game further along the same line does not shrink as
practice grows, and getting back takes only a little less than under `"uniform"`:

| `past_book_finished_cap` | cost after 10 games | after 40 | after 100 | perfect games to get back to 92.2 (after 40) |
| --- | --- | --- | --- | --- |
| 5 | 10.4 | 14.3 | 15.2 | 34 |
| 10 | 6.2 | 9.4 | 10.0 | 31 |
| 20 | 6.2 | 5.5 | 5.9 | 26 |
| no limit | 6.2 | 3.0 | 1.4 | 19 |
| `"uniform"` | 26.4 | 33.7 | 35.5 | 37 |

**What is left**, all pinned in `test_opening_rootcalc.py`:

- **The first game past a finished line still costs once**, by the amounts above. A finished
  line keeps full credit until someone plays past it.
- **A new reply played on deep can cost a little** (0.6 in the first game above), because
  what follows the reply is averaged by sessions, not pooled.
- **If bad games by another move order played the same move, perfect games with that move keep
  lowering the row for a while** (75.0 to 58.6 over ten games after 10 earlier ones). Evidence
  holds one quality total per move, so each of them counts at that move's average. It should be
  rare, because the same move from the same position nearly always gets the same grade.
- **With a single earlier game, the first bad game raises the row** (17.5 to 20.5), because the
  readiness ramp opens faster than mastery falls. From two earlier games on, bad games lower it.

**Drills failed on a small loss still count as clean finishes.** A drill's limit is set from 0 to
50 centipawns: Strict starts at 0, Standard at 25, Lenient at 50. The scorer only sees whether a
move lost 50 or more, so a drill with a lower limit can fail on a move that passes here. After 20
drills failed on a 30 centipawn loss at 5.Ng5, then one bad game past it, that row shows 69.7 at cap
10, against 6.0 under `"uniform"`. A full fix records in the evidence that the drill failed. That
changes the calibration artifact and needs another model version. Accepted for sm-v2-8 on
2026-12-28 and tracked in `g-drill-fail-finish`.

Simulated players with one move per position, 60 games each over the same book end, against
four replies of unequal frequency, with a fifth of the games bad in half of the runs. Counted
over the perfect games, at cap 10: how many lowered any row by more than 0.05 points. Caps of
20 and no limit give the same counts, cap 5 one fall fewer.

| games go on for | perfect games | `"uniform"`: falls / over 5 points | `"pooled"`: falls / over 5 points |
| --- | --- | --- | --- |
| 2 plies | 861 | 36 / 29 | 0 / 0 |
| up to 10 plies | 841 | 265 / 126 | 12 / 2 |
| 0, 2, 4 or 10 plies, mixed | 853 | 144 / 55 | 76 / 5 |

The seven larger `"pooled"` falls go up to 21.8 points. Traced on an earlier version that counted
every finish and every observation, four of its seven (5.9 to 7.5 points) were the first game
past a line finished 3 to 6 times before, and three came from players whose random moves shuffle
pieces back into earlier positions. The simulation was a throwaway script.

What it costs: a reply the player handles badly weighs only as much as it is met, and the row
above no longer shows it as sharply. The reply's own row still does. Scores past the book rise
for players who meet many replies, so sm-v2-8 shifts some displayed scores. On the frozen cohort
few rows change grade, nearly all of them upward.

Rejected, measured on the same rows with throwaway subclasses:

- **Weighting replies by how often they were met** (a finished game counting as 100). The
  first new reply costs 1.8 instead of 37.4, but the row keeps falling for several more
  perfect games, because each one moves weight onto the least practised reply.
- **Pooling without counting finished games.** Playing the same line further still costs 33.7.
- **Not scoring anything past the book.** Nothing falls, but mistakes there stop counting.

In the calibration grid, arm 6 carries `"uniform"` and caps 5 and 20 beside the served cell. No
synthetic diagnostic goes past its book, so all of them score arm 6 like arm 5; only a cohort
and `sign_test_opening_score.py past-book` can tell them apart. The score explanations
(`src/openings/explainScore.ts`) do not suggest more games against a reply past the book met
once, because they are worth no more than games against another. They do say how many games ended
there and how many of those count.

#### Status

sm-v2-8 serves `branch_norm="ratio"` at the inherited `branch_share`,
`frontier_credit="unprepared_charged"` at 0.0 and `readiness_ramp="sessions"` at `k = 1`, all
from sm-v2-7, and `past_book_replies="pooled"` at a cap of 10. Why the first three, and what
they cost, is under *sm-v2-7 constants* below. In the calibration grid, arm 3 sweeps `branch_share`, arm 4 carries every frontier credit tabulated
above with and without the ramp at `k = 1.96`, arm 5 is the served cell, and arm 6 its
alternatives past the book.

The opponent guard grades arms 3 and 4 on a third shape, a position with two prepared moves
(`mix_guard_opp_score`). It fires on a **drop** only, so a pass says nothing about how far
`"neutral"` inflates that score (+4.865), or the ungraded
`deep_guard_unprepared_tail_opp_score` (+10.241); read the operands.
`unprepared_guard_opp_score` is the row that sees `"unprepared_charged"`. It is reported and
never graded, like the deep guard's unprepared tail, because both measure a charge that
`g-ratio-frontier-drag` has since chosen on purpose. At credit 0.0 its drop against the
reference grows with `branch_share`: 2.21 / 12.07 / 18.20 / 24.48 / 28.32 at 0.444 / 0.583 /
0.667 / 0.75 / 0.8, against 0.00 / 8.26 / 13.22 / 18.17 / 21.15 under `"charge"`. The ramp
makes it larger: 3.24 for the served cell.

The mix guard also fires on arm 3 at `branch_share` 0.75 and 0.8. The chosen
`"unprepared_charged"` does not change that, because this scenario scores the same under it
as under `"charge"`; only `"neutral"` would have. The failures also depend on how much
evidence the replies carry. Drop against the reference, limit 12:

| two unmet book replies | 0.75 | 0.8 |
| --- | --- | --- |
| as graded, `"charge"` | 13.32, fires | 16.18, fires |
| as graded, `"neutral"` | 6.02 | 8.55 |
| each met by 1 perfect session, `"charge"` | 12.21, fires | 14.94, fires |
| each met by 4 | 10.48 | 13.01, fires |
| each met by 8 | 8.74 | 11.03 |

Arms 3, 4 and 6 live in the **reporting** grid only. They are deliberately absent from
`RELEASE_ARMS`, so they are never on the selector path: the two producers there score
`selector_required_cells()`, and `_check_required_cells` demands exactly that set.
Arm 5 is on it. The selector's `_opp_guard` therefore reads the deep and mix operands as
well as the broad one, which cannot see the branch-normalisation axes, and its fold checks
read the ramped operand rather than displayed Coverage.

## Confidence Model

Confidence remains parallel telemetry rather than a final multiplier. Sample
sufficiency is now folded into local mastery through the LCB.

### Local confidence

For a user node `n`:

```text
live_attempts_n = live_passes_n + live_fails_n
review_attempts_n = review_passes_n + review_fails_n

evidence_n = live_attempts_n + lambda_review * review_attempts_n
sample_conf_n = 1 - exp(-evidence_n / k_evidence)
freshness_n = exp(-days_since_last_touch_n / half_life_days)

c_n = sample_conf_n * freshness_n
```

Where:

- `last_touch` = max(last live attempt, last review)

Recommended starting values:

- `lambda_review = 0.5`
- `k_evidence = 5`
- `half_life_days = 45`

This treats review evidence as additive but discounted, which is appropriate because review attempts usually also appear in `session_moves`.

### Recursive confidence

```text
C_opp(n) = sum over known children e of w_e * C(child_e)

C_user(n) = c_n, if there are no prepared children
C_user(n) = c_n * sum over prepared children e of r_e * C(child_e), otherwise
```

Normalize to `0-100` against the same tree shape.

## Coverage Model

Coverage uses a separate, acyclic topology and does not change score-recursion
weights, row eligibility, Games, sample size, or recency. Eligible structural
children `T(v)` are deduplicated reference and generated routing destinations
whose two endpoints remain before the middlegame boundary. Evidence edges have
already passed the per-game divider and are not filtered a second time.

Binary `visited_nodes` are both normalized endpoints of every evidence edge with
positive `traversal_count`; count magnitude, review/quality evidence, and ghost
targets do not add credit. This FEN-keyed bit shares a visit across move orders.

Let `C(v)` be the unique positive-traversal destinations from `v`. The recursive
structural set is:

- opponent turn: `S(v) = T(v)`;
- user turn with at least one chosen structural route:
  `S(v) = T(v) intersection C(v)`;
- user turn with no chosen structural route: `S(v) = T(v)` as a full fallback,
  including when every traversed destination is off-book.

Each destination in `S(v)` gets one equal bucket. If `O(v) = C(v) - T(v)` is
nonempty, all off-book destinations share one additional equal bucket. Every
off-book destination is a terminal `(earned, available) = (1, 1)` term; its
descendants never recurse, even if they later transpose into the book.

With served depth decay `delta = 0.79`, inclusive normalized-FEN mass is:

```text
available(v) = 1 + delta * sum(p(v,c) * available_term(v,c))
earned(v)    = visited(v) + delta * sum(p(v,c) * earned_term(v,c))
```

A card excludes its root's local unit and aggregates the same child terms, so a
no-choice child cannot look complete when scored through its parent but empty on
its own card. A true leaf is vacuously `100%`. Valid memoized mass satisfies
`0 <= earned <= available < 1 / (1 - delta) + epsilon`; structural edges must
strictly increase the graph's validated longest-path potential, with no
coverage-only SCC cut.

Coverage is monotone when the relation stays fixed and only visit bits are added.
It is not globally monotone: a first chosen structural route replaces fallback
breadth with the selected route, and new off-book or routing buckets can expose
deeper gaps. An off-book-only choice keeps fallback breadth and adds the one flat
novelty bucket, so leaving book cannot erase known structural denominator mass.

## Underexposed Branch

Return one branch summary specifically for the engine-exposure problem:

- `underexposed_branch`

Definition:

- among scored immediate named child roots reachable through the root's current
  Coverage structural relation, choose the lowest incomplete Coverage, breaking
  ties by opening key
- expose `(1 - coverage_branch)` as the gap value
- exclude fully covered branches; do not filter through the separate readiness gate

This tells the user:

- not "you are bad here"
- but "this branch matters and the system has not shown it enough"

That is the right product answer to off-beat lines and uneven engine exposure.

## Family Cards and Drill-Down

The UI should support two levels on a dedicated opening page.

Do not tack this onto the existing Stats page. The opening score surface should live on its own page.

### Family cards

Top-level opening-page cards show opening families such as:

- `Sicilian Defense`
- `Italian Game`
- `Queen's Gambit Declined`

### Drill-down

Clicking a family card reveals named descendant roots:

- sub-openings
- major variations
- strongest branches
- weakest branches
- underexposed branches

Each drill-down entry is just the same scoring algorithm applied to a deeper named root.

### Shipped card / hero semantics (v2)

The persisted cache and the `/openings` API use **direct-row** semantics:

- Each card shows its **direct** root row (`opening_score` is the root's own
  0-100 mastery value, higher = better). There is no confidence-weighted
  descendant rollup. A card is **unscored** when its direct row is absent
  (`subtree_score == null`); `subtree_root_count` is navigation metadata only
  (count of scored named rows in the subtree) and never feeds a score.
- The top-level hero shows a **synthetic initial-position** ("whole repertoire")
  row, computed in the same shared DAG pass and persisted under the normalized
  initial FEN with `opening_family = "__repertoire__"`. It is excluded from
  family roll-ups. Drilled-in, the current-branch hero is the selected root's
  direct row.
- Strongest / weakest / underexposed branch summaries are persisted from the one
  shared calculation and read directly by the drill-down (no per-request
  recompute).

### Shipped cache invalidation (v2)

The batch fingerprints fold in the score-model, phase-divider, and quality-curve
versions (`SCORE_MODEL_VERSION`, `DIVIDER_VERSION`, `QUALITY_VERSION`, `TAU_WC`,
`TAU_CP`) alongside graph/roots/config, so any model/divider/curve change
invalidates all prior snapshots on the next read. Recompute decisions (cache
miss, registry drift, stale branch keys, evidence change) are consolidated in
`recompute_opening_scores_if_needed()` and run only on the scheduler's single
serialized worker. Reads are stale-while-revalidate: a warm reader (batch
present) calls `request_recompute()` to schedule a coalesced background
convergence and serves the cached batch immediately, never blocking; only a cold
reader (no batch yet) blocks on `refresh_now()` for the one-time initial compute.

### Row-isolated full-batch publication

The durable full-batch writer treats the two derived-coverage validations as a
row boundary. A material opportunity-mass invariant failure or active report-fold
bounds failure omits each named-root or direct-position output whose calculation
depends on it. Valid rows, the batch/shared-scope metadata, and all observed edges
still publish in one transaction. Any other calculation error, database write
error, or commit error still fails and rolls back the whole new generation.
Direct/debug/calibration scoring and the scoped terminal-delta scorer remain
fail-closed; only the durable full-batch builder opts into isolation.

An isolated position is never rewritten as `has_evidence=false`: its score row is
absent. Existing readers therefore expose the current generation as warm/ready and
render nullable metrics as no-data. Family totals and branch summaries use only
surviving rows. The tree remains navigable through independently persisted
observed edges, including an observed off-book destination with no position row.
If the starting-position row is affected, the whole-repertoire hero metrics are
null. A generation with zero named-root and zero position rows is still valid and
current, suppressing unchanged recompute work even though its edge table may be
nonempty.

Rebuild telemetry is aggregate and low-cardinality:
`row_isolation_version=1`, `clean|quarantined`, omitted root/position counts, and
counts for `opportunity_invariant` and `report_fold_bounds`. It never exports a
FEN, coverage operand, score, session, or user-derived row identity. Coverage
errors retain those operands only on the in-process exception for debugging; the
rendered exception is generic.

Warm readers still enqueue ordinary convergence work according to their existing
contracts. Suppression happens when the serialized worker sees that the isolated
batch's evidence/config/registry/decay inputs are unchanged and returns `cached`
before rebuilding the overlay or scorer.

### Baselines and terminal deltas after isolation

A fresh batch with evidence but no baseline-relevant non-synthetic named root is
not a trustworthy session-before map. Synchronous capture, asynchronous capture,
and durable push-fill all leave the baseline null and classify the result as the
terminal `skipped_quarantined_empty`; they do not spend retry budget or request a
redundant recovery recompute. This rule is inferred from persisted shape so it
survives process restarts. Consequently it also includes the indistinguishable
clean rootless-evidence case by design: that rare case gives up a later
`is_new=true` claim to prevent an all-quarantined established repertoire from
being relabelled wholesale as new.

If some ordinary named roots survive, the baseline records them. A root omitted at
capture and recovered later has no before value and is honestly reported as
`is_new=true`. A genuinely no-evidence start retains the valid empty baseline, so
its first later opening is also new. With an entirely suppressed baseline, crossed
roots instead report `before=null`, `delta=null`, and `is_new=false`.

The terminal delta lane deliberately remains fail-closed. One corrupt played-root
closure can make four scoped-publication attempts for a request generation: the
immediate attempt and retries after 0.25, 1.0, and 2.0 seconds. The first three
completion records are `retry_scheduled`; the fourth is `retry_exhausted` unless an
existing supersession/cancellation/overflow rule wins. Polling never starts these
attempts and continues to fall back to the full batch; an isolated missing key is
represented as `after=null`.

## Output Per Opening

Each computed opening record should include:

- `opening_key`
- `opening_name`
- `opening_family`
- `player_color`
- `opening_score`
- `confidence`
- `coverage`
- `weighted_depth`
- `sample_size`
- `last_practiced_at`
- `strongest_branch`
- `weakest_branch`
- `underexposed_branch`
- `computed_at`

### Weighted depth

Also compute a human-readable depth number:

```text
weighted_depth = expected comfortable depth in user decisions
```

Using the same recursion shape:

```text
D_opp(n) = sum over known children e of w_e * D(child_e)
D_user(n) = p_n, if there are no prepared children
D_user(n) = p_n * (1 + gamma * sum over prepared children e of r_e * D(child_e)), otherwise
```

This is easier to reason about than the raw score alone.

**The depth channel is driven by `gamma` alone.** It is deliberately left
un-normalized, and `branch_share` never reaches it, so `weighted_depth` is
byte-identical under both `branch_norm` modes and across the whole `branch_share`
sweep. That separation is why the score channel got its own parameter: `weighted_depth`
is a served API field, and sweeping `gamma` to move the score's depth sensitivity would
compare calibration cells that disagree about a reported depth number (an 8-ply line
drilled 12x per node moves `weighted_depth` from 1.50 to 1548 across
`gamma = 0.8 ... 4.0`).

## Implementation Plan

### Phase 1: offline calculator

Build `OpeningScoreCalculator` as a backend script or debug-only service that:

1. loads the book graph from `eco.json` and `eco.byPosition.json`
2. uses backend FEN normalization from `backend/app/fen.py`
3. derives named roots and family relationships
4. overlays evidence from `session_moves`, `game_sessions`, `blunders`, and `blunder_reviews`
5. computes `opening_score`, `confidence`, `coverage`, and branch summaries for one root
6. exposes per-node debug output so constants can be tuned

This phase is for formula tuning, not production UI.

### Phase 2: cached stats

Add a cache table such as:

```text
user_opening_scores(
  user_id,
  player_color,
  opening_key,
  opening_name,
  opening_family,
  opening_score,
  confidence,
  coverage,
  weighted_depth,
  sample_size,
  strongest_branch,
  weakest_branch,
  underexposed_branch,
  last_practiced_at,
  computed_at
)
```

Recompute:

- after session upload
- after SRS review
- or by a background batch if that proves simpler

### Phase 3: opening page

Add a dedicated opening page with:

- family cards sorted by weakest opportunity
- drill-down into named descendants
- UI treatment that clearly distinguishes:
  - low score
  - low confidence
  - low coverage
  - underexposed branch

## MVP Data Constraints

This can be implemented with current data.

### Works now

- `session_moves.fen_before` and `fen_after` identify observed edges
- `game_sessions.player_color` scopes user-side identity
- `blunders` and `blunder_reviews` provide explicit training evidence
- repo already has canonical FEN normalization in both frontend and backend

### Nice later migrations

Later migrations could make the calculator cheaper and simpler:

- add normalized `fen_before` on `session_moves`
- add `position_id` on `session_moves`
- add stored `move_uci` on `session_moves` if edge joins need to be stricter than SAN plus FEN

None of those are required for MVP tuning.

## Starting Constants

| Constant | Value |
|---|---:|
| `alpha` | 1 |
| `beta` | 2 |
| `rho` | 1 |
| `gamma` | 0.8 |
| `lambda_review` | 0.5 |
| `k_evidence` | 5 |
| `half_life_days` | 45 |
| `coverage_live_threshold` | 1 |
| `report_fold_p` | 0.5 |
| `report_fold_scope` | `user` |
| `report_fold_visit_k` | 3 |
| `report_self_term` | `keep` |
| `branch_norm` | `ratio` |
| `branch_share` | unset (inherits `gamma / (1 + gamma)` = 0.444) |
| `frontier_credit` | `unprepared_charged` |
| `frontier_unprepared_credit` | 0.0 |
| `readiness_ramp` | `sessions` |
| `readiness_ramp_k` | 1 |
| `coverage_review_threshold` | `1 live + 1 review` |
| `tau_wc` | 0.20 |
| `tau_cp` | 100.0 |

> **v2:** `book_exit_extension_user_decisions` is **removed** — the opening
> horizon is the exact Lichess phase divider (§4), not a fixed user-decision
> count. `tau_wc` / `tau_cp` are the continuous win-chance quality-curve
> parameters (`backend/app/opening_quality.py`).

These should stay configurable in a debug view during tuning.

## Calibration Outcome (v2)

v2 is the only live scoring model (no v1 baseline), so calibration is run
**directly on v2** via `backend/scripts/calibrate_opening_scores_v2.py`
(no-write default; see `CALIBRATE_OPENING_SCORES.md`). The script reports
per-user and pooled score distributions, the source mix, horizon behaviour, and
the recursion bound, and is the reproducible basis for the decisions below.

### Quality-curve parameters — **retained**

`tau_wc = 0.20`, `tau_cp = 100.0`. The curve produces the intended smooth,
context-sensitive grading: a near-equality move losing 49cp from an even
position yields `quality ≈ 0.63` (`exp(-0.0899 / 0.20)`), and there is no
discontinuity across the old 49↔50cp pass/fail boundary (asserted by
`test_no_49_50_discontinuity` / `test_context_sensitivity` in
`backend/test_opening_quality.py`). No change.

### Recursive readiness parameters — **retained** (g-xnv7, 2026-07-09)

`lcb_z = 1.0`, `coverage_fold = "gate"`, `coverage_live_threshold = 1`.

The final grid (`backend/.tmp/g-xnv7-final-grid.txt`) used 16 candidate pairs,
5 included pairs at `min_observations = 20`, and passed all three diagnostics:
one-variation specialist true-positive, broadly-prepared false-positive guard,
and thin-but-earned cliff. `gate_x_cov` was rejected because it over-compressed
the bottom of the real distribution; `gate` kept the intended recursive penalty
without double-counting deeper coverage gaps. The broad-prepared guard passed, so
`g-idgs` is not a blocker for this rollout.

At the chosen cell (`lcb_z=1`, `coverage_fold=gate`, live threshold 1), pooled
named-root stats were mean **14.6**, p5 **0.4** / p25 **5.1** / p50 **9.8** /
p75 **20.8** / p95 **43.9** (n=478), synthetic-hero mean **27.6**.

That transition bumped `SCORE_MODEL_VERSION` to `sm-v2-3`; combined with the
then-current `RootCalcConfig` change, it caused registry drift and one recompute
per `(user, color)` on first read.

The stats page strongest/weakest top-3 lists sort persisted `opening_score`, so
specialist openings can reshuffle downward under the readiness fold. That is a
coherent score-model change, not a stats regression.

### User-turn report fold — **introduced in sm-v2-4, session-ramped in sm-v2-7**

The served configuration is exactly:

```text
lcb_z                    = 1.0
coverage_fold            = "gate"
coverage_live_threshold = 1
report_fold_p            = 0.5
report_fold_scope        = "user"
report_fold_visit_k      = 3
report_self_term         = "keep"
branch_norm              = "ratio"
branch_share             = None  (inherited, 0.444)
frontier_credit          = "unprepared_charged"
frontier_unprepared_credit = 0.0
readiness_ramp           = "sessions"
readiness_ramp_k         = 1
past_book_replies        = "pooled"
past_book_finished_cap   = 10
coverage_depth_decay     = 0.79
SCORE_MODEL_VERSION      = "sm-v2-8"
```

The shared named-root/tree-position reporting funnel applies
`reported = pre_fold_quality × fold_operand**0.5` only when the reported row is the
user's turn. Opponent-turn rows keep multiplier `1.0`, avoiding a second coverage
penalty. The operand is the session-ramped one described next, not displayed Coverage.

#### sm-v2-7 constants

Decided 2026-12-23 in `g-sm-v2-7-release`. The release fixes large score swings after
drills (`g-drill-score-swings`). On the reported score:

| | sm-v2-6 | sm-v2-7 |
| --- | --- | --- |
| rows that fall after a strong drill, `sweep` (768 steps) | 17 | 0 |
| rows that fall after a correcting attempt, `flip` (648 changes) | 524, worst -9.68 | 0 |
| largest one-drill rise, new `1...e5` reply | +7.57 | +8.04 |
| largest one-drill rise, new move `1.d4` | +10.59 | +10.34 |

The falls are counted over the `sweep` and `flip` grids. The rises come from a separate
shape: 16 drills, one at a time, beside a Sicilian line (`1.e4 c5`) drilled 40 times,
reading the first three rows of the drilled line. Both sm-v2-6 rises are a row's first
score; on rows that already had one, the largest rises go from +4.45 to +8.04 (`1...e5`)
and from +5.97 to +10.34 (`1.d4`), though over the first three drills with the shipped
book the two versions differ by only about 0.3.

- **`branch_share` inherited.** A share of 0.583 or more drops the ungraded
  `unprepared_guard_opp_score` by over 12 points.
- **`readiness_ramp_k = 1`.** The broad guard drops 1.02 / 7.21 / 14.62 / 24.92 at
  `k = 1 / 1.96 / 3 / 5`, limit 12, and at 1.96 three drills of breadth no longer beat
  three drills of one line.
- **`report_fold_visit_k = 3`.** Without the fold ramp the largest one-drill rise on a new
  reply is about 16 points. A larger `k` makes it smaller and lowers thin rows more.
- **`report_fold_p` stays 0.5.** About 1.5 would keep a player's-turn row at or below its
  best child on the real check, but it regrades far too many rows on the displayed bands:
  one Italian line drilled perfectly ten times goes from 20.8 to 5.4, against 20.6 at 0.5.

**Accepted exceptions.** A further move at a position with a prepared one still lowers the
row (*Decision* above), and so did a new reply met past the end of the book until sm-v2-8
(*Known limit* above). A player's-turn row can score further above its strongest child than
under sm-v2-6: synthetic User-14 has 1.e4 at 48.4 against the Caro-Kann at 26.7, from 46.9
against 34.4. The real check fails as well. `select-candidates` therefore returns
`no_ship`, and the release rests on the recorded decision to override it.

**Why the parent gap stays.** Decided 2026-12-27 in `g-user-parent-gap`. A player's-turn row
keeps `1 - lambda` (0.556) of its own-move quality whatever happens below it, while its best
move is an opponent-turn row held down by the readiness gate. sm-v2-6 has the gap too: on
the frozen cohort it is about as common there. Three report-stage rules were measured, none
of which moves a child row or adds a fall in `sweep` or `flip`. The caps need a position with
no prepared move held to the same margin (0 or 5); without that, the strict cap lowers 76 of
the 648 `flip` rows. "Italian" is the starting row after one Italian line drilled perfectly
ten times, shipped book:

| rule on player's-turn rows | User-14 1.e4 (Caro 26.7) | Italian |
| --- | --- | --- |
| served | 48.4 | 20.6 |
| own-move share cut to 0.25 | 32.3 | 9.6 |
| capped at best move + 5 | 31.7 | 6.9 |
| capped at best move | 26.7 | 1.9 |

The Italian row's best move scores 1.9, so any rule that keeps a row within about a point of
its best move costs that player most of the row. That is the reason `report_fold_p = 1.5`
was turned down. `parent_le_child_raw` and `real_parent_le_child_raw` therefore keep failing
on the served cell.

Judge regrades on the bands in `src/openings/format.ts`. The calibration script's
`fixed_band` (50/38/28/22) is a diagnostic scale that no player sees.

#### Session-ramped visit credit — **served from sm-v2-7** (`report_fold_visit_k`)

Reading Coverage's binary visit bit made one first visit move the whole score by a step.
`RootCalcConfig.report_fold_visit_k = k` gives the fold its own operand instead. Displayed
Coverage stays binary. `None` is the sm-v2-6 behavior.

- **Visit credit.** A position earns `1 - exp(-n / k)` over the `n` distinct sessions
  that traversed any edge touching it.
- **Best-covered route.** Displayed Coverage averages the user's chosen moves equally. At
  a user turn the ramped operand reads whichever is best for the row: one chosen book
  move, or the all-book-moves average that an unchosen position gets. Under an equal
  average, one strong first drill of `2.Bc4` or `1.d4` beside a 40-session `1.e4 e5
  2.Nf3` line cost its row 15-20% at `k=3` on the shipped book.
- **Moves with little book.** A chosen move with less book below it than the average book
  move there is padded, uncovered, to that average. Unpadded, ten drills of `2.a3`, which the
  book does not continue, doubled that same row.
- **Off-book moves.** The off-book bucket ramps in with its own sessions, on top of the
  book moves' shares rather than taking weight from them. A chosen book move is read
  without the user's own off-book moves.

Together these mean no session can lower the operand. What follows from that:

- Credit diminishes only while the best route stays the same. When a drill makes another
  route the best one, that drill can add more than the one before it. A **new user move**
  shows this most: it adds little or nothing until it is covered better than the
  established one, then lifts the row.
- **Beside a well-practised line, the largest one-drill rise is smaller than the binary
  bit's.** In a sweep of 186 alternative user moves beside four White lines on the shipped
  book, the largest rise in the fold multiplier was 35% / 18% / 9% at `k=1` / `3` / `8`
  with 40 sessions on the line, and 35% / 23% / 19% with 8, against 42% for the binary
  bit. This compares the largest rises, not each move with itself: at `k=1`, 52 of the
  186 moves rise by more than they do under the binary bit, by up to 5 percentage points.
- **On thinly practised lines it can be larger**, because the ramp is still paying out
  credit that the binary bit gave all at once. The second session on a line raises the
  multiplier by 17% / 31% / 37%, where the binary bit adds nothing. Beside a line with 3
  sessions, a new move can add up to 37% at `k=8` where the binary bit's largest is 32%.
  In points the early jumps are small: on a new `1.e4 e5` line the biggest is 4.4 at
  `k=3`, against 8.3 for the binary bit.
- **The total after several drills can end higher than the binary bit's**, even beside a
  well-practised line. In the same sweep, seven drills added up to 69% / 61% / 30% with
  40 sessions on the line and 69% / 67% / 63% with 8, against 42%. For example, ten drills
  of `2.Qg4`, which the book continues only briefly, take the 40-session `1.e4 e5` row
  from 27.3 to 46.2 / 45.5 / 40.2 points, against 39.2.
- A user whose only move has less book below it than the average book move there reads
  below displayed Coverage. That is 28% of the moves the book continues, at positions
  with a choice of book moves; fully practised, they typically score about 4% lower, and
  19% at worst. A dead end costs most: ten sessions of `2.a3` alone score about a third
  lower than under the binary bit. This is forced. If such a move alone read 100%, adding
  a real route beside it could not read less.
- The operand is not bounded by displayed Coverage and does not converge to it. A row
  with one well-covered and one thin user move scores as the well-covered one; a row
  whose book move sits beside off-book moves loses the credit the latter gave it.
- The pre-fold quality can still fall on a drill. The ramp does not address that.
- The ramp needs `EdgeEvidence.session_ids` and raises if a traversed edge has none.
  Edges rebuilt from `OpeningPositionEdge` rows have none; scoring never reads those.
- It lowers thinly practised user-turn rows. `sign_test_opening_score.py anchors` prints
  how far on the public anchors, and `sign_test_opening_score.py fold` splits one drill's
  change into its quality and fold parts on the shipped book, always under both
  `branch_norm` modes.

The diagnostic `gate_x_cov` arm consumes the visited-node Coverage
channel. Its outputs are not numerically comparable across the sm-v2-5/sm-v2-6
boundary and must not be used as cross-version tuning evidence.

The fold itself was an explicit product decision using an already-tested synthetic ARM-2
cell, not another percentile selection run. The pre-release cohort was not
representative enough to approve display boundaries, and coverage differs per
opening, so no global remapping of the old bands can preserve grades. The shared
checked-in synthetic fixture is emitted with
`emit-user14-fixture` and pins the intended raw behavior without production
data.

The model bump moves the cache registry fingerprint, forcing exactly one
recompute per `(user, color)` before the new batch becomes the fast path. Newly
captured session baselines carry
`{schema_version, model_version, root_calc_config_fingerprint,
routing_edge_fingerprint, evidence_derivation_fingerprint, scores}`
(baseline schema 3). Legacy, malformed, non-sm-v2-8, non-current-config,
routing-incompatible, or evidence-incompatible baselines cannot be
subtracted from current scores; their after-scores may render, but
before/delta/new claims are suppressed. The model version protects scorer
changes outside `RootCalcConfig`; the config fingerprint separately protects
config-only retunes that legitimately keep the same model version. The evidence
fingerprint protects changes to how raw rows become evidence (for example an
`OPENING_EVIDENCE_INPUTS_VERSION` bump), so a session that straddles such a deploy
shows its new score without a delta instead of reporting the re-score as play.

### Grade thresholds — **frozen pending post-release recalibration**

`A ≥ 44`, `B ≥ 29`, `C ≥ 8`, `D ≥ 2`, `F < 2`; tones `alert < 5`,
`watch < 29` (`src/openings/format.ts`, pinned by `src/openings/format.test.ts`).

These are the g-xnv7 boundaries, intentionally kept unchanged through sm-v2-8.
Their original percentile interpretation belongs to the sm-v2-3 distribution;
it is not claimed for the new user-turn-folded distribution. Representative
post-release data owns any later recalibration.

> **The raw score is still displayed unchanged** (`formatScore`). Grade and
> number can read e.g. "**A · 50**" — the grade is the *relative* position on the
> observed distribution, the number is the *absolute* win-chance quality. This was
> a deliberate product decision (keep the honest absolute number rather than hide
> or rescale it).
>
> Grade/tone are display of an unchanged stored score, so this re-centre does
> **not** bump `QUALITY_VERSION`. The score-model semantic change itself is
> represented by `SCORE_MODEL_VERSION = sm-v2-8` (with the served coverage decay
> in `RootCalcConfig`).
> The cohort is still volume-dominated by one user, so the central tendency is
> useful but the fine 5-band *shape* should be revisited when more high-observation
> users exist.

### Source mix & horizon

Reported by the script per run (aggregated `session_eval` / `analysis_cache` /
`eval_delta` share with a guarded zero denominator; opening-interval-length
distribution; raw-middlegame vs unscored root counts kept distinct).

### Numeric gates (release bar)

- One-pass in-memory scoring per pair (full ~11k-root registry): **< 5 s**.
  Observed on the 2026-06-24 run: median **3.2 s/pair**, max **3.7 s** (total
  38.1 s across the candidate pairs / 11,274 named roots) → **PASS**.
- Cache read (`list_cached_opening_scores` after one isolated recompute, under
  `--write-bench`): **< 50 ms**. Observed **38.96 ms** over 216 cached rows on an
  isolated `ghostreplay_calibrate` Postgres copy (earlier write-bench run; the
  2026-06-24 run was read-only, so cache read was `n/a`) → **PASS**.

**Source mix (2026-06-24 run):** 99.6% `session_eval` / 0.4% `analysis_cache`
(17,693 observations; 128 sessions excluded for broken continuity). **Horizon:**
opening-interval length mean 15.3 plies; 1,253 of 2,345 samples reached
middlegame. **Cohort:** 6 of 13 candidate pairs included (`min_observations = 20`).

## Why This Is The Final Recommendation

This version is the best fit for GhostReplay's actual training loop:

- it measures opening knowledge from real move outcomes, not only stored blunders
- it keeps the crucial opponent-turn vs user-turn distinction
- it rewards learning multiple self-lines without demanding every legal alternative
- it keeps weak repertoire lines visible instead of washing them out
- it treats side-specific identity as a real part of the data model
- it directly exposes the engine-exposure problem through `Coverage` and `underexposed_branch`

That makes it suitable for the dedicated opening page you want:

- one honest score per opening
- drill-down into sub-openings like `Queen's Gambit Declined`
- clear explanations for whether a branch is weak, uncertain, or simply underexposed

### Current-row storage implementation (inactive)

`app/opening_score_storage.py` implements the reviewed B50 publisher. The default
`recompute_opening_scores` writer remains `StorageFormat.LEGACY`; there is no
production environment switch in this milestone. Reader integration and release
qualification must land before activation. The selected schema adds
`opening_current_roots`, `opening_current_positions`, `opening_current_edges`,
and `opening_current_scope`, plus `opening_score_batches.storage_format`.
Storage identity does not change the score-model/config fingerprint or session
baseline compatibility.

Current roots and positions are wide rows with PostgreSQL fillfactor 50. Natural
keys use PostgreSQL C / SQLite BINARY collations, unique identity indexes also
serve owner/color and edge-parent prefix reads, and numeric IDs survive updates.
Every semantic field, including continuous confidence, nullable metrics, branch
summaries and timestamps, participates in exact typed comparison. The publisher
reads the complete current payload under its lock and sends inserts, deletions,
and updates of only changed fields using Core executemany groups of at most 500.
No payload cache, hash, separate confidence table, COPY or quantized time is used.

Generation reservation and matched evidence capture retain their existing order;
CPU scoring holds neither a checked-out connection nor a publication lock. Both
legacy and current publishers acquire the pair's two-int4 transaction advisory
lock (class `0x47525343`, SHA-256 full-int64 owner bucket with a color bit).
SQLite acquires its writer transaction before reading the comparison payload.
An already published equal/higher generation discards the candidate. The
operational caller returns `SUPERSEDED` with the winning batch, no rebuild reason
or isolation summary, and emits no rebuilt analytics. Scheduler waiters treat it
as a successful reload and may fill baselines from the winning batch. Generation
order does not prove evidence freshness; ordinary cheap freshness checks still
converge evidence.

Current publication replaces the small marker and retires every previous marker
and legacy child in the same transaction as payload changes. Empty/quarantined
score sets delete omitted rows while retaining any navigation edges. Legacy-only
publication retains the previous snapshot for existing readers; maintenance
pruning uses the same lock and targets only legacy markers. Returning metadata
requires no post-commit refresh. If commit acknowledgement fails, invalidate that
connection and inspect the reserved generation under the same lock on a fresh
connection: confirmed publication returns normally, a newer publication reports
supersession, and an absent attempt remains an exception without an automatic
scoring retry.

`ScorePayload` provides detached immutable typed rows. `ScoreHandle` captures
exact owner/color, batch ID, generation, format and captured time. `handle_is_live`
is the final fence primitive and `read_payload` raises `RetiredScoreHandle`
instead of resolving a retired ID to current rows. The compatible readers built
on these primitives are described next.

`convert_pair` is an explicit per-pair forward/reverse converter using the same
reservation and publication guard, preserving computed time and evidence stamps.
Real rebuilds also convert lazily when their target format differs. Reverse
conversion writes a complete legacy snapshot and clears current rows atomically.
No startup fleet sweep is installed. Migration `20260919_03` refuses downgrade
while any current marker (even empty) or current payload remains. Operators must
drain publishers and reverse-convert before reverting to a pre-compatibility
binary; disabling new writes alone is insufficient.


Current writes remain an explicit internal/test operation, resolved in the writer
body through `opening_cache.default_storage_format()`, with no production
activation switch.

### Compatible readers (active)

Every opening-score consumer serves either format. The one rule underneath all of
it: **a publication changes current rows and deletes the prior marker atomically,
so a marker still present after a reader's last payload query proves no
publication committed during that read.** Two consequences shape every reader.

*Every current-row query is anchored to a marker in the same SQL statement.* The
marker drives a metadata-rooted outer join, so zero rows means the marker is gone
and one row with a NULL natural key means a live marker with no payload. That is
what keeps a retired generation from being served as a valid empty result — the
rows are still physically present under the NEW generation, so an unanchored
query would happily return them under the old marker's identity. The join carries
format-guarded `ON` clauses over both the current and legacy tables and coalesces
each semantic column, so one statement serves either format; only one side can
match, so a coalesce of two NULLs is a legitimate `has_evidence=false` NULL.
Bounded predicates (`normalized_fen IN (…)`, `parent_fen IN (…)`) go into the
`ON` clauses, never `WHERE`, where they would filter the metadata root away and
turn "no matching FEN" back into "retired".

*Only a multi-statement reader needs a fence.* Single-statement readers
(`/openings`, `/stats`, the session lineage, the delta lane's cached reads)
resolve the newest marker INSIDE the statement, so they have no retirement to
observe, nothing to retry and nothing to fence. Readers hand callers a detached
`BatchView` and detached row snapshots rather than live ORM rows, so a later
attribute read can never re-SELECT a marker a concurrent publication retired.

`/tree` is the only multi-statement reader. It resolves a fresh exact handle,
performs its bounded two-wave visible-parent and position reads anchored to that
marker, and then executes a final SQL marker fence — never an ORM identity-map
hit. A book-only attempt is fenced by proving the pair still has no marker at
all. An invalidated attempt discards the entire builder (partial rows, the
canonicalized line, cached edges and its timings) and retries once, with no
second scheduler enqueue; `ensure_tree_cache` keeps its single trigger, blocking
bootstrap, timeout and rollback boundary, and its returned batch ID is only a
hint. If both optimistic attempts are invalidated the read completes inside one
short read-only REPEATABLE READ snapshot, opened after bootstrap/graph/routing
loading and closed after the response is detached, containing no scorer, no
`refresh_now` and no whole-edge-graph fetch. `cache_state` is labelled against the
marker actually served, so a bootstrap that timed out and was then overtaken by a
fresh publication reports `bootstrapped` instead of making the client discard a
good tree.

Freshness and baseline consumers distinguish retirement from a genuinely empty
scope. `_cheap_evidence_fresh` fails CLOSED on retirement (stale) while an empty
stored scope keeps its existing meaning. Baseline proof 2 raises
`RetiredScoreHandle` rather than returning a watermark mismatch, because
`WATERMARK_MISMATCH` is terminal and would permanently drop a session's baseline
whenever a rebuild published between the two proofs; the baseline job maps it to
the retryable `skipped_stale` and captures on its next attempt, and an
independent post-publication push-fill discards its work and returns 0. No
freshness or baseline writer is converted to REPEATABLE READ. The full-batch
delta fallback stays cache-only at the existing terminal POST/poll boundaries,
the scoped delta lane is untouched, and no O(evidence) digest or replay enters
the request path.

Legacy position/edge inserts retain their rows-staged timing events and a single
bulk execution per group (dialect paging); the 500-row transport applies to current diffs. Atomic retirement and
strict scalar validation already apply to the production-default legacy writer.
A retirement failure therefore rolls back publication, and deletion holds the
publication lock. Qualification must measure this legacy transaction against the
previous writer, including retention cost. Float fields require floats (`0.0`,
not `0`); this catches malformed scorer output before persistence.

Pruning and conversion reject an open caller transaction without changing it.
Conversion preflights no-op/absent pairs without reserving a generation, then
rechecks under the lock after reservation. Conversion preserves old evidence and
can supersede an earlier-reserved rebuild with fresher evidence. A subsequent
freshness check remains responsible for rebuilding; supersession is publication
order only. Ambiguous-commit recovery uses a five-second PostgreSQL lock timeout;
timeout propagates as failure rather than confirming an unknown outcome.

### Release qualification (passed 2026-09-24, activation still gated)

The integrated qualification for `g-score-store-qualify` returned an aggregate
**pass** over fifty gates — forty-five pass, five deferred, no failures, no
insufficient gates and no coverage gaps. The sealed report and its decision
record are `docs/analysis/opening-score-storage-qualification-2026-09-24.json`
and the adjacent `.md`; the runbook is the qualification section of
`backend/scripts/BENCH_OPENING_SCORE_STORAGE.md`.

Passing authorises READINESS for the cutover workflow. It is not a claim that
production is deployed or observed, and it does not activate anything:
`opening_cache.default_storage_format()` still returns `StorageFormat.LEGACY`
and there is still no production activation switch.

Twenty-six cells were measured at revision `0c690ac` against a restored
production snapshot on a census-matched disposable PostgreSQL 18.4 cluster, at
four sizes (245 / 24,848 / 49,696 / 99,392 logical rows) plus the synthetic
fixture on the original spike cluster. The record names two revisions, because
the cells and the reading of them are separate artefacts: the evaluator is
`8222b9b`, run from a clean tree at `43db250`. Changing how a record is read
re-measures nothing, and the run's own homogeneity check would refuse a cell
re-run at the evaluator's commit.

The acceptance gates are A-relative, because ratios transfer across hosts and
absolute local timings do not. B50 measured 0.052–0.191× A on combined WAL
(limit 0.5), 0.056–0.074× A on vacuumed footprint (limit 1.0), 0.391–0.832× A on
publication p95 and 0.132–1.011× A on the two composite read p95s (limit 1.1).
Four `production_shape` ceilings were fitted as fixed overhead plus a
per-logical-row slope: post-checkpoint publication WAL is the
production-applicable one and warm publication WAL is a lower bound, because
`active_users_30d` is 1 and the gaps between publications exceed
`checkpoint_timeout`, so nearly every production publication is
post-checkpoint. That single-user fact also bounds the whole result: "production
shape" means representative SIZE and ROW MIX here, never representative traffic.

Five absolute `local_host_only` ceilings — publication p95, both composite read
p95s, integrated worker RSS and publication allocation peak — are **deferred to
`g-score-store-cutover`**. They are that gate's expectation and a local
regression baseline, never production limits. An aggregate pass with them
deferred is correct precisely because the A-relative counterpart of each is
measured and enforced. Before any production pair is activated, that gate must
produce the absolute ceilings over the real application-to-database path and
confirm the A-relative ratios hold there within the same 1.1 bound.

The legacy-retirement control passed at both sizes: `A_new` publication p95 came
in at 0.573× `A_old` at production shape and 0.855× on the fixture, so the atomic
retirement the production-default legacy writer already performs did not regress
it. The terminal delta lane passed its 3000 ms warm whole-graph-contention gate
in BOTH storage formats, within about 1% of each other — the result the
format-agnostic reader work predicted.

**Leak proofs and the plateau.** Fixed live counts, proved reclamation and clean
orphan checks are gated for both layouts at both sizes and all passed. The 5%
last-five growth rule is the SELECTED DESIGN's gate — the approved budget places
it under `selected_design_ceilings`, and layout A enters that budget only
through the A-relative ratios — so B50's 0.00000 is the gate and layout A's
growth is a characterisation that stops nothing. A separate ten-window
characterisation, deliberately excluded from the verdict because it was measured
at a different revision, establishes that **layout A does plateau at production
shape**: 0.00005 over windows 5–9, where the earlier six-window cell had read
0.07139 over windows 1–5, the steepest part of the same settling curve. At the
much smaller fixture size A instead settles into a period-2 limit cycle,
alternating between two fixed footprints indefinitely — retention rather than a
leak, and not something more windows would change.
