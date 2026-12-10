"""GTIN shape, check-digit, and form helpers (leaf module)."""

from __future__ import annotations

from ilgp.barcodes import barcode_forms

GTIN_LENGTHS = frozenset({8, 12, 13, 14})
_GTIN14 = 14


def _ascii_digits(code: object) -> bool:
    return isinstance(code, str) and code.isascii() and code.isdigit()


def is_gtin_shaped(code: object) -> bool:
    return _ascii_digits(code) and len(code) in GTIN_LENGTHS  # type: ignore[arg-type]


def check_digit_ok(code: object) -> bool:
    if not is_gtin_shaped(code):
        return False
    digits = [int(ch) for ch in code]  # type: ignore[attr-defined]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def gtin14(code: str) -> str:
    if not _ascii_digits(code) or not 1 <= len(code) <= _GTIN14:
        raise ValueError(f"not a 1-14 digit code: {code!r}")
    return code.zfill(_GTIN14)


def has_restricted_prefix(code: str) -> bool:
    """Recognize in-store EAN-8, EAN-13 and UPC-A ranges, independently of checksum."""
    if not is_gtin_shaped(code):
        return False
    if len(code) == 8:
        return code.startswith(("0", "2"))
    # In 14-digit storage, EAN-13 20–29 starts with 02 and UPC-A system 2 with 002.
    return gtin14(code).startswith(("02", "002"))


def same_gtin(a: object, b: object) -> bool:
    if not (is_gtin_shaped(a) and is_gtin_shaped(b)):
        return False
    return a.zfill(_GTIN14) == b.zfill(_GTIN14)  # type: ignore[attr-defined]


def gtin_forms(code: str) -> frozenset[str]:
    forms = set(barcode_forms(code))
    stripped = code.lstrip("0")
    digits = stripped or "0"
    forms.update(digits.zfill(width) for width in range(len(digits), _GTIN14 + 1))
    return frozenset(forms)
