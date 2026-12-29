# Chess Ghosts Client

This repository contains the Chess Ghosts web client. It is a React + Vite (TypeScript) workspace that future tasks will build upon for the Milestone 1 experience described in `SPEC.md`.

The app now separates a landing experience (`/`) from the playable game page (`/game`).

## Prerequisites

- Node.js 26 (the version in `.nvmrc`, which CI also uses)
- npm 10+

## Getting started

```bash
npm install         # install dependencies and create node_modules
npm run dev         # start the Vite dev server on http://localhost:5173
npm run lint        # run the ESLint flat config
npm run build       # compile TypeScript and create a production build
npm run preview     # preview the production build locally
```

## End-to-end testing (Playwright)

```bash
npm run test:e2e
```

Playwright will launch:

- the FastAPI backend via `scripts/e2e/start_backend.sh`
- a seeded E2E database with deterministic test users/blunder fixtures
- the Vite frontend with `VITE_API_URL` pointed at the E2E backend

See `e2e/README.md` for seeded account details and additional E2E commands.

## Landing changes

Enable the version-controlled Git hook once per clone:

```bash
git config core.hooksPath .githooks
```

`master` takes only commits that GitHub has tested. To land one, with the
[GitHub CLI](https://cli.github.com) signed in:

```bash
scripts/land.sh <bead-id> <commit>
```

The script pushes the commit to `ci/<bead-id>`, waits for the `gate` workflow
(`.github/workflows/gate.yml`), and pushes the same commit to `master` if every
job is green. A GitHub ruleset rejects any other commit on `master`, and the hook
refuses such a push before it starts. `AGENTS.md` ("Landing") says what to do
when the gate is red.

### Local checks

Pushing a branch other than `master` or `ci/*` runs the checks on this machine.
To run them without pushing, use `bash .githooks/pre-push`.

The hook runs ESLint with zero warnings allowed, the
TypeScript/production build, all Vitest tests, all non-screenshot Playwright
tests, and the full backend pytest suite with Python warnings treated as
errors. Every gate runs even if an earlier one fails. Combined stdout/stderr
for each command is written to `.test-results/pre-push/<run>/`
(`.test-results/pre-push/latest` is the newest run), and the final summary links
each result to its output file. The backend virtual environment must exist at
`backend/.venv`.

Only one gate runs at a time across the repository's worktrees; other pushes
wait. A push that waited skips the checks if the same commit and files passed in
the same checkout meanwhile.

## Production releases

For changes spanning the Railway backend and Vercel frontend, follow the
[production release checklist](docs/production-release-checklist.md). It records
cross-tier ordering gates that cannot be inferred from a successful build.

The default dev command prints the local URL in the terminal. Open it in a browser and you should see the home page at `/`. Use the **Play a Game** CTA (or navigate to `/game`) to launch gameplay.

## Verifying the chess game

The client now bundles [`react-chessboard`](https://www.npmjs.com/package/react-chessboard) and [`chess.js`](https://www.npmjs.com/package/chess.js) so you can rehearse both sides of the board locally.

1. Run `npm run dev` and open the printed URL.
2. Go to `/game` (or click **Play a Game** from home).
3. Make a few legal moves; the turn indicator should update after every drop.
4. Try an illegal move (for example, move a knight like a bishop). The piece should snap back immediately.
5. Click **Flip board** to play from the opposite side or toggle **Auto-rotate** to have the view swap each move.
6. Use **Reset game** after a full play-through to return to the initial position.

## Project structure

- `src/main.tsx` mounts React and wires up the top-level providers/router
- `src/AppRoutes.tsx` defines route mappings (`/`, `/game`, `/history`, auth pages)
- `src/App.tsx` renders the home/landing page
- `src/pages/GamePage.tsx` hosts the live gameplay view
- `src/components/ChessGame.tsx` powers the local chess sandbox with react-chessboard + chess.js
- `src/openings/openingBook.ts` loads the vendored ECO opening dataset + precomputed position index with caching
- `scripts/build-opening-position-index.mjs` regenerates the precomputed opening position index
- `src/index.css`, eager `src/styles/` primitives, and component/page owner
  stylesheets define the theme and layout
- `public/` holds assets that should be copied verbatim into the build output
- `public/data/openings/eco.json` is the full local ECO opening book (no runtime network dependency)
- `public/data/openings/eco.byPosition.json` is the precomputed normalized-position lookup index
- `vite.config.ts`, `tsconfig.*.json`, and `eslint.config.js` configure the tooling

## Next steps

With the scaffold landed you can now:

1. Continue improving route-level UX between home, game, and review pages
2. Layer in API calls to the coordinator service once it exists
3. Keep iterating on the home/game visual split based on design feedback
