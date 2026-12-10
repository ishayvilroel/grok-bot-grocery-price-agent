"""Opt-in secondary ingredient declarations from public SekerShook product pages."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from html.parser import HTMLParser

import requests

from ilgp import evidence
from ilgp.gtin import check_digit_ok, gtin14, has_restricted_prefix, same_gtin
from ilgp.off import (
    MAX_SLOT_WAIT_SECONDS,
    OFF_TEXT_MAX,
    TRUNCATED_NOTE,
    USER_AGENT,
    Clock,
    Fetcher,
    OffResponse,
    cooldown_seconds,
    prepare_evidence,
    product_slot,
    utc_stamp,
)
from ilgp.sanitize import clean_text

_BASE = "https://sekershook.com/p/"
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_HEADINGS = frozenset("h1 h2 h3 h4 h5 h6".split())


class _ProductPage(HTMLParser):
    """Capture JSON-LD and the first paragraph following the ingredients heading inside the product screen."""

    def __init__(self) -> None:
        super().__init__()
        self.products: list[dict] = []
        self.has_screen = False
        self.text: str | None = None
        self.lang: str | None = None
        self.stack: list[str] = []
        self.screen = self.section = self.capture = 0
        self.heading_matches = False
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in _VOID:
            if tag == "br" and self.capture:
                self.parts.append(" ")
            return
        self.stack.append(tag)
        depth = len(self.stack)
        testid = attrs.get("data-testid")
        if tag == "html":
            self.lang = clean_text(attrs.get("lang"), max_len=16)
        if testid == "product-screen":
            self.has_screen = True
            self.screen = depth
        if self.screen and testid == "product-ingredients":
            self.section = depth
            self.heading_matches = False
        if self.capture:
            return
        json_ld = tag == "script" and attrs.get("type") == "application/ld+json"
        paragraph = tag == "p" and self.heading_matches and self.text is None
        if json_ld or (self.section and (tag in _HEADINGS or paragraph)):
            self.capture = depth
            self.parts = []

    def handle_endtag(self, tag):
        if tag not in self.stack:
            return
        depth = len(self.stack) - self.stack[::-1].index(tag)
        if self.capture >= depth:
            if self.capture == depth:
                self._finish(tag)
            self.capture = 0
        if self.section >= depth:
            self.section = 0
            self.heading_matches = False
        if self.screen >= depth:
            self.screen = 0
        del self.stack[depth - 1 :]

    def handle_data(self, data):
        if self.capture and not any(t in {"script", "style", "template"} for t in self.stack[self.capture :]):
            self.parts.append(data)

    def _finish(self, tag: str) -> None:
        value = "".join(self.parts)
        if tag in _HEADINGS:
            self.heading_matches = clean_text(value) == "רכיבים"
        elif tag == "p":
            self.text = clean_text(value)
            self.heading_matches = False
        elif tag == "script":
            try:
                data = json.loads(value)
            except (ValueError, RecursionError):
                return
            nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
            if isinstance(nodes, list):
                self.products.extend(n for n in nodes if isinstance(n, dict) and n.get("@type") == "Product")

    def observation(self, code: str, stamp: str) -> evidence.EvidenceInput:
        fields = {}
        outcome = "not_found"
        if self.has_screen and self.products:
            product = self.products[0]
            codes = [product[key] for key in ("gtin13", "gtin") if key in product]
            fields["returned_code"] = clean_text(codes[0], max_len=32) if codes else None
            if len(self.products) != 1 or not codes or not all(same_gtin(c, code) for c in codes):
                outcome = "code_mismatch"
            else:
                brand = product.get("brand")
                outcome = "found" if self.text else "found_no_ingredients"
                fields.update(
                    product_name=clean_text(product.get("name"), max_len=500),
                    brand=clean_text(brand.get("name"), max_len=500) if isinstance(brand, dict) else None,
                    ingredients_text=clean_text(self.text, max_len=OFF_TEXT_MAX),
                    ingredients_lang=(self.lang or "generic") if self.text else None,
                    note=TRUNCATED_NOTE if self.text and len(self.text) > OFF_TEXT_MAX else None,
                )
        return evidence.EvidenceInput(
            subject_kind="gtin",
            subject_key=gtin14(code),
            source="sekershook",
            origin="sekershook_web",
            verification="unverified",
            outcome=outcome,
            observed_at=stamp,
            source_url=_BASE + code,
            **fields,
        )


def fetch_page(url: str, headers: Mapping[str, str]) -> OffResponse:
    response = requests.get(url, headers=headers, timeout=10, allow_redirects=False)
    return OffResponse(response.status_code, response.content, response.headers)


class SekerShookClient:
    def __init__(self, fetcher: Fetcher = fetch_page, clock: Clock | None = None) -> None:
        self.fetcher = fetcher
        self.clock = clock or Clock()
        self.halted = False

    def lookup(self, conn: sqlite3.Connection, code: str, *, refresh: bool = False) -> dict:
        """Called after the OFF lookup prepared the schema and the service approved an exact GTIN."""
        if not check_digit_ok(code) or has_restricted_prefix(code):
            return {"status": "invalid_barcode", "error": "invalid GTIN"}
        if not evidence.has_schema(conn):
            prepare_evidence(conn, now=self.clock.now())
        row, waited = product_slot(
            conn,
            code,
            self.clock,
            use_cache=not refresh,
            source="sekershook",
            halted=self.halted,
            max_wait=MAX_SLOT_WAIT_SECONDS,
        )
        if row is not None:
            return {"status": row.outcome, "source": "cache"}
        if waited is None:
            return {"status": "deferred", "error": "SekerShook request budget is busy"}
        try:
            response = self.fetcher(_BASE + code, {"User-Agent": USER_AGENT, "Accept": "text/html"})
        except (requests.RequestException, OSError) as exc:
            return {"status": "fetch_failed", "error": f"SekerShook: {type(exc).__name__}"}
        if response.error:
            return {"status": "fetch_failed", "error": "SekerShook network error"}
        status = response.status_code
        if status == 429 or 500 <= status < 600:
            delay = cooldown_seconds(response.headers, self.clock.now())
            with evidence.write_txn(conn):
                wall = self.clock.wall()
                evidence.record_cooldown(conn, source="sekershook", wall=wall, until=wall + delay)
            self.halted = True
            return {"status": "deferred", "error": f"SekerShook HTTP {status}"}
        if status not in (200, 404):
            return {"status": "fetch_failed", "error": f"SekerShook HTTP {status}"}
        page = _ProductPage()
        if status == 200:
            try:
                page.feed(response.body.decode("utf-8"))
                page.close()
            except (ValueError, AssertionError, RecursionError):
                return {"status": "fetch_failed", "error": "invalid SekerShook HTML"}
        stamp = utc_stamp(self.clock.now())
        item = page.observation(code, stamp)
        with evidence.write_txn(conn):
            evidence.append(conn, item, recorded_at=stamp)
        return {"status": item.outcome, "source": "network"}
