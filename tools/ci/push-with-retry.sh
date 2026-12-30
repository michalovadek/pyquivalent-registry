#!/usr/bin/env bash
# Push the commits on HEAD to BRANCH, rebasing onto the remote and retrying when another job
# pushed first (commit jobs and intake runs push concurrently).
#
#   tools/ci/push-with-retry.sh BRANCH
#
# GITHUB_TOKEN must be in the environment. Checkouts use persist-credentials: false, so the
# token is given to git only here, through a credential helper that reads it from the
# environment when git asks: it is never written to .git/config or put on a command line.
# A rebase conflict (two jobs writing the same path) is never resolved: the push fails, and
# nothing that exists is overwritten.
set -euo pipefail

branch="${1:?usage: push-with-retry.sh BRANCH}"
: "${GITHUB_TOKEN:?GITHUB_TOKEN must be set}"
# a rebase commits again, and git on a runner knows no identity
export GIT_COMMITTER_NAME="github-actions[bot]"
export GIT_COMMITTER_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"

git_auth() {
  # shellcheck disable=SC2016  # $1 and $GITHUB_TOKEN expand in the helper's shell, later
  git -c credential.helper= \
    -c 'credential.helper=!f() { test "$1" = get || exit 0; echo username=x-access-token; echo "password=$GITHUB_TOKEN"; }; f' \
    "$@"
}

push_with_retry() {
  local attempt
  for attempt in 1 2 3 4 5; do
    if git_auth push --quiet origin "HEAD:refs/heads/${branch}"; then
      return 0
    fi
    if [ "$attempt" -eq 5 ]; then
      break
    fi
    sleep $(((RANDOM % 5) + 1))
    if ! git_auth pull --rebase --quiet origin "$branch"; then
      git rebase --abort >/dev/null 2>&1 || true
      echo "push-with-retry: the rebase onto ${branch} failed; nothing was pushed" >&2
      return 1
    fi
  done
  echo "push-with-retry: still rejected after 5 attempts" >&2
  return 1
}

push_with_retry
