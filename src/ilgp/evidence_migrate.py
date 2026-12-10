"""Transactional migrations of the ingredient-owned schema. Caller holds BEGIN IMMEDIATE."""

import sqlite3


def migrate_v1(conn: sqlite3.Connection, evidence_ddl: str, retractions_ddl: str, ledger_source: str) -> None:
    """Widen the evidence CHECK constraints while keeping foreign keys enabled throughout."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "ingredient_evidence" in tables:
        conn.execute(evidence_ddl.replace("IF NOT EXISTS ingredient_evidence", "ingredient_evidence_v2", 1))
        conn.execute("INSERT INTO ingredient_evidence_v2 SELECT * FROM ingredient_evidence")
        # Retractions reference evidence IDs. Preserve them before removing the old parent.
        if "ingredient_retractions" in tables:
            conn.execute("CREATE TABLE ingredient_saved_retractions AS SELECT * FROM ingredient_retractions")
            conn.execute("DROP TABLE ingredient_retractions")
        conn.execute("DROP TABLE ingredient_evidence")
        conn.execute("ALTER TABLE ingredient_evidence_v2 RENAME TO ingredient_evidence")
        if "ingredient_retractions" in tables:
            conn.execute(retractions_ddl)
            conn.execute("INSERT INTO ingredient_retractions SELECT * FROM ingredient_saved_retractions")
            conn.execute("DROP TABLE ingredient_saved_retractions")
    if "ingredient_off_requests" in tables:
        conn.execute(f"ALTER TABLE ingredient_off_requests ADD COLUMN {ledger_source}")
