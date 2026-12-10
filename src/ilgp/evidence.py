"""Append-only ingredient evidence store and the shared Open Food Facts request ledger.

Every helper here is transaction-neutral (no commit, no ``with conn:``, no executescript): callers wrap
writes in :func:`write_txn`. The one documented exception is :func:`reserve_off_slot`, which opens its
own short ``write_txn``. Reads never create schema objects.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields

from ilgp.errors import IlgpError
from ilgp.evidence_migrate import migrate_v1

SCHEMA_VERSION = 2
INGEST_VERSION = "1"
TABLES = (
    "ingredient_evidence",
    "ingredient_name_links",
    "ingredient_retractions",
    "ingredient_off_requests",
    "ingredient_meta",
)
IMMUTABLE_TABLES = ("ingredient_evidence", "ingredient_name_links", "ingredient_retractions")
TRIGGERS = tuple(
    f"trg_{table}_{kind}"
    for table in IMMUTABLE_TABLES
    for kind in ("no_update", "no_delete", "no_replace_id")
) + ("trg_ingredient_evidence_dedupe", "trg_ingredient_retractions_once")

MIN_INTERVAL_SECONDS = 4.0
WINDOW_SECONDS = 60.0
WINDOW_MAX = 15

BUSY_MESSAGE = "database is busy (another ilgp process is writing); try again"


@dataclass(frozen=True, kw_only=True)
class EvidenceInput:
    subject_kind: str
    subject_key: str
    source: str
    origin: str
    verification: str
    outcome: str
    observed_at: str
    product_name: str | None = None
    brand: str | None = None
    ingredients_text: str | None = None
    ingredients_lang: str | None = None
    contains: tuple[str, ...] | None = None
    may_contain: tuple[str, ...] | None = None
    free_from: tuple[str, ...] | None = None
    free_from_quote: str | None = None
    nutrition: dict[str, float | None] | None = None
    returned_code: str | None = None
    source_url: str | None = None
    source_revision: str | None = None
    attachment_sha256: str | None = None
    attachment_path: str | None = None
    recorded_by: str | None = None
    note: str | None = None
    raw_json: str | None = None


@dataclass(frozen=True, kw_only=True)
class EvidenceRow(EvidenceInput):
    id: int
    recorded_at: str
    retracted: bool


_INPUT_FIELDS = tuple(f.name for f in fields(EvidenceInput))
# Dataclass field -> column, for the fields stored as JSON.
_JSON_COLUMNS = {
    "contains": "contains_json",
    "may_contain": "may_contain_json",
    "free_from": "free_from_json",
    "nutrition": "nutrition_json",
}
_EVIDENCE_COLUMNS = tuple(_JSON_COLUMNS.get(name, name) for name in _INPUT_FIELDS)


# --------------------------------------------------------------------------- DDL

_EVIDENCE_DDL = """CREATE TABLE IF NOT EXISTS ingredient_evidence (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_kind      TEXT NOT NULL CHECK (subject_kind IN ('gtin', 'internal')),
    subject_key       TEXT NOT NULL,
    source            TEXT NOT NULL CHECK (source IN ('off', 'manual', 'sekershook')),
    origin            TEXT NOT NULL CHECK (origin IN ('off_api_v3', 'off_products_import',
                                          'sekershook_web', 'package_label',
                                          'supplier_doc', 'manufacturer_doc')),
    verification      TEXT NOT NULL CHECK (verification IN ('community', 'owner_verified', 'unverified')),
    outcome           TEXT NOT NULL CHECK (outcome IN ('found', 'found_no_ingredients', 'not_found',
                                           'code_mismatch', 'code_unverified')),
    product_name      TEXT,
    brand             TEXT,
    ingredients_text  TEXT,
    ingredients_lang  TEXT,
    contains_json     TEXT,
    may_contain_json  TEXT,
    free_from_json    TEXT,
    free_from_quote   TEXT,
    nutrition_json    TEXT,
    returned_code     TEXT,
    source_url        TEXT,
    source_revision   TEXT,
    attachment_sha256 TEXT,
    attachment_path   TEXT,
    recorded_by       TEXT,
    note              TEXT,
    raw_json          TEXT,
    observed_at       TEXT NOT NULL,
    recorded_at       TEXT NOT NULL,
    content_sha256    TEXT NOT NULL,
    ingest_version    TEXT NOT NULL,
    UNIQUE (source, subject_kind, subject_key, observed_at, content_sha256),
    CHECK (free_from_json IS NULL OR (source = 'manual' AND verification = 'owner_verified'
                                      AND free_from_quote IS NOT NULL AND recorded_by IS NOT NULL))
)"""

_RETRACTIONS_DDL = """CREATE TABLE IF NOT EXISTS ingredient_retractions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id INTEGER NOT NULL UNIQUE REFERENCES ingredient_evidence (id),
    reason TEXT NOT NULL, recorded_by TEXT, recorded_at TEXT NOT NULL
)"""

_LEDGER_SOURCE = "source TEXT NOT NULL DEFAULT 'off' CHECK (source IN ('off', 'sekershook'))"

_TABLE_DDL = (
    _EVIDENCE_DDL,
    """CREATE INDEX IF NOT EXISTS idx_ingredient_evidence_subject
    ON ingredient_evidence (subject_kind, subject_key, source, observed_at)""",
    """CREATE TABLE IF NOT EXISTS ingredient_name_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_key TEXT NOT NULL, name_display TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('confirm', 'revoke')),
    gtin TEXT, recorded_by TEXT, note TEXT, recorded_at TEXT NOT NULL,
    CHECK ((action = 'confirm' AND gtin IS NOT NULL) OR (action = 'revoke' AND gtin IS NULL))
)""",
    "CREATE INDEX IF NOT EXISTS idx_ingredient_name_links_key ON ingredient_name_links (name_key, id)",
    _RETRACTIONS_DDL,
    f"""CREATE TABLE IF NOT EXISTS ingredient_off_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('request', 'cooldown')),
    at REAL NOT NULL,
    until REAL,
    barcode TEXT,
    {_LEDGER_SOURCE}
)""",
    "CREATE INDEX IF NOT EXISTS idx_ingredient_off_requests_at ON ingredient_off_requests (kind, at)",
    "CREATE TABLE IF NOT EXISTS ingredient_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


def _trigger_ddl() -> tuple[str, ...]:
    out: list[str] = []
    for t in IMMUTABLE_TABLES:
        abort = f"BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END"
        out.append(f"CREATE TRIGGER IF NOT EXISTS trg_{t}_no_update BEFORE UPDATE ON {t} {abort}")
        out.append(f"CREATE TRIGGER IF NOT EXISTS trg_{t}_no_delete BEFORE DELETE ON {t} {abort}")
        out.append(
            f"CREATE TRIGGER IF NOT EXISTS trg_{t}_no_replace_id BEFORE INSERT ON {t} "
            f"WHEN EXISTS (SELECT 1 FROM {t} WHERE id = NEW.id) {abort}"
        )
    out.append(
        "CREATE TRIGGER IF NOT EXISTS trg_ingredient_evidence_dedupe BEFORE INSERT ON ingredient_evidence "
        "WHEN EXISTS (SELECT 1 FROM ingredient_evidence WHERE source = NEW.source "
        "AND subject_kind = NEW.subject_kind AND subject_key = NEW.subject_key "
        "AND observed_at = NEW.observed_at AND content_sha256 = NEW.content_sha256) "
        "BEGIN SELECT RAISE(IGNORE); END"
    )
    out.append(
        "CREATE TRIGGER IF NOT EXISTS trg_ingredient_retractions_once "
        "BEFORE INSERT ON ingredient_retractions "
        "WHEN EXISTS (SELECT 1 FROM ingredient_retractions WHERE evidence_id = NEW.evidence_id) "
        "BEGIN SELECT RAISE(ABORT, 'evidence already retracted'); END"
    )
    return tuple(out)


_TRIGGER_DDL = _trigger_ddl()


# --------------------------------------------------------------------------- transactions


def is_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    text = str(exc).lower()
    return "locked" in text or "busy" in text


@contextmanager
def write_txn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` ... commit; rollback and re-raise on any error. Cannot nest.

    Works with the default (legacy) ``isolation_level``: the explicit BEGIN puts the connection in a
    transaction, so Python issues no implicit BEGIN/COMMIT of its own, and DDL stays transactional.
    """
    if conn.in_transaction:
        raise RuntimeError("write_txn cannot nest")
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if is_busy(exc):
            raise IlgpError(BUSY_MESSAGE) from exc
        raise
    try:
        yield conn
        conn.commit()
    except BaseException as exc:
        conn.rollback()
        if is_busy(exc):
            raise IlgpError(BUSY_MESSAGE) from exc
        raise


# --------------------------------------------------------------------------- schema


def _existing(conn: sqlite3.Connection, kind: str, names: Iterable[str]) -> set[str]:
    wanted = tuple(names)
    marks = ",".join("?" * len(wanted))
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type = ? AND name IN ({marks})", (kind, *wanted)
    ).fetchall()
    return {row[0] for row in rows}


def _table_exists(conn: sqlite3.Connection, *names: str) -> bool:
    return len(_existing(conn, "table", names)) == len(names)


def _refuse_newer_version(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "ingredient_meta"):
        return
    row = conn.execute("SELECT value FROM ingredient_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        return
    value = row[0]
    try:
        version = int(value)
    except (TypeError, ValueError):
        raise IlgpError(f"ingredient schema version {value!r} is not understood by this ilgp") from None
    if version > SCHEMA_VERSION:
        raise IlgpError(f"ingredient schema version {version} is newer than this ilgp supports")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the ingredient tables, indexes and triggers. Run inside the caller's ``write_txn``.

    A newer ``schema_version`` is refused before anything is written.
    """
    if not conn.in_transaction:
        raise RuntimeError("ensure_schema requires a write transaction")
    _refuse_newer_version(conn)
    version = meta_get(conn, "schema_version")
    if version != str(SCHEMA_VERSION):
        migrate_v1(conn, _EVIDENCE_DDL, _RETRACTIONS_DDL, _LEDGER_SOURCE)
    for statement in _TABLE_DDL + _TRIGGER_DDL:
        conn.execute(statement)
    if version != str(SCHEMA_VERSION):
        meta_put(conn, "schema_version", str(SCHEMA_VERSION))
    missing = [t for t in TABLES if t not in _existing(conn, "table", TABLES)]
    missing += [t for t in TRIGGERS if t not in _existing(conn, "trigger", TRIGGERS)]
    if missing:
        raise IlgpError(f"ingredient schema is incomplete: {', '.join(missing)}")


def has_schema(conn: sqlite3.Connection) -> bool:
    return _table_exists(conn, *TABLES) and meta_get(conn, "schema_version") == str(SCHEMA_VERSION)


# --------------------------------------------------------------------------- evidence


def content_hash(item: EvidenceInput) -> str:
    """sha256 of the canonical JSON of every ``EvidenceInput`` field except ``observed_at``."""
    payload = {name: getattr(item, name) for name in _INPUT_FIELDS if name != "observed_at"}
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _encode(name: str, value: object) -> object:
    if name not in _JSON_COLUMNS or value is None:
        return value
    if name == "nutrition":
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return json.dumps(list(value), ensure_ascii=False)


def _decode(name: str, value: object) -> object:
    if name not in _JSON_COLUMNS or value is None:
        return value
    decoded = json.loads(value)
    return decoded if name == "nutrition" else tuple(decoded)


def append(conn: sqlite3.Connection, item: EvidenceInput, *, recorded_at: str) -> int:
    """Insert one evidence row; return its id, or the id of the identical row already stored."""
    digest = content_hash(item)
    values = [_encode(name, getattr(item, name)) for name in _INPUT_FIELDS]
    columns = _EVIDENCE_COLUMNS + ("recorded_at", "content_sha256", "ingest_version")
    marks = ",".join("?" * len(columns))
    cur = conn.execute(
        f"INSERT INTO ingredient_evidence ({', '.join(columns)}) VALUES ({marks})",
        (*values, recorded_at, digest, INGEST_VERSION),
    )
    if cur.rowcount == 1:
        return int(cur.lastrowid)
    row = conn.execute(
        "SELECT id FROM ingredient_evidence WHERE source = ? AND subject_kind = ? AND subject_key = ? "
        "AND observed_at = ? AND content_sha256 = ?",
        (item.source, item.subject_kind, item.subject_key, item.observed_at, digest),
    ).fetchone()
    if row is None:  # pragma: no cover - the dedupe trigger is the only way to skip the insert
        raise IlgpError("evidence row was not stored")
    return int(row[0])


_SELECT_ROWS = (
    "SELECT e.id, e.recorded_at, r.id IS NOT NULL, "
    + ", ".join(f"e.{c}" for c in _EVIDENCE_COLUMNS)
    + " FROM ingredient_evidence e LEFT JOIN ingredient_retractions r ON r.evidence_id = e.id"
)


def _to_row(raw: tuple) -> EvidenceRow:
    values = {name: _decode(name, raw[3 + i]) for i, name in enumerate(_INPUT_FIELDS)}
    return EvidenceRow(id=int(raw[0]), recorded_at=raw[1], retracted=bool(raw[2]), **values)


def _evidence_readable(conn: sqlite3.Connection) -> bool:
    return _table_exists(conn, "ingredient_evidence", "ingredient_retractions")


def rows_for(conn: sqlite3.Connection, subject_kind: str, subject_keys: Iterable[str]) -> list[EvidenceRow]:
    """All rows (retracted ones flagged) for the subjects, ordered by ``observed_at, id``."""
    keys = list(dict.fromkeys(subject_keys))
    if not keys or not _evidence_readable(conn):
        return []
    marks = ",".join("?" * len(keys))
    rows = conn.execute(
        f"{_SELECT_ROWS} WHERE e.subject_kind = ? AND e.subject_key IN ({marks}) "
        "ORDER BY e.observed_at, e.id",
        (subject_kind, *keys),
    ).fetchall()
    return [_to_row(tuple(r)) for r in rows]


def latest_off(conn: sqlite3.Connection, subject_key: str) -> EvidenceRow | None:
    return latest_snapshot(conn, subject_key, "off")


def latest_snapshot(conn: sqlite3.Connection, subject_key: str, source: str) -> EvidenceRow | None:
    """Newest source snapshot for a GTIN subject (by ``observed_at, id``).

    Retracted rows are returned with ``retracted=True``, not hidden; callers decide.
    """
    if not _evidence_readable(conn):
        return None
    row = conn.execute(
        f"{_SELECT_ROWS} WHERE e.subject_kind = 'gtin' AND e.subject_key = ? AND e.source = ? "
        "ORDER BY e.observed_at DESC, e.id DESC LIMIT 1",
        (subject_key, source),
    ).fetchone()
    return None if row is None else _to_row(tuple(row))


def get_evidence(conn: sqlite3.Connection, evidence_id: int) -> EvidenceRow | None:
    if not _evidence_readable(conn):
        return None
    row = conn.execute(f"{_SELECT_ROWS} WHERE e.id = ?", (evidence_id,)).fetchone()
    return None if row is None else _to_row(tuple(row))


def evidence_count(conn: sqlite3.Connection) -> int | None:
    if not _table_exists(conn, "ingredient_evidence"):
        return None
    return int(conn.execute("SELECT count(*) FROM ingredient_evidence").fetchone()[0])


def retract(
    conn: sqlite3.Connection, evidence_id: int, *, reason: str, recorded_by: str | None, recorded_at: str
) -> int:
    if conn.execute("SELECT 1 FROM ingredient_evidence WHERE id = ?", (evidence_id,)).fetchone() is None:
        raise IlgpError(f"unknown evidence id: {evidence_id}")
    if (
        conn.execute("SELECT 1 FROM ingredient_retractions WHERE evidence_id = ?", (evidence_id,)).fetchone()
        is not None
    ):
        raise IlgpError(f"evidence {evidence_id} is already retracted")
    cur = conn.execute(
        "INSERT INTO ingredient_retractions (evidence_id, reason, recorded_by, recorded_at) "
        "VALUES (?, ?, ?, ?)",
        (evidence_id, reason, recorded_by, recorded_at),
    )
    return int(cur.lastrowid)


# --------------------------------------------------------------------------- name links


def link_name(
    conn: sqlite3.Connection,
    *,
    name_key: str,
    name_display: str,
    gtin: str | None,
    recorded_by: str | None,
    note: str | None,
    recorded_at: str,
) -> int:
    """Append a confirm (``gtin`` given) or revoke (``gtin=None``) link; the latest row wins."""
    action = "revoke" if gtin is None else "confirm"
    cur = conn.execute(
        "INSERT INTO ingredient_name_links "
        "(name_key, name_display, action, gtin, recorded_by, note, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (name_key, name_display, action, gtin, recorded_by, note, recorded_at),
    )
    return int(cur.lastrowid)


def current_name_link(conn: sqlite3.Connection, name_key: str) -> str | None:
    if not _table_exists(conn, "ingredient_name_links"):
        return None
    row = conn.execute(
        "SELECT action, gtin FROM ingredient_name_links WHERE name_key = ? ORDER BY id DESC LIMIT 1",
        (name_key,),
    ).fetchone()
    if row is None or row[0] != "confirm":
        return None
    return row[1]


# --------------------------------------------------------------------------- OFF request ledger


def reserve_off_slot(conn: sqlite3.Connection, *, wall: float | Callable[[], float], barcode: str) -> float:
    """Reserve an OFF request slot at ``wall``; return 0.0 when reserved, else the seconds to wait.

    Documented exception to transaction neutrality: runs in its own short ``write_txn``.
    """
    with write_txn(conn):
        return reserve_slot_in_txn(conn, wall=wall() if callable(wall) else wall, barcode=barcode)


def reserve_slot_in_txn(conn: sqlite3.Connection, *, wall: float, barcode: str, source: str = "off") -> float:
    """Check quota and debit one slot inside an existing writer transaction."""
    spacing, limit = {"off": (MIN_INTERVAL_SECONDS, WINDOW_MAX), "sekershook": (6.0, 6)}[source]
    waits = [0.0]
    last = conn.execute(
        "SELECT max(at) FROM ingredient_off_requests WHERE source = ? AND kind = 'request'", (source,)
    ).fetchone()[0]
    if last is not None:
        waits.append(last + spacing - wall)
    until = conn.execute(
        "SELECT max(until) FROM ingredient_off_requests WHERE source = ? AND kind = 'cooldown'", (source,)
    ).fetchone()[0]
    if until is not None:
        waits.append(until - wall)
    in_window, oldest = conn.execute(
        "SELECT count(*), min(at) FROM ingredient_off_requests "
        "WHERE source = ? AND kind = 'request' AND at > ?",
        (source, wall - WINDOW_SECONDS),
    ).fetchone()
    if in_window >= limit:
        waits.append(oldest + WINDOW_SECONDS - wall)
    wait = max(waits)
    if wait > 0:
        return float(wait)
    conn.execute(
        "INSERT INTO ingredient_off_requests (kind, at, until, barcode, source) "
        "VALUES ('request', ?, NULL, ?, ?)",
        (wall, barcode, source),
    )
    return 0.0


def record_cooldown(conn: sqlite3.Connection, *, wall: float, until: float, source: str = "off") -> None:
    conn.execute(
        "INSERT INTO ingredient_off_requests (kind, at, until, source) VALUES ('cooldown', ?, ?, ?)",
        (wall, until, source),
    )


# --------------------------------------------------------------------------- meta


def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "ingredient_meta"):
        return None
    row = conn.execute("SELECT value FROM ingredient_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def meta_put(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO ingredient_meta (key, value) VALUES (?, ?)", (key, value))
