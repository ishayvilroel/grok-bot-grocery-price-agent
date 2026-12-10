"""Price-transparency XML: stores, PriceFull, and PromoFull.

Tag names are matched case-insensitively. Item/Product and Promotion/Sale
are both accepted. Nested gift items are kept apart from the purchased barcodes.
"""

from __future__ import annotations

from decimal import Decimal

from lxml import etree

from ilgp.config import norm_store_id
from ilgp.errors import ParseError
from ilgp.models import ItemPrice, PriceFile, Promo, Store
from ilgp.money import to_agorot, to_decimal
from ilgp.timeutil import parse_when
from ilgp.xmlutil import (
    all_fields,
    child_text,
    first_field,
    flag,
    iter_end,
    local_name,
    xml_root,
)

_STORE_TAGS = {"store", "branch"}
_PRICE_TAGS = {"item", "product"}
_PROMO_TAGS = {"promotion", "sale", "promo"}


def _optional_decimal(value: str) -> Decimal | None:
    dec = to_decimal(value)
    if dec is None or dec <= 0:
        return None
    return dec


def _qty(value: str, default: str = "1") -> Decimal:
    dec = to_decimal(value)
    if dec is None or dec <= 0:
        dec = Decimal(default)
    return dec


def parse_stores(data: bytes) -> list[Store]:
    try:
        root = xml_root(data)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(f"stores file: {exc}") from exc
    stores: list[Store] = []
    seen: set[tuple[str, str]] = set()
    for elem in root.iter():
        if local_name(elem.tag) not in _STORE_TAGS:
            continue
        if any(local_name(parent.tag) in _STORE_TAGS for parent in elem.iterancestors()):
            continue
        fields = child_text(elem)
        raw_id = fields.get("storeid") or fields.get("storecode") or fields.get("branchnumber") or ""
        if not raw_id:
            continue
        city = fields.get("city") or fields.get("cityname") or ""
        city_id = fields.get("cityid") or fields.get("citycode") or ""
        if city.strip().isdigit() and not city_id:
            city_id = city.strip()
        subchain = fields.get("subchainid") or fields.get("subchain") or ""
        if subchain.isdigit():
            subchain = str(int(subchain))
        key = (norm_store_id(raw_id), subchain)
        if key in seen:
            continue
        seen.add(key)
        stores.append(
            Store(
                store_id=key[0],
                store_id_raw=raw_id.strip(),
                subchain_id=subchain,
                name=fields.get("storename") or fields.get("name") or "",
                address=fields.get("address") or fields.get("storeaddress") or "",
                city=city.strip(),
                city_id=city_id.strip(),
                zipcode=fields.get("zipcode") or fields.get("zip") or "",
            )
        )
    return stores


def _header_value(elem: etree._Element, names: set[str]) -> str:
    parent = elem.getparent()
    if parent is None:
        return ""
    parent_name = local_name(parent.tag)
    if parent_name in _PRICE_TAGS | _PROMO_TAGS | _STORE_TAGS:
        return ""
    if local_name(elem.tag) not in names:
        return ""
    return (elem.text or "").strip()


def parse_prices(data: bytes) -> PriceFile:
    chain_id = ""
    subchain = ""
    raw_store = ""
    items: list[ItemPrice] = []
    seen: set[str] = set()
    try:
        elements = iter_end(data)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(f"price file: {exc}") from exc
    for elem in elements:
        name = local_name(elem.tag)
        if name in {"chainid", "subchainid", "storeid"}:
            text = _header_value(elem, {name})
            if text:
                if name == "chainid" and not chain_id:
                    chain_id = text
                elif name == "subchainid" and not subchain:
                    subchain = str(int(text)) if text.isdigit() else text
                elif name == "storeid" and not raw_store:
                    raw_store = text
        if name not in _PRICE_TAGS:
            continue
        fields = child_text(elem)
        barcode = (fields.get("itemcode") or fields.get("itemid") or "").strip()
        price_text = fields.get("itemprice") or fields.get("price") or ""
        agorot = to_agorot(price_text)
        status = (fields.get("itemstatus") or "").strip()
        if barcode and agorot is not None and agorot > 0 and status not in {"0"}:
            if barcode not in seen:
                seen.add(barcode)
                item_name = (
                    fields.get("itemname")
                    or fields.get("itemnm")
                    or fields.get("manufactureritemdescription")
                    or ""
                )
                allow = fields.get("allowdiscount")
                item_type = (fields.get("itemtype") or "").strip()
                if item_type.isdigit():
                    item_type = str(int(item_type))
                items.append(
                    ItemPrice(
                        barcode=barcode,
                        price_agorot=agorot,
                        name=item_name.strip(),
                        manufacturer=(fields.get("manufacturername") or "").strip(),
                        unit_qty=(fields.get("unitqty") or "").strip(),
                        quantity=(fields.get("quantity") or "").strip(),
                        is_weighted=flag(fields.get("bisweighted")),
                        allow_discount=None if allow is None else flag(allow),
                        item_status=status,
                        price_update=(fields.get("priceupdatedate") or "").strip(),
                        item_type=item_type,
                        unit_measure=(fields.get("unitofmeasure") or "").strip(),
                    )
                )
        elem.clear()
    if not items:
        raise ParseError("price file contained no priced items")
    return PriceFile(
        chain_id=chain_id,
        subchain_id=subchain,
        store_id=norm_store_id(raw_store) if raw_store else "",
        store_id_raw=raw_store,
        items=tuple(items),
    )


def _promo_codes(elem: etree._Element) -> tuple[tuple[str, ...], tuple[str, ...]]:
    purchase: list[str] = []
    gifts: list[str] = []
    for node in elem.iter():
        if node is elem or local_name(node.tag) not in _PRICE_TAGS:
            continue
        code = ""
        gift = False
        for child in node:
            key = local_name(child.tag)
            text = (child.text or "").strip()
            if key in {"itemcode", "code"} and text:
                code = text
            elif key == "isgiftitem" and flag(text):
                gift = True
        if not code:
            continue
        target = gifts if gift else purchase
        if code not in target:
            target.append(code)
    direct = child_text(elem).get("itemcode", "")
    if direct and direct not in purchase and direct not in gifts:
        purchase.append(direct)
    return tuple(purchase), tuple(gifts)


def _int_or_none(value: str) -> int | None:
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            return int(Decimal(text))
        except Exception:
            return None


def parse_one_promo(elem: etree._Element) -> Promo | None:
    description = first_field(elem, {"promotiondescription", "description", "remark", "remarks"})
    promo_id = first_field(elem, {"promotionid", "id"})
    start = parse_when(
        first_field(elem, {"promotionstartdate", "startdate"}),
        first_field(elem, {"promotionstarthour", "starthour"}) or None,
    )
    end = parse_when(
        first_field(elem, {"promotionenddate", "enddate"}),
        first_field(elem, {"promotionendhour", "endhour"}) or None,
        end=True,
    )
    reward = _int_or_none(first_field(elem, {"rewardtype"}))
    discount_type = first_field(elem, {"discounttype"})
    rate = _optional_decimal(first_field(elem, {"discountrate", "discountpercent"}))
    # A zero rate is "no rate"; _optional_decimal already drops <= 0.
    # Percent of 0 is useless. Keep explicit zero as None.
    discounted = _optional_decimal(first_field(elem, {"discountedprice"}))
    per_mida = _optional_decimal(first_field(elem, {"discountedpricepermida", "discountedpriceperunit"}))
    min_qty = _qty(first_field(elem, {"minqty"}), "1")
    max_raw = _optional_decimal(first_field(elem, {"maxqty"}))
    min_purchase = to_decimal(first_field(elem, {"minpurchaseamnt", "minpurchaseamount"})) or Decimal(0)
    if min_purchase < 0:
        min_purchase = Decimal(0)
    clubs = tuple(all_fields(elem, {"clubid"}))
    active_text = first_field(elem, {"additionalisactive"})
    is_active = True if active_text == "" else flag(active_text)
    multiple_text = first_field(elem, {"allowmultiplediscounts"})
    allow_multiple = True if multiple_text == "" else flag(multiple_text)
    barcodes, gifts = _promo_codes(elem)
    if not barcodes and not gifts and not description and reward is None:
        return None
    return Promo(
        promo_id=promo_id,
        description=description,
        start=start,
        end=end,
        reward_type=reward,
        discount_type=discount_type,
        discount_rate=rate,
        discounted_price=discounted,
        price_per_mida=per_mida,
        min_qty=min_qty,
        max_qty=max_raw,
        min_purchase=min_purchase,
        club_ids=clubs,
        is_coupon=flag(first_field(elem, {"additionaliscoupon", "iscoupon"})),
        is_total=flag(first_field(elem, {"additionalistotal", "istotal"})),
        is_active=is_active,
        allow_multiple=allow_multiple,
        barcodes=barcodes,
        gift_barcodes=gifts,
    )


def parse_promos(data: bytes) -> list[Promo]:
    try:
        root = xml_root(data)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(f"promo file: {exc}") from exc
    promos: list[Promo] = []
    for elem in root.iter():
        if local_name(elem.tag) not in _PROMO_TAGS:
            continue
        if any(local_name(parent.tag) in _PROMO_TAGS for parent in elem.iterancestors()):
            continue
        promo = parse_one_promo(elem)
        if promo is not None:
            promos.append(promo)
    return promos
