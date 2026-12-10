import re
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from ilgp import evidence as ev
from ilgp.errors import IlgpError

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-11-26T10:00:00Z"
IMMUTABLE = ("ingredient_evidence", "ingredient_name_links", "ingredient_retractions")
EXPECTED_TRIGGERS = {
    f"trg_{t}_{kind}" for t in IMMUTABLE for kind in ("no_update", "no_delete", "no_replace_id")
} | {"trg_ingredient_evidence_dedupe", "trg_ingredient_retractions_once"}


def open_db(path: Path, **kwargs) -> sqlite3.Connection:
    conn = sqlite3.connect(path, **kwargs)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "ev.db"


@pytest.fixture
def conn(db_path: Path):
    c = open_db(db_path)
    with ev.write_txn(c):
        ev.ensure_schema(c)
    yield c
    c.close()


def item(**overrides) -> ev.EvidenceInput:
    base = ev.EvidenceInput(
        subject_kind="gtin",
        subject_key="07290000000015",
        source="off",
        origin="off_api_v3",
        verification="community",
        outcome="found",
        observed_at="2026-11-01T08:00:00Z",
        product_name="Hummus",
        brand="Brand",
        ingredients_text="chickpeas, tahini",
        ingredients_lang="en",
        contains=("sesame-seeds",),
        may_contain=("nuts", "peanuts"),
        nutrition={"energy-kcal_100g": 250.0, "salt_100g": None},
        returned_code="7290000000015",
        raw_json='{"code": "7290000000015"}',
    )
    return replace(base, **overrides)


def manual_free_from(**overrides) -> ev.EvidenceInput:
    base = ev.EvidenceInput(
        subject_kind="gtin",
        subject_key="07290000000015",
        source="manual",
        origin="package_label",
        verification="owner_verified",
        outcome="found",
        observed_at="2026-11-02T00:00:00Z",
        free_from=("gluten",),
        free_from_quote="ללא גלוטן",
        recorded_by="owner",
    )
    return replace(base, **overrides)


def master(conn: sqlite3.Connection) -> list[tuple]:
    return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()


def ingredient_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'ingredient%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_ensure_schema_idempotent(conn):
    first = master(conn)
    with ev.write_txn(conn):
        ev.ensure_schema(conn)
    assert master(conn) == first
    tables = {r[1] for r in first if r[0] == "table" and r[1] != "sqlite_sequence"}
    assert tables == set(ev.TABLES)
    triggers = {r[1] for r in first if r[0] == "trigger"}
    assert triggers == EXPECTED_TRIGGERS
    assert triggers == set(ev.TRIGGERS)
    assert ev.meta_get(conn, "schema_version") == str(ev.SCHEMA_VERSION)
    assert ev.has_schema(conn) is True


def _populate_immutable(conn) -> int:
    with ev.write_txn(conn):
        eid = ev.append(conn, item(), recorded_at=NOW)
        ev.link_name(
            conn,
            name_key="hummus",
            name_display="Hummus",
            gtin="07290000000015",
            recorded_by="me",
            note=None,
            recorded_at=NOW,
        )
        ev.retract(conn, eid, reason="wrong", recorded_by="me", recorded_at=NOW)
    return eid


@pytest.mark.parametrize("table", IMMUTABLE)
def test_update_delete_blocked(conn, table):
    _populate_immutable(conn)
    column = {
        "ingredient_evidence": "note",
        "ingredient_name_links": "note",
        "ingredient_retractions": "reason",
    }[table]
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"UPDATE {table} SET {column} = 'x'")
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"DELETE FROM {table}")
    conn.rollback()
    assert count(conn, table) == 1


def test_insert_or_replace_cannot_overwrite(conn):
    eid = _populate_immutable(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(
            "INSERT OR REPLACE INTO ingredient_evidence (id, subject_kind, subject_key, source, origin, "
            "verification, outcome, observed_at, recorded_at, content_sha256, ingest_version) "
            "VALUES (?, 'gtin', 'other', 'off', 'off_api_v3', 'community', 'not_found', ?, ?, 'h', '1')",
            (eid, NOW, NOW),
        )
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(
            "INSERT OR REPLACE INTO ingredient_name_links (id, name_key, name_display, action, recorded_at) "
            "VALUES (1, 'k', 'K', 'revoke', ?)",
            (NOW,),
        )
    conn.rollback()
    with ev.write_txn(conn):
        second = ev.append(conn, item(note="second"), recorded_at=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(
            "INSERT OR REPLACE INTO ingredient_retractions (id, evidence_id, reason, recorded_at) "
            "VALUES (1, ?, 'r', ?)",
            (second, NOW),
        )
    conn.rollback()
    assert ev.get_evidence(conn, eid).retracted is True
    assert ev.get_evidence(conn, second).retracted is False

    original = conn.execute(
        "SELECT id, source, subject_kind, subject_key, observed_at, content_sha256, note "
        "FROM ingredient_evidence WHERE id = ?",
        (eid,),
    ).fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO ingredient_evidence (subject_kind, subject_key, source, origin, "
        "verification, outcome, observed_at, recorded_at, content_sha256, ingest_version, note) "
        "VALUES (?, ?, ?, 'off_api_v3', 'community', 'found', ?, ?, ?, '1', 'overwritten')",
        (original[2], original[3], original[1], original[4], NOW, original[5]),
    )
    conn.commit()
    after = conn.execute(
        "SELECT id, source, subject_kind, subject_key, observed_at, content_sha256, note "
        "FROM ingredient_evidence WHERE id = ?",
        (eid,),
    ).fetchall()
    assert after == [original]
    assert ev.evidence_count(conn) == 2
    assert original[6] is None


def test_append_dedupes_and_returns_existing_id(conn):
    with ev.write_txn(conn):
        first = ev.append(conn, item(), recorded_at=NOW)
    with ev.write_txn(conn):
        again = ev.append(conn, item(), recorded_at="2026-11-27T00:00:00Z")
    assert again == first
    assert ev.evidence_count(conn) == 1
    with ev.write_txn(conn):
        later = ev.append(conn, item(observed_at="2026-11-03T00:00:00Z"), recorded_at=NOW)
        changed = ev.append(conn, item(note="different"), recorded_at=NOW)
    assert len({first, later, changed}) == 3
    assert ev.evidence_count(conn) == 3
    row = ev.get_evidence(conn, first)
    assert row is not None and row.recorded_at == NOW


def test_content_hash_ignores_observed_at_only():
    a = item()
    assert ev.content_hash(a) == ev.content_hash(replace(a, observed_at="2030-01-01T00:00:00Z"))
    assert ev.content_hash(a) != ev.content_hash(replace(a, note="n"))
    assert ev.content_hash(a) != ev.content_hash(replace(a, contains=None))
    assert len(ev.content_hash(a)) == 64


def test_rows_roundtrip_and_order(conn):
    with ev.write_txn(conn):
        later = ev.append(conn, item(observed_at="2026-11-05T00:00:00Z"), recorded_at=NOW)
        earlier = ev.append(conn, item(), recorded_at=NOW)
        other = ev.append(conn, item(subject_key="07290000000022"), recorded_at=NOW)
        internal = ev.append(
            conn,
            item(
                subject_kind="internal",
                subject_key="shufersal:123",
                source="manual",
                origin="package_label",
                verification="unverified",
            ),
            recorded_at=NOW,
        )
    rows = ev.rows_for(conn, "gtin", ["07290000000015"])
    assert [r.id for r in rows] == [earlier, later]
    row = rows[0]
    assert row.contains == ("sesame-seeds",)
    assert row.may_contain == ("nuts", "peanuts")
    assert row.free_from is None
    assert row.nutrition == {"energy-kcal_100g": 250.0, "salt_100g": None}
    assert row.retracted is False
    assert ev.EvidenceInput(**{k: getattr(row, k) for k in ev.EvidenceInput.__dataclass_fields__}) == item()
    both = ev.rows_for(conn, "gtin", ["07290000000015", "07290000000022"])
    assert [r.id for r in both] == [earlier, other, later]
    assert [r.id for r in ev.rows_for(conn, "internal", ["shufersal:123"])] == [internal]
    assert ev.rows_for(conn, "gtin", []) == []
    assert ev.latest_off(conn, "07290000000015").id == later
    assert ev.latest_off(conn, "shufersal:123") is None
    assert ev.get_evidence(conn, 999) is None


def test_free_from_check_constraint(conn):
    with pytest.raises(sqlite3.IntegrityError):
        with ev.write_txn(conn):
            ev.append(conn, manual_free_from(verification="unverified"), recorded_at=NOW)
    with pytest.raises(sqlite3.IntegrityError):
        with ev.write_txn(conn):
            ev.append(conn, manual_free_from(free_from_quote=None), recorded_at=NOW)
    assert ev.evidence_count(conn) == 0
    with ev.write_txn(conn):
        eid = ev.append(conn, manual_free_from(), recorded_at=NOW)
    assert ev.get_evidence(conn, eid).free_from == ("gluten",)


def test_write_txn_rolls_back_ddl_and_rows_on_error(db_path):
    c = open_db(db_path)
    with pytest.raises(ValueError, match="boom"):
        with ev.write_txn(c):
            ev.ensure_schema(c)
            ev.append(c, item(), recorded_at=NOW)
            raise ValueError("boom")
    assert ingredient_tables(c) == []
    assert not c.in_transaction
    c.close()
    fresh = sqlite3.connect(db_path)
    assert ingredient_tables(fresh) == []
    fresh.close()


def test_write_txn_commits_for_other_connections(db_path):
    c = open_db(db_path)
    with ev.write_txn(c):
        ev.ensure_schema(c)
        ev.append(c, item(), recorded_at=NOW)
    assert not c.in_transaction
    other = open_db(db_path)
    assert ev.evidence_count(other) == 1
    other.close()
    c.close()


def test_write_txn_rejects_nesting(conn):
    with ev.write_txn(conn):
        with pytest.raises(RuntimeError, match="write_txn cannot nest"):
            with ev.write_txn(conn):
                pass


def test_busy_writer_maps_to_ilgp_error(conn, db_path):
    holder = open_db(db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        conn2 = open_db(db_path, timeout=0.2)
        with pytest.raises(IlgpError, match="busy"):
            with ev.write_txn(conn2):
                ev.append(conn2, item(), recorded_at=NOW)
        assert not conn2.in_transaction
        conn2.close()
    finally:
        holder.rollback()
        holder.close()


def test_two_wal_connections_see_each_others_appends(conn, db_path):
    other = open_db(db_path)
    with ev.write_txn(conn):
        a = ev.append(conn, item(), recorded_at=NOW)
    assert [r.id for r in ev.rows_for(other, "gtin", ["07290000000015"])] == [a]
    with ev.write_txn(other):
        b = ev.append(other, item(observed_at="2026-11-09T00:00:00Z"), recorded_at=NOW)
    assert [r.id for r in ev.rows_for(conn, "gtin", ["07290000000015"])] == [a, b]
    other.close()


def test_retract_and_name_links_latest_wins(conn):
    with ev.write_txn(conn):
        eid = ev.append(conn, item(), recorded_at=NOW)
    with ev.write_txn(conn):
        rid = ev.retract(conn, eid, reason="wrong product", recorded_by="me", recorded_at=NOW)
    assert isinstance(rid, int)
    assert ev.get_evidence(conn, eid).retracted is True
    assert ev.rows_for(conn, "gtin", ["07290000000015"])[0].retracted is True
    with pytest.raises(IlgpError, match=f"evidence {eid} is already retracted"):
        with ev.write_txn(conn):
            ev.retract(conn, eid, reason="again", recorded_by="me", recorded_at=NOW)
    with pytest.raises(IlgpError, match="unknown evidence id: 999"):
        with ev.write_txn(conn):
            ev.retract(conn, 999, reason="x", recorded_by="me", recorded_at=NOW)

    assert ev.current_name_link(conn, "hummus") is None
    with ev.write_txn(conn):
        ev.link_name(
            conn,
            name_key="hummus",
            name_display="Hummus",
            gtin="07290000000015",
            recorded_by="me",
            note=None,
            recorded_at=NOW,
        )
    assert ev.current_name_link(conn, "hummus") == "07290000000015"
    with ev.write_txn(conn):
        ev.link_name(
            conn,
            name_key="hummus",
            name_display="Hummus",
            gtin=None,
            recorded_by="me",
            note="wrong",
            recorded_at=NOW,
        )
    assert ev.current_name_link(conn, "hummus") is None
    with ev.write_txn(conn):
        last = ev.link_name(
            conn,
            name_key="hummus",
            name_display="Hummus",
            gtin="07290000000022",
            recorded_by="me",
            note=None,
            recorded_at=NOW,
        )
    assert isinstance(last, int)
    assert ev.current_name_link(conn, "hummus") == "07290000000022"
    assert ev.current_name_link(conn, "other") is None
    assert count(conn, "ingredient_name_links") == 3


def test_retraction_trigger_blocks_second_raw_insert(conn):
    eid = _populate_immutable(conn)
    with pytest.raises(sqlite3.IntegrityError, match="evidence already retracted"):
        conn.execute(
            "INSERT INTO ingredient_retractions (evidence_id, reason, recorded_at) VALUES (?, 'r', ?)",
            (eid, NOW),
        )
    conn.rollback()


def test_foreign_key_check_clean(conn):
    _populate_immutable(conn)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ingredient_retractions (evidence_id, reason, recorded_at) VALUES (999, 'r', ?)",
            (NOW,),
        )
    conn.rollback()


def test_reads_without_schema_create_nothing(db_path):
    c = open_db(db_path)
    before = master(c)
    assert ev.has_schema(c) is False
    assert ev.rows_for(c, "gtin", ["07290000000015"]) == []
    assert ev.latest_off(c, "07290000000015") is None
    assert ev.get_evidence(c, 1) is None
    assert ev.current_name_link(c, "hummus") is None
    assert ev.meta_get(c, "schema_version") is None
    assert ev.evidence_count(c) is None
    assert master(c) == before == []
    assert not c.in_transaction
    c.close()


def test_newer_schema_version_refused(conn):
    conn.execute("UPDATE ingredient_meta SET value = '3' WHERE key = 'schema_version'")
    conn.commit()
    before = master(conn)
    with pytest.raises(IlgpError, match="ingredient schema version 3 is newer than this ilgp supports"):
        with ev.write_txn(conn):
            ev.ensure_schema(conn)
    assert master(conn) == before
    assert ev.meta_get(conn, "schema_version") == "3"


def test_newer_schema_version_refused_before_any_ddl(db_path):
    c = open_db(db_path)
    c.execute("CREATE TABLE ingredient_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c.execute("INSERT INTO ingredient_meta VALUES ('schema_version', '7')")
    c.commit()
    with pytest.raises(IlgpError, match="version 7 is newer"):
        with ev.write_txn(c):
            ev.ensure_schema(c)
    assert ingredient_tables(c) == ["ingredient_meta"]
    c.close()


def test_meta_put_get_and_count(conn):
    with ev.write_txn(conn):
        ev.meta_put(conn, "off_products_import", '{"rows": 3}')
        ev.meta_put(conn, "off_products_import", '{"rows": 4}')
    assert ev.meta_get(conn, "off_products_import") == '{"rows": 4}'
    assert ev.meta_get(conn, "missing") is None
    assert ev.evidence_count(conn) == 0


def test_helpers_work_with_row_factory(db_path):
    c = open_db(db_path)
    c.row_factory = sqlite3.Row
    with ev.write_txn(c):
        ev.ensure_schema(c)
        eid = ev.append(c, item(), recorded_at=NOW)
        ev.link_name(
            c,
            name_key="k",
            name_display="K",
            gtin="07290000000015",
            recorded_by=None,
            note=None,
            recorded_at=NOW,
        )
    assert ev.get_evidence(c, eid).contains == ("sesame-seeds",)
    assert ev.current_name_link(c, "k") == "07290000000015"
    assert ev.evidence_count(c) == 1
    assert ev.reserve_off_slot(c, wall=0.0, barcode="1") == 0.0
    c.close()


def test_helpers_are_transaction_neutral(conn):
    conn.execute("BEGIN IMMEDIATE")
    ev.append(conn, item(), recorded_at=NOW)
    ev.link_name(
        conn, name_key="k", name_display="K", gtin=None, recorded_by=None, note=None, recorded_at=NOW
    )
    ev.meta_put(conn, "k", "v")
    ev.record_cooldown(conn, wall=1.0, until=2.0)
    assert conn.in_transaction
    conn.rollback()
    assert ev.evidence_count(conn) == 0
    assert ev.meta_get(conn, "k") is None
    assert count(conn, "ingredient_name_links") == 0
    assert count(conn, "ingredient_off_requests") == 0


def _reserve(conn, wall: float) -> float:
    return ev.reserve_off_slot(conn, wall=wall, barcode="7290000000015")


def test_ledger_spacing_window_and_cooldown(conn, db_path):
    assert _reserve(conn, 0) == 0.0
    assert _reserve(conn, 1) == 3.0
    assert _reserve(conn, 4) == 0.0
    assert count(conn, "ingredient_off_requests") == 2
    assert not conn.in_transaction

    fresh = open_db(db_path.with_name("ledger.db"))
    with ev.write_txn(fresh):
        ev.ensure_schema(fresh)
    for step in range(15):
        assert _reserve(fresh, 1 + 4 * step) == 0.0
    assert _reserve(fresh, 60) == 1.0  # oldest (1) leaves the 60 s window at 61
    assert _reserve(fresh, 61) == 0.0

    with ev.write_txn(fresh):
        ev.record_cooldown(fresh, wall=95.0, until=200.0)
    assert _reserve(fresh, 100) == 100.0
    assert _reserve(fresh, 200) == 0.0
    fresh.close()


def test_ledger_window_binds_independently_of_spacing(conn):
    for at in range(10, 25):  # 15 raw requests 1 s apart, bypassing spacing
        conn.execute(
            "INSERT INTO ingredient_off_requests (kind, at, until, barcode) VALUES ('request', ?, NULL, 'x')",
            (float(at),),
        )
    conn.commit()
    assert _reserve(conn, 60) == 10.0
    assert _reserve(conn, 69.5) == 0.5
    assert _reserve(conn, 70) == 0.0


def test_ledger_is_shared_between_connections(conn, db_path):
    other = open_db(db_path)
    assert _reserve(conn, 0) == 0.0
    assert ev.reserve_off_slot(other, wall=2.0, barcode="x") == 2.0
    other.close()


SCHEMA_CHANGE = re.compile(r"\b(ALTER|DROP)\s+(TABLE|INDEX|TRIGGER|VIEW|COLUMN)\b", re.IGNORECASE)


def test_schema_change_regex_self_check():
    assert SCHEMA_CHANGE.search("drop\n table x")
    assert SCHEMA_CHANGE.search("ALTER TABLE")
    assert not SCHEMA_CHANGE.search("# drop the row")


def test_source_has_no_alter_or_drop():
    for name in ("evidence.py", "off.py"):
        text = (ROOT / "src" / "ilgp" / name).read_text(encoding="utf-8")
        match = SCHEMA_CHANGE.search(text)
        assert match is None, f"{name}: {match.group(0)!r}" if match else name


def test_ledger_samples_time_after_taking_write_lock(conn):
    def wall():
        assert conn.in_transaction
        return 123.0

    assert ev.reserve_off_slot(conn, wall=wall, barcode="first") == 0
    assert conn.execute("SELECT at FROM ingredient_off_requests").fetchone()[0] == 123.0
