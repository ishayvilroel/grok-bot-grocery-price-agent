"""Basket lines: barcode first, then a Hebrew name.

A name is acceptable only when every query word equals a whole word of the
item, after punctuation is stripped and an optional leading ה or ו is
ignored. Character scores rank those names and never let another name in.
A shared word inside a longer name is not a perfect match. Single-word
produce queries prefer weighed or short internal items when the scores are
close, and a close pair is returned as ambiguous instead of a silent pick.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from rapidfuzz import fuzz

from ilgp.barcodes import barcode_forms, chain_uses_7290000, internal_7290000, stripped_digits
from ilgp.errors import BasketError
from ilgp.models import CatalogEntry, ItemPrice

_BARCODE = re.compile(r"\d{4,14}")
_CUTOFF = 80.0
_AMBIGUOUS_GAP = 5.0
_LOOSE_BONUS = 6.0
# Hebrew letters plus digits and ASCII letters. Niqqud and punctuation drop out.
_WORD = re.compile(r"[0-9A-Za-z\u05D0-\u05EA]+")


@dataclass(frozen=True)
class BasketLine:
    raw: str
    key: str
    qty: Decimal


@dataclass(frozen=True)
class NameCandidate:
    barcode: str
    name: str
    score: float
    chain_key: str = ""
    weighted: bool = False


@dataclass(frozen=True)
class NameDecision:
    """How one query lands inside one set of items (a catalog, or one branch)."""

    status: str
    barcode: str | None
    name: str
    score: float | None
    candidates: tuple[NameCandidate, ...] = ()


@dataclass(frozen=True)
class MatchedLine:
    raw: str
    key: str
    qty: Decimal
    barcode: str | None
    name: str
    method: str
    score: float | None = None
    ambiguous: bool = False
    alternatives: tuple[str, ...] = ()
    candidates: tuple[NameCandidate, ...] = ()


def norm_name(value: str) -> str:
    text = value.strip().replace("״", '"').replace("׳", "'")
    return " ".join(text.split())


def name_tokens(value: str) -> list[str]:
    """Words of a name. Punctuation is removed; Hebrew letters stay whole."""
    return [token.casefold() for token in _WORD.findall(norm_name(value))]


def token_core(token: str) -> str:
    """Drop one leading ו and one leading ה. Other prefixes stay part of the word."""
    if len(token) > 1 and token[0] == "ו":
        token = token[1:]
    if len(token) > 1 and token[0] == "ה":
        token = token[1:]
    return token


def whole_word_match(query: str, name: str) -> bool:
    """True when every query word equals a whole word of the item name."""
    query_tokens = name_tokens(query)
    name_cores = {token_core(token) for token in name_tokens(name)}
    name_cores.discard("")
    if not query_tokens or not name_cores:
        return False
    return all(token_core(token) in name_cores for token in query_tokens)


def _measure_text(entry: CatalogEntry) -> str:
    text = f"{entry.unit_qty} {entry.unit_measure}"
    for src, dst in (('"', ""), ("'", ""), ("״", ""), ("׳", "")):
        text = text.replace(src, dst)
    return "".join(text.casefold().split())


def is_loose_produce(entry: CatalogEntry) -> bool:
    """Weighed / kg / ItemType 0 / a short internal code, the loose-produce signals."""
    if entry.is_weighted or entry.item_type == "0":
        return True
    measure = _measure_text(entry)
    if "kg" in measure or "קג" in measure or "קילו" in measure:
        return True
    code = entry.barcode.strip()
    return code.isdigit() and len(code) <= 7


def name_similarity(query: str, name: str) -> float:
    """0–100. 100 only when the names are equal, and 0 when a query word is missing."""
    left = norm_name(query)
    right = norm_name(name)
    if not left or not right:
        return 0.0
    if not whole_word_match(left, right):
        return 0.0
    if left == right:
        return 100.0
    sort_score = float(fuzz.token_sort_ratio(left, right))
    ratio_score = float(fuzz.ratio(left, right))
    score = max(sort_score, ratio_score)
    left_tokens = left.split()
    right_tokens = right.split()
    starts = right.startswith(left) and (len(right) == len(left) or right[len(left)] == " ")
    if starts:
        extra = max(0, len(right_tokens) - len(left_tokens))
        score = max(score, 94.0 - 3.0 * extra)
    return max(0.0, min(score, 99.0))


def is_barcode_key(value: str) -> bool:
    return _BARCODE.fullmatch(value) is not None


def parse_basket_text(text: str) -> list[BasketLine]:
    lines: list[BasketLine] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            raise BasketError(f"missing quantity: {stripped}")
        qty_text = parts[-1].replace(",", ".")
        try:
            qty = Decimal(qty_text)
        except Exception as exc:
            raise BasketError(f"quantity must be a number: {stripped}") from exc
        if not qty.is_finite() or qty <= 0:
            raise BasketError(f"quantity must be positive: {stripped}")
        key = " ".join(parts[:-1]).strip()
        if not key:
            raise BasketError(f"missing item: {stripped}")
        lines.append(BasketLine(stripped, key, qty))
    if not lines:
        raise BasketError("basket is empty")
    if len(lines) > 500:
        raise BasketError("basket has more than 500 lines")
    return lines


def _canonical_name(group: list[CatalogEntry]) -> str:
    counts = Counter(entry.name for entry in group if entry.name)
    if not counts:
        return ""
    top = counts.most_common()
    top.sort(key=lambda item: (-item[1], -len(item[0]), item[0]))
    return top[0][0]


@dataclass
class _Scored:
    adjusted: float
    name_score: float
    barcode: str
    name: str
    chain_key: str
    weighted: bool


def _candidate(scored: _Scored) -> NameCandidate:
    return NameCandidate(
        barcode=scored.barcode,
        name=scored.name,
        score=scored.name_score,
        chain_key=scored.chain_key,
        weighted=scored.weighted,
    )


def _score_names(query: str, grouped: dict[str, list[CatalogEntry]]) -> list[_Scored]:
    single_word = len(norm_name(query).split()) == 1
    scored: list[_Scored] = []
    for barcode, group in grouped.items():
        best_name = ""
        best_score = -1.0
        loose = any(is_loose_produce(entry) for entry in group)
        chain = group[0].chain_key if group else ""
        for entry in group:
            if not entry.name or not whole_word_match(query, entry.name):
                continue
            value = name_similarity(query, entry.name)
            if value > best_score or (value == best_score and loose and is_loose_produce(entry)):
                best_score = value
                best_name = entry.name
                chain = entry.chain_key or chain
        if best_score < 0:
            continue
        adjusted = best_score + (_LOOSE_BONUS if single_word and loose else 0.0)
        scored.append(
            _Scored(
                adjusted=adjusted,
                name_score=best_score,
                barcode=barcode,
                name=best_name,
                chain_key=chain,
                weighted=loose,
            )
        )
    scored.sort(key=lambda item: (-item.adjusted, -item.name_score, len(item.name), item.barcode))
    return scored


def _short_catalog_hits(code: str, catalog: list[CatalogEntry]) -> tuple[list[CatalogEntry], bool]:
    """7290000 expansion, else a unique 13-digit suffix. The flag is non-unique."""
    stripped = stripped_digits(code)
    if not stripped or len(stripped) > 7:
        return [], False
    by_chain: dict[str, list[str]] = defaultdict(list)
    for entry in catalog:
        by_chain[entry.chain_key].append(entry.barcode)
    expanded = internal_7290000(code)
    if expanded:
        prefixed = [
            entry
            for entry in catalog
            if entry.barcode == expanded
            and chain_uses_7290000(entry.chain_key, by_chain.get(entry.chain_key, []))
        ]
        if prefixed:
            return prefixed, False
    suffix = [
        entry
        for entry in catalog
        if len(entry.barcode) == 13 and entry.barcode.isdigit() and entry.barcode.endswith(stripped)
    ]
    if len({entry.barcode for entry in suffix}) == 1:
        return suffix, False
    if suffix:
        return suffix, True
    return [], False


def _match_barcode(line: BasketLine, catalog: list[CatalogEntry]) -> MatchedLine:
    forms = barcode_forms(line.key)
    hits = [entry for entry in catalog if barcode_forms(entry.barcode) & forms]
    if not hits:
        hits, several_codes = _short_catalog_hits(line.key, catalog)
        if several_codes:
            stripped = stripped_digits(line.key) or line.key
            distinct = []
            seen_names: set[str] = set()
            for entry in hits:
                key = norm_name(entry.name)
                if not key or key in seen_names:
                    continue
                seen_names.add(key)
                distinct.append(entry)
            candidates = tuple(
                NameCandidate(
                    barcode=entry.barcode,
                    name=entry.name,
                    score=100.0,
                    chain_key=entry.chain_key,
                    weighted=is_loose_produce(entry),
                )
                for entry in distinct[:3]
            )
            return MatchedLine(
                raw=line.raw,
                key=line.key,
                qty=line.qty,
                barcode=stripped,
                name="",
                method="barcode",
                score=100.0,
                ambiguous=len(distinct) > 1,
                alternatives=tuple(f"{item.name} ({item.barcode})" for item in distinct[:3]),
                candidates=candidates,
            )
    if not hits:
        return MatchedLine(
            raw=line.raw,
            key=line.key,
            qty=line.qty,
            barcode=None,
            name="",
            method="unmatched",
        )
    standard = [entry for entry in hits if entry.item_type != "0"]
    pool = standard or hits
    counts = Counter(entry.barcode for entry in pool)
    barcode = counts.most_common(1)[0][0]
    chosen = [entry for entry in pool if entry.barcode == barcode] or pool
    names = {norm_name(entry.name) for entry in pool if entry.name}
    distinct = []
    seen_names: set[str] = set()
    for entry in pool:
        key = norm_name(entry.name)
        if not key or key in seen_names:
            continue
        seen_names.add(key)
        distinct.append(entry)
    candidates = tuple(
        NameCandidate(
            barcode=entry.barcode,
            name=entry.name,
            score=100.0,
            chain_key=entry.chain_key,
            weighted=is_loose_produce(entry),
        )
        for entry in distinct[:3]
    )
    several_products = len(names) > 1 and not standard
    return MatchedLine(
        raw=line.raw,
        key=line.key,
        qty=line.qty,
        barcode=barcode if standard else (line.key.lstrip("0") or barcode),
        name="" if several_products else _canonical_name(chosen if standard else pool),
        method="barcode",
        score=100.0,
        ambiguous=several_products,
        alternatives=tuple(f"{item.name} ({item.barcode})" for item in distinct[:3]),
        candidates=candidates if several_products else (),
    )


def resolve_name(query: str, entries: list[CatalogEntry]) -> NameDecision:
    """Best name inside this item list. 100 only for an equal name; close names stay open."""
    grouped: dict[str, list[CatalogEntry]] = defaultdict(list)
    for entry in entries:
        if entry.barcode:
            grouped[entry.barcode].append(entry)
    scored = _score_names(query, grouped)
    if not scored or scored[0].adjusted < _CUTOFF:
        return NameDecision("missing", None, "", None, ())
    best = scored[0]
    close = [
        item for item in scored if item.adjusted >= _CUTOFF and best.adjusted - item.adjusted < _AMBIGUOUS_GAP
    ]
    distinct_names = {norm_name(item.name) for item in close}
    if len(close) > 1 and len(distinct_names) > 1:
        top = [item for item in scored if item.adjusted >= _CUTOFF][:3]
        return NameDecision(
            "ambiguous",
            None,
            "",
            best.name_score,
            tuple(_candidate(item) for item in top),
        )
    return NameDecision("match", best.barcode, best.name, best.name_score, ())


def resolve_branch_name(query: str, chain_key: str, items: dict[str, ItemPrice]) -> NameDecision:
    """Pick the best name inside one branch. A different branch may pick a different barcode."""
    entries = [
        CatalogEntry(
            barcode=item.barcode,
            name=item.name,
            manufacturer=item.manufacturer,
            chain_key=chain_key,
            is_weighted=item.is_weighted,
            unit_qty=item.unit_qty,
            unit_measure=item.unit_measure,
            item_type=item.item_type,
        )
        for item in items.values()
    ]
    return resolve_name(query, entries)


def _match_name(line: BasketLine, grouped: dict[str, list[CatalogEntry]]) -> MatchedLine:
    decision = resolve_name(line.key, [entry for group in grouped.values() for entry in group])
    if decision.status == "missing":
        return MatchedLine(
            raw=line.raw,
            key=line.key,
            qty=line.qty,
            barcode=None,
            name="",
            method="unmatched",
        )
    if decision.status == "ambiguous":
        return MatchedLine(
            raw=line.raw,
            key=line.key,
            qty=line.qty,
            barcode=None,
            name="",
            method="ambiguous",
            score=decision.score,
            ambiguous=True,
            alternatives=tuple(f"{item.name} ({item.barcode})" for item in decision.candidates),
            candidates=decision.candidates,
        )
    return MatchedLine(
        raw=line.raw,
        key=line.key,
        qty=line.qty,
        barcode=decision.barcode,
        name=decision.name,
        method="name",
        score=decision.score,
        ambiguous=False,
        alternatives=(),
        candidates=(),
    )


def match_basket(lines: list[BasketLine], catalog: list[CatalogEntry]) -> list[MatchedLine]:
    grouped: dict[str, list[CatalogEntry]] = defaultdict(list)
    for entry in catalog:
        grouped[entry.barcode].append(entry)
    matched: list[MatchedLine] = []
    for line in lines:
        if _BARCODE.fullmatch(line.key):
            matched.append(_match_barcode(line, catalog))
            continue
        matched.append(_match_name(line, grouped))
    return matched
