"""SQLite storage. Prices are inserted again only when the agora value changes."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal

from ilgp.chains import REGISTRY, registry_by_key
from ilgp.config import AppConfig
from ilgp.models import BranchState, CatalogEntry, ItemPrice, Promo, Store, StoreRef
from ilgp.timeutil import iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS chains (
    key TEXT PRIMARY KEY,
    name_he TEXT NOT NULL,
    name_en TEXT NOT NULL,
    kind TEXT NOT NULL,
    chain_ids TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS sources (
    chain_key TEXT PRIMARY KEY,
    name_he TEXT NOT NULL,
    name_en TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    last_checked TEXT,
    last_success TEXT,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS stores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_key TEXT NOT NULL,
    store_id TEXT NOT NULL,
    store_id_raw TEXT NOT NULL,
    subchain_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    city_id TEXT NOT NULL DEFAULT '',
    zipcode TEXT NOT NULL DEFAULT '',
    is_home INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(chain_key, store_id, subchain_id)
);

CREATE TABLE IF NOT EXISTS items (
    barcode TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    manufacturer TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_key TEXT NOT NULL,
    store_id TEXT NOT NULL,
    subchain_id TEXT NOT NULL DEFAULT '',
    barcode TEXT NOT NULL,
    price_agorot INTEGER NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    manufacturer TEXT NOT NULL DEFAULT '',
    unit_qty TEXT NOT NULL DEFAULT '',
    quantity TEXT NOT NULL DEFAULT '',
    is_weighted INTEGER NOT NULL DEFAULT 0,
    allow_discount INTEGER,
    item_status TEXT NOT NULL DEFAULT '',
    price_update TEXT NOT NULL DEFAULT '',
    item_type TEXT NOT NULL DEFAULT '',
    unit_measure TEXT NOT NULL DEFAULT '',
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    source_file TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_prices_open
    ON prices(chain_key, subchain_id, store_id, barcode)
    WHERE valid_to IS NULL;

CREATE TABLE IF NOT EXISTS promos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_key TEXT NOT NULL,
    store_id TEXT NOT NULL,
    subchain_id TEXT NOT NULL DEFAULT '',
    promo_id TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    start_at TEXT,
    end_at TEXT,
    reward_type INTEGER,
    discount_type TEXT NOT NULL DEFAULT '',
    discount_rate TEXT NOT NULL DEFAULT '',
    discounted_price TEXT NOT NULL DEFAULT '',
    price_per_mida TEXT NOT NULL DEFAULT '',
    min_qty TEXT NOT NULL DEFAULT '1',
    max_qty TEXT NOT NULL DEFAULT '',
    min_purchase TEXT NOT NULL DEFAULT '0',
    club_ids TEXT NOT NULL DEFAULT '',
    is_coupon INTEGER NOT NULL DEFAULT 0,
    is_total INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1,
    allow_multiple INTEGER NOT NULL DEFAULT 1,
    observed_at TEXT NOT NULL,
    source_file TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_promos_store
    ON promos(chain_key, subchain_id, store_id);

CREATE TABLE IF NOT EXISTS promo_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    promo_row INTEGER NOT NULL REFERENCES promos(id) ON DELETE CASCADE,
    barcode TEXT NOT NULL,
    is_gift INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_promo_items_row ON promo_items(promo_row);

CREATE TABLE IF NOT EXISTS fetch_cache (
    chain_key TEXT NOT NULL,
    store_id TEXT NOT NULL,
    subchain_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    local_date TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (chain_key, store_id, subchain_id, kind, local_date)
);
"""


def connect(cfg: AppConfig) -> sqlite3.Connection:
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cfg.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _ensure_price_columns(conn)
    seed(conn, cfg)
    return conn


def _ensure_price_columns(conn: sqlite3.Connection) -> None:
    present = {row[1] for row in conn.execute("PRAGMA table_info(prices)")}
    with conn:
        if "item_type" not in present:
            conn.execute("ALTER TABLE prices ADD COLUMN item_type TEXT NOT NULL DEFAULT ''")
        if "unit_measure" not in present:
            conn.execute("ALTER TABLE prices ADD COLUMN unit_measure TEXT NOT NULL DEFAULT ''")


def seed(conn: sqlite3.Connection, cfg: AppConfig) -> None:
    disabled = set(cfg.disabled_chains)
    with conn:
        for spec in REGISTRY:
            enabled = spec.key not in disabled
            conn.execute(
                """
                INSERT INTO chains (key, name_he, name_en, kind, chain_ids, username, enabled, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    name_he = excluded.name_he,
                    name_en = excluded.name_en,
                    kind = excluded.kind,
                    chain_ids = excluded.chain_ids,
                    username = excluded.username,
                    enabled = excluded.enabled,
                    notes = excluded.notes
                """,
                (
                    spec.key,
                    spec.name_he,
                    spec.name_en,
                    spec.kind,
                    ",".join(spec.chain_ids),
                    spec.username,
                    1 if enabled else 0,
                    spec.notes,
                ),
            )
            if spec.kind == "priceil" and not cfg.priceil_enabled:
                status, reason = (
                    "disabled",
                    "PriceIL is off (priceil.enabled = false). No API key is used.",
                )
            elif not enabled:
                status, reason = "disabled", "disabled in config"
            else:
                status, reason = "unknown", "not checked yet"
            conn.execute(
                """
                INSERT INTO sources (chain_key, name_he, name_en, kind, status, reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chain_key) DO NOTHING
                """,
                (spec.key, spec.name_he, spec.name_en, spec.kind, status, reason),
            )


def record_source(
    conn: sqlite3.Connection,
    *,
    chain_key: str,
    status: str,
    reason: str,
    now: datetime,
    success: bool,
    detail: str = "",
) -> None:
    spec = registry_by_key().get(chain_key)
    name_he = spec.name_he if spec else chain_key
    name_en = spec.name_en if spec else chain_key
    kind = spec.kind if spec else ""
    checked = iso(now)
    success_at = checked if success else None
    reason = reason.replace("\n", " ")[:500]
    detail = detail.replace("\n", " ")[:500]
    with conn:
        conn.execute(
            """
            INSERT INTO sources (
                chain_key, name_he, name_en, kind, status, reason, last_checked, last_success, detail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chain_key) DO UPDATE SET
                name_he = excluded.name_he,
                name_en = excluded.name_en,
                kind = excluded.kind,
                status = excluded.status,
                reason = excluded.reason,
                last_checked = excluded.last_checked,
                last_success = COALESCE(excluded.last_success, sources.last_success),
                detail = excluded.detail
            """,
            (chain_key, name_he, name_en, kind, status, reason, checked, success_at, detail),
        )


def start_run(conn: sqlite3.Connection, command: str, now: datetime) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO runs (command, started_at, status, detail) VALUES (?, ?, 'running', '')",
            (command, iso(now)),
        )
        return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    status: str,
    detail: str,
    now: datetime,
) -> None:
    with conn:
        conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, detail = ? WHERE id = ?",
            (iso(now), status, detail[:2000], run_id),
        )


def replace_stores(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    chain_key: str,
    stores: list[Store],
    now: datetime,
) -> int:
    stamp = iso(now)
    with conn:
        conn.execute("DELETE FROM stores WHERE chain_key = ?", (chain_key,))
        for store in stores:
            conn.execute(
                """
                INSERT INTO stores (
                    chain_key, store_id, store_id_raw, subchain_id, name, address,
                    city, city_id, zipcode, is_home, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chain_key,
                    store.store_id,
                    store.store_id_raw,
                    store.subchain_id,
                    store.name,
                    store.address,
                    store.city,
                    store.city_id,
                    store.zipcode,
                    1 if cfg.is_home(chain_key, store.store_id) else 0,
                    stamp,
                ),
            )
    return len(stores)


def list_store_refs(conn: sqlite3.Connection, chains: set[str] | None = None) -> list[StoreRef]:
    sql = "SELECT chain_key, store_id, subchain_id, name, city, is_home FROM stores"
    rows = conn.execute(sql).fetchall()
    refs: list[StoreRef] = []
    for row in rows:
        if chains is not None and row["chain_key"] not in chains:
            continue
        refs.append(
            StoreRef(
                chain_key=row["chain_key"],
                store_id=row["store_id"],
                subchain_id=row["subchain_id"],
                name=row["name"],
                city=row["city"],
                is_home=bool(row["is_home"]),
            )
        )
    return refs


def cache_hit(
    conn: sqlite3.Connection,
    store: StoreRef,
    kind: str,
    local_date: str,
) -> bool:
    row = conn.execute(
        """
        SELECT ok FROM fetch_cache
        WHERE chain_key = ? AND store_id = ? AND subchain_id = ? AND kind = ? AND local_date = ?
        """,
        (store.chain_key, store.store_id, store.subchain_id, kind, local_date),
    ).fetchone()
    return bool(row and row["ok"])


def _mark_cache(
    conn: sqlite3.Connection,
    store: StoreRef,
    kind: str,
    local_date: str,
    filename: str,
    ok: bool,
    detail: str,
    now: datetime,
) -> None:
    conn.execute(
        """
        INSERT INTO fetch_cache (
            chain_key, store_id, subchain_id, kind, local_date, filename, fetched_at, ok, detail
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(chain_key, store_id, subchain_id, kind, local_date) DO UPDATE SET
            filename = excluded.filename,
            fetched_at = excluded.fetched_at,
            ok = excluded.ok,
            detail = excluded.detail
        """,
        (
            store.chain_key,
            store.store_id,
            store.subchain_id,
            kind,
            local_date,
            filename,
            iso(now),
            1 if ok else 0,
            detail[:300],
        ),
    )


def _touch_item(conn: sqlite3.Connection, item: ItemPrice, now: datetime) -> None:
    if not item.name and not item.manufacturer:
        return
    conn.execute(
        """
        INSERT INTO items (barcode, name, manufacturer, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(barcode) DO UPDATE SET
            name = CASE WHEN excluded.name != '' THEN excluded.name ELSE items.name END,
            manufacturer = CASE
                WHEN excluded.manufacturer != '' THEN excluded.manufacturer ELSE items.manufacturer
            END,
            updated_at = excluded.updated_at
        """,
        (item.barcode, item.name, item.manufacturer, iso(now)),
    )


def apply_price_snapshot(
    conn: sqlite3.Connection,
    *,
    chain_key: str,
    store_id: str,
    subchain_id: str,
    items: list[ItemPrice] | tuple[ItemPrice, ...],
    now: datetime,
    source_file: str = "",
) -> dict[str, int]:
    """Insert a price row only when the agora price is new. Close rows that left the file."""
    stamp = iso(now)
    current = {
        row["barcode"]: row
        for row in conn.execute(
            """
            SELECT id, barcode, price_agorot, name FROM prices
            WHERE chain_key = ? AND store_id = ? AND subchain_id = ? AND valid_to IS NULL
            """,
            (chain_key, store_id, subchain_id),
        )
    }
    counts = {"inserted": 0, "changed": 0, "unchanged": 0, "closed": 0}
    seen: set[str] = set()
    with conn:
        for item in items:
            seen.add(item.barcode)
            _touch_item(conn, item, now)
            row = current.get(item.barcode)
            if row is None:
                _insert_price(conn, chain_key, store_id, subchain_id, item, stamp, source_file)
                counts["inserted"] += 1
                continue
            if int(row["price_agorot"]) != item.price_agorot:
                conn.execute("UPDATE prices SET valid_to = ? WHERE id = ?", (stamp, row["id"]))
                _insert_price(conn, chain_key, store_id, subchain_id, item, stamp, source_file)
                counts["changed"] += 1
                continue
            if row["name"] != item.name or item.manufacturer:
                conn.execute(
                    """
                    UPDATE prices
                    SET name = ?, manufacturer = ?, unit_qty = ?, quantity = ?,
                        is_weighted = ?, allow_discount = ?, item_status = ?, price_update = ?,
                        item_type = ?, unit_measure = ?
                    WHERE id = ?
                    """,
                    (
                        item.name,
                        item.manufacturer,
                        item.unit_qty,
                        item.quantity,
                        1 if item.is_weighted else 0,
                        None if item.allow_discount is None else int(item.allow_discount),
                        item.item_status,
                        item.price_update,
                        item.item_type,
                        item.unit_measure,
                        row["id"],
                    ),
                )
            counts["unchanged"] += 1
        for barcode, row in current.items():
            if barcode in seen:
                continue
            conn.execute("UPDATE prices SET valid_to = ? WHERE id = ?", (stamp, row["id"]))
            counts["closed"] += 1
    return counts


def _insert_price(
    conn: sqlite3.Connection,
    chain_key: str,
    store_id: str,
    subchain_id: str,
    item: ItemPrice,
    stamp: str,
    source_file: str,
) -> None:
    conn.execute(
        """
        INSERT INTO prices (
            chain_key, store_id, subchain_id, barcode, price_agorot, name, manufacturer,
            unit_qty, quantity, is_weighted, allow_discount, item_status, price_update,
            item_type, unit_measure, valid_from, valid_to, source_file
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        """,
        (
            chain_key,
            store_id,
            subchain_id,
            item.barcode,
            item.price_agorot,
            item.name,
            item.manufacturer,
            item.unit_qty,
            item.quantity,
            1 if item.is_weighted else 0,
            None if item.allow_discount is None else int(item.allow_discount),
            item.item_status,
            item.price_update,
            item.item_type,
            item.unit_measure,
            stamp,
            source_file,
        ),
    )


def replace_promos(
    conn: sqlite3.Connection,
    *,
    chain_key: str,
    store_id: str,
    subchain_id: str,
    promos: list[Promo],
    now: datetime,
    source_file: str = "",
) -> int:
    stamp = iso(now)
    with conn:
        _delete_promos(conn, chain_key, store_id, subchain_id)
        for promo in promos:
            _insert_promo(conn, chain_key, store_id, subchain_id, promo, stamp, source_file)
    return len(promos)


def _delete_promos(conn: sqlite3.Connection, chain_key: str, store_id: str, subchain_id: str) -> None:
    conn.execute(
        """
        DELETE FROM promo_items WHERE promo_row IN (
            SELECT id FROM promos
            WHERE chain_key = ? AND store_id = ? AND subchain_id = ?
        )
        """,
        (chain_key, store_id, subchain_id),
    )
    conn.execute(
        "DELETE FROM promos WHERE chain_key = ? AND store_id = ? AND subchain_id = ?",
        (chain_key, store_id, subchain_id),
    )


def _dec_text(value: Decimal | None) -> str:
    if value is None:
        return ""
    return format(value, "f")


def _insert_promo(
    conn: sqlite3.Connection,
    chain_key: str,
    store_id: str,
    subchain_id: str,
    promo: Promo,
    stamp: str,
    source_file: str,
) -> None:
    cur = conn.execute(
        """
        INSERT INTO promos (
            chain_key, store_id, subchain_id, promo_id, description, start_at, end_at,
            reward_type, discount_type, discount_rate, discounted_price, price_per_mida,
            min_qty, max_qty, min_purchase, club_ids, is_coupon, is_total, is_active,
            allow_multiple, observed_at, source_file
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            chain_key,
            store_id,
            subchain_id,
            promo.promo_id,
            promo.description,
            iso(promo.start) if promo.start else None,
            iso(promo.end) if promo.end else None,
            promo.reward_type,
            promo.discount_type,
            _dec_text(promo.discount_rate),
            _dec_text(promo.discounted_price),
            _dec_text(promo.price_per_mida),
            _dec_text(promo.min_qty),
            _dec_text(promo.max_qty),
            _dec_text(promo.min_purchase),
            ",".join(promo.club_ids),
            1 if promo.is_coupon else 0,
            1 if promo.is_total else 0,
            1 if promo.is_active else 0,
            1 if promo.allow_multiple else 0,
            stamp,
            source_file,
        ),
    )
    promo_row = int(cur.lastrowid)
    for barcode in promo.barcodes:
        conn.execute(
            "INSERT INTO promo_items (promo_row, barcode, is_gift) VALUES (?, ?, 0)",
            (promo_row, barcode),
        )
    for barcode in promo.gift_barcodes:
        conn.execute(
            "INSERT INTO promo_items (promo_row, barcode, is_gift) VALUES (?, ?, 1)",
            (promo_row, barcode),
        )


def write_store_files(
    conn: sqlite3.Connection,
    store: StoreRef,
    *,
    items: tuple[ItemPrice, ...] | None,
    promos: list[Promo] | None,
    cache_marks: list[tuple[str, str, bool, str]],
    local_date: str,
    now: datetime,
    price_file: str = "",
    promo_file: str = "",
) -> dict[str, int]:
    """Persist one branch. None means leave that table alone; an empty promo list clears it."""
    counts = {"inserted": 0, "changed": 0, "unchanged": 0, "closed": 0, "promos": 0}
    with conn:
        if items is not None:
            # apply_price_snapshot commits on its own; do the SQL inline to stay in this transaction.
            counts = _apply_prices_in_txn(conn, store, items, now, price_file)
        if promos is not None:
            _delete_promos(conn, store.chain_key, store.store_id, store.subchain_id)
            for promo in promos:
                _insert_promo(
                    conn,
                    store.chain_key,
                    store.store_id,
                    store.subchain_id,
                    promo,
                    iso(now),
                    promo_file,
                )
            counts["promos"] = len(promos)
        for kind, filename, ok, detail in cache_marks:
            _mark_cache(conn, store, kind, local_date, filename, ok, detail, now)
    return counts


def _apply_prices_in_txn(
    conn: sqlite3.Connection,
    store: StoreRef,
    items: tuple[ItemPrice, ...],
    now: datetime,
    source_file: str,
) -> dict[str, int]:
    stamp = iso(now)
    current = {
        row["barcode"]: row
        for row in conn.execute(
            """
            SELECT id, barcode, price_agorot, name FROM prices
            WHERE chain_key = ? AND store_id = ? AND subchain_id = ? AND valid_to IS NULL
            """,
            (store.chain_key, store.store_id, store.subchain_id),
        )
    }
    counts = {"inserted": 0, "changed": 0, "unchanged": 0, "closed": 0, "promos": 0}
    seen: set[str] = set()
    for item in items:
        seen.add(item.barcode)
        _touch_item(conn, item, now)
        row = current.get(item.barcode)
        if row is None:
            _insert_price(conn, store.chain_key, store.store_id, store.subchain_id, item, stamp, source_file)
            counts["inserted"] += 1
        elif int(row["price_agorot"]) != item.price_agorot:
            conn.execute("UPDATE prices SET valid_to = ? WHERE id = ?", (stamp, row["id"]))
            _insert_price(conn, store.chain_key, store.store_id, store.subchain_id, item, stamp, source_file)
            counts["changed"] += 1
        else:
            if row["name"] != item.name:
                conn.execute(
                    """
                    UPDATE prices
                    SET name = ?, manufacturer = ?, unit_qty = ?, quantity = ?,
                        is_weighted = ?, item_status = ?, price_update = ?,
                        item_type = ?, unit_measure = ?
                    WHERE id = ?
                    """,
                    (
                        item.name,
                        item.manufacturer,
                        item.unit_qty,
                        item.quantity,
                        1 if item.is_weighted else 0,
                        item.item_status,
                        item.price_update,
                        item.item_type,
                        item.unit_measure,
                        row["id"],
                    ),
                )
            counts["unchanged"] += 1
    for barcode, row in current.items():
        if barcode not in seen:
            conn.execute("UPDATE prices SET valid_to = ? WHERE id = ?", (stamp, row["id"]))
            counts["closed"] += 1
    return counts


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _parse_dec(value: str | None) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(value)


def load_catalog(conn: sqlite3.Connection) -> list[CatalogEntry]:
    rows = conn.execute(
        """
        SELECT barcode, name, manufacturer, chain_key, store_id,
               unit_qty, unit_measure, is_weighted, item_type
        FROM prices
        WHERE valid_to IS NULL
        """
    )
    return [
        CatalogEntry(
            barcode=row["barcode"],
            name=row["name"],
            manufacturer=row["manufacturer"],
            chain_key=row["chain_key"],
            store_id=row["store_id"],
            is_weighted=bool(row["is_weighted"]),
            unit_qty=row["unit_qty"],
            unit_measure=row["unit_measure"],
            item_type=row["item_type"] or "",
        )
        for row in rows
    ]


def load_branches(conn: sqlite3.Connection) -> list[BranchState]:
    names = {spec.key: spec.name_he for spec in REGISTRY}
    stores = conn.execute(
        """
        SELECT chain_key, store_id, subchain_id, name, address, city, city_id, is_home
        FROM stores
        ORDER BY chain_key, store_id
        """
    ).fetchall()
    branches: dict[tuple[str, str, str], BranchState] = {}
    for row in stores:
        key = (row["chain_key"], row["subchain_id"], row["store_id"])
        branches[key] = BranchState(
            chain_key=row["chain_key"],
            chain_name=names.get(row["chain_key"], row["chain_key"]),
            store_id=row["store_id"],
            subchain_id=row["subchain_id"],
            name=row["name"],
            city=row["city"],
            city_id=row["city_id"],
            address=row["address"],
            is_home=bool(row["is_home"]),
        )
    for row in conn.execute(
        """
        SELECT chain_key, store_id, subchain_id, barcode, price_agorot, name, manufacturer,
               unit_qty, quantity, is_weighted, allow_discount, item_status, price_update,
               item_type, unit_measure
        FROM prices
        WHERE valid_to IS NULL
        """
    ):
        key = (row["chain_key"], row["subchain_id"], row["store_id"])
        branch = branches.get(key)
        if branch is None:
            continue
        allow = row["allow_discount"]
        branch.prices[row["barcode"]] = ItemPrice(
            barcode=row["barcode"],
            price_agorot=int(row["price_agorot"]),
            name=row["name"],
            manufacturer=row["manufacturer"],
            unit_qty=row["unit_qty"],
            quantity=row["quantity"],
            is_weighted=bool(row["is_weighted"]),
            allow_discount=None if allow is None else bool(allow),
            item_status=row["item_status"],
            price_update=row["price_update"],
            item_type=row["item_type"] or "",
            unit_measure=row["unit_measure"] or "",
        )
    promo_rows = conn.execute("SELECT * FROM promos").fetchall()
    codes: dict[int, list[tuple[str, int]]] = {}
    for row in conn.execute("SELECT promo_row, barcode, is_gift FROM promo_items"):
        codes.setdefault(int(row["promo_row"]), []).append((row["barcode"], int(row["is_gift"])))
    for row in promo_rows:
        key = (row["chain_key"], row["subchain_id"], row["store_id"])
        branch = branches.get(key)
        if branch is None:
            continue
        linked = codes.get(int(row["id"]), [])
        promo = Promo(
            promo_id=row["promo_id"],
            description=row["description"],
            start=_parse_dt(row["start_at"]),
            end=_parse_dt(row["end_at"]),
            reward_type=row["reward_type"],
            discount_type=row["discount_type"],
            discount_rate=_parse_dec(row["discount_rate"]),
            discounted_price=_parse_dec(row["discounted_price"]),
            price_per_mida=_parse_dec(row["price_per_mida"]),
            min_qty=_parse_dec(row["min_qty"]) or Decimal(1),
            max_qty=_parse_dec(row["max_qty"]),
            min_purchase=_parse_dec(row["min_purchase"]) or Decimal(0),
            club_ids=tuple(part for part in (row["club_ids"] or "").split(",") if part),
            is_coupon=bool(row["is_coupon"]),
            is_total=bool(row["is_total"]),
            is_active=bool(row["is_active"]),
            allow_multiple=bool(row["allow_multiple"]),
            barcodes=tuple(barcode for barcode, gift in linked if not gift),
            gift_barcodes=tuple(barcode for barcode, gift in linked if gift),
        )
        for barcode in promo.barcodes:
            branch.promos_by_barcode.setdefault(barcode, []).append(promo)
    return list(branches.values())


def status_snapshot(conn: sqlite3.Connection) -> dict[str, object]:
    sources = [dict(row) for row in conn.execute("SELECT * FROM sources ORDER BY kind, chain_key")]
    runs = [
        dict(row)
        for row in conn.execute(
            "SELECT id, command, started_at, finished_at, status, detail FROM runs ORDER BY id DESC LIMIT 8"
        )
    ]
    store_count = conn.execute("SELECT COUNT(*) AS n FROM stores").fetchone()["n"]
    price_count = conn.execute("SELECT COUNT(*) AS n FROM prices WHERE valid_to IS NULL").fetchone()["n"]
    promo_count = conn.execute("SELECT COUNT(*) AS n FROM promos").fetchone()["n"]
    per_chain = [
        dict(row)
        for row in conn.execute(
            """
            SELECT chain_key, COUNT(*) AS stores FROM stores GROUP BY chain_key ORDER BY chain_key
            """
        )
    ]
    without_prices = [
        dict(row)
        for row in conn.execute(
            """
            SELECT s.chain_key, s.store_id, s.subchain_id, s.name, s.city, s.city_id
            FROM stores s
            WHERE NOT EXISTS (
                SELECT 1 FROM prices p
                WHERE p.chain_key = s.chain_key
                  AND p.store_id = s.store_id
                  AND p.subchain_id = s.subchain_id
                  AND p.valid_to IS NULL
            )
            ORDER BY s.chain_key, s.store_id
            """
        )
    ]
    return {
        "sources": sources,
        "runs": runs,
        "stores": store_count,
        "open_prices": price_count,
        "promos": promo_count,
        "stores_by_chain": per_chain,
        "stores_without_prices": without_prices,
    }
