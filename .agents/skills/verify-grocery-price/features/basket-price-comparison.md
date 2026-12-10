# Basket price comparison

## Sub-features

Compare a complete basket at one branch with a split across branches. Switch club discounts off and enter a basket via standard input.

## How to get to it (user POV)

Use `ilgp basket` with a basket file or `-` for standard input. `--json` exposes the ranked branches and basket line matches.

## Driving it with the ilgp CLI

Preconditions: Complete the skill Launch and Drive setup from the repository root. The fixture database will be created in the scratch directory.

```bash
ILGP_DB="$ILGP_VERIFY_DIR/prices.db" python -c \
  'import os; from pathlib import Path; from scripts.e2e_offline import load_database; load_database(Path(os.environ["ILGP_DB"]))'
```

The command creates `prices.db` in the scratch directory using the fixture snapshots.

```bash
printf '%s\n' 'תנובה חלב 2' '7290000000002 1' > "$ILGP_VERIFY_DIR/basket.txt"
ILGP_DB="$ILGP_VERIFY_DIR/prices.db" ilgp --config ilgp.example.toml \
  basket --club --json "$ILGP_VERIFY_DIR/basket.txt" | tee "$ILGP_VERIFY_EVIDENCE/basket.json"
```

The JSON shows a complete single-branch basket at `20.00` and a split total of `17.00` with `beats_single` true.

```bash
python scripts/e2e_offline.py | tee "$ILGP_VERIFY_EVIDENCE/basket-e2e.txt"
```

The end-to-end check also reports the `23.00` non-club total, the name match, stdin input, and disabled PriceIL.

## Gotchas

The comparison uses synthetic XML and basket values. Leave `--ingredients` off for this drive because it can trigger HTTP ingredient lookups.
