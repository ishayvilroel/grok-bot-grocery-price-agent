"""Record portals that are outside the Shufersal and Cerberus downloaders.

A failed or blocked response is stored as-is. There is no proxy, no mirror,
and no second login.
"""

from __future__ import annotations

import logging

import requests

from ilgp.config import AppConfig
from ilgp.errors import DownloadError
from ilgp.http import RateLimiter, make_session, request_response, safe_url
from ilgp.models import ChainSpec

logger = logging.getLogger("ilgp")

_WALL = ("kramericaindustries", "access denied", "captcha", "attention required", "just a moment")


class PortalProbe:
    def __init__(self, cfg: AppConfig, spec: ChainSpec) -> None:
        self.cfg = cfg
        self.spec = spec
        self.session = make_session()
        self.limiter = RateLimiter(cfg.delay_seconds)

    def run(self) -> tuple[str, str]:
        url = self.spec.probe_url
        if not url:
            return "failed", "no probe URL configured"
        try:
            response = request_response(
                self.session,
                self.cfg,
                self.limiter,
                "GET",
                url,
                retries=1,
            )
        except DownloadError as exc:
            return "blocked", f"{exc}. {self.spec.notes}".strip()
        body = ""
        try:
            body = response.text[:800].lower()
        except requests.RequestException:
            body = ""
        where = safe_url(url)
        if response.status_code >= 400:
            return (
                "blocked",
                f"HTTP {response.status_code} from {where}. {self.spec.notes}".strip(),
            )
        if any(marker in body for marker in _WALL):
            return "blocked", f"HTTP {response.status_code} bot or geo wall at {where}"
        return (
            "unsupported",
            f"HTTP {response.status_code} at {where}; reachable, but not ingested. "
            "Only Shufersal and Cerberus HTTPS are downloaded.",
        )


def parse_priceil_rows(payload: object) -> list[dict[str, object]] | None:
    """Return price rows, an empty list, or None when the JSON is not a price list."""
    items = _price_list(payload)
    if items is None:
        return None
    rows: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        price = item.get("price", item.get("itemPrice"))
        store = item.get("storeId", item.get("store_id", item.get("branchId")))
        if price is None or store is None:
            continue
        rows.append(item)
    if not rows and items:
        return None
    return rows


def _price_list(payload: object) -> list[object] | None:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ("prices", "data", "results", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return None


class PriceILProbe:
    """One anonymous sample when enabled. Prices are not copied into the basket."""

    def __init__(self, cfg: AppConfig, spec: ChainSpec) -> None:
        self.cfg = cfg
        self.spec = spec
        self.session = make_session()
        self.limiter = RateLimiter(cfg.delay_seconds)

    def run(self) -> tuple[str, str]:
        if not self.cfg.priceil_enabled:
            return (
                "disabled",
                "PriceIL is off (priceil.enabled = false). No API key is used.",
            )
        url = f"{self.cfg.priceil_base_url}/products/7290004131074/prices"
        try:
            response = request_response(
                self.session,
                self.cfg,
                self.limiter,
                "GET",
                url,
                retries=1,
            )
        except DownloadError as exc:
            return "failed", str(exc)
        if response.status_code in {401, 403}:
            return (
                "failed",
                f"HTTP {response.status_code} from {safe_url(url)}. "
                "Anonymous access was refused. No API key will be created.",
            )
        if response.status_code >= 400:
            return "failed", f"HTTP {response.status_code} from {safe_url(url)}"
        try:
            payload = response.json()
        except ValueError:
            return "failed", f"HTTP {response.status_code} was not JSON"
        rows = parse_priceil_rows(payload)
        if rows is None:
            return (
                "failed",
                "HTTP 200 but the JSON shape was not a price list. Nothing stored.",
            )
        return (
            "ok",
            f"Anonymous sample returned {len(rows)} rows for barcode 7290004131074. "
            "Basket totals stay on Shufersal and Cerberus files.",
        )
