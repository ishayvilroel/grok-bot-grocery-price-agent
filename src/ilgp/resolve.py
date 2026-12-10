"""Pure resolution of ingredient evidence rows into one result (no I/O).

``resolve_evidence`` builds the resolution part of a result (plan §8). The service adds ``query``,
``identity`` and ``fetch``. Nothing is invented: missing allergen information is ``unknown``, never "free".
Every output string is re-sanitized with :func:`clean_text`.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime

from ilgp.evidence import EvidenceRow
from ilgp.ingredients_view import ALLERGEN_HE
from ilgp.off import cache_is_fresh, empty_nutrition
from ilgp.sanitize import clean_text

RESOLVER_VERSION = "1"
TRUST_RANK = {
    ("manual", "owner_verified"): 3,
    ("off", "community"): 2,
    ("manual", "unverified"): 1,
    ("sekershook", "unverified"): 0,
}
ALLERGEN_TAGS = (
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

_UNUSABLE_OUTCOMES = frozenset({"code_mismatch", "code_unverified"})
_FOUND_OUTCOMES = frozenset({"found", "found_no_ingredients"})
_POSITIVE_KINDS = ("contains", "may_contain")
# Canonical warning order, so output is deterministic whatever step raised them.
_WARNING_ORDER = (
    "source_code_mismatch",
    "single_source",
    "stale_evidence",
    "contains_unverified_claims",
    "unmapped_allergen_tags",
    "ingredients_language_mismatch",
    "source_text_truncated",
)


def empty_allergens() -> dict:
    return {"status": "unknown", "contains": [], "may_contain": [], "free_from": []}


def _rank(row: EvidenceRow) -> int:
    return TRUST_RANK.get((row.source, row.verification), 0)


def _walk_key(row: EvidenceRow) -> tuple:
    return (_rank(row), row.observed_at, row.id)


def _norm(text: str) -> str:
    s = " ".join(unicodedata.normalize("NFC", text).casefold().split())
    return s.rstrip(".").rstrip()


def _has_hebrew(text: str) -> bool:
    return any("א" <= ch <= "ת" for ch in text)


def _tags(value) -> list[str]:
    """Clean a stored tag list; ``None``/empty/``none`` contribute nothing (unknown, never "free")."""
    out: list[str] = []
    for item in value or ():
        tag = clean_text(item, max_len=64)
        if tag is None or tag == "none" or tag in out:
            continue
        out.append(tag)
    return out


def _source_ref(row: EvidenceRow) -> dict:
    return {
        "evidence_id": row.id,
        "source": clean_text(row.source),
        "verification": clean_text(row.verification),
    }


def _entry(tag: str) -> dict:
    return {"tag": tag, "label_he": ALLERGEN_HE.get(tag) if tag in ALLERGEN_TAGS else None, "sources": []}


def _add_source(entry: dict, row: EvidenceRow) -> None:
    if all(s["evidence_id"] != row.id for s in entry["sources"]):
        entry["sources"].append(_source_ref(row))


def _evidence_entry(row: EvidenceRow) -> dict:
    return {
        "id": row.id,
        "source": clean_text(row.source),
        "origin": clean_text(row.origin),
        "verification": clean_text(row.verification),
        "outcome": clean_text(row.outcome),
        "observed_at": clean_text(row.observed_at),
        "source_url": clean_text(row.source_url),
        "revision": clean_text(row.source_revision),
    }


def _nutrition(row: EvidenceRow | None) -> dict | None:
    if row is None or not isinstance(row.nutrition, dict):
        return None
    out = empty_nutrition()
    for key in out:
        value = row.nutrition.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
    return out


def _allergens(walk: list[EvidenceRow], conflicts: list[dict], warnings: set[str]) -> dict:
    found: dict[str, dict[str, dict]] = {"contains": {}, "may_contain": {}}
    # tag -> [(evidence_id, kind)] for every positive claim, in walk order.
    positive: dict[str, list[tuple[int, str]]] = {}
    unmapped: list[tuple[int, str, str]] = []
    for row in walk:
        for kind in _POSITIVE_KINDS:
            for tag in _tags(getattr(row, kind)):
                _add_source(found[kind].setdefault(tag, _entry(tag)), row)
                positive.setdefault(tag, []).append((row.id, kind))
                if tag not in ALLERGEN_TAGS:
                    unmapped.append((row.id, kind, tag))

    contains = list(found["contains"].values())
    may_contain = [e for tag, e in found["may_contain"].items() if tag not in found["contains"]]

    candidates: dict[str, dict] = {}
    claimants: dict[str, list[int]] = {}
    for row in walk:
        if row.free_from is None or row.source != "manual" or row.verification != "owner_verified":
            continue
        quote = clean_text(row.free_from_quote)
        if quote is None:
            continue
        for tag in _tags(row.free_from):
            entry = candidates.setdefault(tag, {**_entry(tag), "quote": quote})
            _add_source(entry, row)
            claimants.setdefault(tag, []).append(row.id)

    free_from: list[dict] = []
    for tag, entry in candidates.items():
        claims = [{"evidence_id": eid, "claim": "free_from"} for eid in claimants[tag]]
        if tag in positive:
            claims += [{"evidence_id": eid, "claim": kind} for eid, kind in positive[tag]]
            conflicts.append({"field": "allergen", "tag": tag, "reason": "positive_claim", "claims": claims})
        elif unmapped:
            claims += [{"evidence_id": eid, "claim": kind, "tag": t} for eid, kind, t in unmapped]
            conflicts.append(
                {"field": "allergen", "tag": tag, "reason": "unmapped_positive_tag", "claims": claims}
            )
        else:
            free_from.append(entry)

    if unmapped:
        warnings.add("unmapped_allergen_tags")
    if any(all(s["verification"] == "unverified" for s in e["sources"]) for e in contains + may_contain):
        warnings.add("contains_unverified_claims")
    status = "declared" if contains or may_contain or free_from else "unknown"
    return {"status": status, "contains": contains, "may_contain": may_contain, "free_from": free_from}


def resolve_evidence(rows: list[EvidenceRow], *, now: datetime) -> dict:
    warnings: set[str] = set()
    conflicts: list[dict] = []

    live = [r for r in rows if not r.retracted]
    mismatches = [r for r in live if r.outcome == "code_mismatch"]
    if mismatches:
        warnings.add("source_code_mismatch")
    usable = [r for r in live if r.outcome not in _UNUSABLE_OUTCOMES]

    off_rows = [r for r in usable if r.source == "off"]
    current_off = max(off_rows, key=lambda r: (r.observed_at, r.id)) if off_rows else None
    current = [r for r in usable if r.source == "manual"]
    if current_off is not None:
        current.append(current_off)
    secondary = max(
        (r for r in live if r.source == "sekershook"), key=lambda r: (r.observed_at, r.id), default=None
    )
    if secondary and secondary.outcome not in _UNUSABLE_OUTCOMES:
        current.append(secondary)
    walk = sorted((r for r in current if r.outcome in _FOUND_OUTCOMES), key=_walk_key, reverse=True)

    texts = {r.id: clean_text(r.ingredients_text) for r in walk}
    langs = {r.id: clean_text(r.ingredients_lang) for r in walk}
    with_text = [r for r in walk if texts[r.id] is not None]
    declaration = with_text[0] if with_text else None

    ingredients = None
    if declaration is not None:
        text, lang = texts[declaration.id], langs[declaration.id]
        ingredients = {
            "text": text,
            "lang": lang,
            "evidence_id": declaration.id,
            "source": clean_text(declaration.source),
            "verification": clean_text(declaration.verification),
        }
        if "source_text_truncated" in (declaration.note or ""):
            warnings.add("source_text_truncated")
        if lang == "he" and not _has_hebrew(text):
            warnings.add("ingredients_language_mismatch")
        if declaration.verification == "unverified":
            warnings.add("contains_unverified_claims")
        for other in with_text[1:]:
            if langs[other.id] == lang and _norm(texts[other.id]) != _norm(text):
                conflicts.append(
                    {
                        "field": "ingredients_text",
                        "evidence_ids": [declaration.id, other.id],
                        "kept_evidence_id": declaration.id,
                    }
                )

    allergens = _allergens(walk, conflicts, warnings)

    if len(current) == 1:
        warnings.add("single_source")
    if any(r.source != "manual" and not cache_is_fresh(r.outcome, r.observed_at, now) for r in current):
        warnings.add("stale_evidence")

    product = {"name": None, "brand": None}
    for key, attr in (("name", "product_name"), ("brand", "brand")):
        for r in walk:
            value = clean_text(getattr(r, attr))
            if value is not None:
                product[key] = value
                break

    listed = {r.id: r for r in current + mismatches}
    evidence = [_evidence_entry(r) for r in sorted(listed.values(), key=lambda r: (r.observed_at, r.id))]

    if declaration is not None:
        status = "resolved"
    elif any(r.source == "manual" or r.outcome in _FOUND_OUTCOMES for r in current):
        status = "no_ingredients"
    elif current and all(r.outcome == "not_found" for r in current):
        status = "not_found"
    else:
        status = "unresolved"

    return {
        "status": status,
        "product": product,
        "ingredients": ingredients,
        "allergens": allergens,
        "nutrition_per_100g": _nutrition(current_off) if current_off in walk else None,
        "conflicts": conflicts,
        "warnings": [w for w in _WARNING_ORDER if w in warnings],
        "evidence": evidence,
    }
