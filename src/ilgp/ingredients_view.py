"""Hebrew view of ingredient-resolver results. Pure; consumes result dicts only."""

from __future__ import annotations

import shlex

DISCLAIMER_HE = (
    "אזהרה: מידע הרכיבים והאלרגנים נאסף ממקורות חיצוניים ועלול להיות חסר, שגוי או לא עדכני. "
    "היעדר מידע על אלרגנים אינו מעיד שהמוצר נקי מאלרגנים. יש לבדוק את האריזה שבידך."
)

STATUS_HE = {
    "resolved": "נמצא",
    "no_ingredients": "אין רשימת רכיבים במקור",
    "not_found": "המוצר לא נמצא במקור",
    "unresolved": "אין מידע",
    "error": "שגיאה בשליפה",
    "deferred": "נדחה בגלל מגבלת קצב, נסו שוב מאוחר יותר",
}

IDENTITY_HE = {
    "confirmed_name_match": "התאמה לפי שם, מאושרת",
    "unconfirmed_name_match": "התאמה לפי שם, לא מאושרת",
    "confirmed_name_price_mismatch": "ההתאמה המאושרת שונה מהמוצר בהשוואת המחירים",
    "bound_internal": "קוד פנימי עם מידע ידני",
    "weighted_unbound": "פריט שקיל או מעדנייה, אין מידע מאומת",
    "internal_unbound": "קוד פנימי, אין מידע מאומת",
    "internal_ambiguous": "קוד פנימי לא חד-משמעי",
    "invalid_gtin_checksum": "ברקוד לא תקין (ספרת ביקורת שגויה)",
    "invalid_identifier": "מזהה לא תקין",
}

SOURCE_HE = {
    ("sekershook", "unverified"): "סקרשוק (מידע לא מאומת)",
    ("off", "community"): "Open Food Facts (מאגר קהילתי)",
    ("manual", "owner_verified"): "תעתיק תווית מאומת",
    ("manual", "unverified"): "הזנה ידנית לא מאומתת",
}

WARNING_HE = {
    "restricted_circulation_code": "ברקוד לשימוש פנימי בחנות",
    "single_source": "מקור יחיד",
    "contains_unverified_claims": "כולל מידע ממקור לא מאומת",
    "stale_evidence": "מידע ישן",
    "fetch_failed": "השליפה נכשלה, מוצג מידע שמור",
    "source_code_mismatch": "המקור החזיר ברקוד אחר והמידע נפסל",
    "unmapped_allergen_tags": "תגיות אלרגנים לא מזוהות",
    "ingredients_language_mismatch": "שדה הרכיבים בעברית אינו בעברית",
    "source_text_truncated": "טקסט המקור קוצר",
    "confirmed_gtin_differs_from_price_match": "הברקוד המאושר שונה מהברקוד בהשוואת המחירים",
    "names_differ_between_chains": "השם שונה בין הרשתות",
}

ALLERGEN_HE = {
    "milk": "חלב",
    "gluten": "גלוטן",
    "eggs": "ביצים",
    "nuts": "אגוזים",
    "peanuts": "בוטנים",
    "soybeans": "סויה",
    "sesame-seeds": "שומשום",
    "fish": "דגים",
    "crustaceans": "סרטנים",
    "molluscs": "רכיכות",
    "celery": "סלרי",
    "mustard": "חרדל",
    "lupin": "תורמוס",
    "sulphur-dioxide-and-sulphites": "סולפיטים",
}

_RESOLVABLE_IDENTITIES = {"gtin", "confirmed_name_match", "bound_internal"}
_TEXT_LIMIT = 2000
_TRUNC_MARK = " … (קוצר, הטקסט המלא ב-JSON)"


def _c(value) -> str:
    from ilgp.sanitize import clean_text

    return clean_text(value) or ""


def allergen_label(tag: str) -> str:
    return ALLERGEN_HE.get(tag, tag)


def _labels(entries) -> str:
    out = []
    for e in entries or []:
        label = e.get("label_he") or allergen_label(e.get("tag", ""))
        out.append(_c(label))
    return ", ".join(out)


def allergen_parts(allergens) -> list[str]:
    allergens = allergens or {}
    parts = []
    if allergens.get("contains"):
        parts.append("מכיל: " + _labels(allergens["contains"]))
    if allergens.get("may_contain"):
        parts.append("עלול להכיל: " + _labels(allergens["may_contain"]))
    if allergens.get("free_from"):
        parts.append("ללא (לפי תעתיק תווית מאומת): " + _labels(allergens["free_from"]))
    return parts or ["אלרגנים: לא ידוע"]


def _warnings_text(warnings) -> str:
    return ", ".join(_c(WARNING_HE.get(w, w)) for w in warnings)


def _identity_text(istatus) -> str:
    return IDENTITY_HE.get(istatus) or _c(istatus) or IDENTITY_HE["invalid_identifier"]


def basket_note(result) -> str:
    identity = result.get("identity") or {}
    istatus = identity.get("status")
    if istatus not in _RESOLVABLE_IDENTITIES:
        line = "  רכיבים: " + _identity_text(istatus)
        if istatus == "unconfirmed_name_match" and identity.get("candidate_gtin"):
            line += (
                " | לאישור: ilgp ingredients confirm-name "
                + shlex.quote(_c(result.get("query")))
                + " "
                + _c(identity["candidate_gtin"])
            )
    else:
        status = result.get("status")
        if status in ("error", "deferred"):
            line = "  רכיבים: " + STATUS_HE[status]
        else:
            parts = [_c(STATUS_HE.get(status, status)), *allergen_parts(result.get("allergens"))]
            line = "  רכיבים: " + " | ".join(parts)
    if result.get("conflicts"):
        line += " | סתירה בין מקורות"
    if result.get("warnings"):
        line += " | אזהרות: " + _warnings_text(result["warnings"])
    return line


def _source_name(source, verification) -> str:
    return _c(SOURCE_HE.get((source, verification), f"{source}/{verification}"))


def _block(result) -> str:
    product = result.get("product") or {}
    lines = [f"{_c(result.get('query'))}: {_c(product.get('name')) or '—'}"]
    identity = result.get("identity") or {}
    istatus = identity.get("status")
    if istatus != "gtin":
        lines.append("  זיהוי: " + _identity_text(istatus))
    status = result.get("status")
    lines.append("  סטטוס: " + _c(STATUS_HE.get(status, status)))
    ing = result.get("ingredients")
    if ing and ing.get("text"):
        text = _c(ing["text"])
        if len(text) > _TEXT_LIMIT:
            text = text[:_TEXT_LIMIT] + _TRUNC_MARK
        lines.append(f"  רכיבים ({_source_name(ing.get('source'), ing.get('verification'))}): {text}")
    for part in allergen_parts(result.get("allergens")):
        lines.append("  " + part)
    if result.get("conflicts"):
        lines.append(f"  סתירות: {len(result['conflicts'])}, פרטים ב-JSON")
    if result.get("warnings"):
        lines.append("  אזהרות: " + _warnings_text(result["warnings"]))
    if result.get("evidence"):
        items = [
            f"#{_c(str(e.get('id', '')))} {_source_name(e.get('source'), e.get('verification'))} "
            f"{_c(e.get('observed_at'))[:10]}"
            for e in result["evidence"]
        ]
        lines.append("  מקורות: " + "; ".join(items))
    return "\n".join(lines)


def format_text(results) -> str:
    blocks = [_block(r) for r in results]
    return "\n\n".join(blocks) + "\n\n" + DISCLAIMER_HE
