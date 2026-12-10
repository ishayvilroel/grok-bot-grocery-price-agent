"""Agora arithmetic. Shelf prices are stored as integer agorot."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
AGORA = Decimal("1")


def to_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if text == "" or text.lower() in {"none", "null"}:
        return None
    try:
        return Decimal(text)
    except Exception:
        return None


def to_agorot(value: object) -> int | None:
    dec = to_decimal(value)
    if dec is None:
        return None
    return int((dec * 100).quantize(AGORA, rounding=ROUND_HALF_UP))


def shekel_text(agorot: int) -> str:
    sign = "-" if agorot < 0 else ""
    n = abs(agorot)
    return f"{sign}{n // 100}.{n % 100:02d}"


def quantize_line(agorot_times_qty: Decimal) -> int:
    return int(agorot_times_qty.quantize(AGORA, rounding=ROUND_HALF_UP))


def mul(unit_agorot: int, qty: Decimal) -> int:
    return quantize_line(Decimal(unit_agorot) * qty)


def percent_fraction(rate: object) -> Decimal | None:
    """Accept 10 or 10.0 as 10 percent, and 0.10 as a fraction."""
    dec = to_decimal(rate)
    if dec is None or dec <= 0:
        return None
    if dec <= 1:
        return dec
    if dec <= 100:
        return (dec / Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return None
