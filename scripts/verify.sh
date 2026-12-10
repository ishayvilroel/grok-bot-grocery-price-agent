#!/usr/bin/env bash
# Offline verification for ilgp. Does not download live price files.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VENV="${VIRTUAL_ENV:-$ROOT/../venv}"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"

if [[ "${ILGP_SKIP_INSTALL:-0}" != 1 ]]; then
  python -m pip install -q -e ".[dev]"
fi
python -m ruff check src tests scripts
python -m ruff format --check src tests scripts
python -m pytest
python scripts/e2e_offline.py
echo "verify: ruff, pytest, and offline e2e passed"
