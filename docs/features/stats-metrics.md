# Stats and metrics contract

The stats summary answers several different player questions, so its metrics intentionally
do not share one denominator. This document records the population policy; the stats API
and its tests are authoritative for query and calculation details.

## Scope

The Games, Moves, and Colors cards are scoped to the signed-in player's visible sessions
in the requested time window. Visible sessions are normal games and legacy drills
converted to normal play before conversion was removed, so failed and unconverted
drills do not enter those populations. Neither do games imported from Lichess: these
cards describe play on Ghost Replay.

The remaining card families intentionally use other scopes: Training combines all-time
retention with review-date window measures, Library combines all-time and creation-date
measures, and Openings reads the latest cached score batch. Imported games count toward
Library, through the targets they create, and toward Openings. The summary therefore does not
apply one session/window predicate to every statistic.

The Elo graph on the same page is not part of the summary. It reads the rating history,
where an imported game against a rated opponent counts at the date it was played.

## Home eligibility

The root route uses a separate all-time account-activity fact to choose its
surface. An authenticated account that owns any durable game session sees the
Stats page at `/`; an account with no session rows sees the marketing page.
There is one synchronous acquisition fast path: when a browser load begins
with neither a stored auth token nor stored credentials, `/` starts the
marketing page immediately while the new anonymous account is registered and
does not request the activity fact for that first-visit route lifetime.
This ownership check includes active normal games and every drill lifecycle,
including unconverted failed or abandoned drills. It also includes imported
games, so a player who has only imported sees Stats with the play cards at zero
and Library and Openings filled. It intentionally applies no
Stats-summary visibility or time-window filter, so it must not be derived from
the summary population described below. The `/stats` route remains an
unconditional Stats surface.

## Move and game populations

| Metric | Grain | Population |
|---|---|---|
| Quality distribution | Move | Classified player moves in every visible windowed session, including active games |
| Mistake-free game rate | Game | All ended visible sessions in the window |
| Accuracy percentage | Game | Ended visible sessions that have a cached accuracy value |

Including active games in the move distribution is intentional: their classified moves are
already evidence of current play. Game-level rates wait for a game to finish because an
active game has not yet had the chance to contain a mistake.

Accuracy is a per-game player measure, not a move-weighted aggregate. The service averages
the cached, already rounded game accuracies and rounds the resulting mean. A game whose
accuracy could not be safely computed has no cached value and is excluded from this one
mean; it remains in the mistake-free population. Treating an unscored game as zero would
turn missing evidence into a false performance claim.

The three Moves metrics, and the color-scoped accuracy percentages, are **null** rather
than zero when their relevant population is empty. Clients must test explicitly for null so
an honest zero is still displayable. Other summary metrics choose their own empty-state
semantics; for example, an empty library can report zero average blunder loss.

## Best streak per opening

An expanded opening card shows **Best streak**: the longest run of best moves the player
has made starting from that opening's position, with that color.

- A run starts at 0 when the board reaches a registered opening position. Each later player
  move classified best adds 1, and the first classified player move that is not best ends
  it. Later streaks in the same game do not count for that opening.
- The move that reaches the opening counts neither for nor against it. Moves without a
  classification are skipped.
- Nested openings each keep their own record, and transpositions share one. If the position
  occurs again after its run ended, a new run starts; the longest is kept.

The population is every visible session, active games included, over all time. Drills neither
raise nor show the record. This is not the drill **best run**, which counts moves accepted
within the chosen accuracy limit during practice; Best streak counts only engine-best moves
in real games.

Records are derived from saved moves on each request and are not stored. The saved
classification decides, not the star on screen: `/history` and `/game` promote some moves to
best for display only, so a card can show a smaller number than the stars beside it. A move
saved before its analysis finished has no classification, so it is skipped until a late
result is saved for it. Some never get one, such as a player's own checkmating move.

An opening without a record shows "—", which is distinct from a record of 0. The number does
not change during a game; `/play` reads it again when a game ends or a move is taken back.
Analysis saved after that shows the next time the records are read.

## Authorities

- Population, calculation, and response contract:
  [backend/app/api/stats.py](../../backend/app/api/stats.py).
- Session visibility and legacy converted-drill boundary:
  [backend/app/session_contracts.py](../../backend/app/session_contracts.py).
- Cached session-accuracy lifecycle:
  [session accuracy versioning](../session-accuracy-versioning.md).
- Best streak per opening:
  [backend/app/opening_streaks.py](../../backend/app/opening_streaks.py), with shared cases
  in [openingStreakParity.json](../../src/openings/__fixtures__/openingStreakParity.json).
- Behavioral coverage:
  [backend/test_stats_api.py](../../backend/test_stats_api.py) and
  [backend/test_opening_streaks.py](../../backend/test_opening_streaks.py).
