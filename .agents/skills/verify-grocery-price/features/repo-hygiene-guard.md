# Repository hygiene guard

## Sub-features

Reject tracked local data and scan publishable files for personal values and embedded credentials.

## How to get to it (user POV)

The CI guard calls the same shell script as the local check. The hygiene test checks file contents and the guard test uses a temporary Git index without commits.

## Driving it with the ilgp CLI

Preconditions: Complete the skill Launch and Drive setup. Run from the repository root with Git and Bash available.

```bash
pytest -q tests/test_repo_hygiene.py | tee "$ILGP_VERIFY_EVIDENCE/repo-hygiene.txt"
```

Pytest reports both checks passed. The scratch repository accepts the example config and rejects staged private paths.

```bash
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  bash scripts/guard_tracked_files.sh > "$ILGP_VERIFY_EVIDENCE/tracked-paths.txt" 2>&1
fi
```

In a Git checkout, the command exits zero and leaves an empty output file when every tracked path is permitted.

## Gotchas

The shell guard needs a Git index. The pytest content check can also inventory a source bundle using repository ignore rules.
