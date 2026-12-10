"""Timed, retried HTTP. Query strings (including SAS tokens) are not logged."""

from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit

import requests

from ilgp.config import AppConfig
from ilgp.errors import DownloadError

logger = logging.getLogger("ilgp")

USER_AGENT = "ilgp/0.1 (Israeli price-transparency client)"
_RETRY_STATUS = {429, 500, 502, 503, 504}


class RateLimiter:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds
        self._next = 0.0

    def wait(self) -> None:
        if self.delay_seconds <= 0:
            return
        moment = time.monotonic()
        if moment < self._next:
            time.sleep(self._next - moment)
        self._next = time.monotonic() + self.delay_seconds


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json,application/xml,application/gzip,*/*",
        }
    )
    return session


def safe_url(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def request_response(
    session: requests.Session,
    cfg: AppConfig,
    limiter: RateLimiter,
    method: str,
    url: str,
    *,
    retries: int | None = None,
    **kwargs: object,
) -> requests.Response:
    attempts = (cfg.retries + 1) if retries is None else max(1, retries)
    timeout = kwargs.pop("timeout", (min(10.0, cfg.timeout_seconds), cfg.timeout_seconds))
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        limiter.wait()
        try:
            response = session.request(method, url, timeout=timeout, **kwargs)  # type: ignore[arg-type]
        except requests.RequestException as exc:
            last = exc
            logger.warning(
                "request failed (%s/%s) %s %s: %s",
                attempt,
                attempts,
                method,
                safe_url(url),
                exc.__class__.__name__,
            )
            if attempt == attempts:
                break
            time.sleep(min(2.0 ** (attempt - 1), 15.0))
            continue
        if response.status_code in _RETRY_STATUS and attempt < attempts:
            logger.warning(
                "HTTP %s (%s/%s) %s",
                response.status_code,
                attempt,
                attempts,
                safe_url(url),
            )
            last = DownloadError(f"HTTP {response.status_code} from {safe_url(url)}")
            time.sleep(min(2.0 ** (attempt - 1), 15.0))
            continue
        return response
    detail = last.__class__.__name__ if last is not None else "request failed"
    message = "" if last is None else str(last)
    if "?" in message or "sig=" in message.lower():
        detail = last.__class__.__name__ if last is not None else detail
    else:
        detail = message or detail
    raise DownloadError(f"{safe_url(url)}: {detail}")


def read_body(response: requests.Response, limit: int = 80_000_000) -> bytes:
    data = response.content
    if len(data) > limit:
        raise DownloadError(f"response from {safe_url(response.url)} is larger than {limit} bytes")
    head = data.lstrip()[:20].lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html") or head.startswith(b"<head"):
        raise DownloadError(f"{safe_url(response.url)} returned an HTML page, not a price file")
    return data
