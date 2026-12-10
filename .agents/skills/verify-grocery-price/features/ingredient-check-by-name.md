# Ingredient check by name

## Sub-features

Confirm a name-to-GTIN link, then resolve the named item with the same stored evidence as its barcode.

## How to get to it (user POV)

Use `ilgp ingredients --name` with a product name. `ilgp ingredients-confirm-name` records an explicit link after the buyer checks the barcode.

## Driving it with the ilgp CLI

Preconditions: Complete the skill Launch and Drive setup and the barcode feature to populate `ingredients.db` with the fixture.

```bash
ILGP_DB="$ILGP_VERIFY_DIR/ingredients.db" ilgp --config ilgp.example.toml \
  ingredients-confirm-name 'Fixture milk' 7290000000107
```

The printed JSON has a `link_id` and GTIN `7290000000107`.

```bash
ILGP_DB="$ILGP_VERIFY_DIR/ingredients.db" ilgp --config ilgp.example.toml \
  ingredients --offline --format envelope --name 'Fixture milk' | tee "$ILGP_VERIFY_EVIDENCE/name.json"
```

The named result has identity `confirmed_name_match` and reports the fixture's milk allergen and manual evidence.

```bash
pytest -q tests/test_ingredients_cli.py::test_name_flag_unconfirmed_then_confirmed_then_revoked \
  | tee "$ILGP_VERIFY_EVIDENCE/name-mock.txt"
```

The test passes and checks the unconfirmed, confirmed, and revoked states using local fixtures and a mock fetcher.

## Gotchas

A fuzzy catalog suggestion requires confirmation before resolving ingredient evidence for a named request.
