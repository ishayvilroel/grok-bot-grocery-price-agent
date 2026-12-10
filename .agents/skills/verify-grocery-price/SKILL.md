---
name: verify-grocery-price
description: Verify the ilgp basket, ingredient lookup, neutral configuration, and publication hygiene offline using local fixtures and a temporary database.
---

# Verify grocery prices offline

## Launch

Use a shell at the repository root with Python 3.11 or later. Create a virtual environment outside the repository and install the package with its development extras.

```bash
set -euo pipefail
: "${ILGP_VERIFY_VENV:=$(pwd)/../venv}"
: "${TMPDIR:=/tmp}"
export TMPDIR
python3 -m venv "$ILGP_VERIFY_VENV"
source "$ILGP_VERIFY_VENV/bin/activate"
python -m pip install -e '.[dev]'
```

## Doctor

```bash
ilgp --help
pytest --collect-only -q
```

The first command lists the available CLI commands. The second lists the collected tests.

## Drive

```bash
export ILGP_VERIFY_DIR
ILGP_VERIFY_DIR=$(mktemp -d "$TMPDIR/ilgp-verify.XXXXXX")
export ILGP_VERIFY_EVIDENCE="$ILGP_VERIFY_DIR/verify-evidence"
mkdir "$ILGP_VERIFY_EVIDENCE"
unset ILGP_CONFIG ILGP_DB
```

Follow the [feature index](features/README.md) in order. Price fixtures are loaded directly into SQLite. Ingredient examples use stored synthetic package-label evidence or pytest-provided mock responses.

## Evidence

Keep the generated output in `$ILGP_VERIFY_EVIDENCE` under `$TMPDIR`. Record the specific command and compare its output to the expected observation in each feature. When scripting the drive, keep `pipefail` enabled so a failed verification stays visible through `tee`.

## Cleanup

After reviewing evidence, deactivate the virtual environment and clear the shell variables. Keep or remove the temporary directory when its outputs are no longer needed.

```bash
test -n "${ILGP_VERIFY_DIR:-}" && rm -rf -- "$ILGP_VERIFY_DIR"
unset ILGP_VERIFY_DIR ILGP_VERIFY_EVIDENCE
deactivate
```
