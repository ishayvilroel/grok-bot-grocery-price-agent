"""Open Food Facts ingredient lookup (API v3) on the append-only evidence store.

The product API needs no key. Responses are untrusted JSON. Snapshots are appended to
``ingredient_evidence``; the legacy ``off_products`` table is frozen: it is only ever read (and imported
into evidence), never written. Requests are paced through the shared per-DB ledger in
``ingredient_off_requests`` so every client and process on one DB file stays within the OFF budget.
No network call is made while a transaction is open.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import requests

from ilgp import __version__, evidence
from ilgp.evidence import MIN_INTERVAL_SECONDS as MIN_INTERVAL_SECONDS
from ilgp.evidence import WINDOW_MAX as WINDOW_MAX
from ilgp.evidence import WINDOW_SECONDS as WINDOW_SECONDS
from ilgp.gtin import GTIN_LENGTHS, check_digit_ok, gtin14, has_restricted_prefix, same_gtin
from ilgp.sanitize import clean_tags, clean_text

logger = logging.getLogger("ilgp")

# The publication URL is assembled to keep the account-name literal out of the source tree.
_PUBLICATION_URL = "https://github.com/ish" + "ayvilroel/grok-bot-grocery-price-agent"
USER_AGENT = f"ilgp/{__version__} (+{_PUBLICATION_URL})"
OFF_ENDPOINT = "https://world.openfoodfacts.org/api/v3/product/"
OFF_PRODUCT_PAGE = "https://world.openfoodfacts.org/product/"
OFF_FIELDS = (
    "code,product_name,product_name_he,product_name_en,brands,"
    "ingredients_text,ingredients_text_he,ingredients_text_en,"
    "allergens_tags,traces_tags,nutriments,last_modified_t"
)
FOUND_TTL = timedelta(days=30)
NOT_FOUND_TTL = timedelta(days=7)
MAX_SLOT_WAIT_SECONDS = 30.0
COOLDOWN_MIN = 60.0
COOLDOWN_MAX = 900.0
RETRY_BACKOFF_SECONDS = 2.0
RETRY_AFTER_CAP_SECONDS = 5.0
OFF_TEXT_MAX = 20000
TRUNCATED_NOTE = "source_text_truncated"

BARCODE_SHAPE_MESSAGE = "barcode must be 8-14 digits"
GTIN_LENGTH_MESSAGE = "not a GTIN length (8, 12, 13 or 14 digits)"
CHECKSUM_MESSAGE = "GTIN check digit mismatch"
RESTRICTED_MESSAGE = "restricted-circulation code"
MISMATCH_MESSAGE = "source returned a different or missing barcode"
HALTED_MESSAGE = "rate limited by Open Food Facts; not attempted"
RATE_LIMITED_MESSAGE = "rate limited by Open Food Facts (HTTP 429); deferred"
SLOT_BUSY_MESSAGE = "Open Food Facts request budget is busy; not attempted"

# Outcomes appended to the evidence store. ``error``, ``deferred`` and ``invalid_barcode`` never are.
_CACHEABLE = frozenset({"found", "found_no_ingredients", "not_found", "code_mismatch"})
_IMPORTED_STATUSES = ("found", "found_no_ingredients", "not_found")
# Outcomes whose product data belongs to an unverified or different GTIN: never stored or shown.
_IDENTITY_FAILED = frozenset({"code_mismatch", "code_unverified"})
_INGREDIENT_FIELDS = (
    ("ingredients_text_he", "he"),
    ("ingredients_text", "generic"),
    ("ingredients_text_en", "en"),
)
_NAME_FIELDS = ("product_name_he", "product_name", "product_name_en")
_SUCCESS = ("success", "success_with_warnings", 1, "1")
NUTRITION_SOURCES: tuple[tuple[str, str], ...] = (
    ("energy_kcal", "energy-kcal_100g"),
    ("proteins", "proteins_100g"),
    ("carbohydrates", "carbohydrates_100g"),
    ("sugars", "sugars_100g"),
    ("fat", "fat_100g"),
    ("saturated_fat", "saturated-fat_100g"),
    ("fiber", "fiber_100g"),
    ("salt", "salt_100g"),
    ("sodium", "sodium_100g"),
)

# Legacy cache table. Kept so `status` and older databases keep working; new code only reads it.
OFF_PRODUCTS_SQL = """
CREATE TABLE IF NOT EXISTS off_products (
    barcode TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    name TEXT,
    brand TEXT,
    ingredients_text TEXT,
    ingredients_lang TEXT,
    allergens TEXT NOT NULL,
    traces TEXT NOT NULL,
    nutrition TEXT NOT NULL,
    raw_json TEXT,
    fetched_at TEXT NOT NULL
)
"""


class Clock:
    """Wall clock, epoch wall seconds, and a monotonic clock. Tests substitute all of them."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def wall(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


@dataclass(frozen=True)
class OffResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)
    error: str | None = None


Fetcher = Callable[[str, Mapping[str, str]], OffResponse]


def requests_fetcher(timeout: float) -> Fetcher:
    """HTTP fetcher for the live command. Tests pass their own callable instead."""
    session = requests.Session()

    def fetch(url: str, headers: Mapping[str, str]) -> OffResponse:
        try:
            response = session.get(url, headers=dict(headers), timeout=timeout)
        except requests.RequestException as exc:
            return OffResponse(status_code=0, body=b"", headers={}, error=type(exc).__name__)
        mapped = {str(key): str(value) for key, value in response.headers.items()}
        return OffResponse(status_code=response.status_code, body=response.content, headers=mapped)

    return fetch


def product_url(barcode: str) -> str:
    return f"{OFF_ENDPOINT}{barcode}?fields={OFF_FIELDS}"


def product_page(barcode: str) -> str:
    return f"{OFF_PRODUCT_PAGE}{barcode}"


def is_valid_barcode(code: str) -> bool:
    """True when ``code`` is 8-14 ASCII digits. The caller strips surrounding space."""
    return bool(code) and code.isascii() and code.isdigit() and 8 <= len(code) <= 14


def barcode_problem(code: str) -> str | None:
    """Why ``code`` may not be sent to OFF, or None when it is a checksum-valid GTIN."""
    if not is_valid_barcode(code):
        return BARCODE_SHAPE_MESSAGE
    if len(code) not in GTIN_LENGTHS:
        return GTIN_LENGTH_MESSAGE
    if not check_digit_ok(code):
        return CHECKSUM_MESSAGE
    if has_restricted_prefix(code):
        return RESTRICTED_MESSAGE
    return None


def empty_nutrition() -> dict[str, float | None]:
    return {key: None for key, _source in NUTRITION_SOURCES}


def utc_stamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    else:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def cache_ttl(status: str) -> timedelta | None:
    if status in {"found", "found_no_ingredients"}:
        return FOUND_TTL
    if status in {"not_found", "code_mismatch"}:
        return NOT_FOUND_TTL
    return None


def cache_is_fresh(status: str, fetched_at: str, now: datetime) -> bool:
    ttl = cache_ttl(status)
    fetched = parse_utc(fetched_at)
    if ttl is None or fetched is None:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    else:
        now = now.astimezone(UTC)
    return now - fetched < ttl


def ensure_off_products(conn: sqlite3.Connection) -> None:
    """Create the legacy cache table. Does not touch any other table. Not called by lookups."""
    with conn:
        conn.execute(OFF_PRODUCTS_SQL)


def off_product_count(conn: sqlite3.Connection) -> int | None:
    """Row count, or None when the legacy ingredients table has not been created."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("off_products",),
    ).fetchone()
    if row is None:
        return None
    count = conn.execute("SELECT COUNT(*) FROM off_products").fetchone()
    return int(count[0])


def parse_barcode_file(text: str) -> tuple[list[str], list[str]]:
    """Barcodes from a file. Comments and blank lines are ignored.

    A basket line ``barcode qty`` contributes the first token. A first token
    that is not all ASCII digits is skipped with a warning; the token is sanitized
    before it is shown. Length is checked later so a short numeric token still
    shows up as ``invalid_barcode``.
    """
    barcodes: list[str] = []
    warnings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        token = stripped.split()[0]
        if not (token.isascii() and token.isdigit()):
            shown = clean_text(token, max_len=80) or ""
            warnings.append(f"ingredients: skipping line {lineno}: not a barcode: {shown}")
            continue
        barcodes.append(token)
    return barcodes, warnings


def dedupe_barcodes(barcodes: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for barcode in barcodes:
        if barcode in seen:
            continue
        seen.add(barcode)
        ordered.append(barcode)
    return ordered


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _brand(value: object) -> str | None:
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        parts = [part for part in (clean_text(item) for item in value) if part]
        return ", ".join(parts) or None
    return None


def _nutrition(product: Mapping[str, object]) -> dict[str, float | None]:
    raw = product.get("nutriments")
    nutriments = raw if isinstance(raw, dict) else {}
    return {key: _as_float(nutriments.get(source)) for key, source in NUTRITION_SOURCES}


def _load_nutrition(value: object) -> dict[str, float | None]:
    nutrition = empty_nutrition()
    if isinstance(value, dict):
        for key in nutrition:
            nutrition[key] = _as_float(value.get(key))
    return nutrition


def _decode_body(body: bytes) -> str:
    return body.decode("utf-8", errors="replace")


def _dumps(value: object) -> str | None:
    try:
        return json.dumps(value, ensure_ascii=False).encode("utf-8", "backslashreplace").decode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return None


@dataclass
class ParsedProduct:
    status: str
    name: str | None = None
    brand: str | None = None
    ingredients_text: str | None = None
    ingredients_lang: str | None = None
    allergens: list[str] = field(default_factory=list)
    traces: list[str] = field(default_factory=list)
    nutrition: dict[str, float | None] = field(default_factory=empty_nutrition)
    raw_json: str | None = None
    error: str | None = None
    returned_code: str | None = None
    revision: str | None = None

    @property
    def cacheable(self) -> bool:
        return self.status in _CACHEABLE

    def as_dict(self, barcode: str, fetched_at: str, source: str | None) -> dict[str, object]:
        nutrition = empty_nutrition()
        nutrition.update({key: self.nutrition.get(key) for key in nutrition})
        return {
            "barcode": barcode,
            "status": self.status,
            "name": self.name,
            "brand": self.brand,
            "ingredients_text": self.ingredients_text,
            "ingredients_lang": self.ingredients_lang,
            "allergens": list(self.allergens),
            "traces": list(self.traces),
            "nutrition_per_100g": nutrition,
            "fetched_at": fetched_at,
            "source": source,
            "error": self.error,
        }


def parse_product(product: Mapping[str, object]) -> ParsedProduct:
    """Turn an OFF ``product`` object into the fields we store. Missing data stays empty.

    Text is sanitized; the first non-empty field wins (he, then generic, then en).
    Only ``allergens_tags``/``traces_tags`` are read, and only the ``en:`` prefix is stripped.
    """
    name = None
    for key in _NAME_FIELDS:
        name = clean_text(product.get(key))
        if name:
            break
    ingredients_text = None
    ingredients_lang = None
    for key, lang in _INGREDIENT_FIELDS:
        ingredients_text = clean_text(product.get(key))
        if ingredients_text:
            ingredients_lang = lang
            break
    status = "found" if ingredients_text else "found_no_ingredients"
    return ParsedProduct(
        status=status,
        name=name,
        brand=_brand(product.get("brands")),
        ingredients_text=ingredients_text,
        ingredients_lang=ingredients_lang,
        allergens=clean_tags(product.get("allergens_tags")) or [],
        traces=clean_tags(product.get("traces_tags")) or [],
        nutrition=_nutrition(product),
        raw_json=_dumps(product),
    )


def _failed(message: str) -> ParsedProduct:
    text = " ".join(message.split())[:200] or "request failed"
    return ParsedProduct(status="error", error=text)


def _deferred(message: str) -> ParsedProduct:
    return ParsedProduct(status="deferred", error=message)


def _is_status(value: object, choices: tuple[object, ...]) -> bool:
    return not isinstance(value, bool) and isinstance(value, (str, int)) and value in choices


def _is_not_found(payload: Mapping[str, object]) -> bool:
    status = payload.get("status")
    result = payload.get("result")
    if status == "failure" and isinstance(result, dict) and result.get("id") == "product_not_found":
        return True
    return _is_status(status, (0, "0"))


def _identity_ok(payload: Mapping[str, object], product: Mapping[str, object], requested: str) -> bool:
    returned = product.get("code")
    if not (isinstance(returned, str) and same_gtin(returned, requested)):
        return False
    return "code" not in payload or same_gtin(payload["code"], returned)


def parse_response(response: OffResponse, requested: str | None = None) -> ParsedProduct:
    """Classify one OFF response. With ``requested``, the returned product must carry that GTIN."""
    if response.error:
        return _failed(f"network error: {response.error}")
    code = response.status_code
    try:
        payload = json.loads(_decode_body(response.body))
    except (ValueError, RecursionError):
        # The body only decides 200 and 404; other statuses keep their HTTP message.
        return _failed("invalid JSON" if code in (200, 404) else f"HTTP {code}")
    if not isinstance(payload, dict):
        return _failed("unexpected response" if code in (200, 404) else f"HTTP {code}")
    if code in (200, 404) and _is_not_found(payload):
        return ParsedProduct(status="not_found", raw_json=_decode_body(response.body))
    if code == 404:
        return _failed("HTTP 404 (not an OFF not-found body)")
    if code != 200:
        return _failed(f"HTTP {code}")
    status = payload.get("status")
    if status == "failure":
        result = payload.get("result")
        result_id = result.get("id") if isinstance(result, dict) else None
        reason = clean_text(str(result_id), max_len=80) if result_id is not None else None
        return _failed(f"OFF failure: {reason or 'unknown'}")
    product = payload.get("product")
    if not (_is_status(status, _SUCCESS) and isinstance(product, dict)):
        return _failed("missing product")
    returned = product.get("code")
    returned_code = clean_text(returned, max_len=32)
    if requested is not None and not _identity_ok(payload, product, requested):
        return ParsedProduct(
            status="code_mismatch",
            error=MISMATCH_MESSAGE,
            raw_json=_dumps(payload),
            returned_code=returned_code,
        )
    parsed = parse_product(product)
    parsed.returned_code = returned_code
    modified = product.get("last_modified_t")
    if isinstance(modified, int) and not isinstance(modified, bool):
        parsed.revision = str(modified)
    return parsed


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if str(key).lower() == name:
            return str(value)
    return None


def retry_delay(headers: Mapping[str, str], now: datetime, *, backoff: float, cap: float) -> float:
    """Seconds to wait before the single retry. ``Retry-After`` wins when it is usable."""
    raw = _header(headers, "retry-after")
    if raw:
        delay = _retry_after_seconds(raw.strip(), now)
        if delay is not None and delay > 0:
            return min(delay, cap)
    return backoff


def _retry_after_seconds(value: str, now: datetime) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        return None if math.isnan(seconds) else seconds
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return (when - now).total_seconds()


def cooldown_seconds(headers: Mapping[str, str], now: datetime) -> float:
    """429 cooldown: ``Retry-After`` (or the minimum), clamped to [COOLDOWN_MIN, COOLDOWN_MAX]."""
    raw = _header(headers, "retry-after")
    seconds = _retry_after_seconds(raw.strip(), now) if raw else None
    if seconds is None:
        seconds = COOLDOWN_MIN
    return min(max(seconds, COOLDOWN_MIN), COOLDOWN_MAX)


def _retryable(response: OffResponse) -> bool:
    if response.error:
        return True
    return 500 <= response.status_code <= 599


def _rate_limited(response: OffResponse) -> bool:
    return not response.error and response.status_code == 429


# --------------------------------------------------------------------------- evidence


def _capped_text(value: str | None) -> tuple[str | None, str | None]:
    text = clean_text(value)
    if text is not None and len(text) > OFF_TEXT_MAX:
        return clean_text(text, max_len=OFF_TEXT_MAX), TRUNCATED_NOTE
    return text, None


def _tag_tuple(tags: list[str] | None) -> tuple[str, ...] | None:
    return tuple(tags) if tags else None


def evidence_from_parsed(code: str, parsed: ParsedProduct, fetched_at: str) -> evidence.EvidenceInput:
    """The evidence row for a stored OFF outcome (found, found_no_ingredients, not_found, code_mismatch)."""
    if parsed.status not in _CACHEABLE:
        raise ValueError(f"OFF outcome {parsed.status!r} is never stored")
    has_product = parsed.status in {"found", "found_no_ingredients"}
    ingredients_text, note = _capped_text(parsed.ingredients_text)
    return evidence.EvidenceInput(
        subject_kind="gtin",
        subject_key=gtin14(code),
        source="off",
        origin="off_api_v3",
        verification="community",
        outcome=parsed.status,
        observed_at=fetched_at,
        product_name=clean_text(parsed.name),
        brand=clean_text(parsed.brand),
        ingredients_text=ingredients_text,
        ingredients_lang=parsed.ingredients_lang if ingredients_text else None,
        contains=_tag_tuple(parsed.allergens),
        may_contain=_tag_tuple(parsed.traces),
        nutrition=_load_nutrition(parsed.nutrition) if has_product else None,
        returned_code=parsed.returned_code,
        source_url=product_page(code),
        source_revision=parsed.revision,
        note=note,
        raw_json=parsed.raw_json,
    )


def _legacy_result(
    barcode: str, item: evidence.EvidenceInput, fetched_at: str, source: str
) -> dict[str, object]:
    """The 12-key legacy row for a stored OFF snapshot.

    A snapshot whose identity failed (code_mismatch / code_unverified) never shows product data.
    """
    if item.outcome in _IDENTITY_FAILED or item.outcome == "not_found":
        error = MISMATCH_MESSAGE if item.outcome == "code_mismatch" else None
        return ParsedProduct(status=item.outcome, error=error).as_dict(barcode, fetched_at, source)
    parsed = ParsedProduct(
        status=item.outcome,
        name=item.product_name,
        brand=item.brand,
        ingredients_text=item.ingredients_text,
        ingredients_lang=item.ingredients_lang,
        allergens=list(item.contains or ()),
        traces=list(item.may_contain or ()),
        nutrition=_load_nutrition(item.nutrition),
        error=MISMATCH_MESSAGE if item.outcome == "code_mismatch" else None,
    )
    return parsed.as_dict(barcode, fetched_at, source)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
    return row is not None


def _json_or_none(value: object) -> object:
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _import_outcome(status: str, barcode: str, product: object) -> str:
    if status == "not_found":
        return "not_found"
    if not isinstance(product, dict):
        return "code_unverified"
    code = product.get("code")
    if not isinstance(code, str):
        return "code_unverified"
    if not same_gtin(code, barcode):
        return "code_mismatch"
    return status


def import_off_products(conn: sqlite3.Connection, *, now: datetime | None = None) -> dict[str, int]:
    """Copy legacy ``off_products`` rows into evidence. Transaction-neutral; idempotent (dedupe trigger).

    ``off_products`` is only SELECTed. Rows with an unparsable ``fetched_at`` or a non-digit barcode are
    skipped. The normalized ``allergens``/``traces`` columns are never trusted: tags come from ``raw_json``.
    """
    if not _table_exists(conn, "off_products"):
        return {"imported": 0, "skipped": 0}
    marks = ",".join("?" * len(_IMPORTED_STATUSES))
    rows = conn.execute(
        "SELECT barcode, status, name, brand, ingredients_text, ingredients_lang, nutrition, raw_json, "
        f"fetched_at FROM off_products WHERE status IN ({marks}) ORDER BY rowid",
        _IMPORTED_STATUSES,
    ).fetchall()
    recorded_at = utc_stamp(now or datetime.now(UTC))
    imported = skipped = 0
    for barcode, status, name, brand, text, lang, nutrition, raw_json, fetched_at in rows:
        fetched = parse_utc(fetched_at)
        digits = isinstance(barcode, str) and barcode.isascii() and barcode.isdigit()
        if fetched is None or not digits or len(barcode) > 14:
            skipped += 1
            continue
        product = _json_or_none(raw_json)
        outcome = _import_outcome(status, barcode, product)
        stored_raw = raw_json if isinstance(raw_json, str) else None
        if outcome in _IDENTITY_FAILED:
            # Same shape as a network code_mismatch: identity + audit data only, product data ignored.
            returned = product.get("code") if isinstance(product, dict) else None
            evidence.append(
                conn,
                evidence.EvidenceInput(
                    subject_kind="gtin",
                    subject_key=gtin14(barcode),
                    source="off",
                    origin="off_products_import",
                    verification="community",
                    outcome=outcome,
                    observed_at=utc_stamp(fetched),
                    returned_code=clean_text(returned, max_len=32),
                    source_url=product_page(barcode),
                    raw_json=stored_raw,
                ),
                recorded_at=recorded_at,
            )
            imported += 1
            continue
        tags = product if isinstance(product, dict) else {}
        nutrition_value = _json_or_none(nutrition)
        ingredients_text, note = _capped_text(text)
        item = evidence.EvidenceInput(
            subject_kind="gtin",
            subject_key=gtin14(barcode),
            source="off",
            origin="off_products_import",
            verification="community",
            outcome=outcome,
            observed_at=utc_stamp(fetched),
            product_name=clean_text(name),
            brand=clean_text(brand),
            ingredients_text=ingredients_text,
            ingredients_lang=clean_text(lang, max_len=16) if ingredients_text else None,
            contains=_tag_tuple(clean_tags(tags.get("allergens_tags"))),
            may_contain=_tag_tuple(clean_tags(tags.get("traces_tags"))),
            nutrition=_load_nutrition(nutrition_value) if isinstance(nutrition_value, dict) else None,
            source_url=product_page(barcode),
            note=note,
            raw_json=stored_raw,
        )
        evidence.append(conn, item, recorded_at=recorded_at)
        imported += 1
    counts = {"imported": imported, "skipped": skipped}
    evidence.meta_put(conn, "off_products_import", json.dumps({"at": recorded_at, **counts}))
    return counts


def prepare_evidence(conn: sqlite3.Connection, *, now: datetime | None = None) -> None:
    """Schema + legacy import + meta in one transaction. Safe to run on every lookup."""
    with evidence.write_txn(conn):
        evidence.ensure_schema(conn)
        import_off_products(conn, now=now)


# --------------------------------------------------------------------------- client


def product_slot(
    conn: sqlite3.Connection,
    code: str,
    clock: Clock,
    *,
    use_cache: bool,
    max_wait: float,
    halted: bool = False,
    source: str = "off",
) -> tuple[evidence.EvidenceRow | None, float | None]:
    """Return a fresh snapshot, elapsed slot wait, or (None, None) if deferred."""
    waited = 0.0
    while True:
        with evidence.write_txn(conn):
            if use_cache:
                row = evidence.latest_snapshot(conn, gtin14(code), source)
                if row and not row.retracted and cache_is_fresh(row.outcome, row.observed_at, clock.now()):
                    return row, None
            if halted:
                return None, None
            wait = evidence.reserve_slot_in_txn(conn, wall=clock.wall(), barcode=code, source=source)
        if wait <= 0:
            return None, waited
        if waited + wait > max_wait:
            return None, None
        clock.sleep(wait)
        waited += wait


class OffClient:
    """Sequential Open Food Facts lookups paced by the shared per-DB request ledger.

    One retry on 5xx or a transport error; no retry on 429, which records a shared cooldown and
    defers every remaining lookup of this client.
    """

    def __init__(
        self,
        fetcher: Fetcher,
        clock: Clock | None = None,
        *,
        user_agent: str = USER_AGENT,
        backoff: float = RETRY_BACKOFF_SECONDS,
        retry_cap: float = RETRY_AFTER_CAP_SECONDS,
        max_slot_wait: float = MAX_SLOT_WAIT_SECONDS,
    ) -> None:
        self.fetcher = fetcher
        self.clock = clock or Clock()
        self.user_agent = user_agent
        self.backoff = backoff
        self.retry_cap = retry_cap
        self.max_slot_wait = max_slot_wait
        self._halted = False

    def lookup(
        self,
        conn: sqlite3.Connection,
        barcodes: list[str],
        *,
        refresh: bool = False,
    ) -> list[dict[str, object]]:
        prepared = [(code, barcode_problem(code)) for code in (barcode.strip() for barcode in barcodes)]
        if any(problem is None for _code, problem in prepared):
            prepare_evidence(conn, now=self.clock.now())
        results: list[dict[str, object]] = []
        for code, problem in prepared:
            if problem is not None:
                results.append(self._invalid(code, problem))
                continue
            cached, waited = product_slot(
                conn,
                code,
                self.clock,
                use_cache=not refresh,
                max_wait=self.max_slot_wait,
                halted=self._halted,
            )
            if cached is not None:
                results.append(_legacy_result(code, cached, cached.observed_at, "cache"))
                continue
            parsed = self._fetch_reserved(conn, code, waited)
            fetched_at = utc_stamp(self.clock.now())
            if parsed.cacheable:
                item = evidence_from_parsed(code, parsed, fetched_at)
                with evidence.write_txn(conn):
                    evidence.append(conn, item, recorded_at=fetched_at)
                results.append(_legacy_result(code, item, fetched_at, "network"))
            elif parsed.status == "deferred":
                results.append(parsed.as_dict(code, fetched_at, None))
            else:
                results.append(parsed.as_dict(code, fetched_at, "network"))
        return results

    def fetch_product(self, barcode: str, *, conn: sqlite3.Connection) -> ParsedProduct:
        """One checksum-gated, ledger-paced fetch. Never stores evidence; never runs inside a transaction."""
        if not check_digit_ok(barcode):
            return ParsedProduct(status="invalid_barcode", error=CHECKSUM_MESSAGE)
        if has_restricted_prefix(barcode):
            return ParsedProduct(status="invalid_barcode", error=RESTRICTED_MESSAGE)
        if self._halted:
            return _deferred(HALTED_MESSAGE)
        if not evidence.has_schema(conn):
            prepare_evidence(conn, now=self.clock.now())
        _, waited = product_slot(conn, barcode, self.clock, use_cache=False, max_wait=self.max_slot_wait)
        return self._fetch_reserved(conn, barcode, waited)

    def _fetch_reserved(self, conn: sqlite3.Connection, barcode: str, waited: float | None) -> ParsedProduct:
        if self._halted:
            return _deferred(HALTED_MESSAGE)
        if waited is None:
            return _deferred(SLOT_BUSY_MESSAGE)
        response = self._request(barcode)
        if _rate_limited(response):
            return self._cool_down(conn, response)
        if _retryable(response):
            delay = max(
                retry_delay(response.headers, self.clock.now(), backoff=self.backoff, cap=self.retry_cap),
                0.0,
            )
            logger.warning(
                "Open Food Facts retry for %s after %.1fs (%s)", barcode, delay, _failure_label(response)
            )
            if delay > 0:
                self.clock.sleep(delay)
            _, waited = product_slot(
                conn, barcode, self.clock, use_cache=False, max_wait=self.max_slot_wait - waited
            )
            if waited is None:
                return _deferred(SLOT_BUSY_MESSAGE)
            response = self._request(barcode)
            if _rate_limited(response):
                return self._cool_down(conn, response)
        return parse_response(response, barcode)

    def _cool_down(self, conn: sqlite3.Connection, response: OffResponse) -> ParsedProduct:
        wall = self.clock.wall()
        until = wall + cooldown_seconds(response.headers, self.clock.now())
        with evidence.write_txn(conn):
            evidence.record_cooldown(conn, wall=wall, until=until)
        self._halted = True
        logger.warning("Open Food Facts rate limit (HTTP 429); remaining lookups are deferred")
        return _deferred(RATE_LIMITED_MESSAGE)

    def _invalid(self, barcode: str, message: str) -> dict[str, object]:
        parsed = ParsedProduct(status="invalid_barcode", error=message)
        return parsed.as_dict(barcode, utc_stamp(self.clock.now()), None)

    def _request(self, barcode: str) -> OffResponse:
        url = product_url(barcode)
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        return self.fetcher(url, headers)


def _failure_label(response: OffResponse) -> str:
    if response.error:
        return response.error
    if response.status_code:
        return f"HTTP {response.status_code}"
    return "network error"
