import gzip
import io
import zipfile
from datetime import datetime
from decimal import Decimal

from ilgp.config import AppConfig
from ilgp.filenames import latest_file, parse_remote_name
from ilgp.parse import parse_prices, parse_promos, parse_stores
from ilgp.shufersal import listing_page_count, parse_shufersal_listing
from ilgp.timeutil import TZ
from tests.conftest import FIXTURES


def test_region_filter_keeps_city_spellings_and_ids() -> None:
    cfg = AppConfig(
        db_path=FIXTURES / "unused.db",
        cities=("Tel Aviv", "תל אביב", "Haifa"),
        city_ids=("5000", "4000"),
    )
    stores = parse_stores((FIXTURES / "stores_region.xml").read_bytes())
    kept = {store.store_id for store in stores if cfg.city_matches(store.city, store.city_id)}
    assert kept == {"1", "2", "55", "77", "12"}
    home = next(store for store in stores if store.store_id == "1")
    assert home.store_id_raw == "001"
    assert home.subchain_id == "1"
    assert home.name.startswith("שלי")


def test_utf16_gzip_zip_and_uppercase_tags() -> None:
    raw = (FIXTURES / "stores_fresh.xml").read_bytes()
    as_utf16 = raw.decode("utf-8").encode("utf-16")
    stores = parse_stores(as_utf16)
    assert stores[0].store_id == "3"
    assert stores[0].name == "פרשמרקט סניף ג"

    packed = gzip.compress(raw)
    assert parse_stores(packed)[0].store_id == "3"

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("PriceFull.xml", (FIXTURES / "price_3.xml").read_bytes())
    priced = parse_prices(buffer.getvalue())
    assert priced.store_id == "3"
    assert priced.items[0].price_agorot == 900
    assert priced.items[0].name == "חלב תנובה 3%"

    upper = """<?xml version="1.0" encoding="UTF-8"?>
    <ROOT><STOREID>1</STOREID><SUBCHAINID>001</SUBCHAINID>
    <ITEMS><ITEM>
      <ITEMCODE>7290000000001</ITEMCODE>
      <ITEMNAME>חלב</ITEMNAME>
      <ITEMPRICE>7.35</ITEMPRICE>
      <ITEMSTATUS>1</ITEMSTATUS>
    </ITEM></ITEMS></ROOT>
    """.encode()
    file = parse_prices(gzip.compress(upper))
    assert file.store_id == "1"
    assert file.items[0].price_agorot == 735


def test_cp1255_price_file() -> None:
    text = """<?xml version="1.0" encoding="windows-1255"?>
    <Root><StoreId>1</StoreId><Items><Item>
      <ItemCode>7290000000001</ItemCode>
      <ItemName>חלב</ItemName>
      <ItemPrice>7.35</ItemPrice>
    </Item></Items></Root>
    """
    parsed = parse_prices(text.encode("cp1255"))
    assert parsed.items[0].name == "חלב"
    assert parsed.items[0].price_agorot == 735


def test_promo_fields_and_skipped_inactive_item() -> None:
    prices = parse_prices((FIXTURES / "price_1.xml").read_bytes())
    assert [item.barcode for item in prices.items] == ["7290000000001", "7290000000002"]
    promos = parse_promos((FIXTURES / "promo_1.xml").read_bytes())
    by_id = {promo.promo_id: promo for promo in promos}
    quantity = by_id["milk-qty"]
    assert quantity.min_qty == Decimal("2")
    assert quantity.discounted_price == Decimal("15.00")
    assert quantity.barcodes == ("7290000000001",)
    assert by_id["milk-club"].club_ids == ("1",)
    assert by_id["bread-coupon"].is_coupon is True
    assert by_id["bread-threshold"].min_purchase == Decimal("100")
    assert by_id["bread-credit"].club_ids == ("2",)


def test_filename_patterns_and_listing_page() -> None:
    current = parse_remote_name("PriceFull7290027600007-001-001-20261105-030000.gz")
    assert current is not None
    assert current.kind == "pricefull"
    assert current.store_id == "1"
    assert current.subchain_id == "1"
    older = parse_remote_name("PriceFull7290027600007-001-001-20261104-030000.gz")
    assert older is not None
    assert latest_file([older, current], "pricefull", "001") == current

    stores = parse_remote_name("Stores7290027600007-000-20261105-020001.xml")
    assert stores is not None and stores.kind == "stores" and stores.store_id is None

    short = parse_remote_name("PriceFull7290058140886-031-202611050600.gz")
    assert short is not None and short.store_id == "31"

    html = (FIXTURES / "shufersal_listing.html").read_text(encoding="utf-8")
    listed = parse_shufersal_listing(html)
    assert listing_page_count(html) == 2
    chosen = latest_file(listed, "pricefull", "1")
    assert chosen is not None
    assert "20261105" in chosen.name
    assert "fixture=listing" in chosen.url
    assert latest_file(listed, "promofull", "1") is not None


def test_cerberus_directory_and_priceil_shape() -> None:
    from ilgp.cerberus import files_from_directory
    from ilgp.probes import parse_priceil_rows

    rows = [
        {
            "name": "Stores7290876100000-000-20261105-0100.xml",
            "time": "2026-11-05 01:00",
            "size": 10,
        },
        {"name": "PriceFull7290876100000-001-003-20261104-030000.gz", "size": 1},
        {"name": "PriceFull7290876100000-001-003-20261105-030000.gz", "size": 1},
        {"name": "PromoFull7290876100000-001-003-20261105-030000.gz", "size": 1},
        ["ignore", "not-a-file.txt"],
    ]
    from ilgp.cerberus import login_rejected, split_directory_rows

    base = "https://url.publishedprices.co.il"
    files = files_from_directory(rows, base)
    chosen = latest_file(files, "pricefull", "3")
    assert chosen is not None and "20261105" in chosen.name
    assert chosen.url.startswith(f"{base}/file/d/")
    stores = latest_file(files, "stores")
    assert stores is not None and stores.store_id is None
    nested = files_from_directory(
        [*rows, {"name": "Yuda", "type": "folder"}, {"name": "Go Up One Folder", "type": "up"}],
        base,
        directory="Yuda",
    )
    nested_price = latest_file(nested, "pricefull", "3")
    assert nested_price is not None
    assert nested_price.url == f"{base}/file/d/Yuda/{nested_price.name}"
    only_files, folders = split_directory_rows(
        [{"name": "Yuda", "type": "folder"}, {"name": "Go Up One Folder", "type": "up"}, rows[0]]
    )
    assert folders == ["Yuda"]
    assert len(only_files) == 1
    assert login_rejected(f"{base}/login/user")
    assert not login_rejected(f"{base}/file")
    assert parse_priceil_rows({"prices": [{"price": 7.35, "storeId": "1", "city": "תל אביב"}]})
    assert parse_priceil_rows({"unexpected": True}) is None


def test_item_type_and_unit_of_measure() -> None:
    payload = """<?xml version="1.0" encoding="UTF-8"?>
    <Root><Items><Item>
      <ItemCode>964775</ItemCode>
      <ItemType>0</ItemType>
      <ItemName>בננה</ItemName>
      <UnitOfMeasure>ק"ג</UnitOfMeasure>
      <bIsWeighted>1</bIsWeighted>
      <ItemPrice>5.90</ItemPrice>
      <ItemStatus>1</ItemStatus>
    </Item></Items></Root>
    """.encode()
    parsed = parse_prices(payload)
    item = parsed.items[0]
    assert item.item_type == "0"
    assert item.is_weighted is True
    assert item.unit_measure == 'ק"ג'
    assert item.barcode == "964775"


def test_when_parser_date_only_end_of_day() -> None:
    from ilgp.timeutil import parse_when

    end = parse_when("2026-11-05", None, end=True)
    assert end == datetime(2026, 11, 5, 23, 59, 59, tzinfo=TZ)
    start = parse_when("2026-11-05", None, end=False)
    assert start == datetime(2026, 11, 5, 0, 0, 0, tzinfo=TZ)
