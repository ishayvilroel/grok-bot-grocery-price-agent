"""Gzip, zip, and the encodings chains actually publish."""

from __future__ import annotations

import gzip
import io
import zipfile
from collections.abc import Iterator

from lxml import etree

from ilgp.errors import ParseError


def decompress(data: bytes) -> bytes:
    if not data:
        raise ParseError("empty file")
    raw = data
    if raw[:2] == b"\x1f\x8b" or raw[:3] == b"\x1f\x8b\x08":
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise ParseError(f"gzip decompress failed: {exc}") from exc
    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                names = [name for name in archive.namelist() if not name.endswith("/")]
                if not names:
                    raise ParseError("zip archive has no files")
                xml_names = [name for name in names if name.lower().endswith(".xml")]
                chosen = xml_names[0] if xml_names else names[0]
                return archive.read(chosen)
        except ParseError:
            raise
        except (OSError, zipfile.BadZipFile, KeyError) as exc:
            raise ParseError(f"zip decompress failed: {exc}") from exc
    return raw


def prepare_xml_bytes(data: bytes) -> bytes:
    """Return bytes lxml can parse, including UTF-16 and Windows-1255 Hebrew."""
    raw = decompress(data).lstrip(b"\r\n\t ")
    if raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"<", b"\x00<", b"<\x00")):
        return raw
    head = raw[:200].lower()
    if b"encoding" in head or b"<?xml" in head or b"<" in raw[:80]:
        return raw
    for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "cp1255", "iso-8859-8"):
        try:
            text = raw.decode(encoding)
        except UnicodeError:
            continue
        if "<" in text:
            return text.encode("utf-8")
    return raw


def local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        tag = tag.split("}", 1)[1]
    return tag.lower()


def xml_root(data: bytes) -> etree._Element:
    payload = prepare_xml_bytes(data)
    parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False)
    try:
        root = etree.fromstring(payload, parser)
    except etree.XMLSyntaxError as exc:
        root = _parse_decoded(payload, parser)
        if root is None:
            raise ParseError(f"XML parse failed: {exc}") from exc
    if root is None:
        raise ParseError("XML parse produced no root")
    return root


def _parse_decoded(payload: bytes, parser: etree.XMLParser) -> etree._Element | None:
    for encoding in ("utf-16", "utf-16-le", "utf-16-be", "cp1255", "iso-8859-8", "utf-8"):
        try:
            text = payload.decode(encoding)
        except UnicodeError:
            continue
        if "<" not in text:
            continue
        try:
            return etree.fromstring(text.encode("utf-8"), parser)
        except etree.XMLSyntaxError:
            continue
    return None


def iter_end(data: bytes) -> Iterator[etree._Element]:
    payload = prepare_xml_bytes(data)
    try:
        context = etree.iterparse(
            io.BytesIO(payload),
            events=("end",),
            recover=True,
            huge_tree=True,
            no_network=True,
        )
        yield from (elem for _, elem in context)
        return
    except etree.XMLSyntaxError:
        parser = etree.XMLParser(recover=True, huge_tree=True, resolve_entities=False)
        root = _parse_decoded(payload, parser)
    if root is None:
        raise ParseError("XML parse failed")
    yield from root.iter()


def child_text(elem: etree._Element) -> dict[str, str]:
    found: dict[str, str] = {}
    for child in elem:
        key = local_name(child.tag)
        if not key or key in found:
            continue
        text = (child.text or "").strip()
        if text:
            found[key] = text
    return found


def inside_item(elem: etree._Element) -> bool:
    parent = elem.getparent()
    while parent is not None:
        if local_name(parent.tag) in {"item", "product"}:
            return True
        parent = parent.getparent()
    return False


def first_field(elem: etree._Element, names: set[str]) -> str:
    for node in elem.iter():
        if node is elem or local_name(node.tag) not in names:
            continue
        if inside_item(node):
            continue
        text = (node.text or "").strip()
        if text:
            return text
    return ""


def all_fields(elem: etree._Element, names: set[str]) -> list[str]:
    values: list[str] = []
    for node in elem.iter():
        if node is elem or local_name(node.tag) not in names:
            continue
        if inside_item(node):
            continue
        text = (node.text or "").strip()
        if text and text not in values:
            values.append(text)
    return values


def flag(value: str | None, *, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y"}
