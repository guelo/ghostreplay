# Weekly cohort scorecard

`cohort_scorecard.py` prints who tried Chess Ghosts, who got as far as reviewing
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
| Person | An account that started at least one game or drill, or imported a game. Accounts are created automatically, so an account alone is not a person who tried it. |
| First week | The Monday of the week of the person's entry: their first game or drill started here, or their first import, whichever came first. |
| Has target | At least one saved mistake. This is not activation. |
| Reviewed | Activation: a stored review of the person's own target, in a session that started after the target's source game. For a target from Lichess, the review must come after the import. `3 (1 in drills)` means 1 of the 3 has only ever reviewed in drills. |
| Back day 1-3, 7-14 | Started a game or drill 1 to 3, or 7 to 14, calendar days after the day of entry. Importing is not a return. `2/5 (3 open)` means 2 of the 5 people whose period is over came back, and 3 people still have time. |
| After 1st review | Started a game or drill on any later day than their first review. This period is "open" only on the day of the review. |
| Coming back, by kind | What a returning person did in that period. Each person is in exactly one row. The two "drills only" rows together are the people who came back but played no game. |
| Finished | The first game or drill reached a result. A resignation or a failed drill counts as finished. |
| Abandoned | The person started a new game over it, or quit the drill in the app. |
| Left open | It has no result and nothing happened in it for an hour. Closing or reloading the tab does this, because that never ends a game. |
| Still active | It has no result, but something happened in it within the last hour. |
| Last saved move | The highest move number saved for the first game or drill: roughly how far the person got. |
| Targets reviewed | Targets with at least one review that counts as activation (see Reviewed). A target whose only reviews do not count, such as one in the game it was saved from, is not included. |
| Stuck at one opportunity | A target with exactly one opportunity since it was saved or last failed. Its priority is exactly 1.0 and the Ghost needs more than 1.0, so it waits for another opportunity. Listed for targets saved here and from Lichess; somebody with both is in both rows, so the people do not add up to "All". |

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

An import is a way to start, not a visit. An imported game is stored as an ordinary
session dated when it was played, so the scorecard uses the time of the import instead.

- A first import counts as entry, on the day of the import.
- An imported game is never a game, a return or a "first game or drill".
  A second import is not a return either.
- For somebody who started by importing, a first game on day 2 is a day 1-3 return.
  "After 1st review" is the column that leaves out finishing the setup.
- A target is "From Lichess" when the game it was first saved from is an import. A
  mistake that was already a target keeps its first source, in both directions.
- Reviewing a target from Lichess is activation if the review came after the import,
  even in a game that was already running.

Three parts appear only when somebody counted has imported:

- **Entered by**: which came first, the first import or the first game or drill. This
  separates how each person started. To compare people from before and after import
  existed, use "First week": it went live on Monday 2026-12-28.
- **People who imported**: each person is in one row, the first that fits. "No game or
  drill since the import" is import without practice, and includes people who imported
  minutes ago.
- **Friction** has one "reviewed" block for each way of starting. People who import can
  review without playing a game first, so one median would hide the difference.

People who imported, minus the people with targets from Lichess, are those whose imports
gave no new target: no suitable mistake, or only mistakes that were already targets.

An attempt to import that stored no game leaves nothing in the database. That account
stays in "did neither"; the participant records cover it.

## Tests

```bash
cd backend && source .venv/bin/activate
pytest test_cohort_scorecard.py -q -W error
```

The test of the read-only PostgreSQL transaction is skipped unless
`GHOSTREPLAY_TEST_PG_URL` points at a disposable test database. CI requires it.
