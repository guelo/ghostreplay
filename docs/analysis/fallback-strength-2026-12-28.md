# Strength of the browser Stockfish fallback

Calibration for `g-sf-fallback-elo`, 2026-12-28. When `/api/game/next-opponent-move`
fails, the browser's Stockfish plays the opponent's move. Until now it played at full
strength whatever bot was chosen. It now plays at roughly the strength of that bot.

## How it is limited

Stockfish's `UCI_Elo` starts at 1320 in the bundled build, so it cannot cover the
600 to 1300 bots. The fallback sets no strength option at all:

1. One search to depth 6 scores every legal move (`MultiPV 256`).
2. The move is drawn with probability proportional to exp(centipawns / temperature).
3. The temperature comes from the session's `engineElo`: 90 at 600, 70 at 1000,
   64 at 1400, 42 at 2000 and 22 at 2600, linear in between.

The search stops on depth, so strength does not depend on the device. It took about
60 ms on average on an Apple laptop, against the 1,200 ms the fallback used before.
Slower devices were not timed. Analysis is unaffected: the analysis board has its own
engine worker, and in Chromium an analysis search gave identical lines with and
without a fallback search before it on the same worker.

The code is `src/components/chess-game/domain/fallbackStrength.ts`.

## What "the bot's strength" means here

The target is a 50% score against the Maia3 bot of the same level, as deployed on
2026-12-28. It is not a rating on Lichess or any other scale. The bots' own ladder is
narrower than its labels ([about 940 Elo from 600 to
2600](bot-strength-full-games-2026-12-27.md)), and the fallback follows the bots.

## Fit

166 games from 15 openings. The fallback's strength was modelled as a
quadratic in temperature, with the bots held at their measured ladder strengths (the
600 bot is 0 Elo). Games at the coarse end (temperature 250) were left out.

| Temperature | Fallback strength, Elo above the 600 bot [95%] |
|---:|---:|
| 15 | 1069 [957, 1324] |
| 30 | 806 [739, 908] |
| 45 | 568 [508, 624] |
| 55 | 422 [362, 473] |
| 65 | 288 [228, 333] |
| 75 | 164 [103, 214] |
| 90 | -2 [-114, 117] |

One centipawn of temperature is worth about 10 to 18 Elo. The anchors are round
numbers that stay within 5 centipawns of the fitted temperature at every level.

## Check on fresh openings

240 games with the final anchors, on 20 openings the fit did not use. Scores are the
fallback's.

| Level | Temperature | Won / drawn / lost | Score % [95%] | Elo gap [95%] |
|---|---:|---:|---:|---:|
| 600 | 90 | 19 / 11 / 10 | 61.3 [47.5, 75.0] | +80 [-17, +191] |
| 1000 | 70 | 21 / 7 / 12 | 61.3 [46.3, 75.0] | +80 [-26, +191] |
| 1400 | 64 | 20 / 8 / 12 | 60.0 [46.3, 73.8] | +70 [-26, +179] |
| 1800 | 49.3 | 20 / 7 / 13 | 58.8 [45.0, 72.5] | +61 [-35, +168] |
| 2200 | 35.3 | 15 / 7 / 18 | 46.3 [32.5, 61.3] | -26 [-127, +80] |
| 2600 | 22 | 18 / 10 / 12 | 57.5 [43.8, 71.3] | +53 [-44, +158] |
| **All** | | 113 / 50 / 77 | **57.5 [50.4, 65.0]** | **+53 [+3, +108]** |

The fallback is probably a little stronger than the bots, by about one 100-point step
on their ladder. No single level is clearly off, but 40 games cannot rule out a gap of
100 to 190 Elo at one level. The anchors were not retuned on these games, because that
would leave them without an independent check.

Intervals resample openings (4,000 times here, 2,000 for the fit). The games are in the
ignored `backend/.maia3_probe/fallback-2026-12-28/`, with these sha256 sums:

- `fit.jsonl`: `37b9ab49e5fefd56c3c31ac4dc6de256cb5e38f09843b623f9638dff0d0b0880`
- `check.jsonl`: `f51354fd5deb0e943ac0fa2685888c445e0d72c2b7904dea5fd85578131ffaef`

## Limits

- Matching a bot's results does not make the moves look like the bot's. The fallback
  makes many small errors and some large ones.
- It does not always take the quickest mate. In the check games it had a mate in one 161
  times and played it 113 times. The other 48 times it chose a mate in two to four, and
  two of those games ended in draws. The bots played 77 of their 158 mates in one.
- A game that falls back for only a few moves mixes both engines. That was not tested.
- If the bots' temperature curve changes (`g-bot-level-spacing`), the fallback will be
  off by as much as the bots move. Rerun the check then. If it is clearly off, play new
  fit games and fit them to the new ladder.

## Reproduce

Needs the Maia3 venv and weights ([backend README](../../backend/README.md)) and an
opening pool made by `probe_maia3_games sample --plan ladder`.

The script asks `backend/app/maia3_client.py` how the bots play, so a rerun tests the
curve in the checkout. `MAIA3_TEMPERATURE_CURVE` in front of the command tests another
one. Both engines' settings are saved with each game, and only games with the same
settings are skipped.

```bash
# The check
node scripts/bench/calibrate-fallback-strength.mjs --out check.jsonl \
  --python <venv>/bin/python --weights <dir>/maia3-23m.pt \
  --pool backend/.maia3_probe/ladder-2026-12-27/pool.json --skip 20 --openings 20 \
  --matches level:600,level:1000,level:1400,level:1800,level:2200,level:2600

# The fit. --ladder is the steps in bot-strength-full-games-2026-12-27.md, added up.
node scripts/bench/fit-fallback-strength.mjs \
  --games backend/.maia3_probe/fallback-2026-12-28/fit.jsonl \
  --ladder 600:0,800:158,1000:228,1100:239,1200:231,1300:268,1400:301,1500:367,1600:405,1700:471,1800:490,1900:550,2000:610,2200:755,2400:889,2600:942
```

Most fit games came from the first command with `--skip 8 --openings 12` and
`--matches 30:2400,45:2200,55:1800,65:1400,75:800,90:600`. The other 22 were a first look
on openings 0 to 2, at temperatures 0, 15, 40, 80 and 150.
