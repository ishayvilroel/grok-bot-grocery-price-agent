"""Records shared by the parser, the database, and the basket."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class ChainSpec:
    key: str
    name_he: str
    name_en: str
    kind: str
    chain_ids: tuple[str, ...] = ()
    username: str = ""
    probe_url: str = ""
    notes: str = ""


@dataclass(frozen=True)
class Store:
    store_id: str
    store_id_raw: str
    subchain_id: str
    name: str
    address: str
    city: str
    city_id: str
    zipcode: str


@dataclass(frozen=True)
class ItemPrice:
    barcode: str
    price_agorot: int
    name: str
    manufacturer: str = ""
    unit_qty: str = ""
    quantity: str = ""
    is_weighted: bool = False
    allow_discount: bool | None = None
    item_status: str = ""
    price_update: str = ""
    item_type: str = ""
    unit_measure: str = ""


@dataclass(frozen=True)
class PriceFile:
    chain_id: str
    subchain_id: str
    store_id: str
    store_id_raw: str
    items: tuple[ItemPrice, ...]


@dataclass(frozen=True)
class Promo:
    promo_id: str
    description: str
    start: datetime | None
    end: datetime | None
    reward_type: int | None
    discount_type: str
    discount_rate: Decimal | None
    discounted_price: Decimal | None
    price_per_mida: Decimal | None
    min_qty: Decimal
    max_qty: Decimal | None
    min_purchase: Decimal
    club_ids: tuple[str, ...]
    is_coupon: bool
    is_total: bool
    is_active: bool
    allow_multiple: bool
    barcodes: tuple[str, ...]
    gift_barcodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class RemoteFile:
    name: str
    url: str
    kind: str
    store_id: str | None
    subchain_id: str
    chain_id: str
    stamp: str


@dataclass
class FetchedFile:
    filename: str
    content: bytes


@dataclass
class StoreRef:
    """A region branch already stored in SQLite."""

    chain_key: str
    store_id: str
    subchain_id: str
    name: str = ""
    city: str = ""
    is_home: bool = False


@dataclass
class CatalogEntry:
    barcode: str
    name: str
    manufacturer: str = ""
    chain_key: str = ""
    store_id: str = ""
    is_weighted: bool = False
    unit_qty: str = ""
    unit_measure: str = ""
    item_type: str = ""


@dataclass
class BranchState:
    chain_key: str
    chain_name: str
    store_id: str
    subchain_id: str
    name: str
    city: str
    address: str
    is_home: bool
    city_id: str = ""
    prices: dict[str, ItemPrice] = field(default_factory=dict)
    promos_by_barcode: dict[str, list[Promo]] = field(default_factory=dict)
    price_index: dict[str, list[ItemPrice]] | None = None
