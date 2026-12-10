#!/usr/bin/env bash
set -euo pipefail

# The pipeline keeps Git failures visible and Git's NUL delimiter preserves unusual paths.
git ls-files -z --full-name --cached -- :/ | (
  status=0
  while IFS= read -r -d '' path; do
    name=${path##*/}
    if [[ /$path == */raw/* || $name == *cookies*.txt || $name == ilgp.toml ||
          $name == *.db || $name == *.db-* || $name == *.log ||
          ( $name != .env.example && ( $name == .env || $name == .env.* ) ) ]]; then
      printf 'Forbidden tracked path: %q\n' "$path" >&2
      status=1
    fi
  done
  exit "$status"
)
