"""Offline Open Food Facts lookups. No test here opens a socket."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest
from scripts.e2e_offline import load_database

import ilgp.off as off
from ilgp import __version__, evidence
from ilgp.basket import attach_ingredients, format_report
from ilgp.cli import main
from ilgp.config import AppConfig
from ilgp.db import connect
from ilgp.gtin import gtin14
from ilgp.ingredients_view import DISCLAIMER_HE
from ilgp.off import (
    USER_AGENT,
    Clock,
    OffClient,
    OffResponse,
    ensure_off_products,
    is_valid_barcode,
    parse_barcode_file,
    product_url,
)
from tests.conftest import FIXTURES

HEBREW = "7290000000107"
GENERIC = "7290000000114"
ENGLISH = "7290000000121"
NO_TEXT = "7290000000138"
MISSING = "7290000000145"
ODD = "7290000000152"
OTHER = "7290000000169"  # checksum-valid, no fixture
UPC = "012345678905"  # checksum-valid UPC-12
MILK = "7290000000001"
BREAD = "7290000000002"
NUTRITION_KEYS = [key for key, _source in off.NUTRITION_SOURCES]
T0 = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
BASKET = "תנובה חלב 2\n7290000000002 1\n"
MISMATCH = "source returned a different or missing barcode"
HALTED = "rate limited by Open Food Facts; not attempted"


class FakeClock(Clock):
    def __init__(self, moment: datetime = T0) -> None:
        self.moment = moment
        self.mono = 0.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.moment

    def monotonic(self) -> float:
        return self.mono

    def wall(self) -> float:
        return self.moment.timestamp() + self.mono

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if seconds > 0:
            self.mono += seconds

    def advance(self, delta: timedelta) -> None:
        self.moment += delta


class RecordingFetcher:
    def __init__(self, responses: list[OffResponse] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> OffResponse:
        self.calls.append((url, dict(headers)))
        if self.responses:
            return self.responses.pop(0)
        barcode = url.split("/product/")[1].split("?")[0]
        path = FIXTURES / "off" / f"{barcode}.json"
        if not path.is_file():
            raise AssertionError(f"unexpected Open Food Facts request for {barcode}")
        return OffResponse(200, path.read_bytes(), {})


def _db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    path = tmp_path / "prices.db"
    cfg = AppConfig(db_path=path, home_chain="shufersal", home_store_id="1", home_label="My home branch")
    return path, connect(cfg)


def _client(fetcher: RecordingFetcher, clock: FakeClock | None = None) -> OffClient:
    return OffClient(fetcher, clock or FakeClock())


def _body(barcode: str) -> bytes:
    return (FIXTURES / "off" / f"{barcode}.json").read_bytes()


def _config(directory: Path, db: Path) -> Path:
    path = directory / "ilgp.toml"
    path.write_text(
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
    return path


def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ILGP_DB", raising=False)
    monkeypatch.delenv("ILGP_CONFIG", raising=False)


def _install(monkeypatch: pytest.MonkeyPatch, fetcher: RecordingFetcher, clock: FakeClock) -> None:
    monkeypatch.setattr("ilgp.cli._off_client", lambda _cfg: OffClient(fetcher, clock))


def _assert_shape(row: dict[str, object]) -> None:
    assert list(row) == [
        "barcode",
        "status",
        "name",
        "brand",
        "ingredients_text",
        "ingredients_lang",
        "allergens",
        "traces",
        "nutrition_per_100g",
        "fetched_at",
        "source",
        "error",
    ]
    nutrition = row["nutrition_per_100g"]
    assert isinstance(nutrition, dict)
    assert list(nutrition) == NUTRITION_KEYS
    for value in nutrition.values():
        assert value is None or isinstance(value, float)
    assert isinstance(row["allergens"], list)
    assert isinstance(row["traces"], list)
    fetched = str(row["fetched_at"])
    assert fetched.endswith("Z")
    datetime.fromisoformat(fetched.replace("Z", "+00:00"))


def _snapshot(db: Path) -> tuple[list[tuple], dict[str, list[tuple]]]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        schema = [
            tuple(row)
            for row in conn.execute(
                """
                SELECT type, name, tbl_name, sql FROM sqlite_master
                WHERE name NOT LIKE 'sqlite_%'
                ORDER BY type, name
                """
            )
        ]
        tables = [
            row["name"]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name
                """
            )
        ]
        data = {
            name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
            for name in tables
        }
        return schema, data
    finally:
        conn.close()


def _without_off(schema: list[tuple]) -> list[tuple]:
    return [
        row
        for row in schema
        if row[1] != "off_products"
        and row[2] != "off_products"
        and not str(row[1]).startswith("ingredient_")
        and not str(row[2]).startswith("ingredient_")
    ]


def _v3_body(
    product: object = None,
    *,
    code: str | None = None,
    status: object = "success",
    result: object = None,
) -> bytes:
    payload: dict[str, object] = {"status": status}
    if code is not None:
        payload["code"] = code
    if result is not None:
        payload["result"] = result
    if product is not None:
        payload["product"] = product
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _evidence_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM ingredient_evidence ORDER BY id").fetchall()


def _evidence_total(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM ingredient_evidence").fetchone()[0])


def _master(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name")]


def _legacy_row(
    conn: sqlite3.Connection,
    barcode: str,
    status: str,
    raw_json: str | None,
    fetched_at: str,
    *,
    name: str | None = None,
    nutrition: str = "{}",
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO off_products (barcode, status, name, brand, ingredients_text, ingredients_lang, "
            "allergens, traces, nutrition, raw_json, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                barcode,
                status,
                name,
                "Brand",
                "legacy text",
                "he",
                '["gluten"]',
                "[]",
                nutrition,
                raw_json,
                fetched_at,
            ),
        )


def _off_rows(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT * FROM off_products ORDER BY rowid")]


def test_user_agent_has_no_email() -> None:
    owner = "ish" + "ayvilroel"
    assert USER_AGENT == f"ilgp/{__version__} (+https://github.com/{owner}/grok-bot-grocery-price-agent)"
    assert "@" not in USER_AGENT


def test_requests_fetcher_sends_headers_and_maps_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class DummyResponse:
        status_code = 200
        content = b"{}"
        headers = {"Retry-After": "3"}

    class DummySession:
        def get(self, url: str, headers: dict[str, str], timeout: float) -> DummyResponse:
            seen["url"] = url
            seen["headers"] = headers
            seen["timeout"] = timeout
            return DummyResponse()

    monkeypatch.setattr(off.requests, "Session", lambda: DummySession())
    fetch = off.requests_fetcher(12.5)
    result = fetch("https://world.openfoodfacts.org/api/v2/product/1", {"User-Agent": USER_AGENT})
    assert result.status_code == 200
    assert result.headers["Retry-After"] == "3"
    assert seen["headers"] == {"User-Agent": USER_AGENT}
    assert seen["timeout"] == 12.5

    class FailingSession:
        def get(self, url: str, headers: dict[str, str], timeout: float) -> DummyResponse:
            raise off.requests.Timeout("slow")

    monkeypatch.setattr(off.requests, "Session", lambda: FailingSession())
    failed = off.requests_fetcher(5)("https://example.test", {"User-Agent": USER_AGENT})
    assert failed.status_code == 0
    assert failed.error == "Timeout"


def test_found_hebrew_generic_english_and_missing_text(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher()
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, [HEBREW, GENERIC, ENGLISH, NO_TEXT])
    conn.close()
    assert [row["status"] for row in rows] == [
        "found",
        "found",
        "found",
        "found_no_ingredients",
    ]
    expected_urls = [product_url(code) for code in (HEBREW, GENERIC, ENGLISH, NO_TEXT)]
    assert [call[0] for call in fetcher.calls] == expected_urls
    assert all(call[1]["User-Agent"] == USER_AGENT for call in fetcher.calls)
    assert clock.sleeps == [4.0, 4.0, 4.0]

    hebrew, generic, english, empty = rows
    for row in rows:
        _assert_shape(row)
        assert row["source"] == "network"
        assert row["error"] is None
        assert row["fetched_at"] == "2026-01-15T12:00:00Z"

    assert hebrew["name"] == "חלב 3%"
    assert hebrew["brand"] == "תנובה"
    assert hebrew["ingredients_text"] == "חלב מפוסטר, ויטמין D"
    assert hebrew["ingredients_lang"] == "he"
    assert hebrew["allergens"] == ["milk", "gluten"]
    assert hebrew["traces"] == ["nuts", "soybeans"]
    assert hebrew["nutrition_per_100g"] == {
        "energy_kcal": 64.0,
        "proteins": 3.4,
        "carbohydrates": 4.8,
        "sugars": 4.8,
        "fat": 3.0,
        "saturated_fat": 1.9,
        "fiber": 0.0,
        "salt": 0.1,
        "sodium": 0.04,
    }

    assert generic["name"] == "לחם אחיד"
    assert generic["ingredients_text"] == "קמח, מים, שמרים, מלח"
    assert generic["ingredients_lang"] == "generic"
    assert generic["allergens"] == ["gluten"]
    assert generic["traces"] == []
    assert generic["nutrition_per_100g"]["proteins"] == 8.5
    assert generic["nutrition_per_100g"]["sugars"] is None
    assert generic["nutrition_per_100g"]["fiber"] is None

    assert english["name"] == "Olive oil"
    assert english["ingredients_text"] == "olive oil"
    assert english["ingredients_lang"] == "en"
    assert english["traces"] == ["peanuts"]
    assert all(value is None for value in english["nutrition_per_100g"].values())

    assert empty["name"] == "מים מינרליים"
    assert empty["brand"] == "נביעות"
    assert empty["ingredients_text"] is None
    assert empty["ingredients_lang"] is None
    assert empty["allergens"] == ["none"]
    assert empty["nutrition_per_100g"]["sodium"] == 0.01
    assert empty["nutrition_per_100g"]["proteins"] is None


def test_odd_types_do_not_raise(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    row = _client(RecordingFetcher()).lookup(conn, [ODD])[0]
    stored = conn.execute(
        "SELECT raw_json FROM ingredient_evidence WHERE subject_key = ?", (gtin14(ODD),)
    ).fetchone()
    conn.close()
    _assert_shape(row)
    assert row["status"] == "found"
    assert row["name"] == "Name"
    assert row["brand"] == "A, B"
    assert row["ingredients_text"] == "ok text"
    assert row["ingredients_lang"] == "generic"
    assert row["allergens"] == []
    assert row["traces"] == ["soy"]
    assert all(value is None for value in row["nutrition_per_100g"].values())
    assert stored is not None and "ok text" in stored["raw_json"]


def test_not_found_from_status_zero_and_http_404(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    body = _body(MISSING)
    fetcher = RecordingFetcher(
        [
            OffResponse(200, body, {}),
            OffResponse(404, body, {}),
        ]
    )
    rows = _client(fetcher).lookup(conn, [MISSING, OTHER])
    stored = conn.execute("SELECT outcome, raw_json FROM ingredient_evidence ORDER BY subject_key").fetchall()
    conn.close()
    assert [row["status"] for row in rows] == ["not_found", "not_found"]
    assert all(row["name"] is None and row["error"] is None and row["source"] == "network" for row in rows)
    assert all(row["ingredients_lang"] is None for row in rows)
    assert len(stored) == 2
    assert [row["outcome"] for row in stored] == ["not_found", "not_found"]
    assert stored[0]["raw_json"] and "product not found" in stored[0]["raw_json"]
    assert fetcher.calls[1][0] == product_url(OTHER)


def test_invalid_barcode_makes_no_request(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher(
        [
            OffResponse(200, _v3_body({"code": "12345670", "product_name": "A"}, code="12345670"), {}),
            OffResponse(200, _v3_body({"code": "12345678901231"}, code="12345678901231"), {}),
        ]
    )
    clock = FakeClock()
    codes = [
        "abc",
        "1234567",
        "123456789012345",
        "7290 000000101",
        "  ",
        "12345678",
        "12345678901234",
        "123456789",
        "12345670",
        "12345678901231",
    ]
    rows = _client(fetcher, clock).lookup(conn, codes)
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    count = _evidence_total(conn)
    conn.close()
    assert [row["barcode"] for row in rows] == [code.strip() for code in codes]
    assert [row["status"] for row in rows[:8]] == ["invalid_barcode"] * 8
    assert [row["status"] for row in rows[8:]] == ["found_no_ingredients", "found_no_ingredients"]
    for row in rows[:8]:
        _assert_shape(row)
        assert row["source"] is None
        assert row["name"] is None
    assert [row["error"] for row in rows[:8]] == ["barcode must be 8-14 digits"] * 5 + [
        "GTIN check digit mismatch",
        "GTIN check digit mismatch",
        "not a GTIN length (8, 12, 13 or 14 digits)",
    ]
    assert [call[0] for call in fetcher.calls] == [product_url("12345670"), product_url("12345678901231")]
    assert clock.sleeps == [4.0]
    assert "ingredient_evidence" in tables
    assert "off_products" not in tables
    assert count == 2
    assert is_valid_barcode("12345678")
    assert not is_valid_barcode("1234567")


def test_invalid_only_does_not_create_the_table(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher()
    rows = _client(fetcher).lookup(conn, ["nope"])
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'off_products'"
    ).fetchone()
    ingredient_tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE name LIKE 'ingredient_%'"
    ).fetchall()
    conn.close()
    assert rows[0]["status"] == "invalid_barcode"
    assert fetcher.calls == []
    assert found is None
    assert ingredient_tables == []


def test_429_sets_shared_cooldown_and_defers(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(429, b"slow", {"Retry-After": "120"})])
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, [HEBREW, GENERIC])
    assert [row["status"] for row in rows] == ["deferred", "deferred"]
    assert len(fetcher.calls) == 1
    assert all(headers["User-Agent"] == USER_AGENT for _url, headers in fetcher.calls)
    for row in rows:
        _assert_shape(row)
        assert row["name"] is None
        assert row["allergens"] == []
    assert rows[1]["error"] == HALTED
    cooldowns = conn.execute(
        "SELECT at, until FROM ingredient_off_requests WHERE kind = 'cooldown'"
    ).fetchall()
    assert [(row[1] - row[0]) for row in cooldowns] == [120.0]
    assert _evidence_total(conn) == 0

    clock.advance(timedelta(seconds=60))
    other = RecordingFetcher()
    again = _client(other, clock).lookup(conn, [GENERIC])[0]
    assert again["status"] == "deferred"
    assert other.calls == []
    assert clock.sleeps == []

    clock.advance(timedelta(seconds=40))
    waited = _client(other, clock).lookup(conn, [GENERIC])[0]
    conn.close()
    assert clock.sleeps == [20.0]
    assert waited["status"] == "found"
    assert waited["source"] == "network"
    assert len(other.calls) == 1


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        ({"Retry-After": "5"}, 60.0),
        ({"Retry-After": "99999"}, 900.0),
        ({}, 60.0),
        ({"Retry-After": "x"}, 60.0),
    ],
)
def test_429_cooldown_is_clamped(tmp_path: Path, retry_after: dict[str, str], expected: float) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(429, b"slow", retry_after)])
    row = _client(fetcher).lookup(conn, [HEBREW])[0]
    cooldown = conn.execute(
        "SELECT at, until FROM ingredient_off_requests WHERE kind = 'cooldown'"
    ).fetchone()
    conn.close()
    assert row["status"] == "deferred"
    assert len(fetcher.calls) == 1
    assert cooldown[1] - cooldown[0] == expected


def test_retry_after_is_capped_and_http_date_is_honored(tmp_path: Path) -> None:
    clock = FakeClock()
    later = format_datetime(clock.moment + timedelta(seconds=4), usegmt=True)

    def once(case: str, barcode: str, responses: list[OffResponse]) -> dict[str, object]:
        # A fresh DB per case: the ledger is per DB, so a shared one would add inter-case spacing.
        clock.sleeps.clear()
        directory = tmp_path / case
        directory.mkdir()
        _path, conn = _db(directory)
        try:
            return _client(RecordingFetcher(responses), clock).lookup(conn, [barcode])[0]
        finally:
            conn.close()

    capped = once(
        "capped",
        GENERIC,
        [OffResponse(503, b"later", {"Retry-After": "90"}), OffResponse(200, _body(GENERIC), {})],
    )
    assert clock.sleeps == [5.0]
    dated = once(
        "dated",
        ENGLISH,
        [OffResponse(503, b"date", {"Retry-After": later}), OffResponse(200, _body(ENGLISH), {})],
    )
    assert clock.sleeps == [4.0]
    garbage = once(
        "garbage",
        NO_TEXT,
        [OffResponse(503, b"nope", {"Retry-After": "soon"}), OffResponse(200, _body(NO_TEXT), {})],
    )
    assert clock.sleeps == [2.0, 2.0]
    assert capped["status"] == "found"
    assert dated["status"] == "found"
    assert garbage["status"] == "found_no_ingredients"


def test_server_error_twice_is_not_cached(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(500, b"no", {}), OffResponse(502, b"no", {})])
    clock = FakeClock()
    row = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    again = RecordingFetcher([OffResponse(500, b"no", {}), OffResponse(500, b"no", {})])
    second = _client(again, clock).lookup(conn, [HEBREW])[0]
    count = _evidence_total(conn)
    conn.close()
    # retry: backoff 2.0, then the ledger tops up to 4.0 after the previous request;
    # the second client shares the ledger, so it first waits 4.0 after the last request.
    assert clock.sleeps == [2.0, 2.0, 4.0, 2.0, 2.0]
    assert len(fetcher.calls) == 2
    assert row["status"] == "error"
    assert row["source"] == "network"
    assert row["error"] == "HTTP 502"
    assert second["status"] == "error"
    assert count == 0


def test_network_error_retries_once_then_is_not_cached(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher(
        [
            OffResponse(0, b"", {}, error="Timeout"),
            OffResponse(0, b"", {}, error="ConnectionError"),
        ]
    )
    clock = FakeClock()
    row = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    count = _evidence_total(conn)
    conn.close()
    assert len(fetcher.calls) == 2
    assert clock.sleeps == [2.0, 2.0]
    assert row["status"] == "error"
    assert row["error"] == "network error: ConnectionError"
    assert count == 0


def test_other_http_errors_do_not_retry(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher(
        [
            OffResponse(400, b"bad", {}),
            OffResponse(200, b"{", {}),
            OffResponse(200, b'{"status": 1}', {}),
        ]
    )
    rows = _client(fetcher).lookup(conn, [HEBREW, GENERIC, ENGLISH])
    count = _evidence_total(conn)
    conn.close()
    assert len(fetcher.calls) == 3
    assert [row["status"] for row in rows] == ["error", "error", "error"]
    assert [row["error"] for row in rows] == ["HTTP 400", "invalid JSON", "missing product"]
    assert count == 0


def test_cache_hit_skips_the_network_and_the_wait(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher()
    clock = FakeClock()
    client = _client(fetcher, clock)
    first = client.lookup(conn, [HEBREW, GENERIC])
    assert clock.sleeps == [4.0]
    clock.sleeps.clear()
    calls = len(fetcher.calls)
    second = client.lookup(conn, [HEBREW, GENERIC])
    third = client.lookup(conn, [ENGLISH])
    conn.close()
    assert len(fetcher.calls) == calls + 1
    assert clock.sleeps == [4.0]
    assert all(row["source"] == "network" for row in first)
    assert all(row["source"] == "cache" for row in second)
    assert second[0]["fetched_at"] == first[0]["fetched_at"]
    assert second[0]["ingredients_text"] == first[0]["ingredients_text"]
    assert third[0]["source"] == "network"


def test_found_stays_cached_for_30_days_and_not_found_for_7(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher()
    clock = FakeClock()
    client = _client(fetcher, clock)
    client.lookup(conn, [HEBREW, MISSING])
    assert len(fetcher.calls) == 2

    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    _client(fetcher, clock).lookup(conn, [HEBREW, MISSING])
    assert len(fetcher.calls) == 2

    clock.advance(timedelta(seconds=1))
    refreshed = _client(fetcher, clock).lookup(conn, [HEBREW, MISSING])
    assert len(fetcher.calls) == 3
    assert [row["source"] for row in refreshed] == ["cache", "network"]
    assert refreshed[1]["status"] == "not_found"
    assert refreshed[1]["fetched_at"] == off.utc_stamp(clock.moment)

    clock.advance(timedelta(days=23) - timedelta(seconds=1))
    _client(fetcher, clock).lookup(conn, [HEBREW])
    assert len(fetcher.calls) == 3
    clock.advance(timedelta(seconds=1))
    expired = _client(fetcher, clock).lookup(conn, [HEBREW])
    conn.close()
    assert len(fetcher.calls) == 4
    assert expired[0]["source"] == "network"
    assert expired[0]["status"] == "found"


def test_refresh_appends_a_new_snapshot_and_errors_are_not_stored(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    renamed = json.loads(_body(HEBREW))
    renamed["product"]["product_name_he"] = "חלב אחר"
    fetcher = RecordingFetcher([OffResponse(200, _body(HEBREW), {})])
    clock = FakeClock()
    client = _client(fetcher, clock)
    original = client.lookup(conn, [HEBREW])[0]
    cached = client.lookup(conn, [HEBREW])[0]
    assert cached["source"] == "cache"
    assert len(fetcher.calls) == 1

    fetcher.responses.append(OffResponse(200, json.dumps(renamed).encode(), {}))
    refreshed = client.lookup(conn, [HEBREW], refresh=True)[0]
    assert refreshed["name"] == "חלב אחר"
    assert refreshed["source"] == "network"
    assert len(fetcher.calls) == 2

    fetcher.responses.extend([OffResponse(500, b"x", {}), OffResponse(500, b"x", {})])
    failed = client.lookup(conn, [HEBREW], refresh=True)[0]
    snapshots = [(row["product_name"], row["outcome"], row["origin"]) for row in _evidence_rows(conn)]
    quiet = RecordingFetcher()
    still = _client(quiet, clock).lookup(conn, [HEBREW])[0]
    conn.close()
    assert failed["status"] == "error"
    assert snapshots == [
        ("חלב 3%", "found", "off_api_v3"),
        ("חלב אחר", "found", "off_api_v3"),
    ]
    assert still["source"] == "cache"
    assert still["name"] == "חלב אחר"
    assert original["name"] == "חלב 3%"
    assert quiet.calls == []


def test_file_comments_basket_lines_skips_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    basket = tmp_path / "codes.txt"
    basket.write_text(
        "\n".join(
            [
                "# comment",
                "",
                f"{HEBREW} 2",
                "חלב תנובה 1",
                HEBREW,
                "not-digits 3",
                GENERIC,
                "  # indented comment",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    code = main(["--config", str(config), "ingredients", ENGLISH, HEBREW, "--file", str(basket)])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert captured.err.splitlines() == [
        "ingredients: skipping line 4: not a barcode: חלב",
        "ingredients: skipping line 6: not a barcode: not-digits",
    ]
    rows = json.loads(captured.out)
    assert [row["barcode"] for row in rows] == [ENGLISH, HEBREW, GENERIC]
    assert [row["status"] for row in rows] == ["found", "found", "found"]
    assert [call[0] for call in fetcher.calls] == [product_url(item) for item in (ENGLISH, HEBREW, GENERIC)]
    parsed, warnings = parse_barcode_file(basket.read_text(encoding="utf-8"))
    assert parsed == [HEBREW, HEBREW, GENERIC]
    assert len(warnings) == 2


def test_ingredients_exit_code_and_json_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    fetcher = RecordingFetcher(
        [
            OffResponse(200, _body(HEBREW), {}),
            OffResponse(500, b"no", {}),
            OffResponse(500, b"no", {}),
        ]
    )
    _install(monkeypatch, fetcher, FakeClock())
    code = main(["--config", str(config), "ingredients", HEBREW, GENERIC, "abc"])
    captured = capsys.readouterr()
    rows = json.loads(captured.out)
    assert code == 1
    assert [row["status"] for row in rows] == ["found", "error", "invalid_barcode"]
    assert captured.out.strip().startswith("[")
    missing = main(["--config", str(config), "ingredients"])
    assert missing == 1
    assert "no barcodes given" in capsys.readouterr().err
    absent = main(["--config", str(config), "ingredients", "--file", str(tmp_path / "missing.txt")])
    assert absent == 1
    assert "not found" in capsys.readouterr().err


def test_refresh_flag_on_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    assert main(["--config", str(config), "ingredients", HEBREW]) == 0
    capsys.readouterr()
    assert main(["--config", str(config), "ingredients", HEBREW]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached[0]["source"] == "cache"
    assert len(fetcher.calls) == 1
    assert main(["--config", str(config), "ingredients", "--refresh", HEBREW]) == 0
    refreshed = json.loads(capsys.readouterr().out)
    assert refreshed[0]["source"] == "network"
    assert len(fetcher.calls) == 2


def test_existing_tables_stay_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    load_database(db)
    before_schema, before_data = _snapshot(db)
    assert len(before_data["prices"]) > 0
    assert len(before_data["stores"]) > 0
    assert len(before_data["promos"]) > 0
    assert len(before_data["promo_items"]) > 0
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    code = main(["--config", str(config), "ingredients", HEBREW])
    assert code == 0, capsys.readouterr().err
    after_schema, after_data = _snapshot(db)
    assert _without_off(after_schema) == _without_off(before_schema)
    for name, rows in before_data.items():
        assert after_data[name] == rows
    assert "ingredient_evidence" in {row[1] for row in after_schema}
    source = Path(off.__file__).read_text(encoding="utf-8")
    for module in (off, evidence):
        text = Path(module.__file__).read_text(encoding="utf-8")
        assert "ALTER " not in text
        assert "DROP " not in text
    assert "CREATE TABLE IF NOT EXISTS off_products" in source


def test_basket_without_ingredients_matches_main_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    load_database(db)
    config = _config(tmp_path, db)
    basket = tmp_path / "basket.txt"
    basket.write_text(BASKET, encoding="utf-8")
    _isolate(monkeypatch)
    text_code = main(["--config", str(config), "basket", str(basket)])
    text = capsys.readouterr()
    assert text_code == 0, text.err
    assert text.out == (FIXTURES / "baseline" / "basket.txt").read_text(encoding="utf-8")
    assert "רכיבים" not in text.out
    json_code = main(["--config", str(config), "basket", str(basket), "--json"])
    payload = capsys.readouterr()
    assert json_code == 0, payload.err
    assert payload.out == (FIXTURES / "baseline" / "basket.json").read_text(encoding="utf-8")
    assert '"ingredients"' not in payload.out
    conn = sqlite3.connect(db)
    try:
        created = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'off_products'"
        ).fetchone()
    finally:
        conn.close()
    assert created is None


def _ingredient_objects(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'ingredient_%'")
        return [row[0] for row in rows]
    finally:
        conn.close()


def test_basket_ingredients_unconfirmed_name_and_invalid_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    load_database(db)
    before_schema, before_data = _snapshot(db)
    config = _config(tmp_path, db)
    basket = tmp_path / "basket.txt"
    basket.write_text(BASKET + "מוצר לא קיים 1\n", encoding="utf-8")
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    text_code = main(["--config", str(config), "basket", str(basket), "--ingredients"])
    text = capsys.readouterr()
    assert text_code == 0, text.err
    lines = text.out.splitlines()
    assert "  רכיבים: התאמה לפי שם, לא מאושרת" in lines
    assert "  רכיבים: ברקוד לא תקין (ספרת ביקורת שגויה)" in lines
    assert text.out.count("רכיבים:") == 2
    missing = lines.index("  לא נמצא: מוצר לא קיים")
    assert not lines[missing + 1].lstrip().startswith("רכיבים")
    assert lines[-1] == DISCLAIMER_HE
    assert fetcher.calls == []

    json_code = main(["--config", str(config), "basket", str(basket), "--json", "--ingredients"])
    captured = capsys.readouterr()
    assert json_code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["cheapest_single"]["total"] == "20.00"
    assert payload["cheapest_split"]["total"] == "17.00"
    assert payload["lines"][0]["ingredients"]["identity_status"] == "unconfirmed_name_match"
    assert payload["lines"][0]["ingredients"]["status"] == "invalid_barcode"
    assert payload["lines"][1]["ingredients"]["identity_status"] == "invalid_gtin_checksum"
    assert payload["lines"][2]["method"] == "unmatched"
    assert "ingredients" not in payload["lines"][2]
    assert payload["ingredients_disclaimer_he"] == DISCLAIMER_HE
    assert payload["ingredients_schema"] == "ilgp.ingredients/1"
    assert fetcher.calls == []

    after_schema, after_data = _snapshot(db)
    assert after_schema == before_schema
    assert after_data == before_data


def test_basket_confirmed_name_and_code_same_gtin_fetch_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    load_database(db)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "INSERT INTO prices(chain_key, store_id, subchain_id, barcode, price_agorot, name, valid_from) "
            "VALUES ('shufersal','1','1', ?, 1500, 'חלב בדיקה', '2026-01-01T00:00:00+02:00')",
            (HEBREW,),
        )
    conn.close()
    config = _config(tmp_path, db)
    basket = tmp_path / "basket.txt"
    basket.write_text("חלב בדיקה 1\n7290000000107 1\n", encoding="utf-8")
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    assert main(["--config", str(config), "ingredients", "confirm-name", "חלב בדיקה", HEBREW]) == 0
    capsys.readouterr()

    text_code = main(["--config", str(config), "basket", str(basket), "--ingredients"])
    text = capsys.readouterr()
    assert text_code == 0, text.err
    note = "  רכיבים: נמצא | מכיל: חלב, גלוטן | עלול להכיל: אגוזים, סויה | אזהרות: מקור יחיד"
    assert text.out.splitlines().count(note) == 2
    assert text.out.splitlines()[-1] == DISCLAIMER_HE
    assert len(fetcher.calls) == 1

    json_code = main(["--config", str(config), "basket", str(basket), "--json", "--ingredients"])
    captured = capsys.readouterr()
    assert json_code == 0, captured.err
    payload = json.loads(captured.out)
    first, second = (line["ingredients"] for line in payload["lines"])
    assert first["identity_status"] == "confirmed_name_match"
    assert second["identity_status"] == "gtin"
    for row in (first, second):
        assert row["status"] == "found"
        assert row["allergens"] == ["milk", "gluten"]
        assert row["disclaimer_he"] == DISCLAIMER_HE
    assert len(fetcher.calls) == 1


def test_unmatched_basket_does_not_call_off_or_create_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    basket = tmp_path / "basket.txt"
    basket.write_text("מוצר לא קיים 1\n", encoding="utf-8")
    _isolate(monkeypatch)
    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    code = main(["--config", str(config), "basket", str(basket), "--ingredients"])
    captured = capsys.readouterr()
    assert code == 1
    assert "רכיבים:" not in captured.out
    assert captured.out.rstrip("\n").splitlines()[-1] == DISCLAIMER_HE
    assert fetcher.calls == []
    conn = sqlite3.connect(db)
    try:
        created = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('off_products', 'ingredient_evidence')"
        ).fetchone()
    finally:
        conn.close()
    assert created is None
    assert _ingredient_objects(db) == []


def test_attach_ingredients_skips_unmatched_and_ambiguous() -> None:
    result = {
        "query": HEBREW,
        "identity": {
            "status": "gtin",
            "gtin": HEBREW,
            "internal": None,
            "candidate_gtin": None,
            "candidates": [],
        },
        "status": "resolved",
        "fetch": {"outcome": "network", "error": None},
        "allergens": {
            "status": "declared",
            "contains": [
                {"tag": "milk", "label_he": "חלב", "sources": []},
                {"tag": "gluten", "label_he": "גלוטן", "sources": []},
            ],
            "may_contain": [],
            "free_from": [],
        },
        "conflicts": [],
        "warnings": [],
    }
    info = {"barcode": HEBREW, "status": "found", "allergens": ["milk", "gluten"], "resolution": result}
    report: dict[str, object] = {
        "ranking": "club",
        "lines": [
            {
                "method": "barcode",
                "barcode": HEBREW,
                "query": HEBREW,
                "qty": "1",
                "name": "חלב",
                "score": 100.0,
                "ambiguous": False,
                "candidates": [],
            },
            {"method": "unmatched", "barcode": None, "query": "nope", "qty": "1"},
            {
                "method": "ambiguous",
                "barcode": None,
                "query": "חלב",
                "qty": "1",
                "name": "",
                "score": 90.0,
                "ambiguous": True,
                "candidates": [{"name": "חלב", "barcode": HEBREW, "score": 90.0}],
            },
        ],
        "branches": [],
        "no_price_data": [],
        "cheapest_single": None,
        "cheapest_split": None,
        "unmatched": ["nope"],
    }
    plain = format_report(report, home_label="")
    assert "רכיבים" not in plain
    attach_ingredients(report, [info, None, None])
    assert report["lines"][0]["ingredients"]["status"] == "found"  # type: ignore[index]
    assert "ingredients" not in report["lines"][1]  # type: ignore[operator]
    assert "ingredients" not in report["lines"][2]  # type: ignore[operator]
    assert report["ingredients_schema"] == "ilgp.ingredients/1"
    assert report["ingredients_disclaimer_he"] == DISCLAIMER_HE
    rendered = format_report(report, home_label="")
    assert rendered.count("רכיבים:") == 1
    assert "  רכיבים: נמצא | מכיל: חלב, גלוטן" in rendered.splitlines()
    assert rendered.endswith("\n\n" + DISCLAIMER_HE)
    empty: dict[str, object] = {**report, "lines": []}
    attach_ingredients(empty, [])
    assert empty["ingredients_disclaimer_he"] == DISCLAIMER_HE


def test_status_is_unchanged_until_the_cache_table_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    assert main(["--config", str(config), "status"]) == 0
    text = capsys.readouterr().out
    assert "off products" not in text
    assert main(["--config", str(config), "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "off_products" not in payload

    conn = connect(AppConfig(db_path=db))
    ensure_off_products(conn)
    conn.close()
    assert main(["--config", str(config), "status"]) == 0
    empty = capsys.readouterr().out
    assert "off products: 0" in empty.splitlines()
    stripped = "\n".join(line for line in empty.splitlines() if not line.startswith("off products:")) + "\n"
    assert stripped == text

    fetcher = RecordingFetcher()
    _install(monkeypatch, fetcher, FakeClock())
    assert main(["--config", str(config), "ingredients", HEBREW]) == 0
    capsys.readouterr()
    assert main(["--config", str(config), "status"]) == 0
    filled = capsys.readouterr().out
    # off_products is frozen: lookups append evidence instead.
    assert "off products: 0" in filled.splitlines()
    assert main(["--config", str(config), "status", "--json"]) == 0
    counted = json.loads(capsys.readouterr().out)
    assert counted.pop("off_products") == 0
    assert counted == payload


# --------------------------------------------------------------------------- Stage 2-D: v3 parsing


def test_v3_success_envelope_parses(tmp_path: Path) -> None:
    assert off.OFF_ENDPOINT == "https://world.openfoodfacts.org/api/v3/product/"
    assert "last_modified_t" in off.OFF_FIELDS.split(",")
    assert "code" in off.OFF_FIELDS.split(",")
    product = {
        "code": HEBREW,
        "product_name_he": "חלב",
        "ingredients_text_he": "חלב מפוסטר",
        "allergens_tags": ["en:milk", "he:שומשום", "en:milk"],
        "traces_tags": [],
        "last_modified_t": 1700000000,
    }
    body = _v3_body(product, code=HEBREW, result={"id": "product_found"})
    parsed = off.parse_response(OffResponse(200, body, {}), HEBREW)
    assert parsed.status == "found"
    assert parsed.returned_code == HEBREW
    assert parsed.revision == "1700000000"
    assert parsed.allergens == ["milk", "he:שומשום"]
    assert parsed.traces == []
    _assert_shape(parsed.as_dict(HEBREW, "2026-01-15T12:00:00Z", "network"))
    warned = off.parse_response(
        OffResponse(200, _v3_body(product, code=HEBREW, status="success_with_warnings"), {}), HEBREW
    )
    assert warned.status == "found"
    unchecked = off.parse_response(OffResponse(200, _v3_body(dict(product, code=GENERIC)), {}))
    assert unchecked.status == "found"
    assert unchecked.returned_code == GENERIC

    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(200, body, {})])
    row = _client(fetcher).lookup(conn, [HEBREW])[0]
    stored = _evidence_rows(conn)
    conn.close()
    assert fetcher.calls[0][0].startswith("https://world.openfoodfacts.org/api/v3/product/" + HEBREW + "?")
    _assert_shape(row)
    assert row["status"] == "found"
    assert row["source"] == "network"
    assert row["allergens"] == ["milk", "he:שומשום"]
    assert row["traces"] == []
    assert len(stored) == 1
    ev = stored[0]
    assert (ev["subject_kind"], ev["subject_key"]) == ("gtin", "0" + HEBREW)
    assert (ev["source"], ev["origin"], ev["verification"], ev["outcome"]) == (
        "off",
        "off_api_v3",
        "community",
        "found",
    )
    assert ev["source_url"] == f"https://world.openfoodfacts.org/product/{HEBREW}"
    assert ev["source_revision"] == "1700000000"
    assert ev["returned_code"] == HEBREW
    assert ev["observed_at"] == "2026-01-15T12:00:00Z"
    assert json.loads(ev["contains_json"]) == ["milk", "he:שומשום"]
    assert ev["may_contain_json"] is None
    assert ev["free_from_json"] is None
    assert json.loads(ev["raw_json"])["code"] == HEBREW
    assert json.loads(ev["nutrition_json"]) == {key: None for key in NUTRITION_KEYS}


def test_v3_failure_not_found_200_and_404(tmp_path: Path) -> None:
    body = _v3_body(code=GENERIC, status="failure", result={"id": "product_not_found"})
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(200, body, {}), OffResponse(404, body, {})])
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, [GENERIC, OTHER])
    stored = _evidence_rows(conn)
    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    cached = _client(fetcher, clock).lookup(conn, [GENERIC])
    conn.close()
    assert [row["status"] for row in rows] == ["not_found", "not_found"]
    assert all(row["error"] is None and row["source"] == "network" for row in rows)
    assert [row["outcome"] for row in stored] == ["not_found", "not_found"]
    assert all("product_not_found" in row["raw_json"] for row in stored)
    assert all(row["contains_json"] is None and row["nutrition_json"] is None for row in stored)
    assert cached[0]["source"] == "cache"
    assert cached[0]["status"] == "not_found"
    assert len(fetcher.calls) == 2

    busy = _v3_body(status="failure", result={"id": "server_busy\x1b[31m‮"})
    other = off.parse_response(OffResponse(200, busy, {}), GENERIC)
    assert other.status == "error"
    assert other.error == "OFF failure: server_busy[31m"
    on_404 = off.parse_response(OffResponse(404, busy, {}), GENERIC)
    assert on_404.status == "error"
    assert on_404.error == "HTTP 404 (not an OFF not-found body)"


def test_html_404_is_error_not_cached(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    html = b"<html><body><h1>Not Found</h1></body></html>"
    fetcher = RecordingFetcher([OffResponse(404, html, {}), OffResponse(404, b'{"detail": "nope"}', {})])
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, [HEBREW, GENERIC])
    assert _evidence_total(conn) == 0
    again = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    conn.close()
    assert [row["status"] for row in rows] == ["error", "error"]
    assert [row["error"] for row in rows] == ["invalid JSON", "HTTP 404 (not an OFF not-found body)"]
    assert len(fetcher.calls) == 3  # no retry on 404; the next lookup asks again
    assert again["status"] == "found"
    assert again["source"] == "network"


def test_returned_code_mismatch_missing_or_contradictory_top_level(tmp_path: Path) -> None:
    data = {
        "product_name": "Wrong product",
        "ingredients_text": "sugar",
        "allergens_tags": ["en:milk"],
        "traces_tags": ["en:nuts"],
    }
    responses = [
        OffResponse(200, _v3_body(dict(data, code=GENERIC), code=HEBREW), {}),  # different
        OffResponse(200, _v3_body(dict(data), code=GENERIC), {}),  # missing
        OffResponse(200, _v3_body(dict(data, code=ENGLISH), code=HEBREW), {}),  # top-level contradicts
    ]
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher(responses)
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, [HEBREW, GENERIC, ENGLISH])
    stored = _evidence_rows(conn)
    assert [row["status"] for row in rows] == ["code_mismatch"] * 3
    for row in rows:
        _assert_shape(row)
        assert row["error"] == MISMATCH
        assert row["name"] is None
        assert row["ingredients_text"] is None
        assert row["allergens"] == []
        assert row["traces"] == []
    assert [row["outcome"] for row in stored] == ["code_mismatch"] * 3
    assert [row["returned_code"] for row in stored] == [GENERIC, None, ENGLISH]
    assert all(row["product_name"] is None and row["contains_json"] is None for row in stored)
    assert all(json.loads(row["raw_json"])["product"]["product_name"] == "Wrong product" for row in stored)

    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    cached = _client(fetcher, clock).lookup(conn, [HEBREW, GENERIC, ENGLISH])
    assert len(fetcher.calls) == 3
    assert [row["source"] for row in cached] == ["cache"] * 3
    assert [row["status"] for row in cached] == ["code_mismatch"] * 3
    assert all(row["error"] == MISMATCH for row in cached)

    clock.advance(timedelta(seconds=1))
    fresh = _client(fetcher, clock).lookup(conn, [HEBREW])
    conn.close()
    assert len(fetcher.calls) == 4
    assert fresh[0]["status"] == "found"


def test_v3_upc12_padded_code_is_same_gtin(tmp_path: Path) -> None:
    product = {"code": "0" + UPC, "product_name": "Imported", "ingredients_text": "corn"}
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher([OffResponse(200, _v3_body(product, code=UPC), {})])
    row = _client(fetcher).lookup(conn, [UPC])[0]
    stored = _evidence_rows(conn)
    conn.close()
    assert fetcher.calls[0][0] == product_url(UPC)
    assert row["status"] == "found"
    assert row["barcode"] == UPC
    assert row["name"] == "Imported"
    assert stored[0]["subject_key"] == "00" + UPC
    assert stored[0]["returned_code"] == "0" + UPC

    eleven = off.parse_response(OffResponse(200, _v3_body(dict(product, code=UPC[1:])), {}), UPC)
    assert eleven.status == "code_mismatch"
    assert eleven.returned_code == UPC[1:]
    padded_top = off.parse_response(OffResponse(200, _v3_body(product, code="00" + UPC), {}), UPC)
    assert padded_top.status == "found"


def test_malformed_nested_types_are_errors(tmp_path: Path) -> None:
    odd_product = {
        "code": NO_TEXT,
        "product_name": ["x"],
        "brands": 5,
        "ingredients_text": {"a": 1},
        "allergens_tags": {"en:milk": 1},
        "traces_tags": [None, 3],
        "nutriments": "bad",
        "last_modified_t": "123",
    }
    responses = [
        OffResponse(200, _v3_body(status="failure", result=["product_not_found"]), {}),
        OffResponse(200, _v3_body("a string", code=GENERIC), {}),
        OffResponse(200, _v3_body({"code": ENGLISH}, status={"ok": 1}), {}),
        OffResponse(200, _v3_body(odd_product, code=NO_TEXT), {}),
    ]
    _path, conn = _db(tmp_path)
    fetcher = RecordingFetcher(responses)
    rows = _client(fetcher).lookup(conn, [HEBREW, GENERIC, ENGLISH, NO_TEXT])
    stored = _evidence_rows(conn)
    conn.close()
    assert [row["status"] for row in rows] == ["error", "error", "error", "found_no_ingredients"]
    assert [row["error"] for row in rows[:3]] == [
        "OFF failure: unknown",
        "missing product",
        "missing product",
    ]
    assert len(fetcher.calls) == 4
    odd = rows[3]
    _assert_shape(odd)
    assert (odd["name"], odd["brand"], odd["allergens"], odd["traces"]) == (None, None, [], [])
    assert len(stored) == 1
    assert stored[0]["contains_json"] is None
    assert stored[0]["may_contain_json"] is None
    assert stored[0]["source_revision"] is None


def test_long_ingredients_are_truncated_with_note() -> None:
    text = "א" * 20500
    product = {"code": HEBREW, "ingredients_text_he": text}
    parsed = off.parse_response(OffResponse(200, _v3_body(product, code=HEBREW), {}), HEBREW)
    item = off.evidence_from_parsed(HEBREW, parsed, "2026-01-15T12:00:00Z")
    assert item.note == "source_text_truncated"
    assert item.ingredients_text is not None
    assert len(item.ingredients_text) == 20000
    assert item.ingredients_text.endswith("…")
    short = off.evidence_from_parsed(
        HEBREW,
        off.parse_response(OffResponse(200, _body(HEBREW), {}), HEBREW),
        "2026-01-15T12:00:00Z",
    )
    assert short.note is None
    assert short.contains == ("milk", "gluten")
    assert short.may_contain == ("nuts", "soybeans")


def test_barcode_file_warning_tokens_are_sanitized() -> None:
    codes, warnings = parse_barcode_file("‮abc\x1b[31m 1\n<b>x</b>y 2\n")
    assert codes == []
    assert warnings == [
        "ingredients: skipping line 1: not a barcode: abc[31m",
        "ingredients: skipping line 2: not a barcode: x y",
    ]


# --------------------------------------------------------------------------- Stage 2-D: gates


def test_fetch_product_checksum_gate_makes_no_request(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    before = _master(conn)
    fetcher = RecordingFetcher()
    client = _client(fetcher)
    for code in ("12345678", "7290000000101", "1234567890123", "123456789", "abc"):
        parsed = client.fetch_product(code, conn=conn)
        assert parsed.status == "invalid_barcode"
        assert parsed.error == "GTIN check digit mismatch"
    after = _master(conn)
    conn.close()
    assert fetcher.calls == []
    assert after == before


def test_invalid_checksum_lookup_creates_nothing(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    before = _master(conn)
    fetcher = RecordingFetcher()
    clock = FakeClock()
    rows = _client(fetcher, clock).lookup(conn, ["7290000000101", "123456789", "12345678"])
    after = _master(conn)
    conn.close()
    assert [row["status"] for row in rows] == ["invalid_barcode"] * 3
    assert [row["error"] for row in rows] == [
        "GTIN check digit mismatch",
        "not a GTIN length (8, 12, 13 or 14 digits)",
        "GTIN check digit mismatch",
    ]
    assert all(row["source"] is None for row in rows)
    assert fetcher.calls == []
    assert clock.sleeps == []
    assert after == before


# --------------------------------------------------------------------------- Stage 2-D: ledger


class TimedFetcher(RecordingFetcher):
    def __init__(self, clock: FakeClock, walls: list[float]) -> None:
        super().__init__()
        self.clock = clock
        self.walls = walls

    def __call__(self, url: str, headers: dict[str, str]) -> OffResponse:
        self.walls.append(self.clock.wall())
        return super().__call__(url, headers)


def test_ledger_is_shared_across_clients_and_connections(tmp_path: Path) -> None:
    path, conn1 = _db(tmp_path)
    conn2 = connect(AppConfig(db_path=path))
    clock = FakeClock()
    walls: list[float] = []
    first = OffClient(TimedFetcher(clock, walls), clock)
    second = OffClient(TimedFetcher(clock, walls), clock)
    first.lookup(conn1, [HEBREW])
    second.lookup(conn2, [GENERIC])
    first.lookup(conn1, [ENGLISH])
    second.lookup(conn2, [NO_TEXT])
    ats = [
        row[0]
        for row in conn1.execute("SELECT at FROM ingredient_off_requests WHERE kind = 'request' ORDER BY id")
    ]
    conn1.close()
    conn2.close()
    assert len(walls) == 4
    assert all(later - earlier >= 4.0 for earlier, later in zip(walls, walls[1:], strict=False))
    assert len(ats) == 4
    assert all(later - earlier >= 4.0 for earlier, later in zip(ats, ats[1:], strict=False))
    assert clock.sleeps == [4.0, 4.0, 4.0]


def test_ledger_reservation_commits_before_network(tmp_path: Path) -> None:
    path, conn = _db(tmp_path)
    in_txn: list[bool] = []
    committed: list[int] = []

    class Checking(RecordingFetcher):
        def __call__(self, url: str, headers: dict[str, str]) -> OffResponse:
            in_txn.append(conn.in_transaction)
            probe = sqlite3.connect(path)
            try:
                count = probe.execute(
                    "SELECT COUNT(*) FROM ingredient_off_requests WHERE kind = 'request'"
                ).fetchone()[0]
                committed.append(count)
            finally:
                probe.close()
            return super().__call__(url, headers)

    fetcher = Checking([OffResponse(503, b"busy", {})])
    rows = _client(fetcher).lookup(conn, [HEBREW, GENERIC])
    conn.close()
    assert [row["status"] for row in rows] == ["found", "found"]
    assert in_txn == [False, False, False]
    assert committed == [1, 2, 3]


# --------------------------------------------------------------------------- Stage 2-D: evidence cache


def test_cache_from_evidence_not_off_products(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    ensure_off_products(conn)
    _legacy_row(conn, HEBREW, "found", None, off.utc_stamp(T0), name="stale legacy")
    before = _off_rows(conn)
    fetcher = RecordingFetcher()
    clock = FakeClock()
    first = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    assert first["source"] == "network"  # the legacy row is code_unverified, never fresh
    assert first["name"] == "חלב 3%"
    second = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    assert second["source"] == "cache"
    assert second["name"] == "חלב 3%"
    assert second["allergens"] == ["milk", "gluten"]
    assert len(fetcher.calls) == 1
    assert _off_rows(conn) == before

    latest = evidence.latest_off(conn, gtin14(HEBREW))
    assert latest is not None and latest.origin == "off_api_v3"
    with evidence.write_txn(conn):
        evidence.retract(conn, latest.id, reason="wrong", recorded_by="owner", recorded_at=off.utc_stamp(T0))
    clock.advance(timedelta(minutes=1))
    third = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    fourth = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    conn.close()
    assert third["source"] == "network"  # a retracted latest snapshot is not fresh
    assert fourth["source"] == "cache"
    assert len(fetcher.calls) == 2


def test_import_outcomes_idempotent_and_off_products_untouched(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    ensure_off_products(conn)
    fresh = off.utc_stamp(T0 - timedelta(days=1))
    _legacy_row(
        conn,
        HEBREW,
        "found",
        json.dumps({"code": HEBREW, "allergens_tags": ["en:milk"], "traces_tags": ["en:nuts"]}),
        fresh,
        name=" Legacy‎ name ",
        nutrition='{"proteins": 3.4, "sugars": "x"}',
    )
    _legacy_row(
        conn,
        GENERIC,
        "found",
        json.dumps({"code": GENERIC, "allergens_tags": []}),
        fresh,
        nutrition="not json",
    )
    _legacy_row(conn, ENGLISH, "found", None, fresh, name="Unverified product", nutrition='{"fat": 2}')
    _legacy_row(
        conn,
        NO_TEXT,
        "found",
        json.dumps({"code": GENERIC, "allergens_tags": ["en:milk"], "traces_tags": ["en:nuts"]}),
        fresh,
        name="Other product",
        nutrition='{"proteins": 1}',
    )
    _legacy_row(conn, MISSING, "not_found", '{"status":0}', fresh)
    _legacy_row(conn, ODD, "found", json.dumps({"code": ODD}), "yesterday")
    _legacy_row(conn, "72900abc", "found", None, fresh)
    _legacy_row(conn, OTHER, "error", None, fresh)
    before = _off_rows(conn)

    with evidence.write_txn(conn):
        evidence.ensure_schema(conn)
        counts = off.import_off_products(conn)
    assert counts == {"imported": 5, "skipped": 2}
    meta = json.loads(evidence.meta_get(conn, "off_products_import") or "{}")
    assert (meta["imported"], meta["skipped"]) == (5, 2)
    assert "at" in meta
    stored = _evidence_rows(conn)
    assert [row["outcome"] for row in stored] == [
        "found",
        "found",
        "code_unverified",
        "code_mismatch",
        "not_found",
    ]
    assert [row["contains_json"] and json.loads(row["contains_json"]) for row in stored] == [
        ["milk"],
        None,
        None,
        None,
        None,
    ]
    first = stored[0]
    assert (first["source"], first["origin"], first["verification"]) == (
        "off",
        "off_products_import",
        "community",
    )
    assert first["subject_key"] == gtin14(HEBREW)
    assert first["observed_at"] == fresh
    assert first["product_name"] == "Legacy name"
    assert first["ingredients_text"] == "legacy text"
    assert first["ingredients_lang"] == "he"
    assert json.loads(first["may_contain_json"]) == ["nuts"]
    nutrition = json.loads(first["nutrition_json"])
    assert nutrition["proteins"] == 3.4
    assert nutrition["sugars"] is None
    assert stored[1]["nutrition_json"] is None
    assert first["raw_json"] == before[0][9]
    # code_unverified / code_mismatch rows keep only identity + audit data; the product data is ignored.
    unverified, mismatch = stored[2], stored[3]
    for row in (unverified, mismatch):
        assert (row["source"], row["origin"]) == ("off", "off_products_import")
        assert row["verification"] == "community"
        assert row["observed_at"] == fresh
        assert row["source_url"] is not None
        for column in (
            "product_name",
            "brand",
            "ingredients_text",
            "ingredients_lang",
            "contains_json",
            "may_contain_json",
            "nutrition_json",
        ):
            assert row[column] is None, column
    assert unverified["returned_code"] is None
    assert unverified["raw_json"] is None
    assert mismatch["returned_code"] == GENERIC
    assert mismatch["raw_json"] == before[3][9]

    off.prepare_evidence(conn)
    off.prepare_evidence(conn)
    assert _evidence_total(conn) == 5
    assert _off_rows(conn) == before

    fetcher = RecordingFetcher()
    cached = _client(fetcher).lookup(conn, [HEBREW])[0]
    mismatched = _client(fetcher).lookup(conn, [NO_TEXT])[0]
    conn.close()
    assert fetcher.calls == []
    assert cached["source"] == "cache"
    assert cached["name"] == "Legacy name"
    assert cached["allergens"] == ["milk"]  # the normalized allergens column is never trusted
    assert cached["traces"] == ["nuts"]
    assert cached["fetched_at"] == fresh
    _assert_shape(mismatched)
    assert mismatched["source"] == "cache"
    assert mismatched["status"] == "code_mismatch"
    assert mismatched["error"] == MISMATCH
    assert (mismatched["name"], mismatched["brand"]) == (None, None)
    assert (mismatched["ingredients_text"], mismatched["ingredients_lang"]) == (None, None)
    assert (mismatched["allergens"], mismatched["traces"]) == ([], [])
    assert all(value is None for value in mismatched["nutrition_per_100g"].values())


def test_cached_code_mismatch_never_shows_product_data(tmp_path: Path) -> None:
    # Defence in depth: even a code_mismatch evidence row that carries product fields is shown empty.
    _path, conn = _db(tmp_path)
    off.prepare_evidence(conn)
    stamp = off.utc_stamp(T0 - timedelta(days=1))
    item = evidence.EvidenceInput(
        subject_kind="gtin",
        subject_key=gtin14(HEBREW),
        source="off",
        origin="off_api_v3",
        verification="community",
        outcome="code_mismatch",
        observed_at=stamp,
        product_name="Other product",
        brand="Other brand",
        ingredients_text="sugar, milk",
        ingredients_lang="en",
        contains=("milk",),
        may_contain=("nuts",),
        nutrition={"proteins": 1.0},
        returned_code=GENERIC,
    )
    with evidence.write_txn(conn):
        evidence.append(conn, item, recorded_at=stamp)
    fetcher = RecordingFetcher()
    row = _client(fetcher).lookup(conn, [HEBREW])[0]
    conn.close()
    assert fetcher.calls == []
    _assert_shape(row)
    assert (row["source"], row["status"], row["error"]) == ("cache", "code_mismatch", MISMATCH)
    assert (row["name"], row["brand"], row["ingredients_text"], row["ingredients_lang"]) == (None,) * 4
    assert (row["allergens"], row["traces"]) == ([], [])
    assert all(value is None for value in row["nutrition_per_100g"].values())


def test_import_picks_up_rows_written_after_first_prepare(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    ensure_off_products(conn)
    fresh = off.utc_stamp(T0 - timedelta(hours=1))
    _legacy_row(conn, HEBREW, "found", json.dumps({"code": HEBREW}), fresh, name="first")
    off.prepare_evidence(conn)
    assert _evidence_total(conn) == 1
    # An old binary (after a rollback) keeps writing off_products.
    _legacy_row(conn, GENERIC, "found", json.dumps({"code": GENERIC}), fresh, name="second")
    off.prepare_evidence(conn)
    names = [row["product_name"] for row in _evidence_rows(conn)]
    fetcher = RecordingFetcher()
    cached = _client(fetcher).lookup(conn, [GENERIC])[0]
    conn.close()
    assert names == ["first", "second"]
    assert fetcher.calls == []
    assert cached["source"] == "cache"
    assert cached["name"] == "second"


def test_import_rolls_back_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _path, conn = _db(tmp_path)
    ensure_off_products(conn)
    fresh = off.utc_stamp(T0)
    for code in (HEBREW, GENERIC, ENGLISH):
        _legacy_row(conn, code, "found", json.dumps({"code": code}), fresh)
    real = evidence.append
    calls: list[str] = []

    def flaky(conn: sqlite3.Connection, item: evidence.EvidenceInput, *, recorded_at: str) -> int:
        calls.append(item.subject_key)
        if len(calls) == 3:
            raise RuntimeError("boom")
        return real(conn, item, recorded_at=recorded_at)

    monkeypatch.setattr(evidence, "append", flaky)
    with pytest.raises(RuntimeError, match="boom"):
        off.prepare_evidence(conn)
    assert len(calls) == 3
    assert not conn.in_transaction
    assert not evidence.has_schema(conn)
    assert evidence.evidence_count(conn) is None
    assert evidence.meta_get(conn, "off_products_import") is None

    monkeypatch.setattr(evidence, "append", real)
    off.prepare_evidence(conn)
    total = _evidence_total(conn)
    conn.close()
    assert total == 3


def test_no_src_file_writes_off_products() -> None:
    writes = re.compile(
        r"\b(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)"
        r"\s+[\"'`\[]?off_products\b",
        re.IGNORECASE,
    )
    assert writes.search("INSERT INTO off_products (barcode) VALUES (?)")
    assert writes.search('update "off_products" set name = 1')
    assert writes.search("DELETE FROM off_products")
    assert writes.search("INSERT OR REPLACE INTO off_products VALUES (1)")
    assert not writes.search("SELECT * FROM off_products")
    source_dir = Path(off.__file__).parent
    offenders = [
        path.name
        for path in sorted(source_dir.glob("*.py"))
        if writes.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_off_rechecks_cache_after_waiting_for_another_writer(tmp_path):
    path, conn = _db(tmp_path)
    clock = FakeClock()
    off.prepare_evidence(conn)
    evidence.reserve_off_slot(conn, wall=clock.wall, barcode=HEBREW)
    other = sqlite3.connect(path)
    fetcher = RecordingFetcher()
    sleep = clock.sleep

    def finish_first_lookup(seconds):
        sleep(seconds)
        parsed = off.parse_response(OffResponse(200, _body(HEBREW)), HEBREW)
        stamp = off.utc_stamp(clock.now())
        with evidence.write_txn(other):
            evidence.append(other, off.evidence_from_parsed(HEBREW, parsed, stamp), recorded_at=stamp)

    clock.sleep = finish_first_lookup
    row = _client(fetcher, clock).lookup(conn, [HEBREW])[0]
    assert row["source"] == "cache" and not fetcher.calls
    assert conn.execute("SELECT count(*) FROM ingredient_off_requests").fetchone()[0] == 1
    other.close()
    conn.close()


def test_non_string_conflicting_off_identifier_is_rejected():
    payload = {"code": int(GENERIC), "status": 1, "product": {"code": HEBREW, "ingredients_text": "milk"}}
    parsed = off.parse_response(OffResponse(200, json.dumps(payload).encode()), requested=HEBREW)
    assert parsed.status == "code_mismatch" and parsed.ingredients_text is None
