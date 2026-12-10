"""Cerberus HTTPS portal used by chains that publish a public user and an empty password.

The FTP host url.retail.publishedprices.co.il is not used: it times out from
outside Israel. A failed HTTPS login is recorded and not routed around.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from urllib.parse import quote, urlsplit

from ilgp.chains import CERBERUS_HOSTS
from ilgp.config import AppConfig
from ilgp.errors import DownloadError, MissingFile
from ilgp.filenames import latest_file, parse_remote_name, stamp_key
from ilgp.http import RateLimiter, make_session, read_body, request_response
from ilgp.models import ChainSpec, FetchedFile, RemoteFile, StoreRef

logger = logging.getLogger("ilgp")

_CSRF = (
    re.compile(r'name="csrftoken"\s+content="([^"]+)"', re.IGNORECASE),
    re.compile(r"name='csrftoken'\s+content='([^']+)'", re.IGNORECASE),
    re.compile(r'name="csrftoken"\s+value="([^"]+)"', re.IGNORECASE),
    re.compile(r'content="([^"]+)"\s+name="csrftoken"', re.IGNORECASE),
    re.compile(r'<input[^>]*name="csrftoken"[^>]*value="([^"]+)"', re.IGNORECASE),
)


def csrf_token(html: str) -> str | None:
    for pattern in _CSRF:
        match = pattern.search(html)
        if match:
            return match.group(1)
    return None


def coerce_dir_row(row: object) -> tuple[str, str]:
    if isinstance(row, dict):
        name = str(row.get("name") or row.get("Name") or row.get("filename") or "")
        when = str(row.get("time") or row.get("date") or row.get("mtime") or "")
        return name, when
    if isinstance(row, list):
        strings = [str(value) for value in row if isinstance(value, (str, int, float))]
        name = next(
            (value for value in strings if value.lower().endswith((".gz", ".xml", ".zip"))),
            "",
        )
        if not name and strings:
            name = strings[0]
        when = next((value for value in strings if value[:2] == "20" and "-" in value), "")
        return name, when
    return "", ""


_FOLDER_TYPES = {"folder", "dir", "directory"}
_UP_TYPES = {"up", "back"}
_UP_NAMES = {"go up one folder", "..", "."}
_NAMED_SEARCHES = ("Stores", "PriceFull", "PromoFull")


def login_rejected(url: str) -> bool:
    path = urlsplit(url).path.rstrip("/").lower()
    return path.endswith("/login") or path.endswith("/login/user")


def split_directory_rows(rows: list[object]) -> tuple[list[object], list[str]]:
    """Separate price files from portal folders. 'Go up' rows are dropped."""
    files: list[object] = []
    folders: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            kind = str(row.get("type") or row.get("typeLabel") or "").casefold()
            name = str(row.get("name") or "").strip()
            if kind in _UP_TYPES or name.casefold() in _UP_NAMES:
                continue
            if kind in _FOLDER_TYPES and name:
                folders.append(name)
                continue
        files.append(row)
    return files, folders


def file_download_url(host: str, directory: str, name: str) -> str:
    parts = [part for part in directory.replace("\\", "/").split("/") if part not in {"", "."}]
    parts.append(name.replace("\\", "/").split("/")[-1])
    encoded = "/".join(quote(part) for part in parts)
    return f"{host.rstrip('/')}/file/d/{encoded}"


def files_from_directory(
    rows: list[object],
    base: str,
    directory: str = "",
) -> list[RemoteFile]:
    found: list[RemoteFile] = []
    seen: set[str] = set()
    file_rows, _folders = split_directory_rows(rows)
    for row in file_rows:
        name, when = coerce_dir_row(row)
        if not name or name in seen:
            continue
        parsed = parse_remote_name(name, file_download_url(base, directory, name))
        if parsed is None:
            continue
        if not parsed.stamp.strip("0") and when:
            parsed = replace(parsed, stamp=stamp_key(re.sub(r"\D", "", when)))
        seen.add(name)
        found.append(parsed)
    return found


class CerberusClient:
    def __init__(self, cfg: AppConfig, spec: ChainSpec) -> None:
        self.cfg = cfg
        self.spec = spec
        self.session = make_session()
        self.limiter = RateLimiter(cfg.delay_seconds)
        self._files: list[RemoteFile] | None = None

    def fetch_stores(self) -> FetchedFile:
        chosen = latest_file(self._listing(), "stores")
        if chosen is None:
            raise MissingFile(f"{self.spec.name_en}: no Stores file in the portal listing")
        return self._download(chosen)

    def fetch_price(self, store: StoreRef) -> FetchedFile:
        return self._fetch_kind(store, "pricefull")

    def fetch_promo(self, store: StoreRef) -> FetchedFile:
        return self._fetch_kind(store, "promofull")

    def _fetch_kind(self, store: StoreRef, kind: str) -> FetchedFile:
        chosen = latest_file(self._listing(), kind, store.store_id)
        if chosen is None:
            raise MissingFile(f"{self.spec.name_en}: no {kind} for store {store.store_id}")
        return self._download(chosen)

    def _listing(self) -> list[RemoteFile]:
        if self._files is not None:
            return self._files
        errors: list[str] = []
        for host in CERBERUS_HOSTS:
            try:
                self._files = self._login_and_list(host)
                logger.info(
                    "%s listing via %s: %s files",
                    self.spec.key,
                    host,
                    len(self._files),
                )
                return self._files
            except DownloadError as exc:
                errors.append(f"{host}: {exc}")
                if "login was not accepted" in str(exc):
                    break
                self.session = make_session()
        raise DownloadError(f"{self.spec.name_en} ({self.spec.username}): " + " | ".join(errors))

    def _login_and_list(self, host: str) -> list[RemoteFile]:
        username = self.spec.username
        login_page = request_response(self.session, self.cfg, self.limiter, "GET", f"{host}/login")
        if login_page.status_code >= 400:
            raise DownloadError(f"login page HTTP {login_page.status_code}")
        token = csrf_token(login_page.text) or self.session.cookies.get("csrftoken")
        if not token:
            raise DownloadError("login page had no csrftoken")
        posted = request_response(
            self.session,
            self.cfg,
            self.limiter,
            "POST",
            f"{host}/login/user",
            data={"username": username, "password": "", "csrftoken": token},
        )
        if posted.status_code >= 400:
            raise DownloadError(f"login HTTP {posted.status_code} for user {username}")
        if login_rejected(posted.url):
            raise DownloadError(f"login was not accepted for user {username}")
        file_page = request_response(self.session, self.cfg, self.limiter, "GET", f"{host}/file")
        if file_page.status_code >= 400:
            raise DownloadError(f"file page HTTP {file_page.status_code}")
        dir_token = csrf_token(file_page.text) or self.session.cookies.get("csrftoken") or token
        found = self._walk(host, dir_token, "", 0, set())
        if not found:
            raise DownloadError(f"portal accepted user {username} but listed no price files")
        return found

    def _directory_rows(self, host: str, token: str, cd: str, query: str) -> list[object]:
        directory = request_response(
            self.session,
            self.cfg,
            self.limiter,
            "POST",
            f"{host}/file/json/dir",
            data={
                "sSearch": query,
                "iDisplayLength": "100000",
                "csrftoken": token,
                "cd": cd or "/",
            },
        )
        if directory.status_code >= 400:
            raise DownloadError(f"directory HTTP {directory.status_code} ({query or 'all'} {cd or '/'})")
        content_type = (directory.headers.get("content-type") or "").lower()
        head = directory.content[:20].lstrip().lower()
        if "html" in content_type or head.startswith((b"<!doctype", b"<html")):
            raise DownloadError("login was not accepted; directory returned HTML")
        try:
            payload = directory.json()
        except ValueError as exc:
            raise DownloadError(f"directory was not JSON (HTTP {directory.status_code})") from exc
        rows = payload.get("aaData") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise DownloadError("directory JSON had no aaData list")
        return rows

    def _walk(self, host: str, token: str, cd: str, depth: int, seen_dirs: set[str]) -> list[RemoteFile]:
        if cd in seen_dirs or depth > 2:
            return []
        seen_dirs.add(cd)
        rows = self._directory_rows(host, token, cd, "")
        file_rows, folders = split_directory_rows(rows)
        if not any(parse_remote_name(name) for name, _when in map(coerce_dir_row, file_rows)):
            for query in _NAMED_SEARCHES:
                extra = self._directory_rows(host, token, cd, query)
                more_files, more_folders = split_directory_rows(extra)
                file_rows.extend(more_files)
                for folder in more_folders:
                    if folder not in folders:
                        folders.append(folder)
        found = files_from_directory(file_rows, host, cd)
        if depth >= 2:
            return found
        for folder in folders:
            child = f"{cd}/{folder}" if cd else folder
            found.extend(self._walk(host, token, child, depth + 1, seen_dirs))
        return found

    def _download(self, remote: RemoteFile) -> FetchedFile:
        logger.info("download %s %s", self.spec.key, remote.name)
        response = request_response(self.session, self.cfg, self.limiter, "GET", remote.url)
        if response.status_code >= 400:
            raise DownloadError(f"{remote.name} HTTP {response.status_code}")
        return FetchedFile(remote.name, read_body(response))
