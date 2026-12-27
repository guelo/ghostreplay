# Bot strength at every level after the Maia3 rollout

Stage A of `g-maia3-difficulty`, 2026-12-27: blunders on single positions, from
stored data. Full games, user ratings and rapid players are later stages.
No change to the curve, the app or ratings.

- **The bots blunder more than top-move play did, across the lower half of the
  ladder.** At 600 to 1500 the rate is about 1.4 to 1.9 times as high. From 2000
  up, no clear difference was found.
- **No level tested blunders clearly more or less than humans of its rating.**
  The intervals are 1 to 3 points wide on each side, so this does not show that
  they match. 600 is the nearest to a difference: it may blunder less.
- **Top-move play blundered less than humans at 600, 1300 and 1500.** 1100 is
  borderline.
- **1800 is not a special case.** Blunder rates fall fairly smoothly from 600 to
  2600, and 1800 sits on that line.

"Top move" is the local model always playing its first choice. It stands in for
the bots before the November 2026 outage; the old remote service cannot be
measured.

## Blunders against humans of the same rating

A blunder goes from a playable position (-1 pawn or better for the mover) to a
lost one (-3 or worse). Percent of moves from playable boards, with 95%
intervals. Both difference columns are in percentage points, on the same boards,
with intervals widened for making seven comparisons.

| Rating | Boards | Humans | Top move | Now | Now minus humans | Now minus top move |
|---|---:|---:|---:|---:|---:|---:|
| 600 | 608 | 13.7 [11.0, 16.4] | 7.1 [5.1, 9.3] | 10.9 [9.1, 12.7] | -2.8 [-5.9, +0.2] | +3.8 [+1.9, +5.8] |
| 1100 | 653 | 8.7 [6.7, 10.9] | 6.1 [4.4, 8.0] | 8.8 [7.4, 10.4] | +0.1 [-2.4, +2.5] | +2.7 [+0.8, +4.6] |
| 1300 | 713 | 8.8 [6.8, 11.0] | 4.2 [2.8, 5.7] | 7.9 [6.6, 9.4] | -0.9 [-3.5, +1.5] | +3.7 [+2.0, +5.5] |
| 1500 | 678 | 6.8 [5.0, 8.7] | 3.7 [2.3, 5.2] | 6.0 [4.8, 7.2] | -0.8 [-3.1, +1.5] | +2.3 [+0.7, +3.9] |
| 2000 | 739 | 3.1 [1.9, 4.4] | 2.3 [1.3, 3.4] | 3.4 [2.5, 4.4] | +0.3 [-1.2, +1.8] | +1.1 [-0.1, +2.3] |
| 2300 | 778 | 1.8 [0.9, 2.7] | 1.4 [0.6, 2.4] | 1.7 [1.1, 2.5] | -0.1 [-1.3, +1.3] | +0.3 [-0.4, +1.1] |
| 2600 | 812 | 1.8 [1.0, 2.8] | 1.7 [0.9, 2.7] | 2.2 [1.4, 3.0] | +0.3 [-1.0, +1.7] | +0.4 [-0.2, +1.1] |

Moves that allow mate in one, same boards. These are rare, and an interval of
[0.0, 0.0] means no case was seen, not that the rate is zero:

| Rating | Humans | Top move | Now |
|---|---:|---:|---:|
| 600 | 0.7 [0.2, 1.4] | 0.7 [0.2, 1.4] | 0.8 [0.3, 1.4] |
| 1100 | 0.2 [0.0, 0.5] | 0.3 [0.0, 0.8] | 0.3 [0.1, 0.6] |
| 1300 | 0.6 [0.1, 1.2] | 0.8 [0.3, 1.6] | 0.6 [0.2, 1.1] |
| 1500 | 0.3 [0.0, 0.7] | 0.1 [0.0, 0.5] | 0.0 [0.0, 0.0] |
| 2000 | 0.0 [0.0, 0.0] | 0.0 [0.0, 0.0] | 0.1 [0.0, 0.1] |
| 2300 | 0.0 [0.0, 0.0] | 0.0 [0.0, 0.0] | 0.0 [0.0, 0.0] |
| 2600 | 0.1 [0.0, 0.4] | 0.0 [0.0, 0.0] | 0.0 [0.0, 0.0] |

## All 16 levels

Every level played the same boards, so the rows compare with each other and not
with humans. The validation pool has 1489 playable boards and the fit pool 1471; the
curve was fitted on the second. The last column is the top-move level that loses
as much per move, on 500 positions.

| Level | Blunders, validation pool | Blunders, fit pool | Mate in one, both pools | Plays like top move at |
|---|---:|---:|---:|---:|
| 600 | 14.4 [13.1, 15.7] | 12.0 [10.8, 13.1] | 0.99 / 0.48 | below 600 [below 600, below 600] |
| 800 | 11.3 [10.2, 12.4] | 9.7 [8.6, 10.7] | 0.75 / 0.38 | below 600 [below 600, below 600] |
| 1000 | 9.9 [8.8, 10.9] | 8.8 [7.8, 9.8] | 0.63 / 0.23 | below 600 [below 600, 617] |
| 1100 | 8.8 [7.8, 9.7] | 7.7 [6.8, 8.6] | 0.52 / 0.20 | below 600 [below 600, 680] |
| 1200 | 8.2 [7.3, 9.2] | 7.3 [6.5, 8.3] | 0.44 / 0.19 | below 600 [below 600, 701] |
| 1300 | 8.3 [7.3, 9.2] | 7.2 [6.3, 8.1] | 0.39 / 0.19 | below 600 [below 600, 701] |
| 1400 | 7.3 [6.4, 8.2] | 7.1 [6.2, 8.1] | 0.30 / 0.16 | 603 [below 600, 735] |
| 1500 | 6.9 [6.1, 7.8] | 6.0 [5.2, 6.8] | 0.31 / 0.19 | 655 [below 600, 825] |
| 1600 | 6.3 [5.5, 7.1] | 5.7 [4.9, 6.5] | 0.32 / 0.10 | 741 [603, 956] |
| 1700 | 5.3 [4.6, 6.0] | 5.5 [4.7, 6.4] | 0.21 / 0.07 | 874 [666, 1126] |
| 1800 | 5.0 [4.3, 5.8] | 4.9 [4.1, 5.7] | 0.26 / 0.11 | 926 [684, 1148] |
| 1900 | 4.7 [4.0, 5.5] | 4.6 [3.8, 5.3] | 0.17 / 0.05 | 1129 [876, 1358] |
| 2000 | 3.9 [3.3, 4.6] | 3.8 [3.2, 4.5] | 0.13 / 0.05 | 1112 [817, 1339] |
| 2200 | 2.8 [2.2, 3.4] | 2.9 [2.3, 3.6] | 0.05 / 0.03 | 1514 [1148, 1933] |
| 2400 | 2.1 [1.6, 2.7] | 2.3 [1.8, 2.9] | 0.08 / 0.04 | 1894 [1410, 2205] |
| 2600 | 1.7 [1.2, 2.2] | 1.8 [1.3, 2.4] | 0.01 / 0.04 | 2226 [1847, 2450] |

- Most neighbouring steps are too small to separate on blunders alone. 1200 and
  1300 are level on both pools, as in the curve report (`g-maia3-1200-1300`).
- The last column uses average loss on single positions, and top-move levels lie
  close together on that measure. In full games, top-move 1800 beat the current
  1800 by about 270 Elo (82.4%), far less than this column suggests. Stage B
  tests that at other levels. Do not read the column as a game rating.

## Method and limits

- Script: `backend/scripts/probe_maia3_levels.py`. It starts no engine. Its input
  is the cache of the 2026-11-23 validation run (sha256 in the JSON), kept
  outside the repository.
- Scores are Stockfish 19 at depth 18. The 1800 pilot
  (`maia3-game-calibration-2026-12-15.md`) used depth 14 and other positions, so
  its rates do not combine with these.
- Five sampled moves per board for the current bots, one for top move and for
  the human. Each board counts once. Intervals resample players, 4,000 times.
- Lichess blitz only, one position per game at plies 16 to 60, none beyond
  +/-10 pawns. Untimed play may be closer to rapid.
- 2300 is a test rating, not a bot level. The other nine bot levels have no human
  comparison here.
- Checks: a separate recount with plain SQL and python-chess gave the same
  blunder rates at all seven ratings, and the same mate-in-one rates at 600 and
  1100. The script's T=1 figures at 1500, 2000 and 2600 equal the 2026-11-18
  report's (669, 968, 1197).

```bash
cd backend && source .venv/bin/activate
python -m scripts.probe_maia3_levels --cache <cache.sqlite3> --json <out.json>
```
