"""Promotion eligibility and basket line totals.

Applied:
- percent off and a fixed shekel amount off a unit
- a fixed promo unit price
- quantity deals: MinQty items for DiscountedPrice (for example 2 for 10)

A deal that does not beat the shelf price is ignored. Club-only rows
(ClubId other than 0) are used only for the club total. Public deals are
also available to club members; the lower line total wins. Deals are not
stacked with each other.

Not applied, and listed as complex when they are still in date:
coupons, whole-basket totals, minimum purchase amounts, credit-card clubs
(ClubId 2), gift items, and reward type 6 (discount on a different item).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ilgp.models import Promo
from ilgp.money import mul, percent_fraction, quantize_line, to_agorot
from ilgp.timeutil import as_local

_BUNDLE = re.compile(
    r"(\d+(?:\.\d+)?)\s*ב\s*[-–]?\s*(\d+(?:\.\d+)?)",
)
_BASKET_WORDS = ("סל", "קנייה", "קניה", "ברכישה מעל", "בקנייה מעל")

REASON_TEXT = {
    "coupon": "קופון",
    "basket-total": "סף סל",
    "basket-threshold": "סף קנייה",
    "credit-card": "כרטיס אשראי",
    "gift-item": "פריט מתנה",
    "requires-other-items": "מותנה בפריטים אחרים",
    "unsupported": "מבצע לא נתמך",
}


def norm_club(value: str) -> str:
    text = value.strip()
    if not text:
        return "0"
    if text.isdigit():
        return str(int(text))
    folded = text.casefold()
    if "אשראי" in text or "credit" in folded or "visa" in folded or "ויזה" in text:
        return "2"
    if text in {"כל", "כולם"} or folded in {"all", "public"}:
        return "0"
    return "other"


def audience(promo: Promo) -> str:
    """public, club, or credit."""
    ids = {norm_club(value) for value in promo.club_ids}
    if not ids or ids <= {"0"}:
        return "public"
    if "0" in ids:
        return "public"
    if ids <= {"2"}:
        return "credit"
    return "club"


def classify(promo: Promo, now: datetime) -> tuple[str, str | None]:
    """Return (kind, reason). kind is active math or a skip/complex label."""
    moment = as_local(now)
    if not promo.is_active:
        return "inactive", None
    if promo.start is not None and promo.start > moment:
        return "pending", None
    if promo.end is not None and promo.end < moment:
        return "expired", None
    if promo.is_coupon:
        return "complex", "coupon"
    if promo.is_total:
        return "complex", "basket-total"
    if promo.min_purchase > 0:
        return "complex", "basket-threshold"
    if audience(promo) == "credit":
        return "complex", "credit-card"
    if promo.gift_barcodes:
        return "complex", "gift-item"
    if promo.reward_type == 6:
        return "complex", "requires-other-items"
    if any(word in promo.description for word in _BASKET_WORDS) and promo.min_qty <= 1:
        if promo.discounted_price is None:
            return "complex", "basket-threshold"
    if _BUNDLE.search(promo.description):
        return "quantity", None
    if promo.min_qty > 1 and promo.discounted_price is not None:
        return "quantity", None
    if promo.discounted_price is not None and promo.min_qty <= 1:
        return "fixed", None
    discount_type = promo.discount_type.strip().casefold()
    if promo.reward_type == 2 or discount_type in {"2", "percent", "percentage", "%"}:
        return "percent", None
    if promo.reward_type == 1 or discount_type in {"1", "amount", "nis", "sum"}:
        return "amount", None
    if (
        promo.reward_type is None
        and promo.discount_rate is not None
        and percent_fraction(promo.discount_rate)
    ):
        return "percent", None
    if promo.reward_type == 7 and promo.min_qty >= 2:
        return "bogo", None
    return "complex", "unsupported"


def _bundle_from_text(description: str) -> tuple[Decimal, Decimal] | None:
    match = _BUNDLE.search(description)
    if not match:
        return None
    count = Decimal(match.group(1))
    price = Decimal(match.group(2))
    if count <= 0 or price <= 0:
        return None
    return count, price


def _quantity_is_unit_price(promo: Promo, unit_agorot: int) -> bool:
    """True when DiscountedPrice is each unit, once MinQty is reached.

    DiscountedPricePerMida equal to DiscountedPrice marks a unit price.
    Per-mida equal to DiscountedPrice/MinQty marks a bundle total ("2 for X"),
    which is also the default when the file does not say.
    """
    deal = promo.discounted_price
    per = promo.price_per_mida
    if deal is None:
        return False
    deal_agorot = to_agorot(deal)
    if deal_agorot is None or deal_agorot >= unit_agorot:
        return False
    if per is None:
        return False
    per_agorot = to_agorot(per)
    if per_agorot is None:
        return False
    if abs(per_agorot - deal_agorot) <= 1:
        return True
    return False


def _cap_units(qty: Decimal, promo: Promo) -> Decimal:
    if promo.max_qty is not None and promo.max_qty > 0:
        return min(qty, promo.max_qty)
    return qty


def _bundle_total(unit_agorot: int, qty: Decimal, count: Decimal, deal: Decimal, promo: Promo) -> int | None:
    deal_agorot = to_agorot(deal)
    if deal_agorot is None or deal_agorot <= 0 or count <= 0:
        return None
    groups = int(qty // count)
    if groups <= 0:
        return None
    if not promo.allow_multiple:
        groups = 1
    if promo.max_qty is not None and promo.max_qty > 0:
        groups = min(groups, int(promo.max_qty // count))
    if groups <= 0:
        return None
    covered = count * groups
    remainder = qty - covered
    if remainder < 0:
        remainder = Decimal(0)
    total = groups * deal_agorot + mul(unit_agorot, remainder)
    regular = mul(unit_agorot, qty)
    if total >= regular:
        return None
    return total


def _unit_deal_total(unit_agorot: int, qty: Decimal, deal_agorot: int, promo: Promo) -> int | None:
    if deal_agorot <= 0 or deal_agorot >= unit_agorot:
        return None
    if qty < promo.min_qty:
        return None
    discounted_units = _cap_units(qty, promo)
    rest = qty - discounted_units
    total = mul(deal_agorot, discounted_units) + mul(unit_agorot, rest)
    if total >= mul(unit_agorot, qty):
        return None
    return total


def promo_line_total(unit_agorot: int, qty: Decimal, promo: Promo, now: datetime) -> int | None:
    """Line total in agorot, or None when this promo does not reduce the line."""
    kind, _reason = classify(promo, now)
    if qty <= 0 or unit_agorot <= 0:
        return None
    if kind == "quantity":
        parsed = _bundle_from_text(promo.description)
        if parsed is not None:
            count, price = parsed
            return _bundle_total(unit_agorot, qty, count, price, promo)
        if promo.discounted_price is None or qty < promo.min_qty:
            return None
        if _quantity_is_unit_price(promo, unit_agorot):
            deal = to_agorot(promo.discounted_price)
            if deal is None:
                return None
            return _unit_deal_total(unit_agorot, qty, deal, promo)
        return _bundle_total(unit_agorot, qty, promo.min_qty, promo.discounted_price, promo)
    if kind == "fixed":
        if promo.discounted_price is None:
            return None
        deal = to_agorot(promo.discounted_price)
        if deal is None:
            return None
        return _unit_deal_total(unit_agorot, qty, deal, promo)
    if kind == "percent":
        fraction = percent_fraction(promo.discount_rate)
        if fraction is None or fraction <= 0 or fraction >= 1:
            return None
        if qty < promo.min_qty:
            return None
        discounted_units = _cap_units(qty, promo)
        rest = qty - discounted_units
        gross = Decimal(unit_agorot) * discounted_units
        off = quantize_line(gross * (Decimal(1) - fraction))
        total = off + mul(unit_agorot, rest)
        if total >= mul(unit_agorot, qty):
            return None
        return total
    if kind == "amount":
        if promo.discount_rate is None or qty < promo.min_qty:
            return None
        off = to_agorot(promo.discount_rate)
        if off is None or off <= 0 or off >= unit_agorot:
            return None
        return _unit_deal_total(unit_agorot, qty, unit_agorot - off, promo)
    if kind == "bogo":
        # Reward type 7: every min_qty-th unit is free (2 → 1+1).
        if promo.min_qty < 2 or qty < promo.min_qty:
            return None
        free_groups = int(qty // promo.min_qty)
        if not promo.allow_multiple:
            free_groups = min(free_groups, 1)
        pay_for = qty - Decimal(free_groups)
        total = mul(unit_agorot, pay_for)
        if total >= mul(unit_agorot, qty):
            return None
        return total
    return None


@dataclass(frozen=True)
class LinePrices:
    regular: int
    promo: int
    club: int
    promo_applied: str | None
    club_applied: str | None
    complex: tuple[tuple[str, str], ...]
    missing: bool = False


def _best(
    unit: int,
    qty: Decimal,
    promos: list[Promo],
    now: datetime,
    *,
    include_club: bool,
) -> tuple[int, str | None]:
    regular = mul(unit, qty)
    best_total = regular
    best_label: str | None = None
    for promo in promos:
        who = audience(promo)
        if who == "credit":
            continue
        if who == "club" and not include_club:
            continue
        if who not in {"public", "club"}:
            continue
        total = promo_line_total(unit, qty, promo, now)
        if total is None or total >= best_total:
            continue
        best_total = total
        best_label = promo.description or promo.promo_id or "מבצע"
    return best_total, best_label


def price_line(
    unit_agorot: int | None,
    qty: Decimal,
    promos: list[Promo],
    now: datetime,
) -> LinePrices:
    if unit_agorot is None:
        return LinePrices(0, 0, 0, None, None, (), True)
    complex_notes: list[tuple[str, str]] = []
    for promo in promos:
        kind, reason = classify(promo, now)
        if kind == "complex" and reason:
            label = promo.description or promo.promo_id or "מבצע"
            complex_notes.append((label, reason))
    promo_total, promo_label = _best(unit_agorot, qty, promos, now, include_club=False)
    club_total, club_label = _best(unit_agorot, qty, promos, now, include_club=True)
    return LinePrices(
        regular=mul(unit_agorot, qty),
        promo=promo_total,
        club=club_total,
        promo_applied=promo_label,
        club_applied=club_label,
        complex=tuple(complex_notes),
    )
