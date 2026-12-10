"""Barcode forms for receipt PLUs, EAN-8, and EAN-13.

A short code such as 964775 is compared with the same digits, with leading
zeros removed, and with EAN-8 / EAN-13 padding. Chain-internal codes
(ItemType 0) stay on the branch that published them; a standard barcode wins
when both share a lookup key in one branch.
"""

from __future__ import annotations

from ilgp.models import BranchState, ItemPrice

_EAN8 = 8
_EAN13 = 13
_SHORT_MAX = 7
# Shufersal (and other chains that publish the same internal range) store a
# receipt PLU N as the 13-digit code 7290000 + N, with N zero-padded to 6 digits.
_INTERNAL_PREFIX = "7290000"


def stripped_digits(code: str) -> str:
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    return digits.lstrip("0")


def internal_7290000(code: str) -> str | None:
    """Map a short code N to the 13-digit 7290000 + N form, when N fits in 6 digits."""
    stripped = stripped_digits(code)
    if not stripped or len(stripped) > 6:
        return None
    expanded = _INTERNAL_PREFIX + stripped.zfill(6)
    if len(expanded) != _EAN13:
        return None
    return expanded


def chain_uses_7290000(chain_key: str, barcodes: list[str]) -> bool:
    """Shufersal always; any other chain that actually publishes 7290000… codes."""
    if chain_key == "shufersal":
        return True
    return any(len(barcode) == _EAN13 and barcode.startswith(_INTERNAL_PREFIX) for barcode in barcodes)


def barcode_forms(code: str) -> set[str]:
    digits = "".join(ch for ch in str(code) if ch.isdigit())
    if not digits:
        return set()
    stripped = digits.lstrip("0") or "0"
    forms = {digits, stripped}
    if len(stripped) <= _EAN8:
        forms.add(stripped.zfill(_EAN8))
    if len(stripped) <= _EAN13:
        forms.add(stripped.zfill(_EAN13))
    return forms


def price_index(items: dict[str, ItemPrice]) -> dict[str, list[ItemPrice]]:
    index: dict[str, list[ItemPrice]] = {}
    seen: set[int] = set()
    for item in items.values():
        marker = id(item)
        if marker in seen:
            continue
        seen.add(marker)
        for key in barcode_forms(item.barcode):
            bucket = index.setdefault(key, [])
            if all(other.barcode != item.barcode for other in bucket):
                bucket.append(item)
    return index


def _prefer(hits: list[ItemPrice], code: str) -> ItemPrice:
    standard = [item for item in hits if item.item_type != "0"]
    pool = standard or hits
    pool.sort(key=lambda item: (item.barcode != code, -len(item.barcode), item.barcode))
    return pool[0]


def find_item(state: BranchState, code: str) -> ItemPrice | None:
    """Resolve a basket code against one branch.

    Tries the code, leading-zero stripping, and EAN-8 / EAN-13 padding first.
    A short receipt code then tries the chain's 7290000 + N form when that
    chain publishes those codes, and finally a 13-digit barcode that ends
    with the short code when that suffix is unique in the branch.
    """
    if state.price_index is None:
        state.price_index = price_index(state.prices)
    hits: list[ItemPrice] = []
    seen: set[str] = set()
    for key in barcode_forms(code):
        for item in state.price_index.get(key, []):
            if item.barcode in seen:
                continue
            seen.add(item.barcode)
            hits.append(item)
    if hits:
        return _prefer(hits, code)

    stripped = stripped_digits(code)
    if not stripped or len(stripped) > _SHORT_MAX:
        return None
    barcodes = [item.barcode for item in state.prices.values()]
    expanded = internal_7290000(code)
    if expanded and chain_uses_7290000(state.chain_key, barcodes):
        item = state.prices.get(expanded)
        if item is None:
            for candidate in state.prices.values():
                if candidate.barcode == expanded:
                    item = candidate
                    break
        if item is not None:
            return item
    suffix = [
        item
        for item in state.prices.values()
        if len(item.barcode) == _EAN13 and item.barcode.isdigit() and item.barcode.endswith(stripped)
    ]
    unique = {item.barcode: item for item in suffix}
    if len(unique) == 1:
        return next(iter(unique.values()))
    return None
