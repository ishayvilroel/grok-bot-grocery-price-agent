"""Stage 3-F: identity classification, resolution service, legacy adapter and verbs. Offline only."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from scripts.e2e_offline import load_database

from ilgp import evidence
from ilgp.basket import build_report
from ilgp.cli import main
from ilgp.config import AppConfig
from ilgp.db import connect, load_branches, load_catalog
from ilgp.errors import IlgpError
from ilgp.gtin import check_digit_ok
from ilgp.ingredients import (
    SCHEMA_ID,
    CatalogFacts,
    add_manual,
    batch_catalog_facts,
    branch_picks,
    confirm_name,
    envelope,
    facts_from_entries,
    identify_basket_line,
    identify_code,
    identify_internal,
    identify_name,
    legacy_row,
    name_key,
    resolve_identities,
    retract_evidence,
)
from ilgp.ingredients_view import DISCLAIMER_HE
from ilgp.match import match_basket, parse_basket_text
from ilgp.off import OffClient, OffResponse, prepare_evidence, utc_stamp
from ilgp.resolve import empty_allergens
from ilgp.sekershook import SekerShookClient
from tests.test_ingredients import (
    BREAD,
    GENERIC,
    HEBREW,
    MILK,
    OTHER,
    T0,
    UPC,
    FakeClock,
    RecordingFetcher,
    _config,
    _isolate,
)

LEGACY_KEYS = [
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
ADDED_KEYS = ["allergens_status", "identity_status", "warnings", "disclaimer_he", "resolution"]
RESULT_KEYS = [
    "query",
    "identity",
    "status",
    "fetch",
    "product",
    "ingredients",
    "allergens",
    "nutrition_per_100g",
    "conflicts",
    "warnings",
    "evidence",
]
EMPTY = CatalogFacts(pairs=(), blocked=False, weighted=False)
STAMP = utc_stamp(T0)


def _cfg(db: Path) -> AppConfig:
    return AppConfig(db_path=db, home_chain="shufersal", home_store_id="1", home_label="My home branch")


def _fixture_db(tmp_path: Path) -> sqlite3.Connection:
    db = tmp_path / "prices.db"
    load_database(db)
    return connect(_cfg(db))


def _empty_db(tmp_path: Path) -> sqlite3.Connection:
    return connect(_cfg(tmp_path / "prices.db"))


def _price(
    conn: sqlite3.Connection,
    barcode: str,
    name: str,
    *,
    chain: str = "shufersal",
    store: str = "1",
    weighted: int = 0,
    item_type: str = "",
    unit_measure: str = "",
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO prices (chain_key, store_id, subchain_id, barcode, price_agorot, name, is_weighted, "
            "item_type, unit_measure, valid_from) VALUES (?, ?, '1', ?, 1500, ?, ?, ?, ?, ?)",
            (chain, store, barcode, name, weighted, item_type, unit_measure, "2026-01-01T00:00:00+02:00"),
        )


def _ingredient_objects(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'ingredient_%'")]


def _basket_lines(conn: sqlite3.Connection, text: str):
    catalog = load_catalog(conn)
    branches = load_branches(conn)
    matched = match_basket(parse_basket_text(text), catalog)
    report = build_report(branches, matched, club=True, now=T0, home_label="")
    return report["lines"], catalog, branches


def _client(fetcher: RecordingFetcher, clock: FakeClock | None = None) -> OffClient:
    return OffClient(fetcher, clock or FakeClock())


def _tags(entries: list[dict]) -> list[str]:
    return [entry["tag"] for entry in entries]


def test_identify_code_order() -> None:
    assert identify_code("", EMPTY).status == "invalid_identifier"
    assert identify_code("   ", EMPTY).status == "invalid_identifier"
    assert identify_code("72900a0000107", EMPTY).status == "invalid_identifier"
    assert identify_code("٧٢٩٠٠٠٠٠٠٠١٠٧", EMPTY).status == "invalid_identifier"  # non-ASCII digits
    # Blocked catalog facts win over length and checksum.
    weighted = CatalogFacts(pairs=(("shufersal", HEBREW),), blocked=True, weighted=True)
    blocked = identify_code(HEBREW, weighted)
    assert blocked.status == "weighted_unbound"
    assert blocked.gtin is None
    assert blocked.pairs == (("shufersal", HEBREW),)
    short = CatalogFacts(pairs=(("shufersal", "2000123"),), blocked=True, weighted=False)
    assert identify_code("2000123", short).status == "internal_unbound"
    two_chains = CatalogFacts(pairs=(("freshmarket", "1"), ("shufersal", "1")), blocked=True, weighted=False)
    assert identify_code("1", two_chains).status == "internal_ambiguous"
    one_chain = CatalogFacts(pairs=(("shufersal", "01"), ("shufersal", "1")), blocked=True, weighted=True)
    assert identify_code("1", one_chain).status == "internal_ambiguous"
    # Then length, then checksum, then gtin.
    assert identify_code("1234567", EMPTY).status == "invalid_identifier"
    assert identify_code("12345678901", EMPTY).status == "invalid_identifier"
    assert identify_code(MILK, EMPTY).status == "invalid_gtin_checksum"
    ok = identify_code(f" {HEBREW} ", EMPTY)
    assert ok.status == "gtin"
    assert ok.gtin == HEBREW
    assert identify_code(UPC, EMPTY).status == "gtin"


def test_basket_expanded_short_code_is_internal(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    lines, catalog, _branches = _basket_lines(conn, "0001 1\n")
    line = lines[0]
    assert line["method"] == "barcode"
    assert line["barcode"] == MILK
    ident = identify_basket_line(conn, line, catalog, frozenset())
    assert ident is not None
    assert ident.status == "internal_ambiguous"  # shufersal and freshmarket publish it

    _price(conn, HEBREW, "מוצר פנימי")
    lines, catalog, _branches = _basket_lines(conn, "0107 1\n")
    line = lines[0]
    assert line["barcode"] == HEBREW
    assert check_digit_ok(HEBREW)  # the expansion is checksum-valid, and still internal
    ident = identify_basket_line(conn, line, catalog, frozenset())
    assert ident is not None
    assert ident.status == "internal_unbound"
    assert ident.pairs == (("shufersal", HEBREW),)
    assert ident.gtin is None
    fetcher = RecordingFetcher()
    [result] = resolve_identities(conn, [ident], client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []
    assert result["fetch"]["outcome"] == "skipped"
    assert result["status"] == "unresolved"
    assert result["allergens"] == empty_allergens()
    assert _ingredient_objects(conn) == []


def test_suffix_matched_code_is_internal(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, "4006381333931", "שוקולד מריר")
    lines, catalog, _branches = _basket_lines(conn, "33931 1\n")
    line = lines[0]
    assert line["method"] == "barcode"
    assert line["barcode"] == "4006381333931"
    ident = identify_basket_line(conn, line, catalog, frozenset())
    assert ident is not None
    assert ident.status == "internal_unbound"
    fetcher = RecordingFetcher()
    resolve_identities(conn, [ident], client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []


def test_padding_equivalents_block_weighted(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, "00012345678905", "גבינה במשקל", weighted=1)
    facts = batch_catalog_facts(conn, [UPC, "0012345678905"])
    for code in (UPC, "0012345678905"):
        assert facts[code].blocked
        assert facts[code].weighted
        ident = identify_code(code, facts[code])
        assert ident.status == "weighted_unbound"
        assert ident.pairs == (("shufersal", "00012345678905"),)
    assert facts_from_entries(UPC, load_catalog(conn)).blocked
    fetcher = RecordingFetcher()
    idents = [identify_code(UPC, facts[UPC])]
    resolve_identities(conn, idents, client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []


def test_multi_chain_internal_is_ambiguous_even_with_one_binding(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, "2000123", "סלט חצילים", weighted=1)
    _price(conn, "2000123", "סלט חצילים", chain="freshmarket", store="3", weighted=1)
    add_manual(
        conn,
        internal="shufersal:2000123",
        origin="package_label",
        verified=True,
        by="owner",
        ingredients="חצילים, טחינה",
        contains="sesame-seeds",
        now=T0,
    )
    facts = batch_catalog_facts(conn, ["2000123"])
    ident = identify_code("2000123", facts["2000123"])
    assert ident.status == "internal_ambiguous"
    [result] = resolve_identities(conn, [ident], client=None, refresh=False, now=T0)
    assert result["identity"]["status"] == "internal_ambiguous"
    assert result["status"] == "unresolved"
    assert result["allergens"] == empty_allergens()
    assert result["evidence"] == []

    bound = identify_internal("shufersal:2000123")
    [resolved] = resolve_identities(conn, [bound], client=None, refresh=False, now=T0)
    assert resolved["identity"]["status"] == "bound_internal"
    assert resolved["identity"]["internal"] == "shufersal:2000123"
    assert resolved["status"] == "resolved"
    assert _tags(resolved["allergens"]["contains"]) == ["sesame-seeds"]
    assert legacy_row(resolved, now_stamp=STAMP)["source"] == "cache"

    other = identify_internal("freshmarket:2000123")
    [unbound] = resolve_identities(conn, [other], client=None, refresh=False, now=T0)
    assert unbound["identity"]["status"] == "internal_unbound"
    assert identify_internal("nochain:123").status == "invalid_identifier"
    assert identify_internal("shufersal:").status == "invalid_identifier"
    assert identify_internal("shufersal").status == "invalid_identifier"


def test_weighted_name_match_ignores_confirmation(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    confirm_name(conn, "עגבניה שרי", HEBREW, by="owner", note=None, now=T0)  # not priced yet: allowed
    _price(conn, HEBREW, "עגבניה שרי", weighted=1, unit_measure="קג")
    lines, catalog, branches = _basket_lines(conn, "עגבניה שרי 1\n")
    line = lines[0]
    assert line["method"] == "name"
    assert line["barcode"] == HEBREW
    ident = identify_basket_line(conn, line, catalog, branch_picks(line["query"], branches))
    assert ident is not None
    assert ident.status == "weighted_unbound"
    direct = identify_name(conn, "עגבניה שרי", catalog)
    assert direct.status == "weighted_unbound"
    fetcher = RecordingFetcher()
    results = resolve_identities(conn, [ident, direct], client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []
    assert [r["status"] for r in results] == ["unresolved", "unresolved"]


def test_restricted_code_in_existing_name_confirmation(tmp_path):
    conn = _empty_db(tmp_path)
    code, name = "2900123015005", "חלב בדיקה"
    with pytest.raises(IlgpError, match="use --internal"):
        confirm_name(conn, name, code, by="owner", note=None, now=T0)
    prepare_evidence(conn, now=T0)
    with evidence.write_txn(conn):
        evidence.link_name(
            conn,
            name_key=name_key(name),
            name_display=name,
            gtin=code,
            recorded_by="owner",
            note=None,
            recorded_at=STAMP,
        )
    direct = identify_name(conn, name, [])
    _price(conn, code, name)
    line = {"method": "name", "query": name, "barcode": code}
    basket = identify_basket_line(conn, line, load_catalog(conn), frozenset({code}))
    for identity in [direct, basket]:
        assert identity.status == "weighted_unbound"
        assert identity.warnings == ("restricted_circulation_code",)
        assert identity.gtin is None


def test_restricted_code_skipped_by_standalone_clients(tmp_path):
    conn = _empty_db(tmp_path)
    code = "2900123015005"
    fetcher = RecordingFetcher()
    off = _client(fetcher)
    assert off.lookup(conn, [code])[0]["status"] == "invalid_barcode"
    assert off.fetch_product(code, conn=conn).status == "invalid_barcode"
    assert SekerShookClient(fetcher, FakeClock()).lookup(conn, code)["status"] == "invalid_barcode"
    assert fetcher.calls == []
    assert _ingredient_objects(conn) == []


def test_confirmed_name_differs_in_a_branch_is_suppressed(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, HEBREW, "חלב בדיקה")
    _price(conn, OTHER, "חלב בדיקה", chain="freshmarket", store="3")
    confirm_name(conn, "חלב בדיקה", HEBREW, by="owner", note=None, now=T0)
    lines, catalog, branches = _basket_lines(conn, "חלב בדיקה 1\n")
    line = lines[0]
    assert line["method"] == "name"
    assert line["barcode"] == HEBREW
    picks = branch_picks(line["query"], branches)
    assert picks == frozenset({HEBREW, OTHER})
    ident = identify_basket_line(conn, line, catalog, picks)
    assert ident is not None
    assert ident.status == "confirmed_name_price_mismatch"
    fetcher = RecordingFetcher()
    [result] = resolve_identities(conn, [ident], client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []
    assert result["status"] == "unresolved"
    row = legacy_row(result, now_stamp=STAMP)
    assert row["status"] == "invalid_barcode"
    assert row["allergens"] == []
    assert row["allergens_status"] == "unknown"
    # Control: when every branch prices the confirmed GTIN, the confirmation applies.
    same = identify_basket_line(conn, line, catalog, frozenset({HEBREW}))
    assert same is not None
    assert same.status == "confirmed_name_match"
    assert same.gtin == HEBREW


def test_confirm_name_rejects_blocked_or_invalid_gtin(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, HEBREW, "גבינה במשקל", weighted=1)
    with pytest.raises(IlgpError, match="use --internal"):
        confirm_name(conn, "גבינה במשקל", HEBREW, by="owner", note=None, now=T0)
    with pytest.raises(IlgpError, match="check digit"):
        confirm_name(conn, "חלב", MILK, by="owner", note=None, now=T0)
    with pytest.raises(IlgpError, match="GTIN"):
        confirm_name(conn, "חלב", "abc", by="owner", note=None, now=T0)
    with pytest.raises(IlgpError, match="GTIN"):
        confirm_name(conn, "חלב", "1234567", by="owner", note=None, now=T0)
    with pytest.raises(IlgpError, match="empty name"):
        confirm_name(conn, "  ", GENERIC, by="owner", note=None, now=T0)
    with pytest.raises(IlgpError, match="@"):
        confirm_name(conn, "חלב", GENERIC, by="a@b", note=None, now=T0)
    assert _ingredient_objects(conn) == []
    link_id = confirm_name(conn, " חלב  בדיקה ", GENERIC, by="owner", note="label", now=T0)
    assert link_id > 0
    assert evidence.current_name_link(conn, name_key("חלב בדיקה")) == GENERIC


def test_add_manual_validation_errors(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    _price(conn, HEBREW, "גבינה במשקל", weighted=1)
    photo = tmp_path / "label.jpg"
    base = {"gtin": GENERIC, "origin": "package_label", "now": T0}
    cases: list[tuple[dict, str]] = [
        ({"gtin": None, "ingredients": "x"}, "exactly one"),
        ({"internal": "shufersal:123", "ingredients": "x"}, "exactly one"),
        ({"gtin": MILK, "ingredients": "x"}, "check digit"),
        ({"gtin": "abc", "ingredients": "x"}, "GTIN"),
        ({"gtin": HEBREW, "ingredients": "x"}, "use --internal"),
        ({"gtin": None, "internal": "nochain:123", "ingredients": "x"}, "unknown chain"),
        ({"gtin": None, "internal": "shufersal", "ingredients": "x"}, "CHAIN:CODE"),
        ({"origin": "website", "ingredients": "x"}, "origin"),
        ({"contains": "milk,chocolate"}, "unknown allergen tag"),
        ({"may_contain": "Peanut"}, "unknown allergen tag"),
        (
            {
                "verified": True,
                "by": "owner",
                "contains": "milk",
                "free_from": "milk",
                "free_from_quote": "ללא חלב",
            },
            "overlap",
        ),
        ({"free_from": "gluten", "free_from_quote": "ללא גלוטן", "by": "owner"}, "--verified"),
        ({"verified": True, "by": "owner", "free_from": "gluten"}, "quote"),
        ({"verified": True, "by": "owner", "ingredients": "x", "free_from_quote": "q"}, "--free-from"),
        ({"verified": True, "ingredients": "x"}, "--by"),
        ({"by": "a@b", "ingredients": "x"}, "@"),
        ({"name": "שם בלבד", "brand": "מותג"}, "no content"),
        ({"ingredients": "   "}, "no content"),
        ({"ingredients": "א" * 20001}, "20000"),
        ({"ingredients": "x", "observed_on": "2026-01-16"}, "future"),
        ({"ingredients": "x", "observed_on": "15/01/2026"}, "YYYY-MM-DD"),
        ({"ingredients": "x", "photo": str(photo)}, "photo"),
    ]
    for override, message in cases:
        fields = {**base, **override}
        with pytest.raises(IlgpError, match=re.escape(message)):
            add_manual(conn, **fields)
    assert _ingredient_objects(conn) == []  # validation happens before any write

    photo.write_bytes(b"\xff\xd8 label")
    eid = add_manual(
        conn,
        gtin=GENERIC,
        origin="supplier_doc",
        ingredients="x",
        photo=str(photo),
        observed_on="2026-01-15",
        now=T0,
    )
    row = evidence.get_evidence(conn, eid)
    assert row is not None
    assert row.attachment_sha256 is not None and len(row.attachment_sha256) == 64
    assert row.observed_at == "2026-01-15T00:00:00Z"
    assert row.verification == "unverified"
    assert row.origin == "supplier_doc"


def test_unverified_free_from_rejected(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    with pytest.raises(IlgpError, match="--verified"):
        add_manual(
            conn,
            gtin=OTHER,
            origin="package_label",
            by="owner",
            free_from="gluten",
            free_from_quote="ללא גלוטן",
            now=T0,
        )
    from ilgp.off import prepare_evidence

    prepare_evidence(conn, now=T0)
    item = evidence.EvidenceInput(
        subject_kind="gtin",
        subject_key="0" + OTHER,
        source="manual",
        origin="package_label",
        verification="unverified",
        outcome="found_no_ingredients",
        observed_at=STAMP,
        free_from=("gluten",),
        free_from_quote="ללא גלוטן",
        recorded_by="owner",
    )
    with pytest.raises(sqlite3.IntegrityError):
        with evidence.write_txn(conn):
            evidence.append(conn, item, recorded_at=STAMP)
    assert evidence.evidence_count(conn) == 0


def test_successive_partial_manual_entries_keep_positive_claims(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    add_manual(conn, gtin=OTHER, origin="package_label", verified=True, by="owner", contains="milk", now=T0)
    add_manual(
        conn,
        gtin=OTHER,
        origin="package_label",
        verified=True,
        by="owner",
        ingredients="סוכר, קקאו",
        now=T0 + timedelta(hours=1),
    )
    with pytest.raises(IlgpError):
        add_manual(
            conn,
            gtin=OTHER,
            origin="package_label",
            free_from="milk",
            free_from_quote="ללא חלב",
            now=T0 + timedelta(hours=2),
        )
    ident = identify_code(OTHER, batch_catalog_facts(conn, [OTHER])[OTHER])
    [result] = resolve_identities(conn, [ident], client=None, refresh=False, now=T0 + timedelta(hours=3))
    assert result["status"] == "resolved"
    assert _tags(result["allergens"]["contains"]) == ["milk"]
    assert result["allergens"]["free_from"] == []
    assert result["ingredients"]["text"] == "סוכר, קקאו"
    assert result["ingredients"]["verification"] == "owner_verified"
    assert result["fetch"]["outcome"] == "offline"
    row = legacy_row(result, now_stamp=STAMP)
    assert row["status"] == "found"
    assert row["allergens"] == ["milk"]
    assert row["source"] == "cache"
    assert row["fetched_at"] == utc_stamp(T0 + timedelta(hours=1))


def test_retract_only_evidence_returns_unknown_not_free(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    eid = add_manual(
        conn,
        gtin=OTHER,
        origin="package_label",
        verified=True,
        by="owner",
        free_from="gluten",
        free_from_quote="ללא גלוטן",
        now=T0,
    )
    ident = identify_code(OTHER, EMPTY)
    [before] = resolve_identities(conn, [ident], client=None, refresh=False, now=T0)
    assert _tags(before["allergens"]["free_from"]) == ["gluten"]
    assert before["allergens"]["status"] == "declared"
    rid = retract_evidence(conn, eid, reason="wrong product", by="owner", now=T0)
    assert rid > 0
    [after] = resolve_identities(conn, [ident], client=None, refresh=False, now=T0)
    assert after["status"] == "unresolved"
    assert after["allergens"] == empty_allergens()
    assert after["evidence"] == []
    row = legacy_row(after, now_stamp=STAMP)
    assert row["status"] == "not_found"
    assert row["allergens_status"] == "unknown"
    assert row["error"]
    with pytest.raises(IlgpError, match="already retracted"):
        retract_evidence(conn, eid, reason="again", by="owner", now=T0)
    with pytest.raises(IlgpError, match="unknown evidence id"):
        retract_evidence(conn, 9999, reason="nope", by="owner", now=T0)
    with pytest.raises(IlgpError, match="reason"):
        retract_evidence(conn, eid, reason="  ", by="owner", now=T0)
    with pytest.raises(IlgpError, match="@"):
        retract_evidence(conn, eid, reason="x", by="reviewer" + "@" + "example.test", now=T0)


def test_manual_evidence_survives_off_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    conn = connect(_cfg(db))
    add_manual(
        conn,
        gtin=HEBREW,
        origin="package_label",
        verified=True,
        by="owner",
        ingredients="חלב מפוסטר",
        contains="milk",
        now=T0,
    )
    # Service level: manual evidence survives, a subject without evidence becomes "error".
    fetcher = RecordingFetcher([OffResponse(500, b"no", {})] * 4)
    idents = [identify_code(HEBREW, EMPTY), identify_code(GENERIC, EMPTY)]
    kept, failed = resolve_identities(conn, idents, client=_client(fetcher), refresh=False, now=T0)
    conn.close()
    assert kept["status"] == "resolved"
    assert "fetch_failed" in kept["warnings"]
    assert kept["fetch"]["outcome"] == "error"
    assert failed["status"] == "error"
    assert "fetch_failed" not in failed["warnings"]
    assert legacy_row(failed, now_stamp=STAMP)["status"] == "error"

    cli_fetcher = RecordingFetcher([OffResponse(500, b"no", {}), OffResponse(500, b"no", {})])
    monkeypatch.setattr("ilgp.cli._off_client", lambda _cfg: OffClient(cli_fetcher, FakeClock()))
    code = main(["--config", str(config), "ingredients", HEBREW])
    captured = capsys.readouterr()
    assert code == 1
    [row] = json.loads(captured.out)
    assert row["status"] == "found"
    assert row["ingredients_text"] == "חלב מפוסטר"
    assert row["allergens"] == ["milk"]
    assert "fetch_failed" in row["warnings"]
    assert row["resolution"]["fetch"]["outcome"] == "error"
    assert row["resolution"]["ingredients"]["source"] == "manual"
    assert row["source"] == "cache"
    assert len(cli_fetcher.calls) == 2


def test_offline_any_age_never_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "prices.db"
    config = _config(tmp_path, db)
    _isolate(monkeypatch)
    conn = connect(_cfg(db))
    _client(RecordingFetcher()).lookup(conn, [HEBREW])
    later = T0 + timedelta(days=400)
    [old] = resolve_identities(conn, [identify_code(HEBREW, EMPTY)], client=None, refresh=False, now=later)
    assert old["status"] == "resolved"
    assert old["fetch"]["outcome"] == "offline"
    assert "stale_evidence" in old["warnings"]
    [none] = resolve_identities(conn, [identify_code(GENERIC, EMPTY)], client=None, refresh=False, now=later)
    conn.close()
    assert none["status"] == "unresolved"
    none_row = legacy_row(none, now_stamp=STAMP)
    assert none_row["status"] == "not_found"
    assert "offline" in none_row["error"]

    def no_client(_cfg):
        raise AssertionError("--offline must not build an OFF client")

    monkeypatch.setattr("ilgp.cli._off_client", no_client)
    monkeypatch.setattr("ilgp.cli._utcnow", lambda: later)
    code = main(["--config", str(config), "ingredients", "--offline", HEBREW, GENERIC])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    rows = json.loads(captured.out)
    assert [r["status"] for r in rows] == ["found", "not_found"]
    assert rows[0]["source"] == "cache"
    assert rows[1]["source"] is None


def test_legacy_row_keys_and_order(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    idents = [identify_code(HEBREW, EMPTY), identify_code(MILK, EMPTY), identify_code("abc", EMPTY)]
    found, checksum, bad = resolve_identities(
        conn, idents, client=_client(RecordingFetcher()), refresh=False, now=T0
    )
    row = legacy_row(found, now_stamp=STAMP)
    assert list(row) == LEGACY_KEYS + ADDED_KEYS
    assert row["barcode"] == HEBREW
    assert row["status"] == "found"
    assert row["name"] == "חלב 3%"
    assert row["ingredients_lang"] == "he"
    assert row["allergens"] == ["milk", "gluten"]
    assert row["traces"] == ["nuts", "soybeans"]
    assert row["source"] == "network"
    assert row["error"] is None
    assert row["fetched_at"] == STAMP
    assert row["allergens_status"] == "declared"
    assert row["identity_status"] == "gtin"
    assert row["warnings"] == ["single_source"]
    assert row["disclaimer_he"] == DISCLAIMER_HE
    assert row["resolution"] is found
    invalid = legacy_row(checksum, now_stamp=STAMP)
    assert list(invalid) == LEGACY_KEYS + ADDED_KEYS
    assert invalid["status"] == "invalid_barcode"
    assert invalid["error"] == "GTIN check digit mismatch"
    assert invalid["source"] is None
    assert invalid["fetched_at"] == STAMP
    assert invalid["allergens_status"] == "unknown"
    assert invalid["nutrition_per_100g"] == {key: None for key in row["nutrition_per_100g"]}
    assert legacy_row(bad, now_stamp=STAMP)["error"] == "barcode must be 8-14 digits"
    assert legacy_row(bad, now_stamp=STAMP)["identity_status"] == "invalid_identifier"


def test_envelope_shape(tmp_path: Path) -> None:
    conn = _empty_db(tmp_path)
    idents = [identify_code(HEBREW, EMPTY), identify_code(MILK, EMPTY)]
    results = resolve_identities(conn, idents, client=_client(RecordingFetcher()), refresh=False, now=T0)
    env = envelope(results, now=T0)
    assert list(env) == ["schema", "resolver_version", "generated_at", "disclaimer_he", "results"]
    assert env["schema"] == SCHEMA_ID == "ilgp.ingredients/1"
    assert env["resolver_version"] == "1"
    assert env["generated_at"] == "2026-01-15T12:00:00Z"
    assert env["disclaimer_he"] == DISCLAIMER_HE
    for result in env["results"]:
        assert list(result) == RESULT_KEYS
        assert list(result["identity"]) == ["status", "gtin", "internal", "candidate_gtin", "candidates"]
        assert list(result["fetch"]) == ["outcome", "error"]
    first, second = env["results"]
    assert first["identity"]["gtin"] == HEBREW
    assert first["fetch"] == {"outcome": "network", "error": None}
    assert first["evidence"][0]["source_url"] == f"https://world.openfoodfacts.org/product/{HEBREW}"
    assert second["identity"]["status"] == "invalid_gtin_checksum"
    assert second["fetch"]["outcome"] == "skipped"
    assert second["allergens"] == empty_allergens()


def test_invalid_only_creates_no_tables(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    catalog = load_catalog(conn)
    fetcher = RecordingFetcher()
    idents = [
        identify_code(MILK, EMPTY),
        identify_code(BREAD, EMPTY),
        identify_code("abc", EMPTY),
        identify_name(conn, "תנובה חלב", catalog),
        identify_internal("nochain:1"),
        identify_internal("shufersal:2000123"),
    ]
    assert idents[3].status == "unconfirmed_name_match"
    results = resolve_identities(conn, idents, client=_client(fetcher), refresh=False, now=T0)
    assert fetcher.calls == []
    assert all(r["fetch"]["outcome"] == "skipped" for r in results)
    assert _ingredient_objects(conn) == []


def test_batch_catalog_facts_single_query(tmp_path: Path) -> None:
    conn = _fixture_db(tmp_path)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    facts = batch_catalog_facts(conn, [MILK, BREAD, HEBREW, "abc", "0001"])
    conn.set_trace_callback(None)
    selects = [s for s in statements if re.search(r"\bSELECT\b.*\bFROM\s+prices\b", s, re.S | re.I)]
    assert len(selects) == 1
    assert set(facts) == {MILK, BREAD, HEBREW, "abc", "0001"}
    assert facts[MILK].pairs == (("freshmarket", MILK), ("shufersal", MILK))
    assert not facts[MILK].blocked
    assert facts[HEBREW] == EMPTY
    assert facts["abc"] == EMPTY
    statements.clear()
    conn.set_trace_callback(statements.append)
    assert batch_catalog_facts(conn, []) == {}
    assert batch_catalog_facts(conn, ["abc"]) == {"abc": EMPTY}
    conn.set_trace_callback(None)
    assert not [s for s in statements if "prices" in s]


def test_padded_query_cannot_hide_weighted_upc(tmp_path):
    conn = _empty_db(tmp_path)
    _price(conn, UPC, "שקיל", weighted=1)
    code = UPC.zfill(14)
    facts = batch_catalog_facts(conn, [code])[code]
    assert identify_code(code, facts).status == "weighted_unbound"


def test_barcode_line_with_different_branch_pick_is_unresolved(tmp_path):
    conn = _empty_db(tmp_path)
    code = "00000109"  # check-valid, also a receipt suffix in another branch
    assert check_digit_ok(code)
    line = {"method": "barcode", "query": code, "barcode": code}
    ident = identify_basket_line(conn, line, [], frozenset({code, HEBREW}))
    assert ident.status == "internal_ambiguous" and ident.gtin is None


def test_new_catalog_entry_blocks_next_lookup_on_same_list(tmp_path):
    from ilgp.models import CatalogEntry

    conn = _empty_db(tmp_path)
    catalog = []
    line = {"method": "barcode", "barcode": HEBREW, "query": HEBREW}
    assert identify_basket_line(conn, line, catalog, frozenset()).status == "gtin"
    catalog.append(CatalogEntry(HEBREW, "שקיל", chain_key="shufersal", is_weighted=True))
    assert identify_basket_line(conn, line, catalog, frozenset()).status == "weighted_unbound"


def test_internal_binding_can_only_resolve_manual_claims(tmp_path):
    conn = _empty_db(tmp_path)
    spec = "shufersal:1234"
    add_manual(conn, internal=spec, now=T0, origin="package_label", ingredients="מלח")
    external = evidence.EvidenceInput(
        source="off",
        verification="community",
        origin="off_api_v3",
        outcome="found",
        subject_kind="internal",
        subject_key=spec,
        observed_at=STAMP,
        ingredients_text="Wrong",
        contains=("milk",),
    )
    with evidence.write_txn(conn):
        evidence.append(conn, external, recorded_at=STAMP)
    (result,) = resolve_identities(conn, [identify_internal(spec)], client=None, refresh=False, now=T0)
    assert result["ingredients"]["text"] == "מלח"
    assert result["allergens"] == empty_allergens()
    assert [e["source"] for e in result["evidence"]] == ["manual"]
