import unicodedata
from datetime import UTC, datetime, timedelta

import pytest

from ilgp.evidence import EvidenceRow
from ilgp.off import empty_nutrition
from ilgp.resolve import (
    ALLERGEN_TAGS,
    RESOLVER_VERSION,
    TRUST_RANK,
    empty_allergens,
    resolve_evidence,
)
from ilgp.sanitize import clean_text

NOW = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
GTIN = "07290000000107"
VERIFIED = {"source": "manual", "verification": "owner_verified", "origin": "package_label"}
UNVERIFIED = {"source": "manual", "verification": "unverified", "origin": "package_label"}


def stamp(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(row_id: int, *, source: str = "off", days_ago: float = 1, **kw) -> EvidenceRow:
    defaults = {
        "subject_kind": "gtin",
        "subject_key": GTIN,
        "source": source,
        "origin": "off_api_v3" if source == "off" else "package_label",
        "verification": "community" if source == "off" else "owner_verified",
        "outcome": "found",
        "observed_at": stamp(days_ago),
        "recorded_at": stamp(days_ago),
        "retracted": False,
    }
    defaults.update(kw)
    return EvidenceRow(id=row_id, **defaults)


def manual(row_id: int, *, verified: bool = True, days_ago: float = 1, **kw) -> EvidenceRow:
    base = dict(VERIFIED if verified else UNVERIFIED)
    if verified:
        base.setdefault("recorded_by", "owner")
    base.update(kw)
    return row(row_id, days_ago=days_ago, **base)


def tags(entries):
    return [e["tag"] for e in entries]


def src(evidence_id, source="off", verification="community"):
    return {"evidence_id": evidence_id, "source": source, "verification": verification}


def test_constants():
    assert RESOLVER_VERSION == "1"
    assert TRUST_RANK == {
        ("manual", "owner_verified"): 3,
        ("off", "community"): 2,
        ("sekershook", "unverified"): 0,
        ("manual", "unverified"): 1,
    }
    assert ALLERGEN_TAGS == (
        "milk",
        "gluten",
        "eggs",
        "nuts",
        "peanuts",
        "soybeans",
        "sesame-seeds",
        "fish",
        "crustaceans",
        "molluscs",
        "celery",
        "mustard",
        "lupin",
        "sulphur-dioxide-and-sulphites",
    )
    assert empty_allergens() == {"status": "unknown", "contains": [], "may_contain": [], "free_from": []}
    first = empty_allergens()
    first["contains"].append("x")
    assert empty_allergens()["contains"] == []


def test_off_only_found():
    off = row(
        41,
        product_name="חלב טרי 3%",
        brand="תנובה",
        ingredients_text="חלב מפוסטר",
        ingredients_lang="he",
        contains=("milk", "gluten"),
        may_contain=("nuts", "milk", "soybeans"),
        nutrition={"energy_kcal": 60.0, "proteins": 3.2},
        source_url=f"https://world.openfoodfacts.org/product/{GTIN}",
        source_revision="17",
    )
    result = resolve_evidence([off], now=NOW)

    assert set(result) == {
        "status",
        "product",
        "ingredients",
        "allergens",
        "nutrition_per_100g",
        "conflicts",
        "warnings",
        "evidence",
    }
    assert result["status"] == "resolved"
    assert result["product"] == {"name": "חלב טרי 3%", "brand": "תנובה"}
    assert result["ingredients"] == {
        "text": "חלב מפוסטר",
        "lang": "he",
        "evidence_id": 41,
        "source": "off",
        "verification": "community",
    }
    allergens = result["allergens"]
    assert allergens["status"] == "declared"
    assert tags(allergens["contains"]) == ["milk", "gluten"]
    assert tags(allergens["may_contain"]) == ["nuts", "soybeans"]
    assert allergens["free_from"] == []
    assert allergens["contains"][0] == {"tag": "milk", "label_he": "חלב", "sources": [src(41)]}
    assert allergens["may_contain"][1] == {"tag": "soybeans", "label_he": "סויה", "sources": [src(41)]}
    expected_nutrition = empty_nutrition()
    expected_nutrition.update({"energy_kcal": 60.0, "proteins": 3.2})
    assert result["nutrition_per_100g"] == expected_nutrition
    assert result["conflicts"] == []
    assert result["warnings"] == ["single_source"]
    assert result["evidence"] == [
        {
            "id": 41,
            "source": "off",
            "origin": "off_api_v3",
            "verification": "community",
            "outcome": "found",
            "observed_at": stamp(1),
            "source_url": f"https://world.openfoodfacts.org/product/{GTIN}",
            "revision": "17",
        }
    ]


@pytest.mark.parametrize(
    ("contains", "may_contain"),
    [(None, None), ((), ()), (("none",), ("none",)), (None, ()), (("none",), None)],
)
def test_empty_null_or_none_tags_are_unknown(contains, may_contain):
    off = row(1, ingredients_text="Water", ingredients_lang="en", contains=contains, may_contain=may_contain)
    result = resolve_evidence([off], now=NOW)
    assert result["status"] == "resolved"
    assert result["allergens"] == empty_allergens()
    assert "unmapped_allergen_tags" not in result["warnings"]


def test_unmapped_tag_kept_and_suppresses_free_from():
    off = row(10, contains=("he:שומשום",), may_contain=("en:unknown-thing",))
    claim = manual(
        11,
        free_from=("sesame-seeds", "milk"),
        free_from_quote="ללא שומשום, ללא חלב",
        origin="supplier_doc",
    )
    # Control: without the unmapped OFF tag the verified free_from claims are emitted.
    alone = resolve_evidence([claim], now=NOW)
    assert tags(alone["allergens"]["free_from"]) == ["sesame-seeds", "milk"]
    assert alone["allergens"]["free_from"][0] == {
        "tag": "sesame-seeds",
        "label_he": "שומשום",
        "sources": [src(11, "manual", "owner_verified")],
        "quote": "ללא שומשום, ללא חלב",
    }

    result = resolve_evidence([off, claim], now=NOW)
    allergens = result["allergens"]
    assert allergens["contains"] == [{"tag": "he:שומשום", "label_he": None, "sources": [src(10)]}]
    assert allergens["may_contain"] == [{"tag": "en:unknown-thing", "label_he": None, "sources": [src(10)]}]
    assert allergens["free_from"] == []
    assert allergens["status"] == "declared"
    assert "unmapped_allergen_tags" in result["warnings"]
    allergen_conflicts = [c for c in result["conflicts"] if c["field"] == "allergen"]
    assert [c["tag"] for c in allergen_conflicts] == ["sesame-seeds", "milk"]
    assert {c["reason"] for c in allergen_conflicts} == {"unmapped_positive_tag"}
    claims = allergen_conflicts[0]["claims"]
    assert {"evidence_id": 11, "claim": "free_from"} in claims
    assert any(c["evidence_id"] == 10 and c.get("tag") == "he:שומשום" for c in claims)


def test_all_manual_rows_stay_current():
    rows = [
        row(1, days_ago=20, contains=("celery",)),
        row(2, days_ago=5, contains=("gluten",)),
        manual(3, days_ago=30, contains=("eggs",)),
        manual(4, days_ago=10, contains=("milk",)),
        manual(5, verified=False, days_ago=2, contains=("peanuts",)),
    ]
    result = resolve_evidence(rows, now=NOW)
    assert sorted(e["id"] for e in result["evidence"]) == [2, 3, 4, 5]
    # Walk order: trust desc, then observed_at desc.
    assert tags(result["allergens"]["contains"]) == ["milk", "eggs", "gluten", "peanuts"]
    assert "single_source" not in result["warnings"]
    assert result["status"] == "no_ingredients"


def test_successive_partial_manual_entries_keep_positive_claims():
    contains_only = manual(1, days_ago=10, contains=("milk",))
    text_only = manual(2, days_ago=2, ingredients_text="חלב, סוכר", ingredients_lang="he")
    result = resolve_evidence([contains_only, text_only], now=NOW)
    assert result["status"] == "resolved"
    assert result["ingredients"]["evidence_id"] == 2
    assert result["allergens"]["contains"] == [
        {"tag": "milk", "label_he": "חלב", "sources": [src(1, "manual", "owner_verified")]}
    ]
    assert result["conflicts"] == []
    assert "contains_unverified_claims" not in result["warnings"]


def test_unverified_manual_never_displaces_off_but_claims_shown_with_warning():
    off = row(10, days_ago=20, ingredients_text="Sugar, cocoa", ingredients_lang="en", contains=("milk",))
    note = manual(
        11,
        verified=False,
        days_ago=1,
        ingredients_text="Sugar",
        ingredients_lang="en",
        contains=("peanuts",),
        may_contain=("milk",),
    )
    result = resolve_evidence([off, note], now=NOW)
    assert result["ingredients"]["evidence_id"] == 10
    assert result["ingredients"]["text"] == "Sugar, cocoa"
    assert result["allergens"]["contains"] == [
        {"tag": "milk", "label_he": "חלב", "sources": [src(10)]},
        {"tag": "peanuts", "label_he": "בוטנים", "sources": [src(11, "manual", "unverified")]},
    ]
    assert result["allergens"]["may_contain"] == []
    assert "contains_unverified_claims" in result["warnings"]
    assert result["conflicts"] == [
        {"field": "ingredients_text", "evidence_ids": [10, 11], "kept_evidence_id": 10}
    ]

    # Only OFF claims: no unverified warning.
    assert "contains_unverified_claims" not in resolve_evidence([off], now=NOW)["warnings"]
    # An unverified declaration on its own is flagged even without allergen claims.
    lone = manual(12, verified=False, ingredients_text="Sugar", ingredients_lang="en")
    lone_result = resolve_evidence([lone], now=NOW)
    assert lone_result["ingredients"]["verification"] == "unverified"
    assert "contains_unverified_claims" in lone_result["warnings"]


def test_verified_manual_wins_declaration_conflict_listed():
    label = manual(5, days_ago=30, ingredients_text="Milk, sugar, salt", ingredients_lang="en")
    off = row(10, days_ago=1, ingredients_text="Milk, sugar", ingredients_lang="en")
    same_normalized = manual(
        6, verified=False, days_ago=3, ingredients_text="  milk,  SUGAR, salt. ", ingredients_lang="en"
    )
    other_lang = manual(7, verified=False, days_ago=3, ingredients_text="חלב", ingredients_lang="he")
    result = resolve_evidence([off, label, same_normalized, other_lang], now=NOW)
    assert result["ingredients"] == {
        "text": "Milk, sugar, salt",
        "lang": "en",
        "evidence_id": 5,
        "source": "manual",
        "verification": "owner_verified",
    }
    assert result["conflicts"] == [
        {"field": "ingredients_text", "evidence_ids": [5, 10], "kept_evidence_id": 5}
    ]


def test_free_from_suppressed_by_positive_claim_from_any_trust():
    claim = manual(1, days_ago=5, free_from=("milk", "eggs"), free_from_quote="ללא חלב וביצים")
    weak = manual(2, verified=False, days_ago=1, may_contain=("milk",))
    result = resolve_evidence([claim, weak], now=NOW)
    allergens = result["allergens"]
    assert allergens["free_from"] == [
        {
            "tag": "eggs",
            "label_he": "ביצים",
            "sources": [src(1, "manual", "owner_verified")],
            "quote": "ללא חלב וביצים",
        }
    ]
    assert tags(allergens["may_contain"]) == ["milk"]
    assert result["conflicts"] == [
        {
            "field": "allergen",
            "tag": "milk",
            "reason": "positive_claim",
            "claims": [{"evidence_id": 1, "claim": "free_from"}, {"evidence_id": 2, "claim": "may_contain"}],
        }
    ]

    off = row(3, contains=("eggs",))
    both = resolve_evidence([claim, off], now=NOW)
    assert tags(both["allergens"]["free_from"]) == ["milk"]
    assert [(c["tag"], c["reason"]) for c in both["conflicts"]] == [("eggs", "positive_claim")]


def test_found_to_empty_transition_uses_latest_off_snapshot():
    old = row(
        1,
        days_ago=20,
        product_name="Old",
        ingredients_text="Milk",
        ingredients_lang="en",
        contains=("milk",),
        nutrition={"fat": 3.0},
    )
    new = row(2, days_ago=2, outcome="found_no_ingredients", product_name="New", nutrition={"fat": 1.0})
    result = resolve_evidence([new, old], now=NOW)
    assert result["status"] == "no_ingredients"
    assert result["ingredients"] is None
    assert result["allergens"] == empty_allergens()
    assert result["product"] == {"name": "New", "brand": None}
    assert result["nutrition_per_100g"]["fat"] == 1.0
    assert [e["id"] for e in result["evidence"]] == [2]


def test_mismatch_and_retracted_ignored():
    good = row(1, days_ago=10, ingredients_text="Water", ingredients_lang="en", contains=("fish",))
    mismatch = row(
        2,
        days_ago=5,
        outcome="code_mismatch",
        ingredients_text="Peanut butter",
        ingredients_lang="en",
        contains=("peanuts",),
        returned_code="7290000000999",
    )
    unverified_code = row(
        3,
        days_ago=3,
        outcome="code_unverified",
        ingredients_text="Sesame",
        ingredients_lang="en",
        contains=("sesame-seeds",),
    )
    retracted = manual(
        4, days_ago=1, ingredients_text="Eggs", ingredients_lang="en", contains=("eggs",), retracted=True
    )
    result = resolve_evidence([good, mismatch, unverified_code, retracted], now=NOW)
    assert result["ingredients"]["evidence_id"] == 1
    assert tags(result["allergens"]["contains"]) == ["fish"]
    assert "source_code_mismatch" in result["warnings"]
    assert "single_source" in result["warnings"]
    assert sorted(e["id"] for e in result["evidence"]) == [1, 2]
    assert {e["id"]: e["outcome"] for e in result["evidence"]}[2] == "code_mismatch"
    assert "source_code_mismatch" not in resolve_evidence([good], now=NOW)["warnings"]


def test_retracting_newest_manual_revives_older():
    older = manual(1, days_ago=10, ingredients_text="Milk", ingredients_lang="en", contains=("milk",))
    newer = manual(2, days_ago=1, ingredients_text="Eggs", ingredients_lang="en", contains=("eggs",))
    live = resolve_evidence([older, newer], now=NOW)
    assert live["ingredients"]["evidence_id"] == 2
    assert tags(live["allergens"]["contains"]) == ["eggs", "milk"]

    newer_retracted = manual(
        2, days_ago=1, ingredients_text="Eggs", ingredients_lang="en", contains=("eggs",), retracted=True
    )
    revived = resolve_evidence([older, newer_retracted], now=NOW)
    assert revived["ingredients"]["evidence_id"] == 1
    assert revived["ingredients"]["text"] == "Milk"
    assert tags(revived["allergens"]["contains"]) == ["milk"]
    assert [e["id"] for e in revived["evidence"]] == [1]
    assert revived["conflicts"] == []


@pytest.mark.parametrize(
    ("rows", "status"),
    [
        ([], "unresolved"),
        ([row(1, outcome="not_found")], "not_found"),
        ([row(1, outcome="found_no_ingredients")], "no_ingredients"),
        ([row(1, ingredients_text="Water", ingredients_lang="en")], "resolved"),
        ([manual(1, contains=("milk",))], "no_ingredients"),
        ([row(1, outcome="not_found"), manual(2, contains=("milk",))], "no_ingredients"),
        (
            [row(1, outcome="not_found"), manual(2, ingredients_text="Milk", ingredients_lang="en")],
            "resolved",
        ),
        ([manual(1, ingredients_text="Milk", ingredients_lang="en", retracted=True)], "unresolved"),
        ([row(1, outcome="code_mismatch", ingredients_text="Milk", ingredients_lang="en")], "unresolved"),
        ([row(1, outcome="code_unverified")], "unresolved"),
    ],
)
def test_status_values(rows, status):
    result = resolve_evidence(rows, now=NOW)
    assert result["status"] == status
    if status != "resolved":
        assert result["ingredients"] is None
    if status in ("unresolved", "not_found"):
        assert result["allergens"] == empty_allergens()
        assert result["product"] == {"name": None, "brand": None}
    if status == "unresolved":
        assert result["nutrition_per_100g"] is None


def test_stale_flag():
    def stale(*rows):
        return "stale_evidence" in resolve_evidence(list(rows), now=NOW)["warnings"]

    assert stale(row(1, days_ago=31))
    assert not stale(row(1, days_ago=29))
    assert stale(row(1, days_ago=30))  # strict <: exactly 30 days is stale
    assert stale(row(1, days_ago=8, outcome="not_found"))
    assert not stale(row(1, days_ago=6, outcome="not_found"))
    assert stale(row(1, days_ago=10, outcome="found_no_ingredients")) is False
    # Only the current OFF row counts; old manual evidence never goes stale.
    assert not stale(manual(1, days_ago=400, contains=("milk",)))
    assert not stale(row(1, days_ago=40), row(2, days_ago=2))


def test_language_mismatch_warning():
    def warnings(text, lang):
        return resolve_evidence([row(1, ingredients_text=text, ingredients_lang=lang)], now=NOW)["warnings"]

    assert "ingredients_language_mismatch" in warnings("Pasteurized milk", "he")
    assert "ingredients_language_mismatch" not in warnings("חלב מפוסטר", "he")
    assert "ingredients_language_mismatch" not in warnings("Pasteurized milk", "en")
    assert "ingredients_language_mismatch" not in warnings("Pasteurized milk", "generic")
    assert warnings("Pasteurized milk", "he") == ["single_source", "ingredients_language_mismatch"]


def test_source_text_truncated_warning():
    def warnings(note):
        off = row(1, ingredients_text="Water", ingredients_lang="en", note=note)
        return resolve_evidence([off], now=NOW)["warnings"]

    assert "source_text_truncated" in warnings("source_text_truncated")
    assert "source_text_truncated" in warnings("x; source_text_truncated")
    assert "source_text_truncated" not in warnings(None)


def _strings(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def test_output_strings_resanitized():
    off = row(
        7,
        product_name="‮Evil\x1b[31m <b>Name</b>",
        brand="Br​and",
        ingredients_text="Milk​,\n<script>alert(1)</script> sugar",
        ingredients_lang="en‎",
        contains=("mi‮lk", "he:⁦שומשום⁩"),
        source_url="https://example.org/\x07p",
        source_revision="1‏7",
    )
    other = manual(
        8,
        ingredients_text="Water\x00",
        ingredients_lang="en",
        free_from=("eggs‍",),
        free_from_quote="<i>ללא</i>‫ ביצים",
    )
    result = resolve_evidence([off, other], now=NOW)
    for s in _strings(result):
        assert clean_text(s) == s, repr(s)
        assert not any(unicodedata.category(ch) in ("Cc", "Cf") for ch in s), repr(s)
        assert "<" not in s, repr(s)
    assert result["product"] == {"name": "Evil[31m Name", "brand": "Brand"}
    assert result["ingredients"]["text"] == "Water"
    assert tags(result["allergens"]["contains"]) == ["milk", "he:שומשום"]
    assert result["allergens"]["contains"][0]["label_he"] == "חלב"
    by_id = {e["id"]: e for e in result["evidence"]}
    assert by_id[7]["source_url"] == "https://example.org/p"
    assert by_id[7]["revision"] == "17"
    # Unmapped tag suppresses free_from; the suppressed tag in the conflict is clean too.
    assert [c["tag"] for c in result["conflicts"] if c["field"] == "allergen"] == ["eggs"]
    off_text = resolve_evidence([off], now=NOW)["ingredients"]
    assert off_text["text"] == "Milk, sugar"
    assert off_text["lang"] == "en"
    free = resolve_evidence([other], now=NOW)["allergens"]["free_from"]
    assert free == [
        {
            "tag": "eggs",
            "label_he": "ביצים",
            "sources": [src(8, "manual", "owner_verified")],
            "quote": "ללא ביצים",
        }
    ]


def test_not_found_snapshot_cannot_supply_product_claims():
    negative = row(
        1,
        outcome="not_found",
        product_name="Wrong",
        ingredients_text="Wrong",
        contains=("milk",),
        nutrition={"fat": 3},
    )
    result = resolve_evidence([negative], now=NOW)
    assert result["status"] == "not_found"
    assert result["allergens"] == empty_allergens()
    assert result["product"]["name"] is result["nutrition_per_100g"] is None
