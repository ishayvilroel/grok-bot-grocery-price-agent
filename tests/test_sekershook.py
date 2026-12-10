import sqlite3
from pathlib import Path

import pytest
import requests

from ilgp import evidence
from ilgp.gtin import gtin14
from ilgp.off import USER_AGENT, OffResponse, prepare_evidence
from ilgp.sekershook import SekerShookClient
from tests.test_ingredients import FakeClock

CHEESE = "7290108504293"
SLICES = "7290017065175"
SAMPLES = Path(__file__).parent / "fixtures" / "sekershook"


def page(code=CHEESE):
    return (SAMPLES / f"{code}.html").read_text()


@pytest.fixture
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    prepare_evidence(conn)
    yield conn
    conn.close()


@pytest.mark.parametrize("code", [CHEESE, SLICES])
def test_public_html_and_cache(db, code):
    calls = []

    def fetch(url, headers):
        calls.append(url)
        assert headers["User-Agent"] == USER_AGENT and not db.in_transaction
        return OffResponse(200, page(code).encode())

    client = SekerShookClient(fetch, FakeClock())
    assert client.lookup(db, code)["status"] == "found"
    assert client.lookup(db, code)["source"] == "cache"
    assert calls == [f"https://sekershook.com/p/{code}"]
    row = evidence.latest_snapshot(db, gtin14(code), "sekershook")
    assert row.ingredients_text.startswith("חלב כבשים מפוסטר, מלח") and row.ingredients_lang == "he"
    assert row.source_url == calls[0] and row.returned_code == code
    assert row.product_name and row.brand == ("אל פסטור" if code == CHEESE else None)
    assert row.contains is row.may_contain is row.free_from is None


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (page("not-found-7290000000000"), "not_found"),
        (page().replace('type="application/ld+json"', 'type="application/json"'), "not_found"),
        (page().replace('data-testid="product-screen"', 'data-testid="screen"'), "not_found"),
        (
            page().replace('data-testid="product-ingredients"', 'data-testid="nutrition"'),
            "found_no_ingredients",
        ),
        (page().replace(">רכיבים<", ">אודות<"), "found_no_ingredients"),
        (page(SLICES), "code_mismatch"),
        (page().replace('"gtin13"', '"unused"'), "code_mismatch"),
        (page().replace('"gtin13"', f'"gtin":"{SLICES}","gtin13"'), "code_mismatch"),
        (page().replace('"gtin13"', '"gtin"').replace(CHEESE, gtin14(CHEESE)), "found"),
    ],
)
def test_page_identity_and_declared_section(db, html, expected):
    client = SekerShookClient(lambda *_: OffResponse(200, html.encode()), FakeClock())
    assert client.lookup(db, CHEESE)["status"] == expected
    row = evidence.latest_snapshot(db, gtin14(CHEESE), "sekershook")
    assert row.outcome == expected
    if expected != "found":
        assert row.ingredients_text is None
    if expected in {"code_mismatch", "not_found"}:
        assert row.product_name is row.brand is None


def test_sanitizes_nested_and_json_text(db):
    html = page().replace("חלב כבשים", "<b>חלב</b><script>hidden</script> כבשים\u202e")
    html = html.replace("אל פסטור", "<b>אל</b> פסטור\u202e")
    SekerShookClient(lambda *_: OffResponse(200, html.encode()), FakeClock()).lookup(db, CHEESE)
    row = evidence.latest_snapshot(db, gtin14(CHEESE), "sekershook")
    assert row.ingredients_text.startswith("חלב כבשים") and row.brand == "אל פסטור"


def test_network_timeout_has_no_cached_outcome(db):
    def timeout(*_):
        raise requests.Timeout("timed out")

    client = SekerShookClient(timeout, FakeClock())
    assert client.lookup(db, CHEESE)["status"] == "fetch_failed"
    assert evidence.evidence_count(db) == 0


@pytest.mark.parametrize("status", [429, 503])
def test_shared_cooldown_is_source_specific(db, status):
    clock = FakeClock()
    client = SekerShookClient(lambda *_: OffResponse(status, b"", {"Retry-After": "120"}), clock)
    assert client.lookup(db, CHEESE)["status"] == "deferred"
    other = SekerShookClient(lambda *_: pytest.fail("cooldown should defer"), clock)
    assert other.lookup(db, SLICES)["status"] == "deferred"
    assert evidence.reserve_off_slot(db, wall=clock.wall, barcode=SLICES) == 0
    assert evidence.evidence_count(db) == 0


def test_secondary_window_shared_between_connections(db):
    clock = FakeClock()
    times = []

    def fetch(*_):
        times.append(clock.wall())
        return OffResponse(404, page("not-found-7290000000000").encode())

    other_db = sqlite3.connect(db.execute("PRAGMA database_list").fetchone()[2])
    for i in range(7):
        SekerShookClient(fetch, clock).lookup(other_db if i % 2 else db, CHEESE, refresh=True)
    other_db.close()
    assert [t - times[0] for t in times] == [0, 6, 12, 18, 24, 30, 60]


def test_public_transport_disables_redirects_and_uses_timeout(db, monkeypatch):
    attempts = []

    def get(url, *, headers, timeout, allow_redirects):
        attempts.append(url)
        assert allow_redirects is False and timeout == 10 and headers["User-Agent"] == USER_AGENT
        raise requests.Timeout()

    monkeypatch.setattr(requests, "get", get)
    client = SekerShookClient(clock=FakeClock())
    assert client.lookup(db, CHEESE)["status"] == "fetch_failed"
    assert attempts == [f"https://sekershook.com/p/{CHEESE}"]


@pytest.mark.parametrize(
    ("body", "days"), [(page(), 30), (page(SLICES), 7), (page("not-found-7290000000000"), 7)]
)
def test_cache_expires_at_off_ttl_boundary(db, body, days):
    from datetime import timedelta

    clock = FakeClock()
    client = SekerShookClient(lambda *_: OffResponse(200, body.encode()), clock)
    assert client.lookup(db, CHEESE)["source"] == "network"
    clock.advance(timedelta(days=days, seconds=-1))
    assert client.lookup(db, CHEESE)["source"] == "cache"
    clock.advance(timedelta(seconds=1))
    assert client.lookup(db, CHEESE)["source"] == "network"
    assert evidence.evidence_count(db) == 2
