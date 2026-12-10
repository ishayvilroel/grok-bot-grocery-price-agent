import shlex

from ilgp import ingredients_view as v


def _res(**over):
    base = {
        "query": "7290004131074",
        "identity": {
            "status": "gtin",
            "gtin": "7290004131074",
            "internal": None,
            "candidate_gtin": None,
            "candidates": [],
        },
        "status": "resolved",
        "fetch": {"outcome": "network", "error": None},
        "product": {"name": "חלב טרי 3%", "brand": None},
        "ingredients": {
            "text": "Pasteurized milk",
            "lang": "he",
            "evidence_id": 41,
            "source": "off",
            "verification": "community",
        },
        "allergens": {"status": "unknown", "contains": [], "may_contain": [], "free_from": []},
        "nutrition_per_100g": None,
        "conflicts": [],
        "warnings": [],
        "evidence": [
            {
                "id": 41,
                "source": "off",
                "origin": "off_api_v3",
                "verification": "community",
                "outcome": "found",
                "observed_at": "2026-11-26T14:05:00Z",
            }
        ],
    }
    base.update(over)
    return base


def _entry(tag):
    return {"tag": tag, "label_he": v.allergen_label(tag), "sources": []}


def _declared(contains=(), may=(), free=()):
    return {
        "status": "declared",
        "contains": [_entry(t) for t in contains],
        "may_contain": [_entry(t) for t in may],
        "free_from": [{**_entry(t), "quote": "q"} for t in free],
    }


def _identity(status, **kw):
    d = {"status": status, "gtin": None, "internal": None, "candidate_gtin": None, "candidates": []}
    d.update(kw)
    return d


def _fixtures():
    return [
        _res(allergens=_declared(["milk", "gluten"], ["nuts", "soybeans"]), warnings=["single_source"]),
        _res(status="no_ingredients", ingredients=None, warnings=["single_source"]),
        _res(identity=_identity("invalid_gtin_checksum"), status="unresolved", ingredients=None),
        _res(status="deferred", ingredients=None, fetch={"outcome": "deferred", "error": None}),
        _res(allergens=_declared(free=["gluten"])),
    ]


def test_disclaimer_exact():
    assert v.DISCLAIMER_HE == (
        "אזהרה: מידע הרכיבים והאלרגנים נאסף ממקורות חיצוניים ועלול להיות חסר, שגוי או לא עדכני. "
        "היעדר מידע על אלרגנים אינו מעיד שהמוצר נקי מאלרגנים. יש לבדוק את האריזה שבידך."
    )


def test_basket_note_variants():
    r = _res(allergens=_declared(["milk", "gluten"], ["nuts", "soybeans"]), warnings=["single_source"])
    assert v.basket_note(r) == (
        "  רכיבים: נמצא | מכיל: חלב, גלוטן | עלול להכיל: אגוזים, סויה | אזהרות: מקור יחיד"
    )

    r = _res(status="no_ingredients", ingredients=None, warnings=["single_source"])
    assert v.basket_note(r) == "  רכיבים: אין רשימת רכיבים במקור | אלרגנים: לא ידוע | אזהרות: מקור יחיד"

    r = _res(identity=_identity("invalid_gtin_checksum"), status="unresolved")
    assert v.basket_note(r) == "  רכיבים: ברקוד לא תקין (ספרת ביקורת שגויה)"

    r = _res(
        query="חלב תנובה",
        identity=_identity("unconfirmed_name_match", candidate_gtin="7290004131074"),
        status="unresolved",
    )
    assert v.basket_note(r) == (
        "  רכיבים: התאמה לפי שם, לא מאושרת | לאישור: ilgp ingredients confirm-name 'חלב תנובה' 7290004131074"
    )

    r = _res(identity=_identity("confirmed_name_price_mismatch"), status="unresolved")
    assert v.basket_note(r) == "  רכיבים: ההתאמה המאושרת שונה מהמוצר בהשוואת המחירים"

    r = _res(status="deferred", ingredients=None, fetch={"outcome": "deferred", "error": None})
    assert v.basket_note(r) == "  רכיבים: נדחה בגלל מגבלת קצב, נסו שוב מאוחר יותר"


def test_basket_note_fetch_failure_with_stored_row_uses_normal_line():
    r = _res(
        status="not_found",
        ingredients=None,
        fetch={"outcome": "error", "error": "boom"},
        warnings=["fetch_failed"],
    )
    assert v.basket_note(r) == (
        "  רכיבים: המוצר לא נמצא במקור | אלרגנים: לא ידוע | אזהרות: השליפה נכשלה, מוצג מידע שמור"
    )
    r = _res(status="unresolved", ingredients=None, fetch={"outcome": "deferred", "error": None})
    assert v.basket_note(r) == "  רכיבים: אין מידע | אלרגנים: לא ידוע"


def test_basket_note_error_status_and_conflicts():
    r = _res(status="error", ingredients=None, fetch={"outcome": "error", "error": "boom"})
    assert v.basket_note(r) == "  רכיבים: שגיאה בשליפה"


def test_basket_note_missing_identity_status():
    r = _res(identity={})
    assert v.basket_note(r) == "  רכיבים: " + v.IDENTITY_HE["invalid_identifier"]
    r = _res()
    del r["identity"]
    assert v.basket_note(r) == "  רכיבים: " + v.IDENTITY_HE["invalid_identifier"]


def test_basket_note_conflicts():
    r = _res(allergens=_declared(["milk"]), conflicts=[{"field": "x"}])
    assert v.basket_note(r) == "  רכיבים: נמצא | מכיל: חלב | סתירה בין מקורות"


def test_unknown_warning_key_does_not_crash():
    out = v.basket_note(_res(warnings=["brand_new_key"]))
    assert out.endswith("אזהרות: brand_new_key")


def test_confirm_hint_is_shell_safe():
    q = 'x"; rm -rf ~; "'
    r = _res(
        query=q,
        identity=_identity("unconfirmed_name_match", candidate_gtin="7290004131074"),
        status="unresolved",
    )
    note = v.basket_note(r)
    hint = note.split("לאישור: ", 1)[1]
    assert shlex.split(hint)[3] == q
    assert shlex.split(hint)[4] == "7290004131074"


def test_no_confirm_hint_without_candidate():
    r = _res(identity=_identity("unconfirmed_name_match"), status="unresolved")
    assert "לאישור" not in v.basket_note(r)


def test_free_from_label():
    assert v.allergen_parts(_declared(free=["gluten"])) == ["ללא (לפי תעתיק תווית מאומת): גלוטן"]


def test_allergen_label_and_unknown():
    assert v.allergen_label("milk") == "חלב"
    assert v.allergen_label("zzz") == "zzz"
    assert v.allergen_parts({"status": "unknown", "contains": [], "may_contain": [], "free_from": []}) == [
        "אלרגנים: לא ידוע"
    ]


def test_never_allergen_free_wording():
    for r in _fixtures():
        assert "ללא אלרגנים" not in v.basket_note(r)
    assert "ללא אלרגנים" not in v.format_text(_fixtures())


def test_format_text_block():
    r = _res(allergens=_declared(["milk"]), warnings=["single_source"], conflicts=[{"field": "x"}])
    out = v.format_text([r])
    lines = out.split("\n")
    assert lines[0] == "7290004131074: חלב טרי 3%"
    assert "  זיהוי:" not in out
    assert "  סטטוס: נמצא" in lines
    assert "  רכיבים (Open Food Facts (מאגר קהילתי)): Pasteurized milk" in lines
    assert "  מכיל: חלב" in lines
    assert "  סתירות: 1, פרטים ב-JSON" in lines
    assert "  אזהרות: מקור יחיד" in lines
    assert "  מקורות: #41 Open Food Facts (מאגר קהילתי) 2026-11-26" in lines


def test_format_text_identity_line_and_blocks_separated():
    a = _res(identity=_identity("invalid_gtin_checksum"), status="unresolved", ingredients=None, product=None)
    out = v.format_text([a, _res()])
    assert "  זיהוי: ברקוד לא תקין (ספרת ביקורת שגויה)" in out
    assert "7290004131074: —" in out
    assert "\n\n7290004131074: חלב טרי 3%" in out


def test_format_text_last_line_is_disclaimer_and_truncates():
    long = "א" * 5000
    r = _res(ingredients={**_res()["ingredients"], "text": long})
    out = v.format_text([r])
    assert out.split("\n")[-1] == v.DISCLAIMER_HE
    assert out.endswith("\n\n" + v.DISCLAIMER_HE)
    assert "קוצר" in out
    assert "א" * 2000 + " … (קוצר, הטקסט המלא ב-JSON)" in out
    assert "א" * 2001 not in out


def test_format_text_sanitizes_values():
    r = _res(product={"name": "<b>חלב</b>‮ x", "brand": None})
    out = v.format_text([r])
    assert "<b>" not in out and "‮" not in out
