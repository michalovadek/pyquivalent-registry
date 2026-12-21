#!/usr/bin/env bash
# Print the end of a log that may hold text from a submission (package names, error messages,
# the sides' output) without letting any of it act as a workflow command: commands are
# switched off with a random token, which the text cannot know, and on again afterwards.
#
#   tools/ci/show-log.sh FILE [LINES]
set -euo pipefail

file="${1:?usage: show-log.sh FILE [LINES]}"
lines="${2:-80}"
[ -f "$file" ] || exit 0
token="pyq-$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
echo "::stop-commands::${token}"
tail -n "$lines" -- "$file"
echo "::${token}::"
