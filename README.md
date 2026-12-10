# grok-bot-grocery-price-agent

`ilgp` is a command-line tool that compares grocery basket prices across branches and checks product ingredients and allergens. It targets Israeli groceries using the public files that supermarket chains publish under Israel's Food Law and price-transparency regulations, and uses Open Food Facts for ingredients, with an optional SekerShook fallback. The same principles apply elsewhere: use public data, label ingredient claims with their evidence, and stay outside private logins.

All integrations are free. No paid APIs, API keys or accounts are required. [Data sources](docs/sources.md)

## Install and configure

Use Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp ilgp.example.toml ilgp.toml
```

Set `[region]` in `ilgp.toml` to the cities you want to compare. Include the Hebrew and English spellings you expect in the store files and the corresponding numeric `city_ids`. Name matching folds case and normalizes spaces, hyphens and apostrophes. The app matches the published city field or city code.

To find your home branch ID, download the store list, then inspect the `no_price_data` entries in the JSON status before your first price download. Those entries include the chain key, store ID, branch name and city. Set `[home]` to the matching chain and store ID and choose a label. The plain status displays the selected home branch and source coverage.

```bash
ilgp update-stores
ilgp status
ilgp status --json
```

`ILGP_DB` overrides the SQLite database path, which defaults to `./data/prices.db`. Use `ILGP_CONFIG` to select a config file or place `--config PATH` before the command to override it. With neither override, ilgp looks for `./ilgp.toml` and then `./config.toml`. Keep the real `ilgp.toml` local.

Run `ilgp update-prices` to populate prices for the selected region. This is a network-heavy operation and can take about 12 minutes, depending on the number of branches and portal response times. Successful downloads are cached for the Israel-local day. Use `--chain shufersal` to limit either update command to a single chain or `--force` on `update-prices` to refresh the day's files.

## A. Compare basket prices

With prices already loaded, run:

```bash
ilgp basket --club --json examples/basket.txt
```

Each basket line is `barcode quantity` or `product name quantity`. Blank lines and `#` comments are skipped. A 7–14 digit token is treated as a barcode. Names are matched against the local catalog, which may yield multiple candidates. Review the resolved names and barcodes before using the totals. Unmatched lines are listed separately. Use `-` in place of the file to read from standard input.

Example output (illustrative values), excerpt based on the offline fixtures

```json
{
  "ranking": "club",
  "cheapest_single": {"chain": "shufersal", "store_id": "1", "total": "20.00", "found": 2, "items": 2},
  "cheapest_split": {"total": "17.00", "saving": "3.00", "found": 2, "items": 2, "beats_single": true}
}
```

The excerpt shows the best single branch and the best split across at most two branches. The full report includes each resolved line, per-branch prices, missing items and the split assignment. Money is expressed as decimal strings in shekels. Branches and pairs rank by basket coverage first and price second. Branches without open prices appear under `no_price_data`.

### Promotions and club prices

Each branch has a shelf-price total (`regular`), a total with public offers (`promo`), and a total with eligible public and club offers (`club`). `--club` is the default ranking. Use `--no-club` to rank by public offers.

- Active PromoFull rows can apply a percentage discount, fixed amount off, fixed unit price or quantity deal. For a bundle such as two for ₪10, leftover units use the shelf price. A matching `DiscountedPricePerMida` and `DiscountedPrice` below shelf price can instead indicate a per-unit price after the minimum quantity is reached.
- `ClubId` zero or empty identifies public offers. Other club IDs can apply to the club total, except credit-card-only offers (`ClubId` 2). The lowest eligible line total wins. Deals do not stack.
- Coupons, whole-basket promotions, minimum-spend offers, credit-card-only offers, gifts and reward type 6 are listed as complex without affecting the total. Expired, future and inactive deals are ignored.

## B. Check ingredients and allergens

Always check the package you have in hand. Ingredient and allergen information can be incomplete, wrong or out of date. An empty allergen list or `unknown` status provides no assurance about the product. The CLI includes a Hebrew safety disclaimer in ingredient output:

> אזהרה: מידע הרכיבים והאלרגנים נאסף ממקורות חיצוניים ועלול להיות חסר, שגוי או לא עדכני. היעדר מידע על אלרגנים אינו מעיד שהמוצר נקי מאלרגנים. יש לבדוק את האריזה שבידך.

### By barcode

Read the GTIN from the package and pass it to `ingredients`. The envelope format shows evidence and verification directly.

```bash
ilgp ingredients --format envelope 7290004131074
```

Example output (illustrative), excerpt

```json
{
  "schema": "ilgp.ingredients/1",
  "results": [{
    "query": "7290004131074",
    "identity": {"status": "gtin", "gtin": "7290004131074"},
    "status": "resolved",
    "ingredients": {"text": "חלב מפוסטר, ויטמין D", "lang": "he", "evidence_id": 1, "source": "off", "verification": "community"},
    "allergens": {
      "status": "declared",
      "contains": [{"tag": "milk", "sources": [{"evidence_id": 1, "source": "off", "verification": "community"}]}]
    }
  }]
}
```

### By name

Look up the name, check the candidate against the package barcode, and record the confirmed mapping. Then repeat the lookup. An unconfirmed name returns `unconfirmed_name_match` without fetching ingredient data.

```bash
ilgp ingredients --format envelope --name "חלב תנובה 3%"
ilgp ingredients confirm-name "חלב תנובה 3%" 7290004131074
ilgp ingredients --format envelope --name "חלב תנובה 3%"
```

Example output (illustrative), excerpt after confirmation

```json
{
  "schema": "ilgp.ingredients/1",
  "results": [{
    "query": "חלב תנובה 3%",
    "identity": {"status": "confirmed_name_match", "gtin": "7290004131074"},
    "status": "resolved",
    "ingredients": {"text": "חלב מפוסטר, ויטמין D", "evidence_id": 1, "source": "off", "verification": "community"},
    "allergens": {
      "status": "declared",
      "contains": [{"tag": "milk", "sources": [{"evidence_id": 1, "source": "off", "verification": "community"}]}]
    }
  }]
}
```

Confirmations are local to the database and keyed by normalized name. Use `ilgp ingredients revoke-name "חלב תנובה 3%"` to remove the mapping. With `ilgp basket --ingredients --json examples/basket.txt`, a name-based enrichment also requires the confirmed GTIN to match the priced product and each branch's selected barcode.

### Evidence and output

- The default format and `--json` return an array. Its `status` is `found`, `found_no_ingredients`, `not_found`, `invalid_barcode` or `error`. Use `identity_status` to distinguish invalid, internal and unconfirmed inputs. `allergens_status` is `declared` or `unknown`. At the row level, `source` describes how the result was served (`network` or `cache`), while `resolution` records provenance.
- `--format envelope` returns `ilgp.ingredients/1`, with identity, fetch outcome and evidence per result. Result statuses are `resolved`, `no_ingredients`, `not_found`, `unresolved`, `error` and `deferred`. Claim sources include Open Food Facts (`off`, `community`), SekerShook (`sekershook`, `unverified`) and manual entries (`manual`, `owner_verified` or `unverified`). `--text` displays the result in Hebrew.
- External lookups require a checksum-valid GTIN and a matching product code in the response. Weighted and restricted-circulation codes stay local. Internal product codes can use evidence recorded for `--internal CHAIN:CODE`; ambiguous internal identities stay unresolved.
- Ingredient text comes from one declaration. Allergen claims come from explicit source tags and can have multiple supporting evidence IDs. A free-from claim requires a verified manual entry and a verbatim quote, and is suppressed when conflicting or unmapped claims are present.
- Use `--offline` to read stored evidence only, `--file` to read codes from a file and `--refresh` to request fresh evidence. A lookup failure or rate-limit deferral can return stored evidence with warnings, including `stale_evidence` when relevant. Ingredient lookups with a fetch error or deferral exit with status 1.
- Add evidence from a package label, supplier document or manufacturer document with `ilgp ingredients add-manual`. For example, to enter an observed declaration locally, run the command below with the details and a reviewer label of your choice. It prints the new `evidence_id`. To withdraw a bad observation, use `ilgp ingredients retract EVIDENCE_ID --reason "incorrect transcription"`. These writes are append-only.

```bash
ilgp ingredients add-manual --gtin 7290004131074 --origin package_label \
  --verified --by reviewer --ingredients "חלב מפוסטר" --contains milk
```

## Troubleshooting and limits

- **Missing stores or prices.** Check `ilgp status` for source errors and branches without prices. Some public portals restrict access outside Israel or display bot challenges. ilgp records that coverage and respects the restrictions. Basket mode uses the SQLite snapshots and reflects publisher freshness and product availability.
- **Open Food Facts pacing.** Processes sharing a database share a request ledger. Requests are spaced at least four seconds apart, with at most 15 per rolling minute. HTTP 429 records a cooldown using `Retry-After` when available. Positive results are cached for 30 days and negative results for seven days.
- **SekerShook.** The public-page fallback is off by default. Check the site's current terms before enabling it with `--sekershook` or `[ingredients] sekershook = true` in the config. It can run after Open Food Facts returns a missing product or missing declaration, for an exact barcode. Its separate ledger spaces requests at least six seconds apart, with at most six per minute. The adapter supplies unverified ingredient text only.
- **PriceIL.** Keep `[priceil] enabled = false` to use only the official price files. Enabling the optional free, anonymous supplement adds a sample availability check to `update-stores` and records the result in `status`. Basket prices come from the chains' files.

## Offline verification

With the virtual environment active and the package installed (`pip install -e '.[dev]'`), everything below runs without network access:

```bash
pytest
ruff check .
ILGP_SKIP_INSTALL=1 scripts/verify.sh
scripts/verify_ingredients.sh
python scripts/e2e_offline.py
```

The test suite and verification scripts exercise fixture XML and JSON through SQLite and the CLI.

## Bot template
<!-- BOT_TEMPLATE_LINK -->
Template link coming soon.

## Credits

- Open Food Facts contributors provide product data under the Open Database License (ODbL). [Open Food Facts](https://world.openfoodfacts.org/) · [ODbL](https://opendatacommons.org/licenses/odbl/1-0/)
- SekerShook publishes the product pages used by the opt-in fallback. [SekerShook](https://sekershook.com/)
- OpenIsraeliSupermarkets is prior art and inspiration. Its scraper project has a non-commercial licence, and ilgp uses its own implementation without that project's code or dependency. [OpenIsraeliSupermarkets/israeli-supermarket-scarpers](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-scarpers)
- Participating supermarket chains publish the public price-transparency files used for basket comparisons. [Data sources](docs/sources.md)

## License

MIT. [LICENSE](LICENSE)
