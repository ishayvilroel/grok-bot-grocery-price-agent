#!/usr/bin/env python3
"""One live attempt against the public portals. Writes docs/live-attempt.md.

Uses a 45s read timeout and a single try. The probe respects portal blocks and
samples at most one PriceFull per chain with branches in the configured region,
capped at three files.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ilgp.clients import build_clients  # noqa: E402
from ilgp.config import load_config  # noqa: E402
from ilgp.db import connect  # noqa: E402
from ilgp.errors import IlgpError  # noqa: E402
from ilgp.parse import parse_prices, parse_stores  # noqa: E402
from ilgp.timeutil import TZ, iso  # noqa: E402

OUT = ROOT / "docs" / "live-attempt.md"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    base = load_config(ROOT / "ilgp.toml")
    db = ROOT / "data" / "live-probe.db"
    cfg = replace(
        base,
        db_path=db,
        timeout_seconds=45,
        retries=0,
        delay_seconds=0.3,
    )
    moment = datetime.now(TZ)
    lines = [
        "# Live portal attempt",
        "",
        f"When: {iso(moment)}",
        "Method: `ilgp` Shufersal and Cerberus clients, one try, 10s connect/TLS timeout, "
        "45s read timeout, no proxy and no second login. PriceIL runs only when enabled in the config.",
        "Database for this probe (not the daily DB): `data/live-probe.db`.",
        "",
        "## Results",
        "",
    ]
    downloads, probes = build_clients(cfg)
    conn = connect(cfg)
    # Preserve chain order. Sample the configured home branch first.
    catalog: list[dict[str, object]] = []
    try:
        for client in downloads:
            spec = client.spec
            try:
                fetched = client.fetch_stores()
                stores = parse_stores(fetched.content)
                region = [store for store in stores if cfg.city_matches(store.city, store.city_id)]
                catalog.append(
                    {
                        "key": spec.key,
                        "summary": (
                            f"- **{spec.key}** ({spec.kind}, user `{spec.username or '-'}`): "
                            f"stores file `{fetched.filename}`, {len(stores)} branches, "
                            f"{len(region)} in the configured region."
                        ),
                        "preferred": [store for store in region if cfg.is_home(spec.key, store.store_id)],
                        "others": [store for store in region if not cfg.is_home(spec.key, store.store_id)],
                        "client": client,
                        "notes": [],
                    }
                )
            except IlgpError as exc:
                catalog.append(
                    {
                        "summary": f"- **{spec.key}** ({spec.kind}): failed or blocked: {exc}",
                        "notes": [],
                    }
                )
            except Exception as exc:
                catalog.append(
                    {
                        "summary": (f"- **{spec.key}** ({spec.kind}): {exc.__class__.__name__}: {exc}"),
                        "notes": [],
                    }
                )
        price_downloads = 0

        def sample(entry: dict[str, object], store: object) -> None:
            nonlocal price_downloads
            notes = entry["notes"]
            assert isinstance(notes, list)
            if price_downloads >= 3:
                return
            client = entry["client"]
            try:
                price = client.fetch_price(store)  # type: ignore[attr-defined]
                parsed = parse_prices(price.content)
                price_downloads += 1
                notes.append(
                    f"  - PriceFull `{price.filename}` store {store.store_id}: "  # type: ignore[attr-defined]
                    f"{len(parsed.items)} priced items"
                )
            except IlgpError as exc:
                notes.append(
                    f"  - PriceFull store {store.store_id} failed: {exc}"  # type: ignore[attr-defined]
                )

        for entry in catalog:
            for store in entry.get("preferred", []):  # type: ignore[union-attr]
                sample(entry, store)
        for entry in catalog:
            preferred = entry.get("preferred") or []
            others = entry.get("others") or []
            if preferred or not others:
                continue
            sample(entry, others[0])  # type: ignore[index]
        for entry in catalog:
            lines.append(str(entry["summary"]))
            notes = entry["notes"]
            assert isinstance(notes, list)
            lines.extend(str(note) for note in notes)
            has_region = bool(entry.get("preferred") or entry.get("others"))
            if has_region and not notes:
                lines.append("  - price sample cap reached (3 files)")
        for probe in probes:
            try:
                status, reason = probe.run()
            except Exception as exc:
                status, reason = "failed", f"{exc.__class__.__name__}: {exc}"
            lines.append(f"- **{probe.spec.key}** ({probe.spec.kind}): {status}: {reason}")
    finally:
        conn.close()
    lines.extend(
        [
            "",
            "## What this does not claim",
            "",
            "- A timeout or HTTP error is the observed result. It is not turned into a successful download.",
            "- The HTTP client caps the TLS handshake at 10s. A stall there is reported",
            "  as a read timeout of 10s.",
            "- Victory, Super-Pharm, Carrefour, Hazi Hinam, and Mahsani Ashuk are probe-only.",
            "- PriceIL sample rows are not merged into basket totals.",
            "",
        ]
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUT.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
