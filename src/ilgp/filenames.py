"""Government price-file names: PriceFull{chain}-{subchain}-{store}-{yyyymmdd}-{hhmmss}.gz."""

from __future__ import annotations

import re

from ilgp.config import norm_store_id
from ilgp.models import RemoteFile

_KIND = re.compile(r"(?i)^(pricefull|promofull|stores|price|promo)(\d+)")
_DATE = re.compile(r"20\d{6}(?:\d{2,8})?")


def stamp_key(stamp: str) -> str:
    digits = re.sub(r"\D", "", stamp)
    if len(digits) >= 14:
        return digits[:14]
    return digits.ljust(14, "0")


def parse_remote_name(filename: str, url: str = "") -> RemoteFile | None:
    base = filename.replace("\\", "/").split("/")[-1]
    stem = base.split(".")[0]
    match = _KIND.match(stem)
    if not match:
        return None
    kind = match.group(1).lower()
    chain_id = match.group(2)
    segments = [part for part in stem[match.end() :].split("-") if part]
    date_at: int | None = None
    for index, segment in enumerate(segments):
        if _DATE.fullmatch(segment):
            date_at = index
            break
    subchain = ""
    store_id: str | None = None
    if date_at is None:
        stamp = ""
        before: list[str] = []
    else:
        stamp = "".join(segments[date_at:])
        before = segments[:date_at]
    if before:
        if kind == "stores" and all(part.lstrip("0") == "" or len(part) <= 3 for part in before):
            subchain = before[0]
        elif len(before) == 1:
            store_id = norm_store_id(before[0])
            if kind == "stores" and store_id == "0":
                store_id = None
                subchain = before[0]
        else:
            subchain = before[0]
            store_id = norm_store_id(before[-1])
            if kind == "stores" and store_id == "0":
                store_id = None
    return RemoteFile(
        name=base,
        url=url,
        kind=kind,
        store_id=store_id,
        subchain_id=subchain.lstrip("0") if subchain.isdigit() else subchain,
        chain_id=chain_id,
        stamp=stamp_key(stamp),
    )


def latest_file(
    files: list[RemoteFile],
    kind: str,
    store_id: str | None = None,
) -> RemoteFile | None:
    wanted = norm_store_id(store_id) if store_id else None
    matches = [item for item in files if item.kind == kind and (wanted is None or item.store_id == wanted)]
    if kind != "stores":
        matches = [item for item in matches if item.store_id]
    if not matches:
        return None
    return max(matches, key=lambda item: item.stamp)
