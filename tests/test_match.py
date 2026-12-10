from decimal import Decimal

from ilgp.match import match_basket, parse_basket_text
from ilgp.models import CatalogEntry

CATALOG = [
    CatalogEntry("7290000000001", "חלב תנובה 3%", "תנובה", "shufersal", "1"),
    CatalogEntry("7290000000001", "חלב תנובה 3%", "תנובה", "freshmarket", "3"),
    CatalogEntry("7290000000002", "לחם אחיד פרוס", "אנג'ל", "shufersal", "1"),
    CatalogEntry("7290000000003", "חלב טרה 1%", "טרה", "shufersal", "1"),
]


def test_barcode_then_fuzzy_hebrew_name() -> None:
    lines = parse_basket_text(
        """
        # comment
        7290000000001 2
        תנובה חלב 1
        לחם אחיד 3
        """
    )
    assert lines[0].qty == Decimal(2)
    matched = match_basket(lines, CATALOG)
    assert matched[0].method == "barcode"
    assert matched[0].barcode == "7290000000001"
    assert matched[0].name == "חלב תנובה 3%"
    assert matched[1].method == "name"
    assert matched[1].barcode == "7290000000001"
    assert "תנובה" in matched[1].name
    assert matched[2].method == "name"
    assert matched[2].barcode == "7290000000002"


def test_unknown_name_is_unmatched() -> None:
    lines = parse_basket_text("שוקולד בלגי נדיר 1\n")
    matched = match_basket(lines, CATALOG)
    assert matched[0].method == "unmatched"
    assert matched[0].barcode is None


def test_produce_name_is_not_a_perfect_substring_match() -> None:
    from ilgp.match import name_similarity

    catalog = [
        CatalogEntry(
            "1111",
            "בננה",
            chain_key="shufersal",
            is_weighted=True,
            unit_measure='ק"ג',
            item_type="0",
        ),
        CatalogEntry("7290000001111", "חטיף קורני פרי בננה", chain_key="shufersal", item_type="1"),
        CatalogEntry(
            "2222",
            "מלפפון",
            chain_key="shufersal",
            is_weighted=True,
            unit_qty="קילוגרמים",
            item_type="0",
        ),
        CatalogEntry("7290000002222", "מלפפון סבא בחומץ", chain_key="shufersal", item_type="1"),
        CatalogEntry("7290000003333", "בננה", chain_key="shufersal", item_type="1"),
    ]
    snack = name_similarity("בננה", "חטיף קורני פרי בננה")
    pickle = name_similarity("מלפפון", "מלפפון סבא בחומץ")
    assert snack < 80
    assert snack != 100
    assert pickle < 100
    matched = match_basket(parse_basket_text("בננה 1\nמלפפון 1\n"), catalog)
    assert matched[0].method == "name"
    assert matched[0].barcode == "1111"
    assert matched[0].score == 100
    assert matched[1].barcode == "2222"
    assert matched[1].name == "מלפפון"
    assert matched[1].score == 100


def test_close_produce_names_are_ambiguous() -> None:
    catalog = [
        CatalogEntry("111", "בננה אורגנית", is_weighted=True, item_type="0"),
        CatalogEntry("222", "בננה גדולה", is_weighted=True, item_type="0"),
    ]
    matched = match_basket(parse_basket_text("בננה 2\n"), catalog)
    assert matched[0].method == "ambiguous"
    assert matched[0].barcode is None
    assert len(matched[0].candidates) == 2
    names = {cand.name for cand in matched[0].candidates}
    assert names == {"בננה אורגנית", "בננה גדולה"}
    assert all(cand.score < 100 for cand in matched[0].candidates)


def test_short_plu_matches_ean_padding_and_internal_codes() -> None:
    catalog = [
        CatalogEntry("0000000964775", "בננה ארוזה", chain_key="shufersal", item_type="1"),
        CatalogEntry("00964776", "עגבניה", chain_key="shufersal", item_type="1"),
        CatalogEntry("964777", "בננה", chain_key="shufersal", item_type="0", is_weighted=True),
        CatalogEntry("964777", "מלפפון", chain_key="rami_levy", item_type="0", is_weighted=True),
    ]
    lines = parse_basket_text("964775 1\n964776 1\n964777 1\n1234 1\n")
    matched = match_basket(lines, catalog)
    assert matched[0].method == "barcode"
    assert matched[0].barcode == "0000000964775"
    assert matched[0].name == "בננה ארוזה"
    assert matched[1].method == "barcode"
    assert matched[1].barcode == "00964776"
    assert matched[2].method == "barcode"
    assert matched[2].barcode == "964777"
    assert matched[2].name == ""
    assert matched[2].ambiguous is True
    assert {cand.name for cand in matched[2].candidates} == {"בננה", "מלפפון"}
    assert matched[3].method == "unmatched"
