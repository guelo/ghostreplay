# PostHog: reading `drill_abandoned` (g-drill-abandon-dash-note)

`drill_abandoned` means "the player left a drill that had not ended". It does not
mean "the player quit without a result". The client abandons a stopped drill on
the way out (Analyze, Again, New Game, Resign), so one failed drill normally
emits both `drill_failed` and `drill_abandoned`. A funnel or total that adds the
two counts that drill twice. This is still true today: what changed on
2026-07-26 is that the two cases can now be told apart.

`drill_failed` and `drill_natural_end` were not affected.

## Properties by date

Times are when Railway created the deployment. The old container kept serving
for a few minutes after each one.

| From (UTC) | Commit | `drill_abandoned` properties |
|---|---|---|
| 2026-06-16 03:02 | `db2117f` | none |
| 2026-07-26 10:12 | `9376785` (contains the fix, `967a8f4`) | `terminal_reason` |
| 2026-12-28 01:58 | `ccd099e` | `terminal_reason`, `cleared` |

| `terminal_reason` | `cleared` | Meaning |
|---|---|---|
| `accuracy` or `off_route` | any | Left after a failure. Already counted by `drill_failed`. |
| null | `true` | Finished the line, then left. Not a quit. |
| null | `false` or absent | Quit mid-drill. |

**A null `terminal_reason` means a quit only from the fix onward.** Older events
lack the property, and PostHog reads a missing property as null too. A null
filter without a date limit therefore counts every older failure as a quit.
Start such queries at 2026-07-27 00:00 UTC, which is clear of the deploy
overlap. `cleared` needs no date limit, because no drill could be cleared before
it shipped.

## Annotation

PostHog can show one annotation on every chart, so dashboards do not need to be
edited one by one:

1. In PostHog, open Data management → Annotations
   (`/data-management/annotations`) and click **New annotation**.
2. Set the date to 2026-07-26 10:12 UTC. The form uses the project's timezone,
   shown beside "Date and time"; in Pacific time this is 03:12.
3. Leave the scope on the project, not an insight or dashboard.
4. Paste the text below into Content (limit 400 characters) and save.

> drill_abandoned: before this date it cannot separate quits from drills that
> had already failed, so adding it to drill_failed counts those drills twice.
> From 2026-07-27 UTC, a quit is terminal_reason null and cleared not true.
> See docs/posthog-drill-abandoned.md.

SQL insights hide annotations until "Show annotations" is turned on for them.

## Query: how drills were left

```sql
SELECT
  toStartOfWeek(timestamp) AS week,
  countIf(properties.terminal_reason IN ('accuracy', 'off_route')) AS left_after_failure,
  countIf(properties.terminal_reason IS NULL AND properties.cleared = true) AS left_after_clear,
  count() - left_after_failure - left_after_clear AS quit_mid_drill
FROM events
WHERE event = 'drill_abandoned'
  AND timestamp >= toDateTime('2026-07-27 00:00:00', 'UTC')
GROUP BY week
ORDER BY week
```

In a Trends or funnel step that should count only quits, filter
`drill_abandoned` to `terminal_reason` is not set and `cleared` is not `true`,
and start the range on 2026-07-27 or later.

## Earlier dates

The old events are immutable and carry no session ID, so they cannot be
corrected or matched to a failure. Use the database instead: migration
`20260810_01` restored the overwritten outcomes, so `game_sessions` is right for
the whole history.

```sql
SELECT
  date_trunc('week', ended_at) AS week,
  count(*) FILTER (WHERE drill_state = 'failed') AS left_after_failure,
  count(*) FILTER (WHERE drill_state = 'abandoned' AND drill_cleared_at IS NOT NULL) AS left_after_clear,
  count(*) FILTER (WHERE drill_state = 'abandoned' AND drill_cleared_at IS NULL) AS quit_mid_drill
FROM game_sessions
WHERE session_mode = 'drill'
  AND result = 'drill_abandon'
GROUP BY week
ORDER BY week;
```
