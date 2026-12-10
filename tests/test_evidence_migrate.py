import sqlite3

import pytest

from ilgp import evidence
from tests.test_evidence import NOW, item


def old_db(fixtures):
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript((fixtures / "ingredient-schema-v1.sql").read_text())
    with evidence.write_txn(conn):
        conn.execute("CREATE TABLE prices (keep TEXT)")
        conn.execute("INSERT INTO prices VALUES ('untouched')")
        eid = evidence.append(conn, item(), recorded_at=NOW)
        evidence.retract(conn, eid, reason="obsolete", recorded_by="owner", recorded_at=NOW)
        conn.execute("INSERT INTO ingredient_off_requests (at, kind) VALUES (1, 'request')")
    return conn


def test_v1_migration_preserves_ids_retractions_and_guards(fixtures):
    conn = old_db(fixtures)
    before = conn.execute("SELECT * FROM ingredient_evidence").fetchall()
    retractions = conn.execute("SELECT * FROM ingredient_retractions").fetchall()
    with evidence.write_txn(conn):
        evidence.ensure_schema(conn)
    assert evidence.meta_get(conn, "schema_version") == "2"
    assert conn.execute("SELECT * FROM ingredient_evidence").fetchall() == before
    assert conn.execute("SELECT * FROM ingredient_retractions").fetchall() == retractions
    assert conn.execute("SELECT source FROM ingredient_off_requests").fetchall() == [("off",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT * FROM prices").fetchall() == [("untouched",)]
    schema = conn.execute("PRAGMA schema_version").fetchone()
    changes = conn.total_changes
    with evidence.write_txn(conn):
        evidence.ensure_schema(conn)
    assert conn.total_changes == changes and conn.execute("PRAGMA schema_version").fetchone() == schema
    with evidence.write_txn(conn):
        new_id = evidence.append(
            conn,
            item(source="sekershook", origin="sekershook_web", verification="unverified"),
            recorded_at=NOW,
        )
        assert new_id > before[0][0]
    for sql in (
        "UPDATE ingredient_evidence SET note='bad'",
        "DELETE FROM ingredient_evidence",
        "DELETE FROM ingredient_retractions",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"), evidence.write_txn(conn):
            conn.execute(sql)
    with pytest.raises(sqlite3.IntegrityError), evidence.write_txn(conn):
        evidence.append(conn, item(source="junk"), recorded_at=NOW)
    conn.close()


def test_interrupted_migration_rolls_back_every_object(fixtures):
    conn = old_db(fixtures)
    before = list(conn.iterdump())

    def authorizer(action, *args):
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ALTER_TABLE else sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    with pytest.raises(sqlite3.DatabaseError), evidence.write_txn(conn):
        evidence.ensure_schema(conn)
    conn.set_authorizer(None)
    assert list(conn.iterdump()) == before
    conn.close()
