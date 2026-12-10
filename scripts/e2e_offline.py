#!/usr/bin/env python3
"""Offline end-to-end: fixture XML into SQLite, then the ilgp CLI.

No network. Encodings exercised here: UTF-16 stores and a gzipped price file.
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT / "src"))

from ilgp.config import AppConfig  # noqa: E402
from ilgp.db import apply_price_snapshot, connect, replace_promos, replace_stores  # noqa: E402
from ilgp.parse import parse_prices, parse_promos, parse_stores  # noqa: E402
from ilgp.timeutil import TZ  # noqa: E402

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)


def load_database(db: Path) -> None:
    cfg = AppConfig(db_path=db, home_chain="shufersal", home_store_id="1", home_label="My home branch")
    conn = connect(cfg)
    basket_stores = [
        store
        for store in parse_stores((FIXTURES / "stores_basket.xml").read_bytes())
        if cfg.city_matches(store.city, store.city_id)
    ]
    fresh_xml = (FIXTURES / "stores_fresh.xml").read_text(encoding="utf-8").encode("utf-16")
    fresh_stores = [store for store in parse_stores(fresh_xml) if cfg.city_matches(store.city, store.city_id)]
    replace_stores(conn, cfg, "shufersal", basket_stores, NOW)
    replace_stores(conn, cfg, "freshmarket", fresh_stores, NOW)
    files = (
        ("shufersal", "1", "price_1.xml", False, "promo_1.xml"),
        ("shufersal", "2", "price_2.xml", True, "promo_empty.xml"),
        ("freshmarket", "3", "price_3.xml", False, "promo_empty.xml"),
    )
    for chain, store_id, price_name, use_gzip, promo_name in files:
        payload = (FIXTURES / price_name).read_bytes()
        if use_gzip:
            payload = gzip.compress(payload)
        priced = parse_prices(payload)
        apply_price_snapshot(
            conn,
            chain_key=chain,
            store_id=store_id,
            subchain_id="1",
            items=list(priced.items),
            now=NOW,
            source_file=price_name,
        )
        replace_promos(
            conn,
            chain_key=chain,
            store_id=store_id,
            subchain_id="1",
            promos=parse_promos((FIXTURES / promo_name).read_bytes()),
            now=NOW,
            source_file=promo_name,
        )
    conn.close()


def run_ilgp(
    args: list[str], env: dict[str, str], stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ilgp", *args],
        input=stdin,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="ilgp-e2e-") as tmp:
        root = Path(tmp)
        db = root / "prices.db"
        load_database(db)
        config = root / "ilgp.toml"
        config.write_text(
            "\n".join(
                [
                    "[database]",
                    f'path = "{db}"',
                    "[home]",
                    'chain = "shufersal"',
                    'store_id = "1"',
                    'label = "My home branch"',
                    "[priceil]",
                    "enabled = false",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        basket = root / "basket.txt"
        basket.write_text("תנובה חלב 2\n7290000000002 1\n", encoding="utf-8")
        env = os.environ.copy()
        env.pop("ILGP_DB", None)
        env.pop("ILGP_CONFIG", None)
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")

        status = run_ilgp(["--config", str(config), "status"], env)
        if status.returncode != 0:
            print(status.stderr, file=sys.stderr)
            return status.returncode
        if "priceil" not in status.stdout or "disabled" not in status.stdout:
            print(status.stdout, file=sys.stderr)
            print("status did not show PriceIL disabled", file=sys.stderr)
            return 1

        club = run_ilgp(["--config", str(config), "basket", str(basket), "--json"], env)
        if club.returncode != 0:
            print(club.stderr, file=sys.stderr)
            return club.returncode
        club_payload = json.loads(club.stdout)
        single = club_payload["cheapest_single"]
        split = club_payload["cheapest_split"]
        if single["store_id"] != "1" or single["total"] != "20.00":
            print(json.dumps(single, ensure_ascii=False), file=sys.stderr)
            return 1
        if split["total"] != "17.00" or split["beats_single"] is not True:
            print(json.dumps(split, ensure_ascii=False), file=sys.stderr)
            return 1
        stores = {row["store_id"] for row in split["assignment"]}
        if stores != {"1", "2"}:
            print(json.dumps(split["assignment"], ensure_ascii=False), file=sys.stderr)
            return 1

        piped = run_ilgp(
            ["--config", str(config), "basket", "-", "--json", "--no-club"],
            env,
            stdin="7290000000001 2\nלחם אחיד 1\n",
        )
        if piped.returncode != 0:
            print(piped.stderr, file=sys.stderr)
            return piped.returncode
        piped_payload = json.loads(piped.stdout)
        if piped_payload["ranking"] != "promo":
            return 1
        if piped_payload["cheapest_single"]["total"] != "23.00":
            print(json.dumps(piped_payload["cheapest_single"], ensure_ascii=False), file=sys.stderr)
            return 1
        if piped_payload["lines"][1]["method"] != "name":
            print(json.dumps(piped_payload["lines"], ensure_ascii=False), file=sys.stderr)
            return 1

    print("e2e offline: club single 20.00 at shufersal 1; split 17.00 across 1+2")
    print("e2e offline: no-club single 23.00; name match and stdin basket ok; priceil disabled")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
