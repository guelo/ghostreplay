#!/usr/bin/env bash
#
# Land a commit on origin/master, but only once GitHub CI has passed it.
#
#   scripts/land.sh <bead-id> [<commit>]        <commit> defaults to HEAD
#
# Pushes the commit to ci/<bead-id>, waits for the gate workflow
# (.github/workflows/gate.yml), and if it is green pushes the same commit to master.
#
# The commit is resolved once, at the start, and every push names its SHA. Several
# agents commit to this checkout, so HEAD moves while CI runs, and pushing a branch
# name would land commits CI has not seen. Earlier commits that are not on
# origin/master yet do land too: CI tested them as part of this one.
#
# Exit status: 0 landed, 1 the gate was not green, 2 anything else. Run it again after
# an interruption or a `gh run rerun`: it picks up the existing run for the commit.

set -euo pipefail

poll_seconds=${LAND_POLL_SECONDS:-30}
start_limit=300       # seconds for GitHub to create the run
finish_limit=$((90 * 60))

landed=false
sha=
report_unlanded() {
  if [[ $landed == false && -n $sha ]]; then
    printf '\nNOT LANDED: %s\n' "$sha" >&2
  fi
}
trap report_unlanded EXIT

die() {
  printf 'land: %s\n' "$*" >&2
  exit 2
}

# Another process fetching at the same moment can hold the ref's lock, so try again.
fetch_master() {
  local attempt
  for attempt in 1 2 3; do
    git fetch --quiet origin +refs/heads/master:refs/remotes/origin/master && return
    sleep "$attempt"
  done
  die 'could not fetch origin/master'
}

on_master() {
  git merge-base --is-ancestor "$sha" refs/remotes/origin/master
}

# The ID of the newest gate run for this commit and branch, or nothing.
newest_run() {
  gh run list --commit "$sha" --branch "$branch" --event push \
    --json databaseId,workflowName \
    --jq 'map(select(.workflowName == "gate"))[0].databaseId // empty'
}

finish_landed() {
  landed=true
  # Through the API, because deleting with git push would run the pre-push hook.
  if [[ $(git ls-remote origin "refs/heads/$branch" | cut -f1) == "$sha" ]]; then
    gh api --silent -X DELETE "repos/{owner}/{repo}/git/refs/heads/$branch" ||
      printf 'land: could not delete %s on GitHub; delete it by hand\n' "$branch" >&2
  fi
  git update-ref -d "refs/remotes/origin/$branch" || true
  printf '\nLANDED: %s is on origin/master\n' "$sha"
  exit 0
}

if (($# < 1 || $# > 2)); then
  printf 'usage: scripts/land.sh <bead-id> [<commit>]\n' >&2
  exit 2
fi
branch=ci/$1
[[ $1 == g-* ]] && git check-ref-format "refs/heads/$branch" || die "not a bead id: $1"
sha=$(git rev-parse --verify --quiet "${2:-HEAD}^{commit}") || die "not a commit: ${2:-HEAD}"

fetch_master
on_master && finish_landed
git merge-base --is-ancestor refs/remotes/origin/master "$sha" ||
  die 'origin/master has commits this one does not include. Bring them into local master, then land the new commit.'
git cat-file -e "$sha:.github/workflows/gate.yml" 2>/dev/null ||
  die 'this commit has no .github/workflows/gate.yml, so no gate would run'

printf 'Commits that will land:\n'
git --no-pager log --format='  %h %s' "refs/remotes/origin/master..$sha"

pushed=$(git ls-remote origin "refs/heads/$branch" | cut -f1) || die 'could not read origin'
old_run=
if [[ $pushed != "$sha" ]]; then
  # This commit may have a run from an earlier push to the branch. GitHub takes a moment
  # to create the new one, so note the old one to tell them apart.
  old_run=$(newest_run) || die 'could not read the existing gate runs'
  # Forced, because the branch may hold an earlier attempt. Only ever a ci/ branch.
  git push origin "+$sha:refs/heads/$branch" || die "could not push $branch"
fi

SECONDS=0
while :; do
  run_id=$(newest_run) || run_id=
  [[ -n $run_id && $run_id != "$old_run" ]] && break
  ((SECONDS < start_limit)) || die "GitHub started no gate run for $branch"
  sleep "$poll_seconds"
done
run_url=$(gh run view "$run_id" --json url --jq .url) || run_url="run $run_id"
printf '\nWaiting for the gate: %s\n' "$run_url"

# Not `gh run watch`: it fails on a network error the same way it fails on a red run.
SECONDS=0
errors=0
while :; do
  if state=$(gh run view "$run_id" --json status,conclusion --jq '.status + " " + .conclusion'); then
    errors=0
    [[ $state == completed\ * ]] && break
  else
    errors=$((errors + 1))
    ((errors < 10)) || die "cannot read the gate's status: $run_url"
  fi
  ((SECONDS < finish_limit)) || die "the gate is still running: $run_url"
  sleep "$poll_seconds"
done
conclusion=${state#completed }

# A later commit that includes this one may have passed and landed in the meantime.
fetch_master
on_master && finish_landed

if [[ $conclusion != success ]]; then
  printf '\nThe gate finished with "%s": %s\n' "$conclusion" "$run_url" >&2
  gh run view "$run_id" --json jobs \
    --jq '.jobs[] | select(.conclusion != "success") | "  " + .name + ": " + .conclusion' >&2 || true
  printf 'Logs: gh run view %s --log-failed\n' "$run_id" >&2
  exit 1
fi

git push origin "$sha:refs/heads/master" || true
fetch_master
on_master || die 'the gate is green, but master did not accept the commit; see the push error above'
finish_landed
