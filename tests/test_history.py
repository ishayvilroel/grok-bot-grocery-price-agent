from datetime import datetime

from ilgp.config import AppConfig
from ilgp.db import apply_price_snapshot, connect
from ilgp.models import ItemPrice
from ilgp.timeutil import TZ

T0 = datetime(2026, 11, 5, 8, 0, tzinfo=TZ)
T1 = datetime(2026, 11, 6, 8, 0, tzinfo=TZ)


def test_insert_only_when_price_changes(tmp_path) -> None:
    conn = connect(AppConfig(db_path=tmp_path / "prices.db"))
    milk = ItemPrice("7290000000001", 1000, "חלב", manufacturer="תנובה")
    first = apply_price_snapshot(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        items=[milk],
        now=T0,
        source_file="a.xml",
    )
    assert first["inserted"] == 1
    again = apply_price_snapshot(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        items=[ItemPrice("7290000000001", 1000, "חלב תנובה 3%")],
        now=T0,
        source_file="a.xml",
    )
    assert again["unchanged"] == 1 and again["inserted"] == 0 and again["changed"] == 0
    rows = conn.execute("SELECT price_agorot, valid_to, name FROM prices ORDER BY id").fetchall()
    assert len(rows) == 1
    assert rows[0]["name"] == "חלב תנובה 3%"
    assert rows[0]["valid_to"] is None

    changed = apply_price_snapshot(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        items=[ItemPrice("7290000000001", 1100, "חלב תנובה 3%")],
        now=T1,
    )
    assert changed["changed"] == 1
    rows = conn.execute("SELECT price_agorot, valid_from, valid_to FROM prices ORDER BY id").fetchall()
    assert len(rows) == 2
    assert rows[0]["price_agorot"] == 1000 and rows[0]["valid_to"] is not None
    assert rows[1]["price_agorot"] == 1100 and rows[1]["valid_to"] is None
    assert rows[1]["valid_from"] != rows[0]["valid_from"]

    closed = apply_price_snapshot(
        conn,
        chain_key="shufersal",
        store_id="1",
        subchain_id="1",
        items=[ItemPrice("7290000000002", 500, "לחם")],
        now=T1,
    )
    assert closed["closed"] == 1 and closed["inserted"] == 1
    open_rows = conn.execute("SELECT barcode FROM prices WHERE valid_to IS NULL").fetchall()
    assert [row["barcode"] for row in open_rows] == ["7290000000002"]
