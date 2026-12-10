import json
from datetime import datetime
from decimal import Decimal

from ilgp.basket import build_report, format_report
from ilgp.cli import main
from ilgp.config import AppConfig
from ilgp.db import (
    apply_price_snapshot,
    connect,
    load_branches,
    load_catalog,
    replace_promos,
    replace_stores,
)
from ilgp.match import MatchedLine, match_basket, parse_basket_text
from ilgp.models import BranchState, CatalogEntry, ItemPrice
from ilgp.parse import parse_prices, parse_promos, parse_stores
from ilgp.timeutil import TZ
from tests.conftest import FIXTURES

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)


def _load(conn, cfg: AppConfig) -> None:
    shufersal = [
        store
        for store in parse_stores((FIXTURES / "stores_basket.xml").read_bytes())
        if cfg.city_matches(store.city, store.city_id)
    ]
    fresh = [
        store
        for store in parse_stores((FIXTURES / "stores_fresh.xml").read_bytes())
        if cfg.city_matches(store.city, store.city_id)
    ]
    replace_stores(conn, cfg, "shufersal", shufersal, NOW)
    replace_stores(conn, cfg, "freshmarket", fresh, NOW)
    for chain, store_id, price_name, promo_name in (
        ("shufersal", "1", "price_1.xml", "promo_1.xml"),
        ("shufersal", "2", "price_2.xml", "promo_empty.xml"),
        ("freshmarket", "3", "price_3.xml", "promo_empty.xml"),
    ):
        priced = parse_prices((FIXTURES / price_name).read_bytes())
        apply_price_snapshot(
            conn,
            chain_key=chain,
            store_id=store_id,
            subchain_id="1",
            items=list(priced.items),
            now=NOW,
            source_file=price_name,
        )
        replace_promos(
            conn,
            chain_key=chain,
            store_id=store_id,
            subchain_id="1",
            promos=parse_promos((FIXTURES / promo_name).read_bytes()),
            now=NOW,
            source_file=promo_name,
        )


def test_two_branch_split_prefers_coverage_then_price(tmp_path, monkeypatch, capsys) -> None:
    db = tmp_path / "prices.db"
    cfg = AppConfig(db_path=db, home_chain="shufersal", home_store_id="1", home_label="My home branch")
    conn = connect(cfg)
    _load(conn, cfg)
    text = "תנובה חלב 2\n7290000000002 1\n"
    matched = match_basket(parse_basket_text(text), load_catalog(conn))
    assert matched[0].method == "name" and matched[0].barcode == "7290000000001"
    report = build_report(load_branches(conn), matched, club=True, now=NOW, home_label="My home branch")
    single = report["cheapest_single"]
    assert isinstance(single, dict)
    assert single["store_id"] == "1"
    assert single["total"] == "20.00"
    assert single["found"] == 2
    split = report["cheapest_split"]
    assert isinstance(split, dict)
    assert split["total"] == "17.00"
    assert split["beats_single"] is True
    assert split["saving"] == "3.00"
    assert split["coverage_only"] is False
    assert split["found"] == 2
    assigned = {(row["barcode"], row["store_id"], row["price"]) for row in split["assignment"]}
    assert assigned == {
        ("7290000000001", "1", "12.00"),
        ("7290000000002", "2", "5.00"),
    }
    fresh = next(row for row in report["branches"] if row["store_id"] == "3")
    assert fresh["found"] == 1
    assert fresh["missing"][0]["barcode"] == "7290000000002"
    rendered = format_report(report, home_label="My home branch")
    assert "הזול ביותר בסניף אחד" in rendered
    assert "17.00" in rendered
    assert "קופון" in rendered

    no_club = build_report(load_branches(conn), matched, club=False, now=NOW, home_label="My home branch")
    assert no_club["cheapest_single"]["total"] == "23.00"
    assert no_club["cheapest_split"]["total"] == "20.00"

    conn.close()
    monkeypatch.delenv("ILGP_DB", raising=False)
    monkeypatch.delenv("ILGP_CONFIG", raising=False)
    config = tmp_path / "ilgp.toml"
    config.write_text(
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
        ),
        encoding="utf-8",
    )
    basket = tmp_path / "basket.txt"
    basket.write_text(text, encoding="utf-8")
    code = main(["--config", str(config), "basket", str(basket), "--json", "--no-club"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["ranking"] == "promo"
    assert payload["cheapest_single"]["total"] == "23.00"
    assert payload["cheapest_split"]["total"] == "20.00"
    assert payload["lines"][0]["method"] == "name"
    assert payload["lines"][0]["name"] == "חלב תנובה 3%"


def test_split_reports_saving_and_coverage_only() -> None:
    milk = ItemPrice("7290000000001", 1000, "חלב")
    bread = ItemPrice("7290000000002", 500, "לחם")
    only_milk = BranchState(
        chain_key="shufersal",
        chain_name="שופרסל",
        store_id="1",
        subchain_id="1",
        name="סניף א",
        city="חיפה",
        address="",
        is_home=True,
        prices={milk.barcode: milk},
    )
    only_bread = BranchState(
        chain_key="shufersal",
        chain_name="שופרסל",
        store_id="2",
        subchain_id="1",
        name="סניף ב",
        city="5000",
        city_id="5000",
        address="",
        is_home=False,
        prices={bread.barcode: bread},
    )
    lines = [
        MatchedLine("חלב 1", "חלב", Decimal(1), milk.barcode, "חלב", "name"),
        MatchedLine("לחם 1", "לחם", Decimal(1), bread.barcode, "לחם", "name"),
    ]
    report = build_report([only_milk, only_bread], lines, club=False, now=NOW, home_label="")
    assert report["cheapest_single"]["store_id"] == "2"
    assert report["cheapest_single"]["total"] == "5.00"
    split = report["cheapest_split"]
    assert split["found"] == 2
    assert split["coverage_only"] is True
    assert split["saving"] == "0.00"
    assert report["branches"][0]["city"] == "תל אביב" or any(
        row["city"] == "תל אביב" for row in report["branches"]
    )
    text = format_report(report, home_label="")
    assert "הפיצול מוסיף כיסוי ואינו מוזיל את אותם הפריטים" in text


def test_branch_without_prices_is_listed_not_ranked() -> None:
    item = ItemPrice("7290000000001", 1000, "חלב")
    priced = BranchState(
        chain_key="shufersal",
        chain_name="שופרסל",
        store_id="1",
        subchain_id="1",
        name="סניף א",
        city="5000",
        city_id="5000",
        address="",
        is_home=True,
        prices={item.barcode: item},
    )
    empty = BranchState(
        chain_key="cofix",
        chain_name="קופיקס",
        store_id="12",
        subchain_id="1",
        name="סניף דוגמה",
        city="5000",
        city_id="5000",
        address="",
        is_home=False,
    )
    line = MatchedLine("חלב 1", "חלב", Decimal(1), item.barcode, "חלב", "barcode")
    report = build_report([empty, priced], [line], club=False, now=NOW, home_label="My home branch")
    assert [row["store_id"] for row in report["branches"]] == ["1"]
    assert report["branches"][0]["city"] == "תל אביב"
    assert report["no_price_data"][0]["store_id"] == "12"
    assert report["no_price_data"][0]["status"] == "no price data"
    assert report["no_price_data"][0]["city"] == "תל אביב"
    assert "no price data:" in format_report(report, home_label="My home branch")


def test_short_code_prices_each_chains_own_item() -> None:
    shufersal = BranchState(
        chain_key="shufersal",
        chain_name="שופרסל",
        store_id="1",
        subchain_id="1",
        name="סניף א",
        city="תל אביב",
        address="",
        is_home=True,
        prices={"0000000964775": ItemPrice("0000000964775", 590, "בננה ארוזה", item_type="1")},
    )
    rami = BranchState(
        chain_key="rami_levy",
        chain_name="רמי לוי",
        store_id="4",
        subchain_id="1",
        name="סניף דוגמה",
        city="תל אביב",
        address="",
        is_home=False,
        prices={"964775": ItemPrice("964775", 490, "בננה", item_type="0", is_weighted=True)},
    )
    catalog = [
        CatalogEntry("0000000964775", "בננה ארוזה", chain_key="shufersal", item_type="1"),
        CatalogEntry("964775", "בננה", chain_key="rami_levy", item_type="0", is_weighted=True),
    ]
    matched = match_basket(parse_basket_text("964775 1\n"), catalog)
    assert matched[0].method == "barcode"
    report = build_report([shufersal, rami], matched, club=False, now=NOW, home_label="")
    by_store = {row["store_id"]: row for row in report["branches"]}
    assert by_store["1"]["lines"][0]["name"] == "בננה ארוזה"
    assert by_store["1"]["promo"] == "5.90"
    assert by_store["4"]["lines"][0]["name"] == "בננה"
    assert by_store["4"]["promo"] == "4.90"


def test_missing_price_does_not_invent_a_store() -> None:
    only = BranchState(
        chain_key="shufersal",
        chain_name="שופרסל",
        store_id="99",
        subchain_id="1",
        name="ריק",
        city="תל אביב",
        address="",
        is_home=False,
        prices={"111": ItemPrice("111", 100, "אחר")},
    )
    line = MatchedLine("x 1", "x", Decimal(1), "7290000000001", "חלב", "barcode")
    report = build_report([only], [line], club=False, now=NOW, home_label="")
    assert report["cheapest_single"] is None
