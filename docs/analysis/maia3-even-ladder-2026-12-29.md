# An evener bot ladder: tested, not adopted

`g-bot-level-spacing`, 2026-12-27 to 2026-12-29. The 16 Maia3 levels are unevenly
spaced in playing strength. A new temperature curve was built to even them out, with
labels and ratings unchanged. **It did space the bots more evenly, but it failed the
check against human players, so today's curve stays.** Nothing was deployed.

| | Curve |
|---|---|
| Today, kept | `600:0.72,1300:1.0,1500:1.0,2000:0.94,2300:0.7,2600:0.49` |
| Tested, not adopted | `600:0.72,800:0.95,1300:0.85,1700:0.88,1800:0.79,2400:0.79,2600:0.49` |

## Before trying this again

- The evener curve made 1300 clearly stronger than humans of its rating and 800 clearly
  weaker. It brought 1500 closer. Overall it was neither clearly closer to humans than
  today's curve nor clearly farther.
- Do not adjust the curve to these results and count them as its test. The November 2026
  positions are used up, like the October 2025 and October 2026 ones. A new curve needs
  another Lichess month.
- Full games between bots and move quality against humans are different measures. Passing
  one did not predict the other.

## Stage 1: how temperature changes strength

4,096 games, each level against itself at another temperature. Warmer play was weaker at
all eight levels tested. The candidate was built from these slopes by a rule fixed before
the results, and frozen before stage 2.

| Level | Elo per +0.01 of temperature [95%] |
|---|---:|
| 800 | -4.4 [-6.6, -2.1] |
| 1000 | -8.5 [-10.8, -6.5] |
| 1200 | -3.9 [-6.1, -1.8] |
| 1400 | -4.2 [-6.6, -2.0] |
| 1600 | -5.7 [-8.0, -3.2] |
| 1800 | -4.4 [-6.7, -2.0] |
| 2000 | -3.7 [-6.0, -1.3] |
| 2400 | -2.5 [-4.6, -0.4] |

## Stage 2: bot against bot, passed

29,696 games on 256 fresh openings: levels one and two apart, under both curves. The
candidate passed all four conditions, which were fixed beforehand:

| Condition | Result |
|---|---|
| S1: closer to even spacing | 33 Elo from even, 55 today; change -23 [-41, -2] |
| S2: no step clearly reversed | None |
| S3: 1000 to 1400 clearly wide enough | 220 Elo [191, 250]; 111 today |
| S4: whole ladder not clearly narrower | Change +22 [-47, +96] |

S1 passed narrowly. Measured from the 600 bot, which is the same under both curves, the
candidate's 1300 to 2000 bots came out about 94 to 122 Elo stronger than today's. Even
spacing needed 47 to 76.

**1200 to 1300** (`g-maia3-1200-1300`) is 22 Elo under today's curve and 64 under the
candidate. In today's head-to-head games 1300 scored 55.7% [49.1, 62.0], so the two levels
are still not clearly separated. That small step is accepted along with today's curve.

## Stage 3: against humans, failed

Lichess blitz games from November 2026, with moves scored by Stockfish 19 at depth 18.
The [rule approved on 2026-11-22](maia3-temperature-curve-2026-11-23.md) was used
unchanged, on 1,000 positions at each of seven ratings and 40 openings:

| Condition | Result |
|---|---|
| R1: closer to humans than temperature 1, in at least 95% of resamples | **Fails: 78.8%** |
| R2: no level grossly off | Holds |
| R3: enough variety in moves | Holds |
| R4: no level clearly weaker than a lower one | Holds |

The candidate was 139 Elo from its labels on average and temperature 1 was 162. The gain of
23 [-41, +105] could be chance. Today's curve passed R1 in November on other positions. It
was not put through R1 again here, so this does not show that it would still pass.

### Next to today's curve

A separate comparison, not part of the rule, on 4,000 other positions at each rating where
the curves differ. The numbers show how far move quality is from that of humans with that
rating, in Elo with 95% intervals. Positive means stronger. They are not playing strength.

| Level | Today | Candidate | Change |
|---|---:|---:|---:|
| 600 | +199 [+78, +316] | the same bot | 0 |
| 800 | +62 [-11, +133] | -127 [-204, -56] | -189 [-234, -147] |
| 1100 | -29 [-104, +41] | -4 [-81, +66] | +25 [-18, +68] |
| 1300 | -23 [-101, +44] | +133 [+60, +209] | +156 [+114, +205] |
| 1500 | -123 [-206, -45] | -4 [-86, +72] | +119 [+73, +168] |
| 2000 | -76 [-160, +9] | +49 [-32, +132] | +124 [+78, +172] |
| 2300 | +23 [-72, +119] | -59 [-154, +34] | -82 [-124, -35] |
| 2600 | -223 [-439, +25] | the same bot | 0 |

The typical (root-mean-square) distance over the rule's seven ratings, which leave out 800,
is 126 Elo today and 127 for the candidate. The change in the mean squared distance is +100
[-5654, +5229] Elo squared, so there is no clear difference either way.

Neither curve blundered from playable into lost positions clearly more or less than humans
at any rating. The candidate did so more often than today's curve at 800 (11.1% of moves
against 9.3%) and less often at 1300, 1500 and 2000 (by 0.6 to 0.8 points).

## Limits

- The bots' spacing was measured only against each other. How even the ladder feels to
  human players is unknown.
- The comparison with today's curve would probably miss a small difference. In simulations
  it found one of about 80 Elo 95% of the time, and one of about 40 Elo 28% of the time.
- 600 plays clearly stronger than its label under both curves. This work kept 600 and 2600
  fixed and did not try to correct them.
- The report first crashed on three human games that went on after a third repetition. The
  blunder counter was fixed before any stage 3 result was seen.

## Data and scripts

The stage 2 and 3 numbers are in the JSON files next to this report:
[stage 2](maia3-even-ladder-2026-12-29-games.json) and
[stage 3](maia3-even-ladder-2026-12-29-humans.json). The scripts are
`backend/scripts/probe_maia3_games.py` (plans `spacing`, `spacing-2400` and
`spacing-ladder`) and `backend/scripts/probe_maia3_two_curves.py`. Their docstrings give
the commands.

The games, positions and move cache are not in git. They are in the ignored folders
`spacing-2026-12-27`, `spacing-2400-2026-12-28`, `spacing-ladder-2026-12-28` and
`two-curves-2026-12-29` under `backend/.maia3_probe/`. These sha256 sums identify them:

- Stage 1 `games.jsonl`: `c1cf895dc0626d8bb7030b42704b63525eef1c5174c59201dd502705830b2f8f`
- Stage 1 `games.jsonl` for 2400: `1a46026fa13b5f9fe88c9cb255894e5a3efe22af016e470bff01dd85262625e4`
- Stage 2 `games.jsonl`: `03f50e3d004763f7db7c3d8cb1e2f5c8d397daeb8d50119f294f46617b2fb2f9`
- Stage 3 `validation.json`: `a8f9ee45f9d5d2bc0fa75f1c306edc7dfb7a488b2041b8676e55636ba80f715d`
- Stage 3 `comparison.json`: `cd1f2a632909b6ecc0259a07cc5156b3aa7e364d7b796c3c77ea66e96eedb834`
- Stage 3 `cache.sqlite3`: `2223c0ea69949de16d5980b95aa94b5a239d1b397c9885e87cf22b8887e6c1c8`
