# Data sources

## Public price-transparency files

Israeli supermarket chains publish branch, price and promotion files under Israel's Food Law and price-transparency regulations. ilgp obtains these files from the chains' public portals. The ingestion and basket calculations use SQLite locally.

### Shufersal

The public HTML listing at `prices.shufersal.co.il/FileObject/UpdateCategory` uses category 5 for Stores, category 2 for PriceFull and category 4 for PromoFull. For prices and promotions, ilgp requests pages scoped to a store ID and follows the listed Azure Blob links to the files, typically gzip-compressed XML. Club promotions are calculated from PromoFull fields.

### Cerberus / PublishedPrices

Rami Levy, Yohananof and Osher Ad are among the chains that publish files on the Cerberus HTTPS portal. These portals publish a shared username and an empty password for public access. ilgp uses `url.publishedprices.co.il` and falls back to `publishedprices.co.il` when applicable.

1. Request `GET /login` and read the portal's CSRF field.
2. Submit `POST /login/user` with the chain's public username, an empty password and the CSRF field.
3. Open `GET /file`, then request the JSON file directory using `POST /file/json/dir`. The listing can include chain-specific folders.
4. Choose the latest matching Stores, PriceFull or PromoFull filename and download it with `GET /file/d/<path>`.

The integration uses the public HTTPS flow exclusively. Rejected access is recorded in `ilgp status`.

### Format and freshness

The adapters accept plain, gzip-compressed or ZIP-compressed XML. The parser handles variants in tag names and case, and handles encodings such as UTF-8, UTF-16 and Windows-1255.

| File | Scope | Common fields |
| --- | --- | --- |
| Stores | Branch directory | `StoreId`, `SubChainId`, `StoreName`, `City`, `CityId`, `Address` |
| PriceFull | Full shelf-price snapshot for a branch | `ItemCode`, `ItemName`, `ItemPrice`, `ManufacturerName`, `PriceUpdateDate`, unit and weighted-item flags |
| PromoFull | Full promotion snapshot for a branch | `PromotionId`, start and end dates, participating item codes, `MinQty`, `DiscountedPrice`, `RewardType`, `ClubId` |

Chains can publish full snapshots daily and separate Price and Promo deltas during the day. This CLI loads full snapshots. Publishing times and coverage vary by chain and branch. `ilgp status --json` reports recent runs and the last success per source. Price and promotion downloads are cached by Israel-local date, and `update-prices --force` requests a fresh download.

### Coverage and optional sources

Some public portals restrict traffic by location or display bot challenges. Victory and Mahsani Ashuk may be geo-blocked outside Israel. Super-Pharm, Carrefour and Hazi Hinam have separate portals that can also be unreachable or unsupported. ilgp records probe results in `status` and respects the portals' restrictions.

PriceIL is an optional free, anonymous supplement and defaults to `[priceil] enabled = false`. When enabled, `update-stores` makes one anonymous sample request and reports whether pricing rows were available. Basket totals use chain-published files. Cheapersal requires an API key and is outside ilgp's free public sources.

## Product ingredients and allergens

Open Food Facts provides community-contributed, barcode-indexed product data. ilgp checks the GTIN returned by the public product endpoint and stores the result as source-tagged evidence. Product data is available under the Open Database License. [Open Food Facts](https://world.openfoodfacts.org/) · [ODbL](https://opendatacommons.org/licenses/odbl/1-0/)

SekerShook is an opt-in fallback that can supply an ingredient declaration from a public product page for the exact barcode. The declaration is marked unverified and carries no allergen claims from that adapter. Check the site's current terms before enabling it. [SekerShook](https://sekershook.com/)

## Prior art

OpenIsraeliSupermarkets' scraper project is prior art with a non-commercial licence. ilgp uses independent adapters and has no dependency on that project's code. [OpenIsraeliSupermarkets/israeli-supermarket-scarpers](https://github.com/OpenIsraeliSupermarkets/israeli-supermarket-scarpers)
