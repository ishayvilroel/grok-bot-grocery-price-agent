"""Per-branch name resolution and Shufersal short-code expansion."""

from datetime import datetime

from ilgp.barcodes import internal_7290000
from ilgp.basket import build_report, format_report
from ilgp.match import match_basket, name_similarity, parse_basket_text
from ilgp.models import BranchState, CatalogEntry, ItemPrice
from ilgp.timeutil import TZ

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)


def _branch(chain: str, chain_name: str, store_id: str, prices: dict[str, ItemPrice]) -> BranchState:
    return BranchState(
        chain_key=chain,
        chain_name=chain_name,
        store_id=store_id,
        subchain_id="1",
        name=store_id,
        city="תל אביב",
        address="",
        is_home=store_id == "1",
        prices=prices,
    )


def test_whole_hebrew_words_reject_character_lookalikes() -> None:
    tiv = _branch(
        "tiv_taam",
        "טיב טעם",
        "88",
        {"4412807": ItemPrice("4412807", 1500, "מלון")},
    )
    shufersal = _branch(
        "shufersal",
        "שופרסל",
        "1",
        {
            "7290000000046": ItemPrice("7290000000046", 890, "מלפפון"),
            "7290000964775": ItemPrice("7290000964775", 1290, "בננה", is_weighted=True, unit_measure='ק"ג'),
            "7290000001111": ItemPrice("7290000001111", 500, "חטיף קורני פרי בננה"),
        },
    )
    catalog = [
        CatalogEntry("4412807", "מלון", chain_key="tiv_taam"),
        CatalogEntry("7290000000046", "מלפפון", chain_key="shufersal"),
        CatalogEntry("7290000964775", "בננה", chain_key="shufersal", is_weighted=True, unit_measure='ק"ג'),
        CatalogEntry("7290000001111", "חטיף קורני פרי בננה", chain_key="shufersal"),
    ]
    assert name_similarity("מלפפון", "מלון") == 0
    matched = match_basket(parse_basket_text("מלפפון 1\nבננה 1\n"), catalog)
    assert matched[0].method == "name"
    assert matched[0].barcode == "7290000000046"
    assert matched[0].name == "מלפפון"
    assert matched[1].barcode == "7290000964775"
    assert matched[1].name == "בננה"
    report = build_report([tiv, shufersal], matched, club=False, now=NOW, home_label="")
    by_store = {row["store_id"]: row for row in report["branches"]}
    tiv_lines = {line["query"]: line for line in by_store["88"]["lines"]}
    assert tiv_lines["מלפפון"]["missing"] is True
    assert tiv_lines["מלפפון"]["barcode"] != "4412807"
    shu = {line["query"]: line for line in by_store["1"]["lines"]}
    assert shu["מלפפון"]["missing"] is False
    assert shu["מלפפון"]["barcode"] == "7290000000046"
    assert shu["מלפפון"]["name"] == "מלפפון"
    assert shu["בננה"]["missing"] is False
    assert shu["בננה"]["barcode"] == "7290000964775"
    assert shu["בננה"]["name"] == "בננה"
    assert shu["בננה"]["name"] != "חטיף קורני פרי בננה"


def test_produce_names_resolve_inside_each_branch() -> None:
    shufersal = _branch(
        "shufersal",
        "שופרסל",
        "1",
        {
            "7290000964775": ItemPrice("7290000964775", 1290, "בננה"),
            "7290000000046": ItemPrice("7290000000046", 890, "מלפפון"),
            "7290000001111": ItemPrice("7290000001111", 500, "חטיף קורני פרי בננה"),
        },
    )
    rami = _branch(
        "rami_levy",
        "רמי לוי",
        "4",
        {"7290000000134": ItemPrice("7290000000134", 990, "בננה")},
    )
    dor = _branch(
        "dor_alon",
        "דור אלון",
        "5",
        {"40363": ItemPrice("40363", 700, "מלפפון", item_type="0")},
    )
    catalog = [
        CatalogEntry("7290000000134", "בננה", chain_key="rami_levy"),
        CatalogEntry("7290000964775", "בננה", chain_key="shufersal"),
        CatalogEntry("7290000001111", "חטיף קורני פרי בננה", chain_key="shufersal"),
        CatalogEntry("40363", "מלפפון", chain_key="dor_alon", item_type="0"),
        CatalogEntry("7290000000046", "מלפפון", chain_key="shufersal"),
    ]
    matched = match_basket(parse_basket_text("בננה 1\nמלפפון 1\n"), catalog)
    assert matched[0].method == "name"
    assert matched[0].barcode == "7290000000134"
    assert matched[1].barcode == "40363"
    report = build_report([shufersal, rami, dor], matched, club=False, now=NOW, home_label="")
    by_store = {row["store_id"]: row for row in report["branches"]}

    shu = {line["query"]: line for line in by_store["1"]["lines"]}
    assert shu["בננה"]["missing"] is False
    assert shu["בננה"]["barcode"] == "7290000964775"
    assert shu["בננה"]["name"] == "בננה"
    assert shu["בננה"]["promo"] == "12.90"
    assert shu["מלפפון"]["missing"] is False
    assert shu["מלפפון"]["barcode"] == "7290000000046"
    assert shu["מלפפון"]["promo"] == "8.90"
    assert by_store["1"]["found"] == 2
    assert by_store["1"]["missing"] == []
    assert by_store["1"]["promo"] == "21.80"

    rami_lines = {line["query"]: line for line in by_store["4"]["lines"]}
    assert rami_lines["בננה"]["barcode"] == "7290000000134"
    assert rami_lines["בננה"]["missing"] is False
    assert rami_lines["מלפפון"]["missing"] is True
    assert by_store["4"]["found"] == 1

    dor_lines = {line["query"]: line for line in by_store["5"]["lines"]}
    assert dor_lines["מלפפון"]["barcode"] == "40363"
    assert dor_lines["מלפפון"]["missing"] is False
    assert dor_lines["בננה"]["missing"] is True
    assert by_store["5"]["found"] == 1

    text = format_report(report, home_label="")
    assert "בננה → בננה (7290000964775)" in text
    assert "מלפפון → מלפפון (7290000000046)" in text


def test_close_names_are_ambiguous_per_branch() -> None:
    mixed = _branch(
        "shufersal",
        "שופרסל",
        "1",
        {
            "111": ItemPrice("111", 1000, "בננה אורגנית", is_weighted=True, item_type="0"),
            "222": ItemPrice("222", 1100, "בננה גדולה", is_weighted=True, item_type="0"),
            "333": ItemPrice("333", 900, "בננה בייבי", is_weighted=True, item_type="0"),
        },
    )
    clear = _branch(
        "rami_levy",
        "רמי לוי",
        "4",
        {"444": ItemPrice("444", 800, "בננה", is_weighted=True, item_type="0")},
    )
    catalog = [
        CatalogEntry("111", "בננה אורגנית", chain_key="shufersal", is_weighted=True, item_type="0"),
        CatalogEntry("222", "בננה גדולה", chain_key="shufersal", is_weighted=True, item_type="0"),
        CatalogEntry("333", "בננה בייבי", chain_key="shufersal", is_weighted=True, item_type="0"),
        CatalogEntry("444", "בננה", chain_key="rami_levy", is_weighted=True, item_type="0"),
    ]
    matched = match_basket(parse_basket_text("בננה 1\n"), catalog)
    report = build_report([mixed, clear], matched, club=False, now=NOW, home_label="")
    by_store = {row["store_id"]: row for row in report["branches"]}
    vague = by_store["1"]["lines"][0]
    assert vague["ambiguous"] is True
    assert vague["missing"] is False
    assert vague["barcode"] is None
    assert by_store["1"]["found"] == 0
    assert by_store["1"]["missing"] == []
    assert by_store["1"]["promo"] == "0.00"
    names = [cand["name"] for cand in vague["candidates"]]
    assert names == ["בננה אורגנית", "בננה גדולה", "בננה בייבי"] or set(names) == {
        "בננה אורגנית",
        "בננה גדולה",
        "בננה בייבי",
    }
    assert len(vague["candidates"]) == 3
    assert all(cand["score"] < 100 for cand in vague["candidates"])
    chosen = by_store["4"]["lines"][0]
    assert chosen["missing"] is False
    assert chosen["ambiguous"] is False
    assert chosen["barcode"] == "444"
    assert chosen["promo"] == "8.00"
    text = format_report(report, home_label="")
    assert "לא חד-משמעי: בננה" in text
    assert "בננה אורגנית (111)" in text
    assert "בננה גדולה (222)" in text
    assert "בננה בייבי (333)" in text


def test_catalog_ambiguous_name_still_prices_each_clear_branch() -> None:
    organic = _branch(
        "shufersal",
        "שופרסל",
        "1",
        {"111": ItemPrice("111", 1000, "בננה אורגנית", is_weighted=True, item_type="0")},
    )
    large = _branch(
        "rami_levy",
        "רמי לוי",
        "4",
        {"222": ItemPrice("222", 900, "בננה גדולה", is_weighted=True, item_type="0")},
    )
    catalog = [
        CatalogEntry("111", "בננה אורגנית", chain_key="shufersal", is_weighted=True, item_type="0"),
        CatalogEntry("222", "בננה גדולה", chain_key="rami_levy", is_weighted=True, item_type="0"),
    ]
    matched = match_basket(parse_basket_text("בננה 1\n"), catalog)
    assert matched[0].method == "ambiguous"
    assert matched[0].barcode is None
    report = build_report([organic, large], matched, club=False, now=NOW, home_label="")
    by_store = {row["store_id"]: row for row in report["branches"]}
    assert by_store["1"]["lines"][0]["barcode"] == "111"
    assert by_store["1"]["lines"][0]["missing"] is False
    assert by_store["1"]["found"] == 1
    assert by_store["4"]["lines"][0]["barcode"] == "222"
    assert by_store["4"]["found"] == 1


def test_short_code_964775_matches_shufersal_7290000964775() -> None:
    assert internal_7290000("964775") == "7290000964775"
    banana = ItemPrice("7290000964775", 1290, "בננה")
    shufersal = _branch("shufersal", "שופרסל", "1", {banana.barcode: banana})
    other_chain = _branch(
        "freshmarket",
        "פרשמרקט",
        "5",
        {"7290000964775": ItemPrice("7290000964775", 1190, "בננה")},
    )
    suffix_only = _branch(
        "yohananof",
        "יוחננוף",
        "9",
        {"5000000964775": ItemPrice("5000000964775", 1000, "בננה")},
    )
    not_unique = _branch(
        "osher_ad",
        "אושר עד",
        "3",
        {
            "5000000964775": ItemPrice("5000000964775", 1000, "בננה"),
            "5111110964775": ItemPrice("5111110964775", 1100, "בננה אחרת"),
        },
    )
    catalog = [
        CatalogEntry("7290000964775", "בננה", chain_key="shufersal"),
        CatalogEntry("7290000964775", "בננה", chain_key="freshmarket"),
        CatalogEntry("5000000964775", "בננה", chain_key="yohananof"),
        CatalogEntry("5000000964775", "בננה", chain_key="osher_ad"),
        CatalogEntry("5111110964775", "בננה אחרת", chain_key="osher_ad"),
    ]
    matched = match_basket(parse_basket_text("964775 1\n"), catalog)
    assert matched[0].method == "barcode"
    assert matched[0].barcode == "7290000964775"
    report = build_report(
        [shufersal, other_chain, suffix_only, not_unique],
        matched,
        club=False,
        now=NOW,
        home_label="",
    )
    by_store = {row["store_id"]: row for row in report["branches"]}
    shu = by_store["1"]["lines"][0]
    assert shu["barcode"] == "7290000964775"
    assert shu["name"] == "בננה"
    assert shu["missing"] is False
    assert shu["promo"] == "12.90"
    assert by_store["1"]["promo"] == "12.90"
    assert by_store["5"]["lines"][0]["barcode"] == "7290000964775"
    assert by_store["5"]["lines"][0]["promo"] == "11.90"
    assert by_store["9"]["lines"][0]["barcode"] == "5000000964775"
    assert by_store["9"]["lines"][0]["missing"] is False
    assert by_store["3"]["lines"][0]["missing"] is True
    assert by_store["3"]["found"] == 0
