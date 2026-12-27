# Maia3 at 1500–2000 in full games and human positions

Offline pilot for `g-maia3-game-calib`, 2026-12-15. No change to the deployed
curve, live settings, matchmaking or ratings.

The human comparison here covers 1800 only. For blunders at every level see
[the all-level report](bot-strength-all-levels-2026-12-27.md).

**Keep the curve for now.** Use Lichess rapid as the working reference for
untimed training, with blitz reported separately for continuity. The main
finding is that lower temperatures made 1800 stronger against the deployed bot.
Whether it would better match a human 1800 over a game remains open.

- On playable rapid positions, deployed 1800 made decisive errors on 4.87%
  of sampled moves compared with 3.93% for the actual movers. The paired gap of +0.94
  percentage points has a 95% interval of −0.64 to +2.44. An error here
  means moving from at least −1 pawn to −3 or worse, in the mover's view.
  The interval leaves room for both a small advantage and a meaningful
  disadvantage. The evidence for excess mate-in-one errors is also thin.
- In 1,024 bot games across eight comparisons, higher adjacent levels scored
  55.1% on average. The upper steps remain uncertain. An isolated boost to
  1800 could make it stronger than 1900 and needs a fresh ladder check.
- At 1800, T=0.85 and T=0.75 scored 64.5% and 62.1% against deployed
  T=0.964. Both gave up some variety. If a harder opponent is the goal,
  test 0.85 first because it retained more variety in both pools. Neither
  cooler setting has shown a clear reduction in decisive errors on rapid
  boards. Local top-move play scored 82.4% and always repeats its choice.
  This last result cannot measure the former remote engine.

## Relative playing strength

Each row is 128 complete games. The first setting gets the score shown.
The first five rows use the deployed curve on both sides. Each remaining
row changes only the first side's sampling temperature at 1800.

| First | Opponent | Wins / draws / losses | Score [95%] |
|---|---|---:|---:|
| 1600 | 1500 | 78 / 9 / 41 | 64.5% [55.9, 73.0] |
| 1700 | 1600 | 65 / 10 / 53 | 54.7% [46.5, 62.5] |
| 1800 | 1700 | 67 / 15 / 46 | 58.2% [50.0, 66.0] |
| 1900 | 1800 | 61 / 11 / 56 | 52.0% [44.1, 60.2] |
| 2000 | 1900 | 53 / 12 / 63 | 46.1% [38.3, 54.3] |
| 1800 at T=0.85 | 1800 at T=0.964 | 76 / 13 / 39 | 64.5% [57.4, 71.5] |
| 1800 at T=0.75 | 1800 at T=0.964 | 75 / 9 / 44 | 62.1% [53.5, 70.7] |
| Local 1800 argmax | 1800 at T=0.964 | 100 / 11 / 17 | 82.4% [75.8, 88.7] |

Across the five adjacent pairs, the higher level scored **55.1% [51.4,
58.8]**. Only 1600 against 1500 has an individual interval strictly above
50%. The observed 2000 shortfall could be sampling noise. The trial cannot
establish a reversal or confirm uniform 100-point steps. The two cooler
samplers each beat deployed 1800 in this pilot. They did not play each
other, so these scores give no reason to rank 0.85 above 0.75.

The 86,341 engine plies ended in 934 checkmates, 45 stalemates, 29
threefold repetitions, 15 insufficient-material draws and one fifty-move
draw. The independent replay in the application's chess.js library found
the same terminations. A separate run of the first opening reproduced all
16 games move for move.

## Decisions on human 1800 boards

The two samples have mean mover ratings of 1797 rapid and 1798 blitz.
Each row uses the same playable boards as the corresponding human row.
The difference is the error rate minus the human rate in percentage points.
The two mate columns count errors that allowed a Stockfish-reported mate and
the subset that allowed mate on the very next move. Each sampled bot made
five choices per board for this comparison.

| Pool | Player | Decisive / playable | Rate [95%] | Difference [95%] | Mate | Mate in one |
|---|---|---:|---:|---:|---:|---:|
| Rapid | Human | 21 / 534 | 3.93% [2.43, 5.62] | — | 2 | 2 |
| Rapid | Deployed | 130 / 2670 | 4.87% [3.71, 6.14] | +0.94 [-0.64, +2.44] | 6 | 4 |
| Rapid | T=0.85 | 116 / 2670 | 4.34% [3.18, 5.62] | +0.41 [-1.12, +1.87] | 3 | 0 |
| Rapid | T=0.75 | 109 / 2670 | 4.08% [3.00, 5.36] | +0.15 [-1.39, +1.61] | 5 | 2 |
| Rapid | Local argmax | 13 / 534 | 2.43% [1.31, 3.75] | -1.50 [-3.18, +0.19] | 1 | 0 |
| Blitz | Human | 19 / 561 | 3.39% [1.96, 4.99] | — | 0 | 0 |
| Blitz | Deployed | 102 / 2805 | 3.64% [2.60, 4.78] | +0.25 [-1.21, +1.64] | 1 | 1 |
| Blitz | T=0.85 | 75 / 2805 | 2.67% [1.75, 3.67] | -0.71 [-2.10, +0.61] | 1 | 1 |
| Blitz | T=0.75 | 74 / 2805 | 2.64% [1.78, 3.60] | -0.75 [-2.14, +0.57] | 0 | 0 |
| Blitz | Local argmax | 7 / 561 | 1.25% [0.36, 2.32] | -2.14 [-3.57, -0.71] | 0 | 0 |

The following differences use deployed 1800 as the reference, in percentage
points. The variety columns give mean distinct moves in 20 samples from
the same board. Argmax returns one by construction.

| Setting | Rapid difference [95%] | Blitz difference [95%] | Rapid variety [95%] | Blitz variety [95%] |
|---|---:|---:|---:|---:|
| Deployed | — | — | 4.98 [4.42, 5.58] | 4.17 [3.67, 4.69] |
| T=0.85 | -0.52 [-1.35, +0.34] | -0.96 [-1.64, -0.32] | 4.55 [4.00, 5.13] | 3.81 [3.31, 4.33] |
| T=0.75 | -0.79 [-1.57, +0.04] | -1.00 [-1.78, -0.29] | 3.69 [3.23, 4.17] | 3.50 [3.03, 3.98] |
| Local argmax | -2.43 [-3.56, -1.27] | -2.39 [-3.35, -1.46] | 1 | 1 |

## Errors during the 1800 matches

Each pair of rows covers both sides of the same 128 games. A game can have
several decisive errors and either player can recover. The last three columns
count **games** with at least one event by that side from a playable board.

| Opposing settings | Side | Errors / playable moves | Error rate | Games with error | With mate allowed | With mate in one |
|---|---|---:|---:|---:|---:|---:|
| T=0.85 vs deployed | T=0.85 | 81 / 4172 | 1.94% | 60 | 4 | 0 |
| T=0.85 vs deployed | Deployed | 119 / 3494 | 3.41% | 74 | 8 | 4 |
| T=0.75 vs deployed | T=0.75 | 73 / 4054 | 1.80% | 49 | 4 | 2 |
| T=0.75 vs deployed | Deployed | 101 / 3296 | 3.06% | 70 | 6 | 4 |
| Local argmax vs deployed | Local argmax | 47 / 4390 | 1.07% | 32 | 3 | 0 |
| Local argmax vs deployed | Deployed | 78 / 2426 | 3.22% | 64 | 3 | 0 |

Against 1700 and 1900 under the deployed curve, 1800 made 197 decisive
errors in 7,455 playable moves, with at least one in 132 of 256 games.
It gave the opponent mate in one in 112 games if we include already lost
positions, but only **9 of 256** from a playable board. Treating every
last defense before checkmate as a new blunder would obscure this distinction.

### Example and cross-checks

On rapid board 505 (one-based), Black to move, the human castled kingside.
One of the five deployed samples played **15…Ba6**, allowing **16.Qxf7#**.

```text
rn1qk2r/pb3ppp/8/2p1P1N1/4pQ2/B7/P1P2PPP/R3K2R b KQkq - 1 15
```

- The four deployed mate-in-one concessions on playable rapid boards came
  from three positions. One of the two human cases also occurred on one of
  those boards. Both human and bot played …Rg8, allowing Nxf7#.
- Across both speeds chess.js independently checked all 6,196 distinct
  board–move pairs, including extra variety samples. It agreed on all
  immediate replies. For the 21 distinct roots with such a reply, a fresh
  Stockfish 19 depth-18 search left all 21 on the same side of the −100 cp
  cutoff. This spot check covers the human-board sample only.
- The sampler reproduced the 1,600 distinct boards exactly. None shared an
  EPD with the 14,110 positions in the three earlier fixtures. An independent
  scoring pass agreed on the root and human-move scores for all 1,536 decisions.

## What to compare

Use **rated Lichess rapid at the displayed number** as the working human
reference for an untimed training game. More thinking time makes rapid a
reasonable starting point. A rapid rating still belongs to a timed pool. Keep
blitz as a separate control because [the deployed
curve](maia3-temperature-curve-2026-11-23.md) was fitted to blitz move loss.
There is no conversion here to a personal GhostReplay rating or to an
over-the-board rating.

There are two questions. Can the bot play a decision about as safely as a
person who actually had that decision? Does the higher setting usually win a
game against the lower one? The first needs a human move on an identical
board. The second needs both sides to choose their *own* later moves. A PGN
cannot tell us how a human would have answered a different move. These games
measure relative bot strength. A direct human match protocol appears below.

## Sample and scoring

- Source was the first 64 MiB of the [September 2026 rated standard
  archive](https://database.lichess.org/standard/lichess_db_standard_rated_2026-09.pgn.zst)
  from the [Lichess open database](https://database.lichess.org/) (CC0). This
  is a slice of September 1 in dump order. Time of day, player mix and opening
  mix could change the result.
- Use the November probe's rated standard start, clock and non-BOT filters.
  Exclude rules infractions. Take one decision per game, uniformly at ply
  16–60 among plies with a human move, with at least 30 seconds left on
  the mover's previous clock. Both players must be 1750–1850. Exclude a mover
  already used in either speed. Keep 768 per speed. Estimated duration is
  base plus 40 increments, 480–1499 seconds for rapid and 180–479 for blitz.
- Take openings after ten plies from separate rapid games outside the human
  selection, both players 1500–2000 and within 100 of a common level.
  Keep the first 64 within ±60 cp at Stockfish depth 14. Exclude by EPD all boards already
  taken and all boards from the original probe, extra fit and validation
  fixtures, regardless of move order. This exclusion applies to the initial
  decisions and openings. Later play can transpose. Freshness is relative to
  our studies, with no claim about the model's training set.
- Use the unmodified pinned maia3-23m UCI child, production engine command,
  history of up to eight plies, one thread, CPU, TopP 1. As in the app, the single UCI
  Elo option sets both rating inputs to the moving side's level. Use the
  deployed temperature curve, or override just temperature
  at 1800. T=0 is **local argmax**, a proxy for the earlier top-move rule.
  This cannot reconstruct the old remote service. No Ghost library
  moves, local browser fallback, clocks, resignations or API requests enter
  these games.
- Play both colors from each opening for every comparison. Carry the full
  history for draw detection. End on checkmate, stalemate, insufficient
  material, the third occurrence or 100 plies without a capture or pawn move.
  A win scores one, a draw half. No adjudication by evaluation. The per-opening mean combines
  both colors. The pooled adjacent result averages all five pairs within
  each opening first.
- A decision is **playable** if the mover starts at −100 cp or better,
  including winning positions. A **decisive error** ends at −300 cp or worse
  from the same player's perspective. A detected mate against the mover
  counts as losing. Mate in one is checked directly by legal move generation
  even if the opponent misses it. A move ending the game gives no reply.
  The main rates exclude moves in positions already worse than −100 cp.
  In the JSON, `mate1` is the subset from playable positions and
  `all_mate1` includes lost positions.
- Use Stockfish 19, one thread and 64 MiB hash per worker. Search the human
  positions and each distinct child independently at depth 14. In full games
  screen every position at 6,000 nodes, keeping hash within a game. Reuse
  each child as the next root with the sign reversed. Full-game rates depend
  on which positions each player reaches and on shallower search. Compare
  players on the **same** human boards for cleaner evidence of move quality.
  A centipawn threshold is a practical warning. Even a reported longer mate
  is a finite search result. Only the immediate reply is enumerated exactly.
- Draw five moves per sampled arm on each human board. On the first 64
  boards per speed take 20 and use only the first five for errors. Use all
  20 for mean distinct legal choices. Argmax needs one draw. Count each
  human position once, including in paired differences. No attempt to
  estimate human variety from one move.
- Brackets are pointwise 95% bootstrap intervals, 4,000 resamples with seed
  20261215. Resample whole openings or human decisions, retaining matched
  arms and all draws together. With multiple comparisons, rare mates and
  only one time window, these are exploratory results. An interval crossing
  zero for a difference or 50% for a score leaves direction unresolved.
  It does not establish equivalence.

## What would settle human game strength

For a direct check, recruit consenting players with established rapid ratings
near 1800, give each player the same untimed conditions as GhostReplay and
blind them to the setting. Randomize order. Balance colors and openings
across settings and players, avoiding a second look at a line for the same
player. Use a separate account-free study with no rating writes. Record
completed wins, draws, losses, withdrawals and their reasons separately.
Use player-level paired scores and intervals that account for repeated players
and openings. Predeclare a practical equivalence margin around 50%, size the
study for it using participant-level variance, and count a wide interval as
inconclusive. Human agreement on one move cannot substitute for this test.

For an engine follow-up, freeze any candidate before fresh data, reserve a
different month and opening set, repeat the color pairs with independent
seeds and recheck decisive transitions at higher depth. Test the five adjacent
contrasts together. Check the whole curve and the previous variety guard on
both natural and opening positions before considering any change. This pilot
is spent for that purpose. Spacing at 1200–1300 and browser fallback strength
remain separate questions.

## Reproduce the pilot

Run from `backend/` with the engine venv and verified 23m weights described
in [the backend README](../../backend/README.md), Stockfish 19 and zstd.
The run used Python 3.12.7, chess 1.11.2 and torch 2.15.0 on macOS arm64.
The [JSON summary](maia3-game-calibration-2026-12-15.json) gives the upstream
pin, weights digest, temperatures and counts by arm. Intervals are stored as
`[estimate, lower, upper]`. Rates and paired differences are fractions.

```bash
source .venv/bin/activate
out=$(mktemp -d)
curl --fail --location --range 0-67108863 --max-filesize 67108864 \
  https://database.lichess.org/standard/lichess_db_standard_rated_2026-09.pgn.zst \
  -o "$out/sample.pgn.zst"
shasum -a 256 "$out/sample.pgn.zst"
zstd -dc "$out/sample.pgn.zst" | python -m scripts.probe_maia3_games sample \
  > "$out/pool.json"
python -m scripts.probe_maia3_games play < "$out/pool.json" > "$out/played.json"
python -m scripts.probe_maia3_games judge < "$out/played.json" > "$out/scored.json"
python -m scripts.probe_maia3_games report < "$out/scored.json" > "$out/report.json"
```

The local run kept the scored file in the ignored directory
`backend/.maia3_probe/game-calib-2026-12-15/`. Its SHA-256 was
`d92f8bf048c5aa722e7ccaa1a9ed4ee86d23bcf70b3adda34e853e9eaa16202f`.
The prefix SHA-256 was
`9976827d30c69c67ea3ae411675cc4221d22461277789932c25dcdbb0e563673`.
Sampling stops when all pools fill. The upstream decompressor can report
a broken pipe. Check that the Python stage succeeded and produced a full pool.
Use `--weights-dir DIR` on `play` for a non-default location. Workers take
every eighth opening and then every eighth decision in each speed, beginning
at their worker index. Each child gets the seed plus that index. Changing
the worker count, engine build or numerical platform may change samples.
Preserve the scored file to regenerate the report without any engines.
The pilot is offline and can take tens of minutes. The unit tests use fakes.

```bash
python -m pytest -q test_probe_maia3_games.py
```
