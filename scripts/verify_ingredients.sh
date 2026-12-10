#!/usr/bin/env bash
# Offline check for ilgp ingredients and basket --ingredients.
# Does not call openfoodfacts.org.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

VENV="${VIRTUAL_ENV:-$ROOT/../venv}"
if [[ ! -x "$VENV/bin/python" ]]; then
  python3 -m venv "$VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"

if ! python -c 'import ilgp, pytest, lxml, requests' >/dev/null 2>&1; then
  python -m pip install -q -e ".[dev]"
fi

unset ILGP_DB ILGP_CONFIG || true

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
DB="$TMP/prices.db"
CFG="$TMP/ilgp.toml"
BASKET="$TMP/basket.txt"
COUNTS="$TMP/counts.txt"
MILK_GTIN="7290000000107"
BREAD_GTIN="7290000000114"

python - "$DB" "$CFG" "$BASKET" "$COUNTS" "$MILK_GTIN" "$BREAD_GTIN" <<'PY'
import sqlite3
import sys
from pathlib import Path

from scripts.e2e_offline import load_database

db, cfg, basket, counts = map(Path, sys.argv[1:5])
milk_gtin, bread_gtin = sys.argv[5:]
load_database(db)
cfg.write_text(
    "\n".join(
        [
            "[database]",
            f'path = "{db}"',
            "[home]",
            'chain = "shufersal"',
            'store_id = "1"',
            'label = "My home branch"',
            "[priceil]",
            "enabled = false",
        ]
    )
    + "\n",
    encoding="utf-8",
)
basket.write_text(f"תנובה חלב 2\n{bread_gtin} 1\n", encoding="utf-8")

# Pair the price rows with checksum-valid OFF fixtures only in this scratch database.
barcodes = (("7290000000001", milk_gtin), ("7290000000002", bread_gtin))
conn = sqlite3.connect(db)
with conn:
    for table in ("items", "prices", "promo_items"):
        conn.executemany(
            f'UPDATE "{table}" SET barcode = ? WHERE barcode = ?',
            [(new, old) for old, new in barcodes],
        )

for suffix in ("txt", "json"):
    baseline = Path(f"tests/fixtures/baseline/basket.{suffix}").read_text(encoding="utf-8")
    for old, new in barcodes:
        baseline = baseline.replace(old, new)
    (basket.parent / f"baseline.{suffix}").write_text(baseline, encoding="utf-8")

TABLES = (
    "chains",
    "sources",
    "runs",
    "stores",
    "items",
    "prices",
    "promos",
    "promo_items",
    "fetch_cache",
)
lines = []
for name in TABLES:
    count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    lines.append(f"{name}={count}")
ingredient_tables = conn.execute(
    "SELECT name FROM sqlite_master WHERE type = 'table' "
    "AND name IN ('off_products', 'ingredient_evidence')"
).fetchall()
conn.close()
if ingredient_tables:
    raise SystemExit(f"ingredient tables were created while loading price fixtures: {ingredient_tables}")
counts.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("verify_ingredients: counts before:", " ".join(lines))
PY

echo "verify_ingredients: pytest tests/test_ingredients.py"
python -m pytest tests/test_ingredients.py --tb=line

python - "$ROOT" "$CFG" "$BASKET" "$TMP" "$MILK_GTIN" <<'PY'
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import requests

import ilgp.cli as cli
from ilgp.off import USER_AGENT, OffClient, OffResponse

root, cfg, basket, tmp = map(Path, sys.argv[1:5])
found = sys.argv[5]
fixture_dir = root / "tests" / "fixtures" / "off"
calls: list[str] = []


def refuse_live(*_args, **_kwargs):
    raise RuntimeError("verify_ingredients refused a live HTTP call")


requests.Session.request = refuse_live  # type: ignore[method-assign]
requests.Session.get = refuse_live  # type: ignore[method-assign]


def fetch(url: str, headers: dict[str, str]) -> OffResponse:
    if headers.get("User-Agent") != USER_AGENT:
        raise SystemExit(f"unexpected User-Agent: {headers.get('User-Agent')}")
    calls.append(url)
    barcode = url.split("/product/")[1].split("?")[0]
    path = fixture_dir / f"{barcode}.json"
    if path.is_file():
        return OffResponse(200, path.read_bytes(), {})
    body = b'{"status":0,"status_verbose":"product not found"}'
    return OffResponse(404, body, {})


cli._off_client = lambda _config: OffClient(fetch)  # type: ignore[method-assign]


def run(args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(args)
    return code, out.getvalue(), err.getvalue()


missing = "0000000000000"
code, out, err = run(["--config", str(cfg), "ingredients", found, missing])
if code != 0:
    raise SystemExit(f"ingredients command exited {code}: {err}")
rows = json.loads(out)
if [row["barcode"] for row in rows] != [found, missing]:
    raise SystemExit(f"unexpected barcode order: {rows}")
if rows[0]["status"] != "found" or rows[0]["ingredients_lang"] != "he":
    raise SystemExit(f"expected a Hebrew product, got {rows[0]['status']}")
if rows[1]["status"] != "not_found" or rows[1]["source"] != "network":
    raise SystemExit(f"expected not_found, got {rows[1]['status']}")
if len(calls) != 2:
    raise SystemExit(f"expected 2 Open Food Facts requests, got {len(calls)}")
print("verify_ingredients: ilgp ingredients (fixture fetcher)")
print(json.dumps(rows[0], ensure_ascii=False, indent=2))

confirm_code, _, confirm_err = run(
    ["--config", str(cfg), "ingredients", "confirm-name", "תנובה חלב", found]
)
if confirm_code != 0:
    raise SystemExit(f"ingredients confirm-name exited {confirm_code}: {confirm_err}")

text_code, text, text_err = run(["--config", str(cfg), "basket", str(basket), "--ingredients"])
if text_code != 0:
    raise SystemExit(f"basket --ingredients exited {text_code}: {text_err}")
milk_note = "  רכיבים: נמצא | מכיל: חלב, גלוטן | עלול להכיל: אגוזים, סויה"
bread_note = "  רכיבים: נמצא | מכיל: גלוטן"
if milk_note not in text or bread_note not in text:
    raise SystemExit(f"basket --ingredients did not print the expected ingredients lines:\n{text}")
if text.count("רכיבים:") != 2:
    raise SystemExit(f"expected 2 ingredients lines, saw {text.count('רכיבים:')}")

json_code, payload_text, json_err = run(
    ["--config", str(cfg), "basket", str(basket), "--json", "--ingredients"]
)
if json_code != 0:
    raise SystemExit(f"basket --json --ingredients exited {json_code}: {json_err}")
payload = json.loads(payload_text)
if payload["cheapest_single"]["total"] != "20.00" or payload["cheapest_split"]["total"] != "17.00":
    raise SystemExit("basket totals changed when ingredients were attached")
if payload["lines"][0]["ingredients"]["status"] != "found":
    raise SystemExit("matched line is missing ingredients")
if payload["lines"][0]["ingredients"]["allergens"] != ["milk", "gluten"]:
    raise SystemExit("expected the milk fixture's milk and gluten allergens")
print("verify_ingredients: basket --ingredients added status and allergens")
(tmp / "ingredients-basket.txt").write_text(text, encoding="utf-8")
PY

cat >"$TMP/sitecustomize.py" <<'PY'
import requests


def _blocked(*_args, **_kwargs):
    raise RuntimeError("verify_ingredients refused a live HTTP call")


requests.Session.request = _blocked
requests.Session.get = _blocked
PY

export PYTHONPATH="${TMP}${PYTHONPATH:+:$PYTHONPATH}"
python -m ilgp --config "$CFG" basket "$BASKET" >"$TMP/basket-out.txt"
python -m ilgp --config "$CFG" basket "$BASKET" --json >"$TMP/basket-out.json"
unset PYTHONPATH

diff -u "$TMP/baseline.txt" "$TMP/basket-out.txt"
diff -u "$TMP/baseline.json" "$TMP/basket-out.json"
echo "verify_ingredients: basket text matches baseline"
echo "verify_ingredients: basket json matches baseline"

python - "$DB" "$COUNTS" <<'PY'
import sqlite3
import sys
from pathlib import Path

db, counts = map(Path, sys.argv[1:])
before = dict(line.split("=", 1) for line in counts.read_text(encoding="utf-8").splitlines())
conn = sqlite3.connect(db)
mismatches = []
for name, expected in before.items():
    actual = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    if str(actual) != expected:
        mismatches.append(f"{name}: {expected} -> {actual}")
off_rows = conn.execute(
    "SELECT COUNT(*) FROM ingredient_evidence WHERE source = 'off' AND outcome = 'found'"
).fetchone()[0]
conn.close()
if mismatches:
    raise SystemExit("row counts changed: " + ", ".join(mismatches))
if off_rows < 1:
    raise SystemExit("ingredients lookup did not cache a found Open Food Facts evidence row")
print(f"verify_ingredients: existing row counts unchanged; found OFF evidence rows={off_rows}")
PY

echo "verify_ingredients: passed"
