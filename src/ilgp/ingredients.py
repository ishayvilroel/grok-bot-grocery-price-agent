"""Ingredient identity classification, resolution service, legacy adapter and write verbs (plan §6, §8, §9).

Only ``gtin`` and ``confirmed_name_match`` identities ever reach Open Food Facts, and only
``bound_internal`` resolves internal (chain-specific) evidence. Catalog facts are used only to *block* a
lookup, never to enable one. Nothing here invents ingredient data: missing allergen information stays
``unknown``. Output strings are re-sanitized by the caller with ``clean_payload`` before printing.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

from ilgp import evidence
from ilgp.barcodes import barcode_forms
from ilgp.chains import REGISTRY
from ilgp.errors import IlgpError
from ilgp.gtin import (
    GTIN_LENGTHS,
    check_digit_ok,
    gtin14,
    gtin_forms,
    has_restricted_prefix,
    is_gtin_shaped,
    same_gtin,
)
from ilgp.ingredients_view import DISCLAIMER_HE
from ilgp.match import is_loose_produce, norm_name, resolve_branch_name, resolve_name
from ilgp.models import BranchState, CatalogEntry
from ilgp.off import (
    CHECKSUM_MESSAGE,
    MISMATCH_MESSAGE,
    OffClient,
    barcode_problem,
    empty_nutrition,
    prepare_evidence,
    utc_stamp,
)
from ilgp.resolve import ALLERGEN_TAGS, RESOLVER_VERSION, empty_allergens, resolve_evidence
from ilgp.sanitize import clean_text
from ilgp.sekershook import SekerShookClient
from ilgp.timeutil import TZ

SCHEMA_ID = "ilgp.ingredients/1"
MANUAL_TEXT_MAX = 20000
ORIGINS = ("package_label", "supplier_doc", "manufacturer_doc")
CHAIN_KEYS = frozenset(spec.key for spec in REGISTRY)

LOOKUP_IDENTITIES = frozenset({"gtin", "confirmed_name_match"})
RESOLVABLE_IDENTITIES = frozenset({"gtin", "confirmed_name_match", "bound_internal"})
_UNBOUND = frozenset({"weighted_unbound", "internal_unbound"})
_INTERNAL = frozenset({"weighted_unbound", "internal_unbound", "internal_ambiguous"})
_LEGACY_INVALID = frozenset(
    {
        "invalid_identifier",
        "invalid_gtin_checksum",
        "weighted_unbound",
        "internal_unbound",
        "internal_ambiguous",
        "unconfirmed_name_match",
        "confirmed_name_price_mismatch",
    }
)
_FAILED_OUTCOMES = ("error", "deferred")
_SQL_VARIABLES_MAX = 30000

INTERNAL_MESSAGE = "internal or weighted item; not looked up"
UNCONFIRMED_MESSAGE = "name match not confirmed"
PRICE_MISMATCH_MESSAGE = "confirmed name match differs from the priced product; not looked up"
INVALID_IDENTIFIER_MESSAGE = "not a valid identifier"
INVALID_INTERNAL_MESSAGE = "not a known CHAIN:CODE internal item"
DEFERRED_MESSAGE = "rate limited; deferred"
FAILED_MESSAGE = "lookup failed"
OFFLINE_MESSAGE = "offline; no stored evidence"
NO_EVIDENCE_MESSAGE = "no usable evidence"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class CatalogFacts:
    pairs: tuple[tuple[str, str], ...]
    blocked: bool
    weighted: bool


@dataclass(frozen=True)
class Identity:
    query: str
    status: str
    gtin: str | None = None
    pairs: tuple[tuple[str, str], ...] = ()
    candidate_gtin: str | None = None
    candidates: tuple[dict, ...] = ()
    warnings: tuple[str, ...] = ()


_NO_FACTS = CatalogFacts(pairs=(), blocked=False, weighted=False)


def _digits(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isascii() and value.isdigit()


def _short(value: object, limit: int = 40) -> str:
    return clean_text(str(value), max_len=limit) or ""


def name_key(value: str) -> str:
    """Global name-confirmation key: sanitized, NFC, quotes unified, whitespace collapsed, casefolded."""
    return norm_name(clean_text(value) or "").casefold()


# --------------------------------------------------------------------------- catalog facts


def facts_from_entries(code: str, entries: list[CatalogEntry]) -> CatalogFacts:
    """Facts of every entry whose barcode forms intersect ``gtin_forms(code)``. Any signal blocks."""
    if not _digits(code):
        return _NO_FACTS
    forms = gtin_forms(code)
    matching = [entry for entry in entries if barcode_forms(entry.barcode) & forms]
    if not matching:
        return _NO_FACTS
    return CatalogFacts(
        pairs=tuple(sorted({(entry.chain_key, entry.barcode) for entry in matching})),
        blocked=any(is_loose_produce(entry) for entry in matching),
        weighted=any(entry.is_weighted for entry in matching),
    )


def catalog_index(catalog: list[CatalogEntry]) -> dict[str, list[CatalogEntry]]:
    """Index the loaded basket catalog once for this command."""
    index: dict[str, list[CatalogEntry]] = {}
    for entry in catalog:
        for form in barcode_forms(entry.barcode):
            index.setdefault(form, []).append(entry)
    return index


def _catalog_facts(
    code: str | None,
    catalog: list[CatalogEntry] | dict[str, list[CatalogEntry]],
) -> CatalogFacts:
    if not _digits(code):
        return _NO_FACTS
    if isinstance(catalog, list):
        return facts_from_entries(code, catalog)
    index = catalog
    found: dict[int, CatalogEntry] = {}
    for form in gtin_forms(code):  # type: ignore[arg-type]
        for entry in index.get(form, ()):
            found[id(entry)] = entry
    return facts_from_entries(code, list(found.values()))  # type: ignore[arg-type]


def batch_catalog_facts(conn: sqlite3.Connection, codes: list[str]) -> dict[str, CatalogFacts]:
    """Catalog facts for direct lookups with one batched ``IN (...)`` query over open prices."""
    wanted = [code for code in dict.fromkeys(codes) if _digits(code)]
    forms = sorted({form for code in wanted for form in gtin_forms(code)})
    entries: list[CatalogEntry] = []
    for start in range(0, len(forms), _SQL_VARIABLES_MAX):
        chunk = forms[start : start + _SQL_VARIABLES_MAX]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            "SELECT chain_key, barcode, is_weighted, item_type, unit_qty, unit_measure FROM prices "
            f"WHERE valid_to IS NULL AND barcode IN ({marks})",
            chunk,
        ).fetchall()
        entries.extend(
            CatalogEntry(
                barcode=row[1],
                name="",
                chain_key=row[0],
                is_weighted=bool(row[2]),
                item_type=row[3] or "",
                unit_qty=row[4] or "",
                unit_measure=row[5] or "",
            )
            for row in rows
        )
    return {code: facts_from_entries(code, entries) if _digits(code) else _NO_FACTS for code in codes}


# --------------------------------------------------------------------------- identity


def _internal_prestate(
    query: str, facts: CatalogFacts, *, ambiguous: bool = False, restricted: bool = False
) -> Identity:
    chains = {chain for chain, _code in facts.pairs}
    if len(chains) > 1 or len(facts.pairs) > 1 or (not facts.pairs and ambiguous):
        status = "internal_ambiguous"
    elif facts.weighted or restricted:
        status = "weighted_unbound"
    else:
        status = "internal_unbound"
    return Identity(
        query=query,
        status=status,
        pairs=facts.pairs,
        warnings=("restricted_circulation_code",) if restricted else (),
    )


def identify_code(code: str, facts: CatalogFacts) -> Identity:
    text = code.strip() if isinstance(code, str) else ""
    if not _digits(text):
        return Identity(query=text or str(code), status="invalid_identifier")
    valid_checksum = check_digit_ok(text)
    restricted = valid_checksum and (
        has_restricted_prefix(text) or any(has_restricted_prefix(code) for _, code in facts.pairs)
    )
    if facts.blocked or restricted:
        return _internal_prestate(text, facts, restricted=restricted)
    if len(text) not in GTIN_LENGTHS:
        return Identity(query=text, status="invalid_identifier")
    if not valid_checksum:
        return Identity(query=text, status="invalid_gtin_checksum")
    return Identity(query=text, status="gtin", gtin=text)


def identify_internal(spec: str) -> Identity:
    """``--internal CHAIN:CODE``: an explicit binding of exactly one ``(chain, barcode)`` pair."""
    text = spec.strip() if isinstance(spec, str) else ""
    chain, sep, code = text.partition(":")
    if not sep or chain not in CHAIN_KEYS or not _digits(code):
        return Identity(query=text, status="invalid_identifier")
    return Identity(query=text, status="internal_unbound", pairs=((chain, code),))


def identify_name(conn: sqlite3.Connection, text: str, catalog: list[CatalogEntry]) -> Identity:
    """Direct ``--name TEXT``. Never reaches OFF without an owner confirmation."""
    key = name_key(text)
    if not key:
        return Identity(query=text, status="invalid_identifier")
    decision = resolve_name(text, catalog)
    matched = decision.barcode if decision.status == "match" else None
    match_identity = identify_code(matched or "", _catalog_facts(matched, catalog))
    link = evidence.current_name_link(conn, key)
    if link is None:
        if decision.status == "match" and matched:
            candidates: tuple[dict, ...] = ({"barcode": matched, "name": decision.name},)
        else:
            candidates = tuple({"barcode": c.barcode, "name": c.name} for c in decision.candidates[:3])
        return Identity(
            query=text,
            status="unconfirmed_name_match",
            candidate_gtin=match_identity.gtin,
            candidates=candidates,
        )
    link_identity = identify_code(link, _catalog_facts(link, catalog))
    if link_identity.status in _INTERNAL:
        return replace(link_identity, query=text)
    if match_identity.status in _INTERNAL:
        return replace(match_identity, query=text)
    if link_identity.gtin != link:
        return Identity(query=text, status="invalid_gtin_checksum")
    warnings: tuple[str, ...] = ()
    if match_identity.gtin and not same_gtin(link, match_identity.gtin):
        warnings = ("confirmed_gtin_differs_from_price_match",)
    return Identity(query=text, status="confirmed_name_match", gtin=link, warnings=warnings)


def branch_picks(query: str, branches: list[BranchState]) -> frozenset[str]:
    """Barcodes each loaded branch picks for a name line (``resolve_branch_name`` matches only)."""
    picks: set[str] = set()
    for state in branches:
        if not state.prices:
            continue
        decision = resolve_branch_name(query, state.chain_key, state.prices)
        if decision.status == "match" and decision.barcode and decision.barcode in state.prices:
            picks.add(decision.barcode)
    return frozenset(picks)


def identify_basket_line(
    conn: sqlite3.Connection,
    line: dict,
    catalog: list[CatalogEntry] | dict[str, list[CatalogEntry]],
    branch_picks: frozenset[str],
) -> Identity | None:
    """Identity of one basket report line; None for lines that get no ingredients (unmatched/ambiguous)."""
    method = line.get("method")
    if method not in ("barcode", "name"):
        return None
    query = str(line.get("query") or "")
    raw_barcode = line.get("barcode")
    barcode = raw_barcode if isinstance(raw_barcode, str) else ""
    facts = _catalog_facts(barcode, catalog)
    ambiguous = bool(line.get("ambiguous"))
    if method == "barcode":
        typed = identify_code(query, facts)
        if same_gtin(query, barcode):
            if (
                not facts.blocked
                and check_digit_ok(query)
                and any(not same_gtin(query, pick) for pick in branch_picks)
            ):
                return Identity(query=query, status="internal_ambiguous", warnings=typed.warnings)
            if typed.status == "gtin" and ambiguous:
                return replace(typed, warnings=("names_differ_between_chains",))
            return typed
        if typed.status == "invalid_gtin_checksum":
            return typed
        if has_restricted_prefix(query) and check_digit_ok(query):
            # A receipt suffix can select a different product. Only bind equivalent codes.
            binding_facts = facts if barcode in gtin_forms(query) else _NO_FACTS
            return _internal_prestate(query, binding_facts, ambiguous=ambiguous, restricted=True)
        # Short, suffix, 7290000-expanded, ambiguous or blocked codes are internal whatever their checksum.
        return _internal_prestate(query, facts, ambiguous=ambiguous)
    priced = identify_code(barcode, facts)
    if priced.status in _INTERNAL:
        return replace(priced, query=query)
    link = evidence.current_name_link(conn, name_key(query))
    if link is None:
        candidates = tuple(
            {"barcode": cand.get("barcode"), "name": cand.get("name")}
            for cand in (line.get("candidates") or [])[:3]
            if isinstance(cand, dict)
        )
        return Identity(
            query=query, status="unconfirmed_name_match", candidate_gtin=priced.gtin, candidates=candidates
        )
    if same_gtin(link, barcode) and all(same_gtin(link, pick) for pick in branch_picks):
        if has_restricted_prefix(link):
            return replace(identify_code(link, facts), query=query)
        return Identity(query=query, status="confirmed_name_match", gtin=link)
    return Identity(query=query, status="confirmed_name_price_mismatch")


# --------------------------------------------------------------------------- resolution service


def _internal_key(identity: Identity) -> str:
    chain, code = identity.pairs[0]
    return f"{chain}:{code}"


def _bind(conn: sqlite3.Connection, identity: Identity) -> Identity:
    """An unbound single-pair internal identity becomes ``bound_internal`` when manual evidence exists."""
    if identity.status not in _UNBOUND or len(identity.pairs) != 1:
        return identity
    rows = evidence.rows_for(conn, "internal", [_internal_key(identity)])
    if any(row.source == "manual" and not row.retracted for row in rows):
        return replace(identity, status="bound_internal")
    return identity


def _identity_dict(identity: Identity) -> dict:
    return {
        "status": identity.status,
        "gtin": identity.gtin,
        "internal": _internal_key(identity) if len(identity.pairs) == 1 else None,
        "candidate_gtin": identity.candidate_gtin,
        "candidates": [dict(candidate) for candidate in identity.candidates],
    }


def _fetch_outcome(row: dict | None) -> tuple[str, str | None]:
    if row is None:
        return "error", FAILED_MESSAGE
    status = row.get("status")
    if status == "deferred":
        return "deferred", clean_text(row.get("error"), max_len=200) or DEFERRED_MESSAGE
    if status in ("error", "fetch_failed", "invalid_barcode"):
        return "error", clean_text(row.get("error"), max_len=200) or FAILED_MESSAGE
    # found / found_no_ingredients / not_found / code_mismatch: the fetch completed; evidence decides.
    return ("cache" if row.get("source") == "cache" else "network"), None


def _result(
    identity: Identity,
    *,
    status: str,
    outcome: str,
    error: str | None,
    resolution: dict | None,
    warnings: list[str],
) -> dict:
    res = resolution or {}
    return {
        "query": identity.query,
        "identity": _identity_dict(identity),
        "status": status,
        "fetch": {"outcome": outcome, "error": error},
        "product": res.get("product") or {"name": None, "brand": None},
        "ingredients": res.get("ingredients"),
        "allergens": res.get("allergens") or empty_allergens(),
        "nutrition_per_100g": res.get("nutrition_per_100g"),
        "conflicts": list(res.get("conflicts") or []),
        "warnings": warnings,
        "evidence": list(res.get("evidence") or []),
    }


def _resolve_one(
    conn: sqlite3.Connection,
    identity: Identity,
    *,
    client: OffClient | None,
    fetched: dict[str, dict],
    secondary: dict[str, dict],
    include_secondary: bool,
    now: datetime,
) -> dict:
    if identity.status not in RESOLVABLE_IDENTITIES:
        return _result(
            identity,
            status="unresolved",
            outcome="skipped",
            error=None,
            resolution=None,
            warnings=list(identity.warnings),
        )
    attempts = {}
    if identity.status == "bound_internal":
        rows = [
            r for r in evidence.rows_for(conn, "internal", [_internal_key(identity)]) if r.source == "manual"
        ]
        outcome, error = "skipped", None
    else:
        key = gtin14(identity.gtin or "")
        outcome, error = ("offline", None) if client is None else _fetch_outcome(fetched.get(key))
        rows = evidence.rows_for(conn, "gtin", [key])
        if not include_secondary or identity.status != "gtin":
            rows = [row for row in rows if row.source != "sekershook"]
        elif key in secondary:
            secondary_outcome, error = _fetch_outcome(secondary[key])
            attempts = {
                "off": {"outcome": outcome, "status": fetched[key]["status"]},
                "sekershook": {"outcome": secondary_outcome, "status": secondary[key]["status"]},
            }
            if secondary_outcome != "cache" or outcome != "network":
                outcome = secondary_outcome
    resolution = resolve_evidence(rows, now=now)
    status = resolution["status"]
    warnings = list(resolution["warnings"])
    if outcome in _FAILED_OUTCOMES:
        if status == "unresolved":
            status = outcome
        else:
            warnings.append("fetch_failed")
    for warning in identity.warnings:
        if warning not in warnings:
            warnings.append(warning)
    result = _result(
        identity, status=status, outcome=outcome, error=error, resolution=resolution, warnings=warnings
    )
    if attempts:
        result["fetch"]["sources"] = attempts
    return result


def resolve_identities(
    conn: sqlite3.Connection,
    identities: list[Identity],
    *,
    client: OffClient | None,
    refresh: bool,
    now: datetime,
    sekershook: SekerShookClient | None = None,
) -> list[dict]:
    """One result per identity, in order. OFF is called once, for the unique GTINs of lookup identities."""
    final = [_bind(conn, identity) for identity in identities]
    unique: dict[str, str] = {}
    for identity in final:
        if identity.status in LOOKUP_IDENTITIES and identity.gtin:
            unique.setdefault(gtin14(identity.gtin), identity.gtin)
    resolvable = any(identity.status in RESOLVABLE_IDENTITIES for identity in final)
    fetched: dict[str, dict] = {}
    if client is not None and unique:
        codes = list(unique.values())
        rows = client.lookup(conn, codes, refresh=refresh)  # runs prepare_evidence itself
        fetched = {gtin14(code): row for code, row in zip(codes, rows, strict=True)}
    elif resolvable:
        prepare_evidence(conn, now=now)
    secondary = {}
    if sekershook is not None and client is not None:
        for identity in final:
            if identity.status != "gtin" or not identity.gtin:
                continue
            key = gtin14(identity.gtin)
            if key not in secondary and fetched[key]["status"] in {"not_found", "found_no_ingredients"}:
                secondary[key] = sekershook.lookup(conn, identity.gtin, refresh=refresh)
    return [
        _resolve_one(
            conn,
            identity,
            client=client,
            fetched=fetched,
            secondary=secondary,
            include_secondary=sekershook is not None,
            now=now,
        )
        for identity in final
    ]


# --------------------------------------------------------------------------- output adapters


def _identity_error(status: str | None, query: object) -> str:
    if status == "invalid_identifier":
        text = query.strip() if isinstance(query, str) else ""
        if ":" in text:
            return INVALID_INTERNAL_MESSAGE
        return (barcode_problem(text) if text else None) or INVALID_IDENTIFIER_MESSAGE
    if status == "invalid_gtin_checksum":
        return CHECKSUM_MESSAGE
    if status in _INTERNAL:
        return INTERNAL_MESSAGE
    if status == "unconfirmed_name_match":
        return UNCONFIRMED_MESSAGE
    return PRICE_MISMATCH_MESSAGE


def _legacy_status(result: dict) -> tuple[str, str | None]:
    identity = result.get("identity") or {}
    if identity.get("status") in _LEGACY_INVALID:
        return "invalid_barcode", _identity_error(identity.get("status"), result.get("query"))
    fetch = result.get("fetch") or {}
    outcome = fetch.get("outcome")
    failure = None
    if outcome == "deferred":
        failure = DEFERRED_MESSAGE
    elif outcome == "error":
        failure = fetch.get("error") or FAILED_MESSAGE
    status = result.get("status")
    if status in _FAILED_OUTCOMES:
        return "error", failure or FAILED_MESSAGE
    if status == "resolved":
        return "found", failure
    if status == "no_ingredients":
        return "found_no_ingredients", failure
    if status == "not_found":
        return "not_found", failure
    if outcome == "offline":
        return "not_found", OFFLINE_MESSAGE
    if "source_code_mismatch" in (result.get("warnings") or []):
        return "not_found", MISMATCH_MESSAGE
    return "not_found", NO_EVIDENCE_MESSAGE


def _fetched_at(result: dict, now_stamp: str) -> str:
    entries = [e for e in result.get("evidence") or [] if isinstance(e, dict)]
    declared = (result.get("ingredients") or {}).get("evidence_id")
    if declared is not None:
        for entry in entries:
            if entry.get("id") == declared and entry.get("observed_at"):
                return str(entry["observed_at"])
    current = [
        str(e["observed_at"]) for e in entries if e.get("outcome") != "code_mismatch" and e.get("observed_at")
    ]
    return max(current) if current else now_stamp


def _legacy_source(result: dict) -> str | None:
    if (result.get("fetch") or {}).get("outcome") == "network":
        return "network"
    if result.get("status") in ("resolved", "no_ingredients", "not_found"):
        return "cache"
    return None


def _legacy_nutrition(value: object) -> dict[str, float | None]:
    out = empty_nutrition()
    if isinstance(value, dict):
        for key in out:
            out[key] = value.get(key)
    return out


def legacy_row(result: dict, *, now_stamp: str) -> dict:
    """The 12 legacy keys in legacy order, then the 5 additive keys (plan §9)."""
    product = result.get("product") or {}
    ingredients = result.get("ingredients") or {}
    allergens = result.get("allergens") or empty_allergens()
    status, error = _legacy_status(result)
    return {
        "barcode": result.get("query"),
        "status": status,
        "name": product.get("name"),
        "brand": product.get("brand"),
        "ingredients_text": ingredients.get("text"),
        "ingredients_lang": ingredients.get("lang"),
        "allergens": [entry.get("tag") for entry in allergens.get("contains") or []],
        "traces": [entry.get("tag") for entry in allergens.get("may_contain") or []],
        "nutrition_per_100g": _legacy_nutrition(result.get("nutrition_per_100g")),
        "fetched_at": _fetched_at(result, now_stamp),
        "source": _legacy_source(result),
        "error": error,
        "allergens_status": allergens.get("status") or "unknown",
        "identity_status": (result.get("identity") or {}).get("status"),
        "warnings": list(result.get("warnings") or []),
        "disclaimer_he": DISCLAIMER_HE,
        "resolution": result,
    }


def envelope(results: list[dict], *, now: datetime) -> dict:
    return {
        "schema": SCHEMA_ID,
        "resolver_version": RESOLVER_VERSION,
        "generated_at": utc_stamp(now),
        "disclaimer_he": DISCLAIMER_HE,
        "results": results,
    }


# --------------------------------------------------------------------------- write verbs


def _check_by(by: str | None) -> str | None:
    if by is None:
        return None
    if "@" in by:
        raise IlgpError("--by must be a plain label, not an email address (no @)")
    return clean_text(by, max_len=80)


def _validate_gtin(conn: sqlite3.Connection, code: object) -> str:
    text = code.strip() if isinstance(code, str) else ""
    if not is_gtin_shaped(text):
        raise IlgpError(f"not a GTIN (8, 12, 13 or 14 digits): {_short(text)}")
    if not check_digit_ok(text):
        raise IlgpError(f"GTIN check digit mismatch: {_short(text)}")
    if identify_code(text, batch_catalog_facts(conn, [text])[text]).status in _INTERNAL:
        raise IlgpError(
            f"{text} is an internal or weighted item; use --internal CHAIN:CODE with add-manual instead"
        )
    return text


def _parse_internal(spec: object) -> tuple[str, str]:
    text = spec.strip() if isinstance(spec, str) else ""
    chain, sep, code = text.partition(":")
    if not sep or not chain or not code:
        raise IlgpError(f"--internal must be CHAIN:CODE: {_short(text)}")
    if chain not in CHAIN_KEYS:
        raise IlgpError(f"unknown chain: {_short(chain)}")
    if not _digits(code):
        raise IlgpError(f"--internal CODE must be digits as stored in the price data: {_short(code)}")
    return chain, code


def _tag_list(value: str | Iterable[str] | None, flag: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    items = value.split(",") if isinstance(value, str) else list(value)
    tags: list[str] = []
    for item in items:
        tag = (clean_text(item, max_len=64) or "").lower() if isinstance(item, str) else ""
        if not tag:
            continue
        if tag not in ALLERGEN_TAGS:
            known = ", ".join(ALLERGEN_TAGS)
            raise IlgpError(f"unknown allergen tag for {flag}: {_short(tag)} (known: {known})")
        if tag not in tags:
            tags.append(tag)
    return tuple(tags) or None


def _today(now: datetime) -> date:
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return moment.astimezone(TZ).date()


def _observed_at(observed_on: str | None, now: datetime) -> str:
    if observed_on is None:
        return utc_stamp(now)
    text = observed_on.strip()
    try:
        if not _DATE.fullmatch(text):
            raise ValueError(text)
        day = date.fromisoformat(text)
    except ValueError:
        raise IlgpError(f"--observed-on must be YYYY-MM-DD: {_short(text)}") from None
    if day > _today(now):
        raise IlgpError(f"--observed-on {day.isoformat()} is in the future")
    return f"{day.isoformat()}T00:00:00Z"


def _photo(photo: str | None) -> tuple[str | None, str | None]:
    if photo is None:
        return None, None
    path = Path(photo)
    if not path.is_file():
        raise IlgpError(f"photo not found: {_short(photo, 200)}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest(), str(path.resolve())


def add_manual(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    gtin: str | None = None,
    internal: str | None = None,
    origin: str | None = None,
    verified: bool = False,
    by: str | None = None,
    ingredients: str | None = None,
    lang: str | None = "he",
    contains: str | Iterable[str] | None = None,
    may_contain: str | Iterable[str] | None = None,
    free_from: str | Iterable[str] | None = None,
    free_from_quote: str | None = None,
    name: str | None = None,
    brand: str | None = None,
    photo: str | None = None,
    note: str | None = None,
    observed_on: str | None = None,
) -> int:
    """Append one owner-typed evidence row. Every rule is validated before anything is written."""
    if (gtin is None) == (internal is None):
        raise IlgpError("give exactly one of --gtin or --internal")
    if gtin is not None:
        subject_kind, subject_key = "gtin", gtin14(_validate_gtin(conn, gtin))
    else:
        chain, code = _parse_internal(internal)
        subject_kind, subject_key = "internal", f"{chain}:{code}"
    if origin not in ORIGINS:
        raise IlgpError(f"unknown origin: {_short(origin)} (use {', '.join(ORIGINS)})")
    recorded_by = _check_by(by)
    if verified and not recorded_by:
        raise IlgpError("--verified requires --by")
    contains_tags = _tag_list(contains, "--contains")
    may_tags = _tag_list(may_contain, "--may-contain")
    free_tags = _tag_list(free_from, "--free-from")
    quote = None
    if free_tags:
        if not verified:
            raise IlgpError("--free-from requires --verified and --by")
        quote = clean_text(free_from_quote, max_len=2000)
        if not quote:
            raise IlgpError("--free-from requires --free-from-quote with the verbatim label wording")
        positive = set(contains_tags or ()) | set(may_tags or ())
        overlap = [tag for tag in free_tags if tag in positive]
        if overlap:
            raise IlgpError("--free-from overlaps --contains/--may-contain: " + ", ".join(overlap))
    elif free_from_quote is not None:
        raise IlgpError("--free-from-quote requires --free-from")
    text = clean_text(ingredients)
    if text is not None and len(text) > MANUAL_TEXT_MAX:
        raise IlgpError(f"ingredients text is longer than {MANUAL_TEXT_MAX} characters")
    if not (text or contains_tags or may_tags or free_tags):
        raise IlgpError("no content: give --ingredients, --contains, --may-contain or --free-from")
    observed_at = _observed_at(observed_on, now)
    attachment_sha256, attachment_path = _photo(photo)
    item = evidence.EvidenceInput(
        subject_kind=subject_kind,
        subject_key=subject_key,
        source="manual",
        origin=origin,
        verification="owner_verified" if verified else "unverified",
        outcome="found" if text else "found_no_ingredients",
        observed_at=observed_at,
        product_name=clean_text(name, max_len=500),
        brand=clean_text(brand, max_len=500),
        ingredients_text=text,
        ingredients_lang=(clean_text(lang, max_len=16) or "he") if text else None,
        contains=contains_tags,
        may_contain=may_tags,
        free_from=free_tags,
        free_from_quote=quote,
        attachment_sha256=attachment_sha256,
        attachment_path=attachment_path,
        recorded_by=recorded_by,
        note=clean_text(note, max_len=2000),
    )
    prepare_evidence(conn, now=now)
    with evidence.write_txn(conn):
        return evidence.append(conn, item, recorded_at=utc_stamp(now))


def _display_name(name: object) -> tuple[str, str]:
    display = clean_text(name, max_len=200) if isinstance(name, str) else None
    key = name_key(name) if isinstance(name, str) else ""
    if not display or not key:
        raise IlgpError("empty name")
    return display, key


def confirm_name(
    conn: sqlite3.Connection, name: str, gtin: str, *, by: str | None, note: str | None, now: datetime
) -> int:
    display, key = _display_name(name)
    recorded_by = _check_by(by)
    code = _validate_gtin(conn, gtin)
    prepare_evidence(conn, now=now)
    with evidence.write_txn(conn):
        return evidence.link_name(
            conn,
            name_key=key,
            name_display=display,
            gtin=code,
            recorded_by=recorded_by,
            note=clean_text(note, max_len=2000),
            recorded_at=utc_stamp(now),
        )


def revoke_name(
    conn: sqlite3.Connection, name: str, *, by: str | None, note: str | None, now: datetime
) -> int:
    display, key = _display_name(name)
    recorded_by = _check_by(by)
    prepare_evidence(conn, now=now)
    with evidence.write_txn(conn):
        return evidence.link_name(
            conn,
            name_key=key,
            name_display=display,
            gtin=None,
            recorded_by=recorded_by,
            note=clean_text(note, max_len=2000),
            recorded_at=utc_stamp(now),
        )


def retract_evidence(
    conn: sqlite3.Connection, evidence_id: int, *, reason: str, by: str | None, now: datetime
) -> int:
    text = clean_text(reason, max_len=2000)
    if not text:
        raise IlgpError("--reason is required")
    recorded_by = _check_by(by)
    if evidence.get_evidence(conn, evidence_id) is None:  # no schema → None, nothing created
        raise IlgpError(f"unknown evidence id: {evidence_id}")
    prepare_evidence(conn, now=now)
    with evidence.write_txn(conn):
        return evidence.retract(
            conn, evidence_id, reason=text, recorded_by=recorded_by, recorded_at=utc_stamp(now)
        )
