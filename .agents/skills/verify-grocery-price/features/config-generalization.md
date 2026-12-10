# Configuration generalization

## Sub-features

Use neutral built-in defaults, configure a region and home branch, and keep the optional sources off by default.

## How to get to it (user POV)

Copy `ilgp.example.toml` to a private config file. Set the home branch and regional names or city codes, then inspect them with `ilgp status --json`.

## Driving it with the ilgp CLI

Preconditions: Complete the skill Launch and Drive setup from the repository root. These commands use a scratch database and do not refresh its contents.

```bash
(cd "$ILGP_VERIFY_DIR" && ILGP_DB="$ILGP_VERIFY_DIR/config.db" ilgp status --json) \
  | tee "$ILGP_VERIFY_EVIDENCE/config-defaults.json"
```

The result shows Tel Aviv, city code `5000`, the `My home branch` label, and `priceil_enabled` false.

```bash
sed -e 's/Tel Aviv/Haifa/' -e 's/תל אביב/חיפה/' -e 's/5000/4000/' \
  -e 's/My home branch/Fixture market/' ilgp.example.toml > "$ILGP_VERIFY_DIR/custom.toml"
ILGP_DB="$ILGP_VERIFY_DIR/config.db" ILGP_CONFIG="$ILGP_VERIFY_DIR/custom.toml" ilgp status --json \
  | tee "$ILGP_VERIFY_EVIDENCE/config-custom.json"
```

The result shows Haifa, city code `4000`, and the `Fixture market` label. The reported database is the scratch database set by `ILGP_DB`.

## Gotchas

`ILGP_DB` overrides the TOML database path. `status` reads local data and can create an empty SQLite database. Updating the store list requires network access and is outside the offline drive.
