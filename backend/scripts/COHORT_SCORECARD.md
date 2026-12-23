# Weekly cohort scorecard

`cohort_scorecard.py` prints who tried Ghost Replay, who got as far as reviewing
one of their own mistakes, and who came back. It is the repeatable read for the
weekly review in `g-2th2` (section 8). It only reads, in one read-only
transaction, and prints counts: no usernames, IDs or games.

It uses the application tables, not PostHog. Analytics events can be missing, and
frontend capture respects Do Not Track.

## Run it against production

Needs the Railway CLI, logged in, in the linked main checkout.

Put the founder and demo usernames in a private file outside the repository, once:

```bash
# ~/.ghostreplay-scorecard.env, mode 600
GHOSTREPLAY_SCORECARD_EXCLUDE=first_username,second_username
```

Then, every week:

```bash
cd backend && source .venv/bin/activate
set -a; . ~/.ghostreplay-scorecard.env; set +a
railway run --service Postgres -- \
  sh -c 'DATABASE_URL="$DATABASE_PUBLIC_URL" exec python scripts/cohort_scorecard.py'
```

`DATABASE_PUBLIC_URL` is needed because the private database address does not
resolve outside Railway. Do not print the URL or paste it into the command.

The script stops if the variable is missing or empty, or names a username that does
not exist, so a mistyped name or file cannot quietly count the founder as a player.
It cannot know about an account you left off the list: check the "Busiest counted
account" line for one that dominates. To count every account on purpose, add
`--include-everyone`; the report then says so.

Days are calendar days in Pacific time. Use `--timezone Europe/Madrid` (any IANA
name) for a cohort that lives elsewhere, and keep it the same from week to week.

## What the numbers mean

| Term | Definition |
| --- | --- |
| Person | An account that started at least one game or drill. Accounts are created automatically, so an account alone is not a person who tried it. |
| First week | The Monday of the week in which the person started their first game or drill. |
| Has target | At least one saved mistake. This is not activation. |
| Reviewed | Activation: a stored review of the person's own target, in a session that started after the target's source game. `3 (1 in drills)` means 1 of the 3 has only ever reviewed in drills. |
| Back day 1-3, 7-14 | Started a game or drill 1 to 3, or 7 to 14, calendar days after the first day. `2/5 (3 open)` means 2 of the 5 people whose period is over came back, and 3 people still have time. |
| After 1st review | Started a game or drill on any later day than their first review. This period is "open" only on the day of the review. |
| Coming back, by kind | What a returning person did in that period. Each person is in exactly one row. The two "drills only" rows together are the people who came back but played no game. |
| Finished | The first game or drill reached a result. A resignation or a failed drill counts as finished. |
| Abandoned | The person started a new game over it, or quit the drill in the app. |
| Left open | It has no result and nothing happened in it for an hour. Closing or reloading the tab does this, because that never ends a game. |
| Still active | It has no result, but something happened in it within the last hour. |
| Last saved move | The highest move number saved for the first game or drill: roughly how far the person got. |
| Stuck at one opportunity | A target with exactly one opportunity since it was saved or last failed. Its priority is exactly 1.0 and the Ghost needs more than 1.0, so it waits for another opportunity. |

## What they do not show

- Prompting, help and recruitment by hand. Compare with the participant records.
- One person with two accounts (another browser, or cleared storage) counts twice.
- "No moves saved" does not prove that nobody moved. During play only analysed
  moves are saved, so someone who left early may have made a few.
- Each median and range is worked out separately. The lowest value in one line and
  the lowest in another can belong to different people.
- A sitting that runs past midnight counts as a visit on the next day.
- Source is the first tracked link. `(unknown)` includes everyone who registered
  before it was recorded, and does not mean "direct".
- Small groups: read them as direction, not proof.

## Lichess import

The script refuses to run once the database holds an imported game. Imported
games are stored as ordinary sessions dated when they were played, so they would
move people's first week into the past and look like return visits.

## Tests

```bash
cd backend && source .venv/bin/activate
pytest test_cohort_scorecard.py -q -W error
```

The test of the read-only PostgreSQL transaction is skipped unless
`GHOSTREPLAY_TEST_PG_URL` points at a disposable test database. CI requires it.
