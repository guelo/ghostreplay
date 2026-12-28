# Opening-score drill-repeat wait telemetry

This document describes the client events used to evaluate the player-visible
wait between ending a drill and repeating it. The accepted behavior uses the
entire opening-delta poll as the gate: a matching repeat action unlocks when the
poll reports fresh data, exhausts its attempts, or is evicted by the client work
cap.

The first request is immediate. Each retry waits after the previous response has
been read, so requests never overlap:

| Retries | Wait before each |
|---|---|
| 1–8 | 100 ms |
| 9–12 | 250 ms |
| 13, 14, 15 | 500, 750, 1000 ms |
| 16–40 | 1500 ms |

The dense start matches when results arrive: the scoped lane has no debounce and
usually publishes within about a second. The cap is **41 requests**. With instant
responses the first-to-last request-start span is **41.55 seconds**, which keeps
the 40.2-second recovery span that whole-graph convergence needs. If every request
reaches its 4-second timeout, the complete bound is **205.55 seconds**
(`41 × 4s + 41.55s`), before any extra delay from browser suspension.
`DELTA_POLL_RETRY_DELAYS_MS` in `src/utils/openingDeltaPoll.ts` is the authority.

Start/end visibility properties make hidden-tab observations
separately filterable.

## Event reference

### `opening_delta_poll_completed`

Emitted exactly once for each newly-created poll loop. A second caller for the
same session joins the existing loop and does not emit another event.

A fresh completion does not imply presentation: after session replacement, the
result cannot update the current score or show a previous-drill notification.
The old terminal loop still reports its actual outcome, with
`session_replaced_before_completion=true` and response-derived
`has_renderable_change`.

| Property | Meaning |
|---|---|
| `trigger` | `drill_accuracy_fail`, `drill_natural_end`, `drill_leave`, `game_end`, `game_resign`, `game_revert`, `game_opening_boundary`, or `drill_opening_boundary` |
| `mode` | `drill` or `game`, derived from the trigger |
| `outcome` | `fresh`, `attempts_exhausted`, `abandoned`, or `capacity_evicted` |
| `elapsed_ms` | Monotonic time from loop creation through finalization |
| `attempt_count` | Number of score-delta GETs started |
| `request_error_count` | Rejected or timed-out requests, excluding an explicit loop abort |
| `poll_policy` | Name of the retry schedule. Absent on events from before `early-100ms-v1` (fixed 1.5 s waits, 28 requests) |
| `request_elapsed_ms` | Total time in requests, including body reads and errors |
| `retry_wait_ms` | Total time actually slept between requests |
| `fresh_on_first_attempt` | Whether attempt one returned `is_fresh: true` |
| `session_replaced_before_completion` | Whether another session owned the game store at finalization |
| `has_renderable_change` | Whether the fresh response contains a visible score badge |
| `visibility_at_start`, `visibility_at_end` | Browser visibility state at the two timing boundaries |
| `visibility_changed` | Whether those two states differ |

### `drill_again_blocked`

Emitted for every pointer, touch, keyboard, or programmatic activation attempt
while the current session's opening delta is pending. Attempts are deliberately
not debounced.

| Property | Meaning |
|---|---|
| `surface` | `drill_stop`, `drill_cleared` (Again while a cleared drill is still being played) or `post_game` |
| `trigger` | Trigger from the active poll, or `unknown` during the narrow terminal-finalization race |
| `wait_elapsed_ms` | Elapsed poll time at activation, or `null` in that same race |
| `input_method` | `pointer`, `keyboard`, or `programmatic` |
| `visibility` | Browser visibility state at activation |

The existing `drill_again_clicked` event describes successful activation. It
now also carries `surface` and `opening_delta_state_at_click` (`fresh`,
`unavailable`, or `not_applicable`).

**Retry this line** does not wait and never emits these events. It has its own
`drill_retry_line_clicked`, whose `cleared` property says whether the drill being
retried had cleared its line.

None of the completion or blocked-attempt properties contains a session/user
identifier, opening key/name, score, delta, error message, or other
high-cardinality/user-derived value. That privacy choice also means the two
event streams can be compared only in aggregate, not joined into individual
waits.

## The server side of the same wait

These client events say how long a poll took, never why. The backend answers that
in Railway logs, one line per poll GET:

```
opening_score_delta_read source=… scoped=… reason=… session_id=… read_ms=…
```

`source` is the precedence branch that served the read, so a fresh poll says
whether the scoped lane or the whole-graph batch got there first — the two are
not interchangeable when attributing a wait. `reason` names the guard that
refused a scoped publication, which is what turns a run of identical stale polls
into a diagnosis (g-delta-read-reason). Pair it with `terminal_delta_recovery`
and `scoped_opening_delta` for the lane side. Field meanings are in
[`opening_boundary_rollout_monitoring.md` §4](./opening_boundary_rollout_monitoring.md#4-what-posthog-cannot-see);
the authoritative reason list is `ScopedDeltaRejection` in
`backend/app/opening_score_delta.py`.

Unlike the client events above, this line carries `session_id`. That joins a poll
to its own `terminal_delta_recovery` line and to the HTTP access line, which
prints the same id in the request path. It does not reach the lane's own logs:
`scoped_opening_delta` carries counts and timings and
`opening_score_delta_lane_run` carries user and colour, neither a session — so a
poll is still tied to a lane run by user plus timing, now anchored by the
recovery line. The poll line carries no digest, token, FEN, opening key or
score. Report any log-derived number through
[`railway-log-query-completeness.md`](./railway-log-query-completeness.md).

### When the lane reruns a discard

A run whose freshness counters moved while it was reading publishes nothing and is
rerun by the lane itself, after 0.25, 1 and 2 seconds at most. The run line keeps
`outcome=counter_drift` (or `scope_identity_drift`) and shows `retry_scheduled=1`; the
rerun is the next line for that user and colour, with a higher `retry_number`.
`retry_exhausted=1` means all three reruns were used. Other outcomes that publish
nothing, such as `no_publishable_overlays`, are not rerun by the lane. While a rerun is
waiting, polls for that session leave it alone instead of requesting their own.

The counters are checked before scoring. A write that lands later, during scoring or
after publication, does not trigger a rerun: the reader refuses the publication if the
write was to that player's evidence for that colour, or changed shared evidence it used.
A finished game or drill then recovers through its next poll, but an opening boundary
waits out the reader's 10-second cooldown. Those polls log `scoped=opening_boundary`
with `reason=shared_digest` or `reason=evidence_seq`.

### What the lane loads

The lane scores from a history held in memory (`backend/app/opening_history.py`), so
an ordinary run loads one new game instead of rebuilding every past game.
`opening_score_delta_lane_run` says how that went:

| Field | Meaning |
|---|---|
| `history_mode` | `warm` (updated in memory), `cold` (loaded by this run), `bypassed` (switched off), `fault` (failed, so this run rebuilt from the database). A run that builds more than once reports the worst of them, in this order |
| `history_changed_games`, `history_removed_games` | Games loaded or dropped. Normally 1 and 0 |
| `history_wait_ms` | Time spent waiting for another load of the same history |
| `history_check_ms` | The query that finds changed games. It covers every game on every run |
| `history_load_ms`, `history_analysis_ms`, `history_totals_ms`, `history_assemble_ms` | Loading changed games, shared-analysis lookups, re-adding affected positions, building the result |

These are parts of `overlay_ms`, which also covers ghost targets and reviews.

A process starts with nothing in memory. Starting a game or drill loads that colour's
history in the background and logs `opening_history_warm … total_ms=…`. A `cold` lane run
means that did not happen in time.

After each whole-graph recompute, which still reads everything from the database, a
background job compares the two and logs `opening_history_check outcome=…`:

| Outcome | Meaning |
|---|---|
| `match` | Identical evidence |
| `mismatch` | Different evidence, confirmed by building both again. Logged as an ERROR. That player and colour use full rebuilds until the process restarts. `fields` names what differed |
| `mismatch_unconfirmed` | Different at first, identical when built again: something changed the evidence without moving a counter |
| `skipped_absent`, `skipped_busy`, `skipped_drift` | Nothing in memory, the lane has scores to compute for any player, or new evidence since the recompute read it. `fields` is filled in if a difference was seen but could not be confirmed |

To turn the held history off, set `OPENING_SCORE_HISTORY_ENABLED=false` and restart.
Scores do not change; the lane goes back to a full rebuild per run.

## Example PostHog queries

Use a deployment-bounded date range for every query. Client capture can be
disabled by privacy settings or content blockers, so interpret these as the
observed capture cohort rather than all players.

### Fresh drill wait distribution

Keep visible-tab and hidden-tab results separate. This query is the visible-only
view; remove the two visibility predicates and group by them for diagnosis.

```sql
SELECT
  properties.trigger AS trigger,
  count() AS polls,
  round(quantile(0.50)(toFloat(properties.elapsed_ms)), 1) AS p50_ms,
  round(quantile(0.90)(toFloat(properties.elapsed_ms)), 1) AS p90_ms,
  round(quantile(0.95)(toFloat(properties.elapsed_ms)), 1) AS p95_ms,
  round(max(toFloat(properties.elapsed_ms)), 1) AS max_ms
FROM events
WHERE event = 'opening_delta_poll_completed'
  AND properties.mode = 'drill'
  AND properties.outcome = 'fresh'
  AND properties.visibility_at_start = 'visible'
  AND properties.visibility_at_end = 'visible'
  AND timestamp > now() - INTERVAL 14 DAY
GROUP BY trigger
ORDER BY trigger
```

### Completion outcomes

```sql
SELECT
  properties.trigger AS trigger,
  properties.outcome AS outcome,
  count() AS polls
FROM events
WHERE event = 'opening_delta_poll_completed'
  AND properties.mode = 'drill'
  AND timestamp > now() - INTERVAL 14 DAY
GROUP BY trigger, outcome
ORDER BY trigger, polls DESC
```

### Blocked-attempt count

```sql
SELECT
  properties.surface AS surface,
  properties.input_method AS input_method,
  count() AS attempts
FROM events
WHERE event = 'drill_again_blocked'
  AND timestamp > now() - INTERVAL 14 DAY
GROUP BY surface, input_method
ORDER BY attempts DESC
```

### Wait already experienced at a blocked attempt

Exclude null snapshots and hidden-tab attempts from the primary rhythm read;
inspect them in separate breakdowns rather than silently mixing them in.

```sql
SELECT
  properties.surface AS surface,
  count() AS attempts,
  round(quantile(0.50)(toFloat(properties.wait_elapsed_ms)), 1) AS p50_ms,
  round(quantile(0.90)(toFloat(properties.wait_elapsed_ms)), 1) AS p90_ms,
  round(quantile(0.95)(toFloat(properties.wait_elapsed_ms)), 1) AS p95_ms,
  round(max(toFloat(properties.wait_elapsed_ms)), 1) AS max_ms
FROM events
WHERE event = 'drill_again_blocked'
  AND properties.wait_elapsed_ms IS NOT NULL
  AND properties.visibility = 'visible'
  AND timestamp > now() - INTERVAL 14 DAY
GROUP BY surface
ORDER BY surface
```

These aggregates inform the manual keep/tune/revert decision; they do not
define a pre-rollout sample threshold or replace playing the repeated drill
flow.
