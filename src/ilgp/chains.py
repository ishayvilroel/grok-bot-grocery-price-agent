"""Public price-file sources.

Cerberus usernames are the chains' published portal users. The password is
empty. They are not personal credentials. Portals that fail outside Israel are
probed and recorded; nothing here routes around a block.
"""

from __future__ import annotations

from ilgp.models import ChainSpec

SHUFERSAL_LIST = "https://prices.shufersal.co.il/FileObject/UpdateCategory"
CERBERUS_HOSTS = (
    "https://url.publishedprices.co.il",
    "https://publishedprices.co.il",
)

# catID values used by prices.shufersal.co.il.
SHUFERSAL_CAT_PRICE_FULL = "2"
SHUFERSAL_CAT_PROMO_FULL = "4"
SHUFERSAL_CAT_STORES = "5"


def _cerberus(
    key: str,
    name_he: str,
    name_en: str,
    username: str,
    chain_ids: tuple[str, ...],
    notes: str = "",
) -> ChainSpec:
    return ChainSpec(
        key=key,
        name_he=name_he,
        name_en=name_en,
        kind="cerberus",
        chain_ids=chain_ids,
        username=username,
        notes=notes,
    )


REGISTRY: tuple[ChainSpec, ...] = (
    ChainSpec(
        key="shufersal",
        name_he="שופרסל",
        name_en="Shufersal",
        kind="shufersal",
        chain_ids=("7290027600007",),
        notes="prices.shufersal.co.il FileObject/UpdateCategory",
    ),
    _cerberus("rami_levy", "רמי לוי", "Rami Levy", "RamiLevi", ("7290058140886",)),
    _cerberus("yohananof", "יוחננוף", "Yohananof", "yohananof", ("7290803800003",)),
    _cerberus("osher_ad", "אושר עד", "Osher Ad", "osherad", ("7290103152017",)),
    _cerberus(
        "freshmarket",
        "פרשמרקט",
        "Freshmarket",
        "freshmarket",
        ("7290876100000",),
        "Includes Super Dosh on the same portal user.",
    ),
    _cerberus("tiv_taam", "טיב טעם", "Tiv Taam", "TivTaam", ("7290873255550",)),
    _cerberus("keshet", "קשת טעמים", "Keshet Taamim", "Keshet", ("7290785400000",)),
    _cerberus("dor_alon", "דור אלון", "Dor Alon", "doralon", ("7290492000005",)),
    _cerberus(
        "stop_market",
        "סטופ מרקט",
        "Stop Market",
        "Stop_Market",
        ("7290639000004",),
    ),
    _cerberus("salach_dabach", "סאלח דבאח", "Salach Dabach", "SalachD", ("7290526500006",)),
    _cerberus("politzer", "פוליצר", "Politzer", "politzer", ("7291059100008",)),
    _cerberus(
        "super_yuda",
        "סופר יודה",
        "Super Yuda",
        "yuda_ho",
        ("7290058198450", "7290058177776"),
    ),
    _cerberus("yellow", "יילו", "Yellow", "Paz_bo", ("7290644700005",)),
    _cerberus(
        "cofix",
        "קופיקס",
        "Super Cofix",
        "SuperCofixApp",
        ("7291056200008",),
        "Often folded into Rami Levy. A failed login is recorded, not retried via another portal.",
    ),
    ChainSpec(
        key="victory",
        name_he="ויקטורי",
        name_en="Victory",
        kind="probe",
        chain_ids=("7290696200003",),
        probe_url="https://laibcatalog.co.il/",
        notes="laibcatalog.co.il is geo-blocked outside Israel. Not bypassed.",
    ),
    ChainSpec(
        key="super_pharm",
        name_he="סופר-פארם",
        name_en="Super-Pharm",
        kind="probe",
        chain_ids=("7290172900007",),
        probe_url="http://prices.super-pharm.co.il/",
        notes="Direct portal returns HTTP 500 or a bot wall outside Israel. Not bypassed.",
    ),
    ChainSpec(
        key="carrefour",
        name_he="קרפור",
        name_en="Carrefour / Yeinot Bitan",
        kind="probe",
        chain_ids=("7290055700007",),
        probe_url="https://prices.carrefour.co.il/",
        notes="PublishPrice portal. Treated as blocked when the request fails from outside Israel.",
    ),
    ChainSpec(
        key="hazi_hinam",
        name_he="חצי חינם",
        name_en="Hazi Hinam",
        kind="probe",
        chain_ids=("7290700100008",),
        probe_url="https://shop.hazi-hinam.co.il/Prices",
        notes="No longer a Cerberus user. The shop portal is often blocked outside Israel.",
    ),
    ChainSpec(
        key="mahsani_ashuk",
        name_he="מחסני השוק",
        name_en="Mahsani Ashuk",
        kind="probe",
        chain_ids=("7290661400001",),
        probe_url="https://laibcatalog.co.il/",
        notes="laibcatalog.co.il, same geo-block as Victory. Not bypassed.",
    ),
    ChainSpec(
        key="priceil",
        name_he="PriceIL",
        name_en="PriceIL",
        kind="priceil",
        notes="Optional anonymous supplement. Off unless priceil.enabled is true. No API key.",
    ),
)


def registry_by_key() -> dict[str, ChainSpec]:
    return {spec.key: spec for spec in REGISTRY}


def enabled_specs(disabled: set[str]) -> list[ChainSpec]:
    return [spec for spec in REGISTRY if spec.key not in disabled and spec.kind != "priceil"]
