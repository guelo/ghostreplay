# Bot strength in full games, all 16 levels

Stage B of `g-maia3-difficulty`, 2026-12-27: 4,608 bot-against-bot games. Follows
[the blunder report](bot-strength-all-levels-2026-12-27.md). No change to the
curve, the app or ratings.

- **Every bot tested is weaker than top-move play at the same level.** The gap is
  about 240 to 270 Elo from 1100 to 2000, about 170 at 600 and about 100 at 2600.
- **The ladder is much flatter than its labels.** From 600 to 2600 the steps add
  up to about 940 Elo [780, 1110], not 2,000. All 15 steps came out smaller than
  their labels, and 8 are clearly smaller.
- **1000 to 1400 is the flattest stretch:** about 70 Elo [-10, +155] for a label
  gap of 400. No step is reversed.
- **1800 is not a special case.** Its drop matches its neighbours'.

"Top move" is the local model always playing its first choice. It stands in for
the bots before the November 2026 outage; the old remote service cannot be
measured.

## Top move against the current bot

128 games per row, from top move's side. The last two columns are blunders per
playable move in these games, in percent. They depend on the opponent, so they
do not compare with human rates.

| Level | Won / drawn / lost | Score % [95%] | Elo gap [95%] | Top move blunders | Current bot blunders |
|---|---:|---:|---:|---:|---:|
| 600 | 82 / 22 / 24 | 72.7 [65.6, 79.7] | +170 [+112, +237] | 3.0 | 9.5 |
| 1100 | 94 / 16 / 18 | 79.7 [72.7, 85.9] | +237 [+170, +314] | 1.7 | 5.4 |
| 1300 | 99 / 13 / 16 | 82.4 [75.8, 88.3] | +268 [+198, +351] | 1.4 | 5.2 |
| 1500 | 99 / 8 / 21 | 80.5 [73.0, 87.1] | +246 [+173, +332] | 1.1 | 4.3 |
| 1800 (pilot) | 100 / 11 / 17 | 82.4 [75.8, 88.7] | +268 [+198, +358] | 1.1 | 3.2 |
| 2000 | 101 / 10 / 17 | 82.8 [76.6, 88.3] | +273 [+206, +351] | 0.7 | 3.4 |
| 2600 | 68 / 27 / 33 | 63.7 [56.2, 71.1] | +97 [+44, +156] | 1.0 | 1.3 |

Read against the ladder below, a top-move 1500 is about as far above today's 1500
as today's 2000 is. This assumes that gaps add up; top move did not play the other
levels.

Average loss on single positions had suggested much larger drops: top-move
strength of about 655 for today's 1500 and 2226 for today's 2600. The games show
246 and 97 Elo. **Do not quote move-loss Elo for changes in playing strength.**

## Steps up the ladder

256 games per row, from the higher level's side. "Label" is what the rating gap
predicts. A step is flat if its 95% interval includes 50%. "Below label" uses
intervals widened for 15 comparisons.

| Step | Won / drawn / lost | Score % [95%] | Label % | Elo gap [95%] | Label gap | Reading | Below label |
|---|---:|---:|---:|---:|---:|---|---|
| 600 to 800 | 167 / 31 / 58 | 71.3 [66.4, 76.2] | 76 | +158 [+118, +202] | 200 | stronger | not resolved |
| 800 to 1000 | 138 / 31 / 87 | 60.0 [53.7, 66.2] | 76 | +70 [+26, +117] | 200 | stronger | yes |
| 1000 to 1100 | 124 / 16 / 116 | 51.6 [45.9, 57.0] | 64 | +11 [-29, +49] | 100 | flat | yes |
| 1100 to 1200 | 104 / 42 / 110 | 48.8 [43.4, 54.5] | 64 | -8 [-46, +31] | 100 | flat | yes |
| 1200 to 1300 | 134 / 15 / 107 | 55.3 [49.0, 61.3] | 64 | +37 [-7, +80] | 100 | flat | not resolved |
| 1300 to 1400 | 129 / 22 / 105 | 54.7 [48.4, 60.5] | 64 | +33 [-11, +74] | 100 | flat | yes |
| 1400 to 1500 | 142 / 20 / 94 | 59.4 [53.5, 64.7] | 64 | +66 [+24, +105] | 100 | stronger | not resolved |
| 1500 to 1600 | 128 / 28 / 100 | 55.5 [50.0, 60.9] | 64 | +38 [+0, +77] | 100 | flat | yes |
| 1600 to 1700 | 137 / 30 / 89 | 59.4 [53.9, 64.8] | 64 | +66 [+27, +106] | 100 | stronger | not resolved |
| 1700 to 1800 | 124 / 22 / 110 | 52.7 [47.3, 58.4] | 64 | +19 [-19, +59] | 100 | flat | yes |
| 1800 to 1900 | 136 / 28 / 92 | 58.6 [52.7, 64.1] | 64 | +60 [+19, +100] | 100 | stronger | not resolved |
| 1900 to 2000 | 139 / 22 / 95 | 58.6 [52.7, 64.5] | 64 | +60 [+19, +103] | 100 | stronger | not resolved |
| 2000 to 2200 | 168 / 21 / 67 | 69.7 [64.5, 74.8] | 76 | +145 [+103, +189] | 200 | stronger | not resolved |
| 2200 to 2400 | 157 / 36 / 63 | 68.4 [62.7, 73.6] | 76 | +134 [+90, +178] | 200 | stronger | yes |
| 2400 to 2600 | 127 / 41 / 88 | 57.6 [52.3, 63.1] | 76 | +53 [+16, +93] | 200 | stronger | yes |

Steps added together, resampling openings:

| Range | Label gap | Measured gap [95%] |
|---|---:|---:|
| 600 to 1000 | 400 | 228 [165, 296] |
| 1000 to 1400 | 400 | 72 [-11, 155] |
| 1400 to 2000 | 600 | 310 [216, 406] |
| 2000 to 2600 | 600 | 332 [262, 408] |
| **600 to 2600** | **2000** | **942 [782, 1110]** |

- "Flat" means not separated by 256 games, not proven equal.
- The curve warms from 0.88 at 1000 to 1.0 at 1300, and more randomness weakens
  play. That may cancel the gain from a higher level there. It was not tested.
- 1200 to 1300 (`g-maia3-1200-1300`) is one of several small steps in that
  stretch, not an isolated one.
- In the pilot 2000 scored 46.1% against 1900. On fresh openings it scored 58.6%,
  so that shortfall was probably noise.

## What this does and does not say

- These are gaps between bots. They do not place any bot on a human scale, so they
  cannot say which end of the ladder is off. The earlier report found no clear
  difference from human blunder rates at the seven ratings tested.
- App ratings credit the label. If the gaps between bots are smaller than the
  labels, choosing a higher bot may be rewarded more than it is harder. Stage C
  would check this against real results.
- Openings come from 1500-2000 rapid games, so low levels start from positions
  that stronger players reach.
- No ghost moves, clocks, resignations or browser fallback.

## Method and checks

- `backend/scripts/probe_maia3_games.py --plan ladder` at commit `99b210a`; the
  commands are in its docstring. Settings, seeds and counts are in the
  [JSON](bot-strength-full-games-2026-12-27.json).
- 128 openings of ten plies within +/-0.6 pawns, from the pilot's Lichess slice,
  none shared with the pilot or the fixtures. Both colors from each. Top-move
  matches use the first 64.
- Intervals resample openings, 4,000 times (20,000 for the added steps). Blunders
  are screened with Stockfish 19 at 6,000 nodes per position.
- All 4,608 games were replayed with python-chess outside the report code: every
  result and ending agreed. Replaying and rescoring one opening in a new process
  gave the same 30 games and counts.
- `scored.jsonl` sha256
  `10d9e97b43b78c3d92c60eefb8a6bb06f6609f893d438d054675c1fed50e245d`, kept in the
  ignored `backend/.maia3_probe/ladder-2026-12-27/`.
