"""Shufersal publishes file links at prices.shufersal.co.il. No login."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

from lxml import html as lxml_html

from ilgp.chains import (
    SHUFERSAL_CAT_PRICE_FULL,
    SHUFERSAL_CAT_PROMO_FULL,
    SHUFERSAL_CAT_STORES,
    SHUFERSAL_LIST,
)
from ilgp.config import AppConfig, norm_store_id
from ilgp.errors import DownloadError, MissingFile
from ilgp.filenames import latest_file, parse_remote_name
from ilgp.http import RateLimiter, make_session, read_body, request_response, safe_url
from ilgp.models import ChainSpec, FetchedFile, RemoteFile, StoreRef

logger = logging.getLogger("ilgp")

_BASE = "https://prices.shufersal.co.il/"


def parse_shufersal_listing(html: str) -> list[RemoteFile]:
    hrefs: list[str] = []
    try:
        document = lxml_html.fromstring(html)
        hrefs = [str(value) for value in document.xpath("//a/@href")]
    except Exception:
        hrefs = []
    if not hrefs:
        hrefs = re.findall(r"""href=["']([^"']+)["']""", html, flags=re.IGNORECASE)
    found: list[RemoteFile] = []
    seen: set[str] = set()
    for href in hrefs:
        absolute = urljoin(_BASE, href)
        name = absolute.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        parsed = parse_remote_name(name, absolute)
        if parsed is None or parsed.name in seen:
            continue
        if parsed.kind not in {"stores", "pricefull", "promofull", "price", "promo"}:
            continue
        seen.add(parsed.name)
        found.append(parsed)
    return found


def listing_page_count(html: str) -> int:
    text = html.replace("&amp;", "&")
    numbers = [int(value) for value in re.findall(r"[?&]page=(\d+)", text)]
    return max(numbers) if numbers else 1


class ShufersalClient:
    def __init__(self, cfg: AppConfig, spec: ChainSpec) -> None:
        self.cfg = cfg
        self.spec = spec
        self.session = make_session()
        self.limiter = RateLimiter(cfg.delay_seconds)

    def fetch_stores(self) -> FetchedFile:
        listed = self._list(SHUFERSAL_CAT_STORES, None, page_cap=5)
        chosen = latest_file(listed, "stores")
        if chosen is None:
            raise MissingFile("Shufersal listing had no Stores file")
        return self._download(chosen)

    def fetch_price(self, store: StoreRef) -> FetchedFile:
        return self._fetch_store_file(store, "pricefull", SHUFERSAL_CAT_PRICE_FULL)

    def fetch_promo(self, store: StoreRef) -> FetchedFile:
        return self._fetch_store_file(store, "promofull", SHUFERSAL_CAT_PROMO_FULL)

    def _fetch_store_file(self, store: StoreRef, kind: str, cat_id: str) -> FetchedFile:
        listed = self._list(cat_id, store.store_id, page_cap=3)
        chosen = latest_file(listed, kind, store.store_id)
        if chosen is None:
            raise MissingFile(f"Shufersal has no {kind} for store {store.store_id}")
        return self._download(chosen)

    def _list(self, cat_id: str, store_id: str | None, *, page_cap: int) -> list[RemoteFile]:
        files: list[RemoteFile] = []
        seen: set[str] = set()
        page = 1
        while page <= page_cap:
            params: dict[str, str] = {"catID": cat_id, "page": str(page)}
            if store_id:
                params["storeId"] = norm_store_id(store_id)
            response = request_response(
                self.session,
                self.cfg,
                self.limiter,
                "GET",
                SHUFERSAL_LIST,
                params=params,
            )
            if response.status_code >= 400:
                raise DownloadError(
                    f"Shufersal listing HTTP {response.status_code} ({safe_url(response.url)})"
                )
            batch = parse_shufersal_listing(response.text)
            fresh = [item for item in batch if item.name not in seen]
            for item in fresh:
                seen.add(item.name)
                files.append(item)
            logger.info(
                "shufersal cat %s store %s page %s: %s files",
                cat_id,
                store_id or "-",
                page,
                len(batch),
            )
            if not fresh or page >= listing_page_count(response.text):
                break
            page += 1
        return files

    def _download(self, remote: RemoteFile) -> FetchedFile:
        logger.info("download %s", remote.name)
        response = request_response(self.session, self.cfg, self.limiter, "GET", remote.url)
        if response.status_code >= 400:
            raise DownloadError(f"Shufersal file HTTP {response.status_code} ({remote.name})")
        return FetchedFile(remote.name, read_body(response))
