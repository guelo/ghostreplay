# Agent Instructions

`SPEC.md` is the project overview: stable product capabilities, system
boundaries, and source-checked paths to detailed authority. Update it when a
stable capability or boundary changes; keep exact API/schema/algorithm and
operational detail with code, generated OpenAPI, migrations, focused documents,
and tests.

When running python and related commands you need to activate the venv in backend/.venv `cd backend && source .venv/bin/activate`
If pytests fail due to temp dir, use TMPDIR=/Users/mvargas/src/ghostreplay/backend/.tmp or another valid temp path.

## Frontend Architecture
- React 19 + Vite + TypeScript
- Main game component: `src/components/ChessGame.tsx` (~1000 lines)
- Styles: component/page owner stylesheets plus eager shared files under
  `src/styles/` (no CSS modules)
- Toast pattern: absolute-positioned in `.chessboard-board-area`, z-index 8, slide-up animation via `blunder-toast-in` keyframes
- Blunder review flow: `blunderReviewId` set in `applyGhostMove` when `target_blunder_id` received from API

## Design Preferences
- [Zustand store design](docs/memory/feedback_zustand_store_design.md) — narrow stores, derive cheap values, keep Chess + effects outside

## Feedback
- [No commit without review](docs/memory/feedback_no_commit_without_review.md) — do not commit until user has reviewed changes
- [Thorough plans](docs/memory/feedback_thorough_plans.md) — plans must trace data flows, layout math, sizing constraints, and test coverage precisely
- [Plans in beads](docs/memory/feedback_plans_in_beads.md) — always update bead design field with plan content before exiting plan mode

## Testing Guidance
- Avoid overly detailed UI/interface tests (exact layout structure, cosmetic copy, or styling-specific assertions).
- Prefer testing behavior contracts, data flow, and critical user outcomes instead of pixel-level or nav-chrome details.
- A test that needs minutes of wall clock, or that reads host state other agents are editing, does not belong in the pre-push gate. Mark it `@pytest.mark.release_seal` (registered in `backend/pytest.ini`; `.githooks/pre-push` deselects it and prints what it skipped) and document when it must be run. Today that marker covers the production-shape PostgreSQL delta-lane benchmark — see `backend/scripts/BENCH_OPENING_SCORE_DELTA_LANE.md` — and the Maia3 engine release test (`backend/test_maia3_engine_release.py`, real torch engine and weights). Run the Maia3 test after changing the torch or maia3 pins, the weights pins or `app/maia3_client.py`; the CI `maia3-engine` job runs it on every backend push.

## Railway Config

The build and deploy settings of the API service and the hourly `decision-cleanup` service live in `.railway/railway.ts`. Railway does not read that file during deploys, so **a push does not change them**, and nothing detects drift. To check for drift:

    npm install
    railway config plan --detailed-exit-code   # 0 clean, 2 changes pending

To change the settings, commit the edit to `.railway/`, then apply the exact plan you reviewed. A plain `railway config apply` re-evaluates the file instead. Keep the plan file outside `.railway/`, because apply refuses if the checked-out tree differs from the planned one:

    railway config plan --out /tmp/railway-plan.json
    railway config apply --plan /tmp/railway-plan.json --yes   # after reviewing the plan

Removing a resource declared in the file deletes it on the next apply. Do not pass `--confirm-destructive` without the user's approval, even if apply refuses without it or Railway's docs show the flag. Service variables are not managed here. Keep `.railway/` out of the tsconfigs: typechecking must not depend on the SDK being installed, and the SDK's types reject `variables: { managed: false }`, which the CLI needs.

## Multi-Agent Workspace Rules

This repo may be edited by multiple agents/users at the same time.

- Assume unrelated modified/untracked files are expected.
- NEVER stash, reset, checkout, or revert files you didn't edit
- Do not include unrelated files in commits.
- Stage only files for your task (path-by-path `git add`)
- If branch is ahead and push is requested, skip `git pull --rebase` unless explicitly told.
- If unexpected files appear, ignore them unless user asks to include them.
- NEVER create git worktrees. Work in the local master. Commit via hunks if unrelated edits to the same file make it necessary. It's ok to push other commits along with your own. 
- Before pushing check if another agent is already running the pre-push scripts and wait for it to finish to avoid running the push scripts in parallel and overloading the machine. 

## Pushing

Run a bare `git push`, with no environment variables in front of it. The pre-push gate (`.githooks/pre-push`) inherits your shell's environment, and the failures below look like repository problems but are not. Never answer them with `--no-verify`.

- **`NO_COLOR` fails the gate even when every test passes.** Playwright sets `FORCE_COLOR`, Node warns that `NO_COLOR` is ignored, and the gate rejects any line containing `Warning:`. If your shell already exports `NO_COLOR`, push with `env -u NO_COLOR git push`. The logs are in `.test-results/pre-push/latest/`.
- **An exported `DATABASE_URL` reaches the gate too, even a production one.** The backend test count must be the same with and without it. If it differs, fix the test that reads it.
- **Exit 141 after `All pre-push checks passed.`, with no transport output, means nothing was pushed.** Git opens the ssh connection before the gate runs, and the remote closed it while it sat idle. Set `ServerAliveInterval 30` and `ServerAliveCountMax 40` for `github.com` in `~/.ssh/config`, then push again. See `bd show g-push-ssh-idle-141`.

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:ca08a54f -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

### CLI Notes

- When using `bd update --design-file -` through a TTY, the terminal echo may visually garble pasted text or control characters. Always verify the persisted field with `bd show <id>` before retrying. Prefer non-TTY/file-based input when available; if stdin closes immediately, TTY input is acceptable as long as the stored bead text is verified afterward.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **living design document** - Update SPEC.md if the change is a large noteworthy architectural or feature change, or if it conflicts with existing descriptions.
3. **Run quality gates** (if code changed) - Tests, linters, builds
4. **Update issue status** - Close finished work, update in-progress items
5. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   bd dolt push
   git push
   git status  # MUST show "up to date with origin"
   ```
6. **Clean up** - Clear stashes, prune remote branches
7. **Verify** - All changes committed AND pushed
8. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
<!-- END BEADS INTEGRATION -->

**CRITICAL**: Use the `bd` CLI tool exclusively. Never read or modify files in the `.beads/` directory directly.

 **REQUIRED**: Always pass `--id=g-<slug>` when creating issues. `<slug>` must be 5–20 char lowercase kebab-case mini-summary (e.g. `g-fix-login-redirect`). Never let beads auto-generate IDs.
