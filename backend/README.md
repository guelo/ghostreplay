# Chess Ghosts Backend

This directory contains the FastAPI backend skeleton for Chess Ghosts.

## Getting started

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt -c requirements.production.constraints.txt -c requirements-dev.constraints.txt
export DATABASE_URL="postgresql+psycopg://postgres:postgres@localhost:5432/ghostreplay"
uvicorn app.main:app --reload --port 8000 --no-access-log
```

### Maia3 engine (opponent moves)

Bot moves come from a local Maia3 engine that the API runs as a separate UCI
process (`app/maia3_client.py`; license: `THIRD_PARTY_NOTICES.md`). It is off
unless `MAIA3_ENABLED=1`, and it needs torch, upstream maia3 and the pinned
weights. The supported dev platforms are macOS (arm64) and Linux x86_64:

```bash
pip install -r requirements.txt -r requirements-dev.txt -r requirements-maia3.txt -c requirements.production.constraints.txt -c requirements-dev.constraints.txt
MAIA3_ENABLED=1 python scripts/prepare_maia3_engine.py   # once: fetch, verify, smoke
MAIA3_ENABLED=1 uvicorn app.main:app --reload --port 8000 --no-access-log
```

`prepare_maia3_engine.py` downloads the checkpoint (maia3-23m, about 92 MB) into
the git-ignored `maia3_weights/` at its pinned revision and checks its size and
sha256. It then starts the engine, plays one move and ends with
`maia3 smoke ok ... child_hwm_kb=...`. Without the weights, or with
`MAIA3_ENABLED=0` (the default), opponent moves answer 503 and the browser plays
its local Stockfish instead. `MAIA3_MODEL=maia3-5m` selects the smaller
checkpoint. The other `MAIA3_*` settings are in `app/maia3_client.py`
(`Maia3Settings`).

The sampling temperature follows the target rating, and the API sends it with
every move:

- **Default.** maia3-23m plays on a measured curve
  (`DEFAULT_TEMPERATURE_CURVES` in `app/maia3_client.py`; the measurement is
  `docs/analysis/maia3-temperature-curve-2026-11-23.md`). maia3-5m was not
  measured and plays at temperature 1. An evener curve was tested and not adopted:
  `docs/analysis/maia3-even-ladder-2026-12-29.md`.
- **`MAIA3_TEMPERATURE_CURVE`** replaces the curve for whichever model is
  configured. It takes `elo:temperature` anchors such as `600:0.75,1500:1.0`;
  the temperature is linear between two anchors and flat outside them.
- **`MAIA3_TEMPERATURE`** sets one temperature (0 to 2) for every rating and
  wins over any curve. `MAIA3_TEMPERATURE=1` turns the curve off.

`MAIA3_TOP_P` (above 0, at most 1; default 1, which is off) leaves out the least likely
moves after the temperature is applied. Upstream also drops the move that crosses the limit,
so it is stricter than Top-P usually is. It is a ceiling: a drill's first reply where the
book has none is drawn at 0.95 (`app/drill_first_reply.py`) or at this value if it is lower.

An unusable value stops the API at startup. The `maia3 engine ready` log line
names the temperature in force and where it came from.

`scripts/probe_maia3.py` measures how strongly the engine plays at each Elo
against Lichess blitz players of the same rating, on the positions in
`scripts/fixtures/maia3_probe_*.json`. `--run` and `--report` compare top-move
(T=0) and sampled (T=1) play. `--sweep`, `--fit`, `--ladder` and `--validate`
fit a temperature curve on one set of positions and check it on another, and
`--speed-counts` compares blitz, rapid and classical players of one rating. It
also measures cold start, per-move latency and child memory (`--latency`). It
needs Stockfish (`STOCKFISH_PATH`, or `brew install stockfish`); its docstring
gives the commands, and its cache lives in the git-ignored `.maia3_probe/`.

On Railway, the service's `NIXPACKS_INSTALL_CMD` adds `-r requirements-maia3.txt`,
and the build command in `.railway/railway.ts` runs `prepare_maia3_engine.py`, so
the weights are baked into the image. With `MAIA3_ENABLED=1` on the service, any
failure there, including the smoke test, fails the build. A deployment that still
boots without valid weights answers 503 on `/health`, so Railway's deploy
healthcheck keeps the previous deployment. The pins are in
`requirements-maia3.constraints.txt`, which the requirements file applies itself.

## Database migrations (Alembic)

```bash
cd backend
alembic -c alembic.ini upgrade head
```

## Dependencies

`requirements.txt` lists the runtime dependencies without versions;
`requirements.production.constraints.txt` pins their full closure to what Railway
installs (the service's `NIXPACKS_INSTALL_CMD`, set in the Railway dashboard,
passes the same `-c`). Always install with those constraints so tests run the
libraries production runs. When the constraints file changes, rerun the install
above in every existing venv: `test_dependency_pins.py` fails the suite (and so
the pre-push gate and CI) when the venv's runtime versions differ from the pins,
or when a runtime dependency has no pin. A venv
with `requirements-maia3.txt` installed is also held to
`requirements-maia3.constraints.txt` and to the torch pin. After changing either,
run the Maia3 engine release test (`test_maia3_engine_release.py`; its docstring
gives the command).

The test tools have their own pins, because the suite runs under `-W error` and a new
release of any of them could fail it: pytest, httpx2 and their dependencies in
`requirements-dev.constraints.txt`, ruff in `requirements-dev.txt`, and pytest-xdist in
`requirements-gate.txt`. `test_dependency_pins.py` holds every venv to those too, so
rerun the install when they change.

### Bumping the pins

The `dependency-canary` workflow installs the newest releases `requirements.txt`
allows, without the constraints, and runs the suite under `-W error` every Monday.
It blocks nothing. Its run summary lists the versions it tested against the pins.
While it is red, its failures are what to fix before a bump, but rerun it first: some
tests check live timings, and one failure can make an unrelated test fail too. Once it
is green:

1. Replace all the pins in `requirements.production.constraints.txt` with the full list
   from the run summary, and update the file's header, which says when and where its
   versions were observed. The list comes from Linux, so it is the closure production
   installs. Replacing all of it also removes the pins of packages that are gone, which
   fail `test_dependency_pins.py` in CI but not on macOS.
2. Rerun the install in every venv, and run the full suite under `-W error`.
3. Push, then check in the Railway build logs of **both** services that the new versions
   were installed: `ghostreplay` (the API) and `decision-cleanup`. The second builds from
   the same folder with an install command of its own, and it permanently deletes data
   (`scripts/RETAIN_OPPONENT_DECISIONS.md`, section 6).

To bump a single package, for a security fix for example, change its pin and follow steps
2 and 3; there is no need to wait for the canary. If the new release brings in a package
that has no pin, `test_dependency_pins.py` names it.

`gh workflow run dependency-canary.yml` starts a run at any time. The canary does not
cover what `requirements.txt` itself holds back (`chess`, `posthog<4`) or the Maia3
engine's requirements.

The canary also runs the newest pytest and httpx2. Its summary leaves them out; the
versions are in the log of its install step. To bump them, edit
`requirements-dev.constraints.txt` and follow step 2. A package that
`requirements-maia3.constraints.txt` also pins must have the same version in both
files, so change both and run the Maia3 engine release test.

No scheduled run tests newer pytest-xdist releases, because the canary does not install
it. Bump it by hand, with its dependency execnet, in `requirements-gate.txt`: rerun the
install, then run the full suite under `-W error` with `-n 4 --dist loadfile`.

## Testing

```bash
cd backend
source .venv/bin/activate
pytest                          # one process
pytest -n 4 --dist loadfile     # four, as the pre-push gate runs it
```

Parallel runs need `pytest-xdist`, from `requirements-gate.txt`; without it the
pre-push gate runs the tests in one process:

```bash
pip install -r requirements.txt -r requirements-dev.txt -r requirements-gate.txt -c requirements.production.constraints.txt -c requirements-dev.constraints.txt
```

Parallel workers must all collect the same tests in the same order. Do not
parametrize over an unsorted set or put an object's `repr` in a test ID.

### PostgreSQL gate

Tests marked `pg_gate` exercise behavior SQLite cannot prove. Point the gate at a
dedicated test database and provide separate maintenance authority for the
UUID-named disposable databases used by migration tests:

```bash
GHOSTREPLAY_REQUIRE_PG_TESTS=1 \
GHOSTREPLAY_TEST_PG_URL="postgresql://.../ghostreplay_test" \
GHOSTREPLAY_TEST_PG_MAINT_URL="postgresql://.../postgres" \
pytest -m pg_gate --strict-markers -rs
```

`GHOSTREPLAY_REQUIRE_PG_TESTS=1` means the complete manifest ran, so it rejects a
narrowed selection by design. To run a subset, unset it, keep both URLs, and select
by node id without `-m pg_gate`.

`GHOSTREPLAY_TEST_PG_URL` (or the legacy `TEST_DATABASE_URL_PG`) is never dropped.
When a run selects at least one `@pg_gate` test or a known shared-schema PostgreSQL
fixture and the URL is configured, an autouse session fixture opens a dedicated
connection, labels it `ghostreplay_pytest_schema_lease`, and holds a session-scoped
PostgreSQL advisory lock from the first test setup through final fixture teardown.
The fixture check includes the legacy analysis-cache and position-analysis PG tests,
which deliberately use local `skipif` markers instead of `@pg_gate`. An ambient URL
is still ignored by genuinely SQLite-only selections. Concurrent PG invocations
targeting the same database wait for the lease, so Alembic, per-test `TRUNCATE`
resets, and legacy-fixture writes cannot overlap. The waiter immediately names the
holder PID/application/state/query and repeats that diagnostic periodically.
Different databases do not share the lease, and PostgreSQL releases it automatically
if a test process exits or dies.

`GHOSTREPLAY_TEST_PG_MAINT_URL` is used only to create and remove
`ghostreplay_mig_test_<uuid>` databases. Required mode fails if that URL is absent;
the fixture also refuses any name outside that disposable namespace or equal to the
shared test database.

## Endpoints

- `GET /` -> basic service info
- `GET /health` -> health check
