# Ingredient check by barcode

## Sub-features

Look up a product GTIN and inspect ingredient text, allergen tags, and the attached source evidence.

## How to get to it (user POV)

Use `ilgp ingredients` with a barcode. Request the envelope to see identity, ingredients, allergens, and provenance together.

## Driving it with the ilgp CLI

Preconditions: Complete the skill Launch and Drive setup from the repository root. Use a fresh synthetic evidence database in the scratch directory.

```bash
ILGP_DB="$ILGP_VERIFY_DIR/ingredients.db" ilgp --config ilgp.example.toml ingredients-add-manual \
  --gtin 7290000000107 --origin package_label --verified --by fixture \
  --lang en --ingredients 'Milk, vitamin D' --contains milk --name 'Fixture milk'
```

The CLI outputs a JSON object with an `evidence_id`.

```bash
ILGP_DB="$ILGP_VERIFY_DIR/ingredients.db" ilgp --config ilgp.example.toml \
  ingredients --offline --format envelope 7290000000107 | tee "$ILGP_VERIFY_EVIDENCE/barcode.json"
```

The result has identity `gtin`, ingredient text `Milk, vitamin D`, the `milk` allergen tag, and a `manual` evidence source.

```bash
pytest -q tests/test_ingredients_cli.py::test_format_envelope | tee "$ILGP_VERIFY_EVIDENCE/barcode-mock.txt"
```

The test passes using an Open Food Facts mock and checks that the envelope keeps allergen and identity fields.

## Gotchas

Keep `--offline` on the CLI lookup. The evidence is synthetic. For dietary decisions, check the actual package.
