# Drill mode contract

Drill mode is opening practice with a deliberate boundary between guided route play and
ordinary chess evidence. This document records that boundary and the player-visible
lifecycle. The drill routes, models, API payloads, and behavior tests are authoritative
for exact implementation details.

## Start and session lifecycle

A player chooses an opening target from the opening registry, a reachable position in
the openings tree, or a played opening card on /play or /history. A drill session starts
unrated and carries its own drill outcome in addition to the normal session lifecycle.

- **active** means the player is working toward the target.
- **root reached** means the server has confirmed the target position.
- **failed** records an off-route failure, a post-root accuracy failure, or a natural game end.
- **abandoned** records an unconverted stop with no earlier failure outcome.
- **converted** is a legacy state for drills that previously became rated normal games.
  New drills cannot convert to normal play.

The outcome and ordinary session lifecycle are intentionally separate. Stopping a failed
drill ends its session but preserves the failure; only legacy converted drills are visible to
normal game history and statistics.

## Route confirmation and the evidence boundary

In automatic mode, the drill route is selected from the opening graph when the target
belongs to it, or from the exact chosen line for an ad-hoc target. The same route selection is used for opponent
steering so guidance and validation cannot choose different routes. In-book routing's
backwards BFS is already transposition-tolerant across recorded graph edges; the routing-only
transposition overlay additionally connects otherwise unrecorded move orders. If that artifact
is unavailable, routing degrades to the base graph rather than failing the drill; ad-hoc targets
keep their exact-line route in automatic mode.

Played opening cards and opening-tree selections (Start Drill on `/openings` and
"Use this opening" in the drill dialog's Tree picker) use **preferred route guidance**
(`prefer_line`). The card occurrence's actual prefix, or the exact move route selected
in the tree, replayed from the standard start, supplies the opponent's preferred
continuation at each normalized position, even when that route is a transposition, a
longer move order, or one a main-line tiebreak would not choose. Other routes remain valid when
they can reach the target through the known graph, routing overlay, or the supplied
line's legal edges. After an accepted deviation the opponent uses target-directed
guidance; when play transposes back onto the saved route it resumes the preference,
regardless of the history or ply used to get there. Unknown routes still fail off-route;
this does not perform arbitrary forward chess search.

An unavailable, illegal, overlong, nonstandard-start, repeated-position, or mismatched
card prefix disables only its drill action, with an accessible explanation. Tree
actions apply the same client-side check (`validateDrillLine` in
[drillSelection.ts](../../src/openings/drillSelection.ts), the twin of the server's
`validate_drill_line`) to the expanded node's route: a provisional frontier click
that repeats a position or exceeds 80 plies cannot be confirmed until the tree
settles on a valid route, while a valid frontier card stays confirmable when loading
its children fails. Every supplied route is checked before a live session is touched,
preferred or strict (an off-book automatic drill). A route-free automatic selection
resolves only through the registered openings, like a legacy FEN-only target. A
navigation that mixes a selection, an opening key, and a tree target is rejected, as
is malformed navigation state; malformed stored preferences are ignored. A rejected route never abandons a live
drill, never falls back to automatic guidance or sticky setup preferences, and clears
any opening already picked in an open setup panel. Setup shows the guidance mode.
Confirming a List selection selects automatic guidance, including when the target is
unchanged; confirming a Tree selection selects preferred guidance along the confirmed
route; tentative exploration and cancel preserve the prior selection and mode. Again, settings, and analysis return retain the accepted mode,
line, and full server opening metadata. Registry depth is independent of line length.

Preference affects opponent selection only before the target. Player and opponent
root confirmation retain their existing evidence proofs and record the actual arrival
ply, which can differ from the saved line length. Post-root and legacy converted play retain
the behavior below. Saved-route replay and combined reverse BFS run before acquiring
the opponent endpoint's session row lock; refreshed state and cached decisions keep
their existing precedence. Supplemental route edges never modify shared graph or
target-route caches.

A route-check normally confirms target arrival. It records both the root-reached state and
a write-once boundary ply when the server can prove the arrival. Serving a suggested move
is not confirmation. The observed-root fallback in opponent-move handling can make the
same transition when its request already proves that the current position is the target.
The client holds play at the root while route-check resolves and retries the same
confirmation rather than advancing play.

When opponent replay retention is enabled, both opponent requests and route
checks expire at the session's immutable deadline. A `410` carrying
`error.details.error_code=OPPONENT_SESSION_EXPIRED` stops active or root-reached
drills: the applied board and any pending confirmation remain intact, with no
failure or root stamp inferred from the error. Further moves, automatic retries,
remount retries and manual Retry are suppressed. Existing new-drill and abandon
actions remain available. The recovery flag lives with the in-memory session and
resets when a new session begins; stale responses cannot stop a replacement game.
Ordinary network failures keep their existing Retry behavior. Converted games
retain normal local-engine fallback. Once the maintenance job prunes an expired
session's envelopes, a confirmed boundary keeps its stored
`drill_root_reached_ply`: the durable proof result outlives the decisions that
produced it, and route checks on that session still answer `410` rather than
losing or inventing the arrival. See
[opponent retention](opponent-retention.md).

Pre-root moves are guided route play. At the current evidence boundary, observations at or
after it seed downstream opportunity discovery, but only observations strictly after it
count as a reached opportunity; when the boundary is the root, the root is therefore a
seed rather than a reach. A drill without a confirmed boundary contributes no broad
evidence. Legacy converted sessions retain their recorded normal-play boundary. Historical repair is
operational maintenance, not a runtime fallback.

For a registered target, opponent guidance continues after the root while the live position
has a score-relevant opening continuation. Base reference moves take priority and follow the
quality scorer's child-only opening boundary. When no eligible base reference move remains,
the routing-only transposition overlay may supply a continuation using Coverage's stricter
parent-and-child opening boundary. This keeps practice evidence inside a subtree that can
affect the selected opening's score without changing scorer weights or evidence rules.

A due Ghost target whose first move parses to an allowed continuation keeps ordinary Ghost
priority and metadata. If none is due, the server chooses a stable structural move for that
session and position. Off-graph positions, exhausted opening topology, ad-hoc exact-line
targets after their root, and legacy converted drills use the ordinary unconstrained Ghost-then-Maia
pipeline. Structural guidance uses the existing Ghost response mode, so the board displays
**Replay Ghost** during that phase and returns to Maia presentation at the boundary. A later
transposition back into structural topology can therefore produce the existing “The haunting
resumes” presentation.

Two drills replace that choice after the target. A retried one follows its saved line: see
[Clearing a line](#clearing-a-line). Where the book has no reply below the chosen opening,
or the opening is outside the book, Maia3 chooses the first opponent reply: see
[When the book has no reply](#when-the-book-has-no-reply).

## Choosing the reply to practise

The opening the player chooses is the **anchor**. Unless the start is a retry, the browser
asks the server to schedule the drill, and the server picks one book reply by the opponent
at or below the anchor. That reply is the **assigned edge**, a position and a move, and the
position after it is the drill's target. The saved session's opening is the target; the
anchor is kept in `drill_assignments`. Next variation, the settings panel and the stored
preference all use the anchor, so repeated drills never drift deeper. An optional **focus**
below the anchor narrows the choice until the player leaves it: see [Focus](#focus).

**What can be picked.** Only replies the player can reach with moves they know: book moves
they played in a finished normal game, or had accepted in a drill after its target. Guided,
missed and ungraded moves do not count. When nothing qualifies the anchor itself is drilled,
and `fallback_reason` says why. The common cases are an anchor at the end of the book, one
outside it, and one where the player is to move and knows no move yet.

**How it is picked.** The last three targets, reached or not, and the half of the choices
reached most recently are left out while others remain. The last three go first, so skipping
a reply never brings it straight back when there is another. Every fourth Next may go to
the outstanding miss reviewed least recently. The rest is a weighted draw that favours an
even spread across the player's own moves, misses, and replies faced rarely or long ago. It
uses sessions and clears, never the opening scores, so it does not wait for them. One
player's concurrent starts of one color take turns.

**The route.** A scheduled drill must pass the anchor, any focus and the assigned edge in
that order. A move that skips one of them is off route even if both of its positions are on
it, and so is reaching the target by another move. The player's transpositions that still
pass every point are accepted. While the target is ahead, the browser lists the moves still
needed, because the player may know two moves in one position and only one leads there. It
stops at the target.

**Retry this line** copies the source drill's anchor, focus, edge and route, or the reason
it had no edge.

### When the book has no reply

An anchor past the end of the book or outside it (`no_book_replies`, `anchor_off_book`) has
nothing to schedule. Left to the usual order, a due Ghost target or the only steering move
would answer first in every drill. So Maia3 chooses the **first opponent reply** there, at
the drill's own rating. This comes before steering and before Ghost, even when either has a
move, and the drill may leave the lines that count toward the opening score. From the second
reply on the usual order applies: a due Ghost target, then steering while the position is in
the book, then Maia3. The other fallback reasons keep the usual order throughout.

Plausibility comes before novelty. Maia3 draws up to five times, with its least likely moves
left out, and the first draw that is not one of the last three different replies the player got
in that position is played. If every draw is recent, the least recent of them is. A reply
Maia3 did not draw is never put in. Earlier drills count by position, so another move order
to the same opening does not hide a repeat. Redraws stop 1.5 seconds after the first draw
began. If Maia3 cannot answer at all, the drill goes on in the usual order and does not wait
for it twice.

Clears, bests and the retry flag stay on the anchor, because such a reply is not a target. It
has a history of its own only when it happens to be a book reply.

## Clearing a line

An **accepted move** is a player move after the target that passes the drill's strictness.
The third one **clears the line**. A clear is a saved milestone, not an ending: the drill
state, session status and evidence eligibility do not change, nothing is recomputed, and
play goes on until the player misses, the game ends or they start another drill. A later
miss or takeback does not undo it. A game that ends before three accepted moves is not a
clear.

The browser sends the clear without waiting for it, so the opponent replies as usual.
Ending the drill gives an unsaved clear a bounded wait and one retry, but never depends on
it. The grade is client-asserted, as it is for an accuracy failure. The server checks that
the ply is a player turn no earlier than the third after the confirmed boundary: root+5
when the player moves first at the target, root+6 when the opponent does. A drill whose
boundary ply is unknown shows no pips and cannot be cleared.

Four facts are stored:

- `drill_cleared_at`, written once, when the line was cleared.
- One permanent `drill_variation_clears` row for each book reply that three accepted moves
  followed. It survives a takeback that deletes the moves themselves. A reply that is
  missing, illegal or outside the book saves the clear without a row. `cleared_at` is null
  when the time is unknown; no other time may stand in for it.
- `drill_accepted_ply`, the last accepted ply when the drill ended. Without it a final good
  move that the opponent never answered would not count.
- `drill_miss_loss_cp`, the loss reported by whatever graded the missed move. It is null
  when that source had none, as an exact-best miss may. It is a drill outcome only and never
  affects scores, published analysis or reviews.

An impossible accepted ply or loss is stored as null. It never stops a drill from ending.

The **run** is the number of accepted moves in one drill. When a drill starts, the server
returns the **best run** from earlier drills with the same color and target at the same or
a tighter limit, and separately whether the target was ever cleared at any limit. Older
drills without a saved ply count the player moves that the opponent answered. Three pips
fill during the drill and then give way to the run and the best.

**Retry this line** starts a drill that replays the opponent's moves from the one just
played, at the same strength, limit and route. The server copies that line to the new
session, so later pruning cannot change it. A retry that stops partway through its line
passes the whole line on to the next retry. Replayed moves carry no Ghost target: an
immediate repeat is not a spaced review. Leaving the saved line with another accepted move
returns the opponent to normal selection, including Maia3's first reply where the book has
none, and routing before the target is unchanged. Retry
leads after a miss before the clear, **Next variation** after one. Neither off-route stops nor
servers that predate this feature offer Retry.

Leaving is the normal way to finish a cleared drill, so a drill that reached its target
uploads its complete line before it is abandoned. Its moves become evidence then, so the
server requests the same score updates as any other ending. The next drill starts without
waiting for them; after a resign the end screen follows them. Its stored outcome is still *abandoned*;
the `cleared` property on the outcome events tells a finished drill from a quit.

Drills show no perfect-move streak. They mark opening-score changes as games do: on the
opening cards, and on phones in the openings bar. Playing on past the end of the book can
still lower a score after good moves; see *Known limit: playing on past the book*
in [the score model](../openingscore_final.md).

## Variations and history

Every book reply by the opponent at or after the target starts its own **challenge**, and
three accepted moves after it clear that variation. Challenges overlap, so from the third
accepted move on, each further one can clear another reply. The opponent-move response names
a book reply in `book_reply_fen`, which is worked out as it is served and never stored with
the decision. The browser derives the challenges from the move list, so a takeback rewinds
them with the board.

A target and a variation share one key, the normalized position. They have the same history
only when the target is itself a book reply. Each history holds a best run, a clear count
and **Missed last time**. A clear is permanent. The retry flag is separate: a miss sets it,
the next clear removes it, and neither one hides the other. A miss at a tighter limit than
the last clear does not count against it unless the reported loss also exceeds the earlier
limit.

Histories are computed from earlier drills when they are needed and never cached. They fold
in start order, a drill's clears before its own miss, and leave out the current drill, so a
repeated request gets the same answer. `GET /api/drills/{id}/progress` returns them after a
drill starts. Play never waits for it, and until it arrives the status stays blank.

During play, a **Current variation** pill above the opening cards shows the latest book
reply, its three pips and its history. Past the book it stays on the deepest open challenge,
then disappears. It never names the player's next move. Phones hide it with the cards.

One drill gives at most one reward card, for its own target only. It takes no clicks,
because the drill is still live:

| What came before | Card |
| --- | --- |
| Never cleared | Line cleared |
| An outstanding miss | Got it this time! |
| Last cleared at least 24 hours ago | Cleared again, with the elapsed time |
| Anything else, including an unknown time | None |

The first time ever that a deeper reply is cleared, the progress strip names it for 2.4
seconds: a green tint, **First clear** and the reply, such as *7.f4*. The strip is in the
moves column, which phones place under the board. The notice covers the strip's text but not
**Next variation**, and nothing changes size. It names the reply that was cleared, even when
the opponent has already played another one. Any other clear stays quiet, and so does the
target, which has the card. When the player moved into the target, the third move finishes
the line and clears the opponent's first reply, so the card comes first and the notice after
it.

A first clear is reported only once, so the notice waits while something else has the
player's attention: a card, a dialog, the promotion picker, a blunder alert or the
repeated-mistake spotlight. It then gets its full time, and starts over if one of those
interrupts it. Only the newest clear is named, by the order of the moves and not of the
answers, so a slow save never replaces a later clear. Ghost review messages do not hold the
notice back, because they stay on the board. A miss or the next drill drops it, and an
answer that arrives while the player is leaving is ignored.

Passing an earlier best run is announced at most once per drill, and never twice for one
move. From the third move on, the browser decides after the save returns:

| The same move also | How the best is announced |
| --- | --- |
| Earned the card | Not at all, because the card stands in for it |
| Cleared a deeper reply for the first time | Inside that notice |
| Did neither, or could not be saved | A small notification on the board |

That notification waits for the same things as the notice, and for Ghost review messages
too, because they share the board. It then gets its full time. A first clear that arrives
while it is up or waiting takes the best into its notice, and a newer clear takes it over
from the notice it replaces. The number is always the current run. The card stands in for any
best up to the third move, so replaying that move after a takeback stays quiet; a best from a
later move waits for a card whose save was slow.

A best passed by a quiet move while a card or a notice is up or waiting is not announced; the
strip's own text shows it. A miss or the end of the drill removes the notification, so that
nothing covers the correction. A repeated save never replays any of these.

The stop panel and the natural-end banner recap the target, the run against the previous
best, what changed deeper in the line, and this page's tally of clears. A cleared drill left
during play has no such panel, so the strip that offers the next drill shows the run and the
tally. The tally lives in memory and a reload resets it.

Each clear is committed before its history is read. If that read fails, the response still
reports the saved clear, with no card and no change to the tally.

A drill that ends also writes any clear it earned but never saved, with an unknown time.
`backend/scripts/backfill_drill_variation_clears.py` does the same for older drills. It
is a dry run unless given `--apply`.

## The replies below an opening

`GET /api/drills/{id}/reply-tree` lists the book replies below the anchor and what the
player has achieved on each, for choosing the next drill. Every drill contract carries
`reply_tree_version`, so a browser can tell whether the server has it.

It is read once a drill has stopped: a recorded failure counts even while the session is
still active, and a drill still being played answers `409`. It writes nothing. Unlike
`/progress`, it includes the drill that just ended.

- **What is listed.** The tree follows only moves the player knows, by the scheduler's rule,
  and lists every opponent book reply there, faced or not. Replies are grouped by decision. A
  group counts its replies and those with a clear. A later miss, a repeated clear or anything
  deeper never changes that count. The player's own choices are separate groups, the one
  played in most sessions first.
- **Rows are ways, not positions.** A row's ID is the line to it. Two move orders into one
  position are two rows with the same progress.
- **The played path.** `played_group_ids` follows the drill's saved moves up to its last
  accepted one. It stops for good at a gap, an unknown move, a repeated position or the first
  move outside the book, even if play comes back. A missed move never opens a group.
- **What a row offers.** `pick` and `focus_option` are the `reply` and `focus` to send to
  `/start`. Without a focus option, `focus_unavailable_reason` says whether the book has no
  reply below or the player knows no move there. `within_focus` says whether a pick keeps the
  drill's focus. The reply that leads to the focus does not.
- **Limits.** Lines repeat no position and have at most 80 plies, the reply included. A
  response holds at most 256 replies, in whole groups: the drill's own line first, then the
  player's other moves beside it, the path to the focus, and the rest level by level. That
  line runs to the last accepted move, or to the target after a miss on the very next move, so
  the reply just missed is listed even though the played path stops short of it.
  `children_truncated` marks a reply with more below it and `root_truncated` missing groups
  at the opening. Neither is the end of the book.
- **Nothing to show.** `empty_reason` says why: the anchor is outside the book, its line
  cannot be used, the book has no replies there, or the player knows no move there. An `auto`
  anchor whose own line has a move outside the book cannot be used: every pick would follow
  that line, and `/start` refuses those.

A listed line is not a checked route. Checking hundreds would take seconds and empty the
route cache that live drills use, so the tree never builds one. `/start` decides, and a
browser must handle its refusal.

### Moves and Replies

Once a drill is over, the moves column has two tabs at every width. **Moves** holds the
result, the next-drill controls and the move list, and **Replies** the tree. Each gets the
whole column below the tabs, so the board never changes size. Browsing starts nothing, ends
nothing, sets no focus and earns no credit.

| How the drill ended | What the player sees |
| --- | --- |
| A miss or an off-route move | Moves, with the stop panel. Opening Replies does not leave the drill. |
| **End & see replies** on a saved clear | Replies. Moves keeps the clear, the run and the tally. |
| Resignation or a natural end | The result banner and Moves. **See replies** in the banner opens Replies. |
| Return from Analyze | The same tab, selection and replies as before. |

**End & see replies** ends the drill, without the resignation question or a lost-game sound.
It is there only once the clear is saved, and waits while the latest move is being graded or
a takeback is pending. Playing on and going straight to **Next variation** stay possible.

The replies are read once per drill and kept in memory for that drill and account. Tabs,
opening a row, and a visit to the analysis never read them again; only **Refresh** and **Try
again** do. A successful **Next variation** from a live clear never reads them at all.

From 1100 px the whole path is on screen, open along the moves that were played. Below that,
one decision is shown at a time, with the way to it above. Moves where neither side had a
choice are joined into one line, which opens to show each reply. The list stays open around
a reply that has been selected, also after it is closed and when the width changes.

### Choosing the next drill

- **Drill this reply** first shows both sides' moves from the opening to the reply, and
  starts only on **Start**. While that reply is still ahead, the drill lists the moves needed
  to reach it. Those moves earn no credit.
- **Explore deeper from** a reply lets the server pick below that reply, and makes it the
  focus. Where nothing can be practised below, the row says why and offers only the way back.

Neither waits for the opening score, because the player has already chosen. **Next
variation** still does. No start waits for the engine to evaluate a missed move. If that
evaluation is missing when the drill is left, its review says that it is partial.

### Focus

While there is a focus, **Focus · 7.f4** and **Back to** the opening stay beside the variation:
on the way to the target, past the book, and between drills on both tabs. The focus applies to
Next, and to the settings panel for the same opening and color. A picked reply keeps it only
if `within_focus` says so; otherwise the preview says that starting ends the focus.

Going back is local. It asks the server nothing and does not change the drill just played.
Retry replays its drill whatever the focus is, and a focus the player has left stays left
after it. The stored preference is always the anchor, never the focus.

When nothing below the focus can be picked, the server drills the focus itself and the drill
says so. If the focus cannot be drilled either, `/start` answers `422` with
`DRILL_FOCUS_EXHAUSTED`. The browser then disables that choice and offers the way back. It
never retries without the focus by itself.

### When the next drill cannot start

The old drill has often been ended by then, and it is not ended twice. The player gets back
the screen they started from, with the error on the tab where they asked. The result banner is
beside both tabs, so its errors go to the open one:

- After a stopped drill: its result, correction, run and review, and the same reply selected.
- After **Next variation** from a live clear: the clear, run and tally on Moves.
- After a resignation or a natural end: the same result banner, and the same reply selected.

The board stays frozen and the settings do not open by themselves. If ending the old drill is
what failed, that drill goes on and nothing is started. What is kept goes away with the next
drill or game, a reset, or another account.

## Strictness and terminal outcomes

Before the root, leaving the accepted route fails the drill. After the root, strictness
sets the allowed engine-loss threshold; an exact-best setting requires the engine's best
move. A natural game end from either active or root-reached state is also a terminal drill
outcome. The terminal reason records how a failure occurred and is not a substitute for the
session outcome.

A drill that stops on a bad or off-route move rewinds the board and immediately shows the
played move as a red arrow and the better or route moves as green ones. The board's edge
and the green arrows pulse briefly, unless the player prefers reduced motion. The stop
panel's icon-led banner names the reason and gives the same moves in chess notation, and
screen readers get one announcement. The arrows clear when the player navigates; the
banner stays for as long as the drill stays stopped.

After a bad move, the banner also gives both moves' evals from White's side, the loss
between them and the drill's limit. An exact-best drill can stop before the engine has
those evals, in which case they are filled in when it finishes; they never change the
verdict.

A drill-failing move that also ends the game keeps the final position on the board, with
no arrows. It gets the same brief, skippable fanfare a finished game uses, because that
path records no game result and so never reaches the game-end fanfare. Its banner still
gives the numbers for a bad move, and explains an off-route move in a sentence.

Stopped drills remain unrated and outside normal game history. The former
"Continue as normal game" action and its API endpoint have been removed. Historical
converted sessions retain their stored rating boundary, normal-game visibility, and
game-end behavior; removing the action does not migrate those rows.

## Transient drill review

After a stopped drill, Analyze may open an in-memory review of the moves just played.
Analyze finalizes the stopped drill through abandon, preserving any failure outcome.
The snapshot is identity-bound to that session and disappears on refresh or direct entry.
It creates no rating event, saved game review, history row, or normal-game statistic.
Returning to the stopped-drill presentation never revives the ended backend session.

## Repeating a finished drill

When a terminal drill response starts opening-score reconciliation, a direct repeat
action for that same session waits for the provably-fresh result. A fresh response
with no visible score change still releases the action. Poll exhaustion or client
capacity eviction fails open rather than stranding the end screen; a pre-root
off-route failure starts no reconciliation and remains immediately repeatable.
Settings, analysis, ordinary new-game actions, and other departures are not gated.

The gate applies to **Next variation** and its natural-end equivalent. The button reads
**Again** when no book reply is scheduled for the next drill: past the end of the book,
outside it, or on a server that does not schedule. In the first two cases Maia3 may still
choose a different first reply. Retry this line bypasses the gate, because it is about the
moves just missed rather than the score. So do the replies the player picks or explores.

The accepted repeat gate uses the full reconciliation lifetime.
The exact attempt, timeout, failure, accessibility, and telemetry mechanics live in
[opening-score drill-repeat wait telemetry](../opening-delta-drill-wait.md) and the
browser implementation. Updated scores and their changes appear only for the current
session, in the opening cards or, on phones, the openings bar. Results arriving after a
successful replacement are suppressed; there is no previous-drill notification. Old terminal
polls still finish or are evicted and report their actual completion outcome.

While a replacement request is pending, the old session keeps ownership of its
score. Freshness may arrive during that request, but repeat controls stay disabled
until the start settles. A failed start retains that fresh score and releases the
repeat gate; an already-abandoned drill stays ended. Visiting drill analysis and
returning without replacing the session preserves its reconciliation and gate.

## Rollout

Roll out the additive `20260919_02` migration and backend before the frontend producer.
Existing rows and omitted request modes remain `auto`. A preferred start requires the
server to echo `prefer_line`; an older or incompatible response produces a start error
and best-effort cleanup of the returned session, without making it playable. No graph
rebuild, artifact regeneration, score recomputation, or production repair is required.
The model edit changes scorer source provenance, not the scoring formula.

The `20261227_01` migration for clearing a line is additive and also goes out with the
backend first. Against an older server the browser shows the pips and the run, hides the
best and Retry, and says that the clear was not saved.

Variations need no migration. The backend goes out first: against an older server the
browser shows no pill and no reward card. Run the backfill once after the backend is live,
reviewing its dry run first.

The `20261228_01` migration for scheduled replies only adds a table. The backend goes out
first: an older server ignores the request and drills the chosen opening, as before. An
older browser never asks. Judge the effect with `backend/scripts/report_drill_variety.py`,
which counts the replies really played in both periods. Never compare assigned targets.
Its last section compares first replies before and after Maia3 began to choose them where
the book has none, which needed no migration and no browser change.

In the report's main figures, retries, replies the player picked and practice under a focus
are counted apart, in that order, and stay out of the windows and repeat rates. The
`drill_started` event says only whether there was a focus, in `has_focus`. Events from before
the property existed lack it, which is not the same as `false`.

The reply tree needs no migration or backfill. The backend goes out before the controls that
use it, and older browsers ignore the new fields. The browser shows the tabs and **End & see
replies** only for a drill whose `reply_tree_version` is 1. With an older server everything
else works as before, and no drill is ended to find out.

## Authorities

- Lifecycle and route validation:
  [backend/app/api/drills.py](../../backend/app/api/drills.py) and
  [backend/app/api/game.py](../../backend/app/api/game.py).
- Route selection and steering:
  [backend/app/drill_steering.py](../../backend/app/drill_steering.py).
- Which replies can be picked, and how:
  [backend/app/drill_scheduler.py](../../backend/app/drill_scheduler.py) and
  [backend/app/drill_practice.py](../../backend/app/drill_practice.py).
- The replies below an opening after a drill:
  [backend/app/drill_reply_tree.py](../../backend/app/drill_reply_tree.py).
- What the browser keeps and shows of them:
  [src/services/drillReview.ts](../../src/services/drillReview.ts),
  [src/stores/drillReviewStore.ts](../../src/stores/drillReviewStore.ts) and
  [src/components/chess-game/ui/DrillReplyTree.tsx](../../src/components/chess-game/ui/DrillReplyTree.tsx).
- Maia3's first reply where the book has none:
  [backend/app/drill_first_reply.py](../../backend/app/drill_first_reply.py).
- Clears, runs and the retried line:
  [backend/app/drill_progress.py](../../backend/app/drill_progress.py) and
  [src/services/drillClear.ts](../../src/services/drillClear.ts).
- Variation histories, reward kinds and missing clears:
  [backend/app/drill_variations.py](../../backend/app/drill_variations.py).
- Challenges, recap and card wording:
  [src/components/chess-game/domain/drillProgress.ts](../../src/components/chess-game/domain/drillProgress.ts) and
  [src/components/chess-game/domain/drillRecap.ts](../../src/components/chess-game/domain/drillRecap.ts).
- First-clear notice:
  [src/components/chess-game/ui/DrillClearStrip.tsx](../../src/components/chess-game/ui/DrillClearStrip.tsx).
- Evidence boundary and opportunity accounting:
  [backend/app/evidence_boundary.py](../../backend/app/evidence_boundary.py).
- Visible-session policy:
  [backend/app/session_contracts.py](../../backend/app/session_contracts.py).
- Browser lifecycle and review behavior:
  [src/hooks/useChessGameLifecycle.ts](../../src/hooks/useChessGameLifecycle.ts),
  [src/components/ChessGame.tsx](../../src/components/ChessGame.tsx), and their tests.
- Played-card route validation and complete setup selections:
  [src/openings/lineageDrill.ts](../../src/openings/lineageDrill.ts) and
  [src/openings/drillSelection.ts](../../src/openings/drillSelection.ts).
- Repeat-gate timing and event contract:
  [opening-score drill-repeat wait telemetry](../opening-delta-drill-wait.md).
