"""Human-readable `ilgp status`."""

from __future__ import annotations

import json

from ilgp.config import AppConfig, display_city
from ilgp.db import status_snapshot
from ilgp.off import off_product_count


def _display(row: dict, cfg: AppConfig) -> tuple[str, str]:
    key = str(row["chain_key"])
    if key in set(cfg.disabled_chains):
        return "disabled", "disabled in config"
    if key == "priceil" and not cfg.priceil_enabled:
        return "disabled", "PriceIL is off (priceil.enabled = false). No API key is used."
    return str(row["status"]), str(row["reason"])


def status_payload(conn, cfg: AppConfig) -> dict[str, object]:
    snap = status_snapshot(conn)
    sources = []
    for row in snap["sources"]:
        assert isinstance(row, dict)
        status, reason = _display(row, cfg)
        sources.append(
            {
                "chain": row["chain_key"],
                "name_he": row["name_he"],
                "name_en": row["name_en"],
                "kind": row["kind"],
                "status": status,
                "reason": reason,
                "last_checked": row["last_checked"],
                "last_success": row["last_success"],
                "detail": row["detail"],
            }
        )
    payload = {
        "db": str(cfg.db_path),
        "cities": list(cfg.cities),
        "city_ids": list(cfg.city_ids),
        "home": {
            "chain": cfg.home_chain,
            "store_id": cfg.home_store_id,
            "label": cfg.home_label,
        },
        "priceil_enabled": cfg.priceil_enabled,
        "stores": snap["stores"],
        "open_prices": snap["open_prices"],
        "promos": snap["promos"],
        "stores_by_chain": snap["stores_by_chain"],
        "no_price_data": [
            {
                "chain": row["chain_key"],
                "store_id": row["store_id"],
                "subchain_id": row["subchain_id"],
                "name": row["name"],
                "city": display_city(str(row["city"]), str(row["city_id"])),
                "status": "no price data",
            }
            for row in snap["stores_without_prices"]
        ],
        "sources": sources,
        "runs": snap["runs"],
    }
    cached = off_product_count(conn)
    if cached is not None:
        payload["off_products"] = cached
    return payload


def format_status(payload: dict[str, object]) -> str:
    home = payload["home"]
    assert isinstance(home, dict)
    lines = [
        f"db: {payload['db']}",
        f"home: {home['chain']} {home['store_id']} {home['label']}",
        f"stores: {payload['stores']}  open prices: {payload['open_prices']}  promos: {payload['promos']}",
    ]
    if "off_products" in payload:
        lines.append(f"off products: {payload['off_products']}")
    lines.append("")
    bare = payload.get("no_price_data") or []
    if isinstance(bare, list) and bare:
        listed = ", ".join(
            f"{row['chain']} {row['store_id']} ({row['city']})"
            if row["city"]
            else f"{row['chain']} {row['store_id']}"
            for row in bare
        )
        lines.append(f"no price data: {listed}")
    else:
        lines.append("no price data: 0")
    lines.append("")
    lines.append(f"{'chain':<16} {'kind':<12} {'status':<12} reason")
    sources = payload["sources"]
    assert isinstance(sources, list)
    for row in sources:
        lines.append(f"{row['chain']:<16} {row['kind']:<12} {row['status']:<12} {row['reason']}")
    runs = payload["runs"]
    assert isinstance(runs, list)
    if runs:
        lines.append("")
        lines.append("recent runs:")
        for run in runs:
            lines.append(f"  {run['started_at']}  {run['command']:<14} {run['status']}")
    return "\n".join(lines)


def status_json(payload: dict[str, object]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)
