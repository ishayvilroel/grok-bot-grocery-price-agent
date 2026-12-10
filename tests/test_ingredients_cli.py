"""Stage 3-F: the `ilgp ingredients` command, its verbs, and basket enrichment. Offline only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from scripts.e2e_offline import load_database

import ilgp.cli as cli
from ilgp.cli import _route_verbs, main
from ilgp.ingredients_view import DISCLAIMER_HE
from ilgp.off import OffClient, OffResponse
from ilgp.resolve import empty_allergens
from ilgp.sekershook import SekerShookClient
from tests.test_ingredients import (
    GENERIC,
    HEBREW,
    MILK,
    NO_TEXT,
    OTHER,
    T0,
    FakeClock,
    RecordingFetcher,
    _body,
    _config,
    _isolate,
    _v3_body,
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
HOSTILE = ("\x1b", "‮", "\x07", "\\u001b", "\\u202e", "\\u0007", "<script", "alert(1)", "<b>")


class Env:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        *,
        fixture: bool = False,
        fetcher: RecordingFetcher | None = None,
    ) -> None:
        self.db = tmp_path / "prices.db"
        if fixture:
            load_database(self.db)
        self.config = _config(tmp_path, self.db)
        self.capsys = capsys
        self.fetcher = fetcher or RecordingFetcher()
        self.clock = FakeClock()
        _isolate(monkeypatch)
        monkeypatch.setattr("ilgp.cli._off_client", lambda _cfg: OffClient(self.fetcher, self.clock))
        monkeypatch.setattr("ilgp.cli._utcnow", lambda: T0)

    def run(self, *args: str) -> tuple[int, str, str]:
        code = main(["--config", str(self.config), *args])
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    def json(self, *args: str, expect: int = 0):
        code, out, err = self.run(*args)
        assert code == expect, err
        return json.loads(out)

    def sql(self, statement: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                return [tuple(r) for r in conn.execute(statement, params)]
        finally:
            conn.close()

    def price(self, barcode: str, name: str, *, chain: str = "shufersal", store: str = "1") -> None:
        self.sql(
            "INSERT INTO prices (chain_key, store_id, subchain_id, barcode, price_agorot, name, valid_from) "
            "VALUES (?, ?, '1', ?, 1500, ?, '2026-01-01T00:00:00+02:00')",
            (chain, store, barcode, name),
        )


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Env:
    return Env(tmp_path, monkeypatch, capsys)


@pytest.fixture
def fixture_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Env:
    return Env(tmp_path, monkeypatch, capsys, fixture=True)


def _assert_clean(*texts: str) -> None:
    for text in texts:
        for bad in HOSTILE:
            assert bad not in text, (bad, text)


def test_route_verbs() -> None:
    assert _route_verbs(["ingredients", "confirm-name", "x", HEBREW]) == [
        "ingredients-confirm-name",
        "x",
        HEBREW,
    ]
    assert _route_verbs(["--config", "a.toml", "-v", "ingredients", "retract", "3"]) == [
        "--config",
        "a.toml",
        "-v",
        "ingredients-retract",
        "3",
    ]
    assert _route_verbs(["--config=a.toml", "--verbose", "ingredients", "add-manual", "--gtin", HEBREW]) == [
        "--config=a.toml",
        "--verbose",
        "ingredients-add-manual",
        "--gtin",
        HEBREW,
    ]
    assert _route_verbs(["ingredients", "revoke-name", "x"]) == ["ingredients-revoke-name", "x"]
    assert _route_verbs(["ingredients", HEBREW, "confirm-name"]) == ["ingredients", HEBREW, "confirm-name"]
    assert _route_verbs(["basket", "confirm-name"]) == ["basket", "confirm-name"]
    assert _route_verbs(["--config", "ingredients", "retract"]) == ["--config", "ingredients", "retract"]
    assert _route_verbs(["ingredients"]) == ["ingredients"]
    assert _route_verbs([]) == []


def test_default_is_bare_array_with_disclaimer_per_item(env: Env) -> None:
    code, out, err = env.run("ingredients", HEBREW, MILK, "abc")
    assert code == 0, err
    assert out.lstrip().startswith("[")
    rows = json.loads(out)
    assert isinstance(rows, list)
    assert [row["barcode"] for row in rows] == [HEBREW, MILK, "abc"]
    for row in rows:
        assert list(row) == LEGACY_KEYS + ADDED_KEYS
        assert row["disclaimer_he"] == DISCLAIMER_HE
    assert [row["status"] for row in rows] == ["found", "invalid_barcode", "invalid_barcode"]
    assert [row["identity_status"] for row in rows] == ["gtin", "invalid_gtin_checksum", "invalid_identifier"]
    assert rows[0]["allergens"] == ["milk", "gluten"]
    assert rows[0]["resolution"]["identity"]["gtin"] == HEBREW
    assert len(env.fetcher.calls) == 1


def test_json_flag_equals_default(env: Env) -> None:
    env.run("ingredients", HEBREW, NO_TEXT)  # warm the cache so the next outputs are identical
    _code, default, _err = env.run("ingredients", HEBREW, NO_TEXT)
    _code, explicit, _err = env.run("ingredients", "--json", HEBREW, NO_TEXT)
    _code, legacy, _err = env.run("ingredients", "--format", "legacy", HEBREW, NO_TEXT)
    assert default == explicit == legacy
    assert json.loads(default)[0]["source"] == "cache"


def test_format_envelope(env: Env) -> None:
    payload = env.json("ingredients", "--format", "envelope", HEBREW, MILK)
    assert payload["schema"] == "ilgp.ingredients/1"
    assert payload["resolver_version"] == "1"
    assert payload["disclaimer_he"] == DISCLAIMER_HE
    assert payload["generated_at"] == "2026-01-15T12:00:00Z"
    first, second = payload["results"]
    assert first["identity"]["status"] == "gtin"
    assert first["status"] == "resolved"
    assert [e["tag"] for e in first["allergens"]["contains"]] == ["milk", "gluten"]
    assert first["allergens"]["contains"][0]["label_he"] == "חלב"
    assert second["identity"]["status"] == "invalid_gtin_checksum"
    assert "raw_json" not in json.dumps(payload)


def test_text_output(env: Env) -> None:
    code, out, err = env.run("ingredients", "--text", HEBREW, MILK)
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert lines[-1] == DISCLAIMER_HE
    assert lines[0] == f"{HEBREW}: חלב 3%"
    assert "  סטטוס: נמצא" in lines
    assert "  רכיבים (Open Food Facts (מאגר קהילתי)): חלב מפוסטר, ויטמין D" in lines
    assert "  מכיל: חלב, גלוטן" in lines
    assert "  עלול להכיל: אגוזים, סויה" in lines
    assert "  זיהוי: ברקוד לא תקין (ספרת ביקורת שגויה)" in lines
    with pytest.raises(SystemExit) as exited:
        main(["--config", str(env.config), "ingredients", "--text", "--json", HEBREW])
    assert exited.value.code == 2
    with pytest.raises(SystemExit):
        main(["--config", str(env.config), "ingredients", "--text", "--format", "envelope", HEBREW])


def test_missing_allergens_render_unknown(env: Env) -> None:
    code, out, err = env.run("ingredients", "--text", NO_TEXT)
    assert code == 0, err
    assert "  אלרגנים: לא ידוע" in out.splitlines()
    assert "ללא אלרגנים" not in out
    [row] = env.json("ingredients", NO_TEXT)
    assert row["status"] == "found_no_ingredients"
    assert row["allergens"] == []
    assert row["allergens_status"] == "unknown"
    assert "ללא אלרגנים" not in json.dumps(row, ensure_ascii=False)


def test_name_flag_unconfirmed_then_confirmed_then_revoked(fixture_env: Env) -> None:
    env = fixture_env
    env.price(HEBREW, "חלב בדיקה")
    [row] = env.json("ingredients", "--name", "חלב בדיקה")
    assert row["identity_status"] == "unconfirmed_name_match"
    assert row["status"] == "invalid_barcode"
    assert row["resolution"]["identity"]["candidate_gtin"] == HEBREW
    assert row["resolution"]["identity"]["candidates"] == [{"barcode": HEBREW, "name": "חלב בדיקה"}]
    assert env.fetcher.calls == []
    code, out, err = env.run("ingredients", "--text", "--name", "חלב בדיקה")
    assert code == 0, err
    assert "  זיהוי: התאמה לפי שם, לא מאושרת" in out.splitlines()

    confirmed = env.json("ingredients", "confirm-name", "חלב בדיקה", HEBREW, "--by", "owner")
    assert list(confirmed) == ["link_id", "name_key", "gtin"]
    assert confirmed["gtin"] == HEBREW
    assert confirmed["name_key"] == "חלב בדיקה"
    [row] = env.json("ingredients", "--name", "חלב בדיקה")
    assert row["identity_status"] == "confirmed_name_match"
    assert row["status"] == "found"
    assert row["barcode"] == "חלב בדיקה"
    assert row["allergens"] == ["milk", "gluten"]
    assert len(env.fetcher.calls) == 1

    revoked = env.json("ingredients", "revoke-name", "חלב בדיקה", "--by", "owner", "--note", "wrong")
    assert list(revoked) == ["link_id", "name_key", "gtin"]
    assert revoked["gtin"] is None
    assert revoked["link_id"] > confirmed["link_id"]
    [row] = env.json("ingredients", "--name", "חלב בדיקה")
    assert row["identity_status"] == "unconfirmed_name_match"
    assert len(env.fetcher.calls) == 1


def test_add_manual_then_offline_then_retract(env: Env) -> None:
    added = env.json(
        "ingredients",
        "add-manual",
        "--gtin",
        OTHER,
        "--origin",
        "package_label",
        "--ingredients",
        "קמח חיטה, מלח",
        "--contains",
        "gluten",
        "--may-contain",
        "sesame-seeds,eggs",
        "--name",
        "לחם בדיקה",
    )
    assert list(added) == ["evidence_id"]
    [row] = env.json("ingredients", "--offline", OTHER)
    assert row["status"] == "found"
    assert row["name"] == "לחם בדיקה"
    assert row["ingredients_text"] == "קמח חיטה, מלח"
    assert row["allergens"] == ["gluten"]
    assert row["traces"] == ["sesame-seeds", "eggs"]
    assert "contains_unverified_claims" in row["warnings"]
    assert row["resolution"]["fetch"]["outcome"] == "offline"
    assert row["resolution"]["ingredients"]["verification"] == "unverified"
    code, out, err = env.run("ingredients", "--offline", "--text", OTHER)
    assert code == 0, err
    assert "  רכיבים (הזנה ידנית לא מאומתת): קמח חיטה, מלח" in out.splitlines()

    eid = str(added["evidence_id"])
    retracted = env.json("ingredients", "retract", eid, "--reason", "typo", "--by", "owner")
    assert retracted["evidence_id"] == added["evidence_id"]
    assert list(retracted) == ["retraction_id", "evidence_id"]
    [row] = env.json("ingredients", "--offline", OTHER)
    assert row["status"] == "not_found"
    assert row["allergens_status"] == "unknown"
    assert row["allergens"] == []
    assert row["error"]
    assert env.fetcher.calls == []
    code, _out, err = env.run("ingredients", "retract", str(added["evidence_id"]), "--reason", "again")
    assert code == 1
    assert "already retracted" in err


def test_add_manual_rejects_bad_input_exit_1(env: Env) -> None:
    base = ["ingredients", "add-manual", "--gtin", OTHER, "--origin", "package_label"]
    bad = [
        [*base, "--ingredients", "x", "--by", "a@b"],
        [*base, "--ingredients", "x", "--observed-on", "2026-01-16"],
        [*base, "--ingredients", "א" * 20001],
        [*base, "--contains", "chocolate"],
        [*base, "--free-from", "gluten", "--free-from-quote", "ללא גלוטן", "--by", "owner"],
        [*base, "--verified", "--ingredients", "x"],
        [*base, "--name", "רק שם"],
        [*base, "--ingredients", "x", "--photo", "/nonexistent/label.jpg"],
        ["ingredients", "add-manual", "--gtin", MILK, "--origin", "package_label", "--ingredients", "x"],
        [
            "ingredients",
            "add-manual",
            "--internal",
            "nochain:1",
            "--origin",
            "package_label",
            "--ingredients",
            "x",
        ],
        ["ingredients", "confirm-name", "  ", HEBREW],
        ["ingredients", "retract", "77", "--reason", "x"],
    ]
    for args in bad:
        code, out, err = env.run(*args)
        assert code == 1, args
        assert out == ""
        assert err.strip(), args
    tables = env.sql("SELECT name FROM sqlite_master WHERE name = 'ingredient_evidence'")
    if tables:
        assert env.sql("SELECT count(*) FROM ingredient_evidence") == [(0,)]
    with pytest.raises(SystemExit) as exited:
        main(["--config", str(env.config), "ingredients", "add-manual", "--gtin", OTHER, "--origin", "web"])
    assert exited.value.code == 2


def test_malicious_text_never_reaches_stdout_or_stderr(env: Env, tmp_path: Path) -> None:
    evil = "\x1b[31mEVIL‮<script>alert(1)</script><b>x</b>\x07"
    product = json.loads(_body(HEBREW))["product"]
    product["product_name_he"] = evil
    env.fetcher.responses = [OffResponse(200, _v3_body(product, code=HEBREW), {})]
    code, out, err = env.run("ingredients", HEBREW)
    assert code == 0, err
    assert "EVIL" in out
    _assert_clean(out, err)
    code, out, err = env.run("ingredients", "--text", HEBREW)
    _assert_clean(out, err)
    code, out, err = env.run("ingredients", "--format", "envelope", HEBREW)
    _assert_clean(out, err)

    env.price(GENERIC, "חלב רעיל \x1b[2J‮<b>x</b>\x07")
    [row] = env.json("ingredients", "--name", "חלב רעיל")
    assert row["resolution"]["identity"]["candidates"][0]["barcode"] == GENERIC
    code, out, err = env.run("ingredients", "--name", "חלב רעיל")
    _assert_clean(out, err)

    listing = tmp_path / "codes.txt"
    listing.write_text("\x1b]0;pwned\x07‮abc 1\n" + HEBREW + "\n", encoding="utf-8")
    code, out, err = env.run("ingredients", "--file", str(listing))
    assert "skipping line 1" in err
    _assert_clean(out, err)

    code, out, err = env.run("ingredients", "confirm-name", "x\x1b[2J", "‮12\x1b[0m3")
    assert code == 1
    assert err.strip()
    _assert_clean(out, err)
    code, out, err = env.run(
        "ingredients",
        "add-manual",
        "--gtin",
        OTHER,
        "--origin",
        "package_label",
        "--contains",
        "\x1b[31mmilk‮",
    )
    assert code == 1
    _assert_clean(out, err)


def test_exit_codes(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.fetcher.responses = [OffResponse(429, b"", {"Retry-After": "120"})]
    code, out, err = env.run("ingredients", HEBREW, GENERIC)
    assert code == 1, err
    rows = json.loads(out)
    assert [row["status"] for row in rows] == ["error", "error"]
    assert [row["resolution"]["fetch"]["outcome"] for row in rows] == ["deferred", "deferred"]
    assert [row["resolution"]["status"] for row in rows] == ["deferred", "deferred"]
    assert rows[0]["error"] == "rate limited; deferred"
    assert len(env.fetcher.calls) == 1

    not_found = _v3_body(status="failure", result={"id": "product_not_found"})
    env.fetcher.responses = [OffResponse(404, not_found, {})]
    env.clock.mono += 1000.0  # past the shared cooldown
    code, out, err = env.run("ingredients", OTHER)
    assert code == 0, err
    assert json.loads(out)[0]["status"] == "not_found"

    code, out, err = env.run("ingredients", MILK, "12345678901")
    assert code == 0, err
    assert [row["status"] for row in json.loads(out)] == ["invalid_barcode", "invalid_barcode"]

    code, _out, err = env.run("ingredients")
    assert code == 1
    assert "no barcodes given" in err

    real_connect = cli.connect
    holders: list[sqlite3.Connection] = []

    def busy_connect(cfg):
        conn = real_connect(cfg)
        conn.execute("PRAGMA busy_timeout = 0")
        holder = sqlite3.connect(cfg.db_path)
        holder.execute("BEGIN IMMEDIATE")
        holders.append(holder)
        return conn

    monkeypatch.setattr("ilgp.cli.connect", busy_connect)
    code, _out, err = env.run("ingredients", "--refresh", HEBREW)
    for holder in holders:
        holder.rollback()
        holder.close()
    assert code == 1
    assert "database is busy" in err


def test_basket_enrichment_failure_keeps_exit_0_and_warns_on_stderr(fixture_env: Env, tmp_path: Path) -> None:
    env = fixture_env
    env.price(HEBREW, "חלב בדיקה")
    env.fetcher.responses = [OffResponse(500, b"no", {}), OffResponse(500, b"no", {})]
    basket = tmp_path / "basket.txt"
    basket.write_text(f"{HEBREW} 1\n", encoding="utf-8")
    code, out, err = env.run("basket", str(basket), "--ingredients")
    assert code == 0, err
    assert "ingredients: 1 lookups failed or were deferred" in err.splitlines()
    assert "  רכיבים: שגיאה בשליפה" in out.splitlines()
    assert out.rstrip("\n").splitlines()[-1] == DISCLAIMER_HE
    assert len(env.fetcher.calls) == 2


def test_malformed_off_fields_roundtrip_without_crashing(env):
    product = {"code": HEBREW, "ingredients_text_he": "מלח\ud800", "nutriments": {"salt_100g": 10**400}}
    env.fetcher.responses = [OffResponse(200, json.dumps({"status": 1, "product": product}).encode())]
    row = env.json("ingredients", HEBREW)[0]
    assert row["ingredients_text"] == "מלח"
    assert row["nutrition_per_100g"]["salt"] is None


def test_busy_during_cli_connect_returns_one(env, monkeypatch):
    def locked(cfg):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cli, "connect", locked)
    code, out, err = env.run("ingredients", HEBREW)
    assert code == 1 and not out and "database is busy" in err


def test_basket_ingredients_sanitizes_price_names(fixture_env, tmp_path):
    fixture_env.price(HEBREW, "<script>alert(1)</script>חלב\u202e")
    basket = tmp_path / "basket.txt"
    basket.write_text(f"{HEBREW} 1\n")
    for output in ([], ["--json"]):
        code, out, err = fixture_env.run("basket", str(basket), "--ingredients", *output)
        assert code == 0
        _assert_clean(out, err)


def test_secondary_opt_in_config_cli_read_scope_and_conflicts(env, monkeypatch):
    from ilgp.sekershook import SekerShookClient
    from tests.test_sekershook import CHEESE, page

    calls = []

    def fetch(url, headers):
        calls.append(url)
        return OffResponse(200, page().encode())

    monkeypatch.setattr(cli, "SekerShookClient", lambda **kw: SekerShookClient(fetch, env.clock))
    env.fetcher.responses = [OffResponse(200, _v3_body({"code": CHEESE}))]
    assert env.json("ingredients", CHEESE)[0]["status"] == "found_no_ingredients"
    assert not calls
    with env.config.open("a") as config:
        config.write("\n[ingredients]\nsekershook = true\n")
    result = env.json("ingredients", CHEESE)[0]["resolution"]
    assert result["ingredients"]["source"] == "sekershook"
    assert result["ingredients"]["verification"] == "unverified"
    assert result["allergens"]["status"] == "unknown"
    assert result["fetch"]["outcome"] == "network"
    assert env.json("ingredients", CHEESE)[0]["source"] == "cache"
    assert env.json("ingredients", CHEESE, "--no-sekershook")[0]["ingredients_text"] is None
    assert env.json("ingredients", CHEESE, "--offline")[0]["ingredients_text"]
    env.json("ingredients", "confirm-name", "גבינה", CHEESE)
    both = env.json("ingredients", CHEESE, "--name", "גבינה", "--sekershook")
    assert both[0]["ingredients_text"] and both[1]["ingredients_text"] is None
    env.json(
        "ingredients", "add-manual", "--gtin", CHEESE, "--origin", "package_label", "--ingredients", "מהתווית"
    )
    manual = env.json("ingredients", CHEESE)[0]["resolution"]
    assert manual["ingredients"]["source"] == "manual" and manual["conflicts"]
    env.json(
        "ingredients",
        "add-manual",
        "--gtin",
        CHEESE,
        "--origin",
        "package_label",
        "--ingredients",
        "מהתווית המאומתת",
        "--verified",
        "--by",
        "owner",
    )
    result = env.json("ingredients", CHEESE)[0]["resolution"]
    assert result["ingredients"]["verification"] == "owner_verified"
    assert result["conflicts"] and len(calls) == len(env.fetcher.calls) == 1
    _, text, _ = env.run("ingredients", CHEESE, "--text")
    assert "סקרשוק" in text and text.rstrip().endswith(DISCLAIMER_HE)


@pytest.mark.parametrize("status", ["found", "error", "deferred", "code_mismatch"])
def test_secondary_skips_non_fallback_off_outcomes(env, monkeypatch, status):
    monkeypatch.setattr(cli, "SekerShookClient", lambda **kw: object())
    response = {
        "found": OffResponse(200, _body(HEBREW)),
        "code_mismatch": OffResponse(200, _body(GENERIC)),
        "deferred": OffResponse(429, b""),
        "error": OffResponse(500, b""),
    }[status]
    env.fetcher.responses = [response, response]
    env.json("ingredients", "--sekershook", HEBREW, expect=int(status in {"deferred", "error"}))


def test_secondary_skips_weighted_internal_invalid_and_name_only(fixture_env, monkeypatch):
    env = fixture_env
    monkeypatch.setattr(cli, "SekerShookClient", lambda **kw: object())
    env.json("ingredients", "confirm-name", "גבינה", OTHER)
    env.fetcher.responses = [OffResponse(404, _v3_body(status="failure", result={"id": "product_not_found"}))]
    env.price(HEBREW, "שקיל")
    env.sql("UPDATE prices SET is_weighted=1 WHERE barcode=?", (HEBREW,))
    results = env.json(
        "ingredients",
        "--sekershook",
        HEBREW,
        MILK,
        "--internal",
        "shufersal:123",
        "--name",
        "גבינה",
        "--name",
        "לא מאושר",
    )
    assert [r["identity_status"] for r in results] == [
        "weighted_unbound",
        "invalid_gtin_checksum",
        "confirmed_name_match",
        "unconfirmed_name_match",
        "internal_unbound",
    ]
    assert len(env.fetcher.calls) == 1


@pytest.mark.parametrize("flags", [[], ["--sekershook"]])
def test_restricted_codes_skip_both_sources(env, monkeypatch, tmp_path, flags):
    secondary = RecordingFetcher()
    monkeypatch.setattr(cli, "SekerShookClient", lambda **kw: SekerShookClient(secondary, env.clock))
    ean = "2900123015005"
    codes = [
        ean,
        "2000123015002",
        ean.zfill(14),
        "234567890129",
        "0234567890129",
        "00234567890129",
        "01234565",
        "23456785",
    ]
    invalid = "2900123015006"
    direct = env.json("ingredients", "--format", "envelope", *flags, *codes, invalid)["results"]
    assert direct[-1]["identity"]["status"] == "invalid_gtin_checksum"
    assert direct[-1]["warnings"] == []

    basket = tmp_path / "labels.txt"
    basket.write_text(f"{ean} 1\n")
    from_file = env.json("ingredients", "--format", "envelope", "--file", str(basket), *flags)["results"]
    env.price(ean, "גבינה מהמעדנייה")  # A matched basket line with no weighted flag.
    report = env.json("basket", str(basket), "--json", "--ingredients", *flags)
    basket_result = report["lines"][0]["ingredients"]["resolution"]
    for result in [*direct[:-1], *from_file, basket_result]:
        assert result["identity"]["status"] == "weighted_unbound"
        assert result["identity"]["gtin"] is None
        assert "restricted_circulation_code" in result["warnings"]
        assert result["status"] == "unresolved"
        assert result["fetch"]["outcome"] == "skipped"
        assert result["ingredients"] is None
        assert result["allergens"] == empty_allergens()
    _, output, _ = env.run("ingredients", "--text", ean, *flags)
    assert "פריט שקיל או מעדנייה, אין מידע מאומת" in output

    binding = f"shufersal:{ean}"
    env.json(
        "ingredients",
        "add-manual",
        "--internal",
        binding,
        "--origin",
        "package_label",
        "--ingredients",
        "חלב, מלח",
    )
    [bound] = env.json("ingredients", "--internal", binding, *flags)
    assert bound["identity_status"] == "bound_internal"
    assert bound["ingredients_text"] == "חלב, מלח"
    assert env.fetcher.calls == []
    assert secondary.calls == []


@pytest.mark.parametrize(
    "code",
    [
        "7290004131074",
        "7290108504293",
        "7290017065175",
        "0401234567893",
        "0491234567894",
        "12900123015002",
        "12345670",
    ],
)
def test_other_prefixes_still_fetch(env, code):
    env.fetcher.responses = [OffResponse(200, _v3_body({"code": code, "ingredients_text": "salt"}))]
    [result] = env.json("ingredients", code, "--format", "envelope")["results"]
    assert result["identity"]["status"] == "gtin"
    assert result["fetch"]["outcome"] == "network"
    assert len(env.fetcher.calls) == 1


def test_secondary_failure_exit_and_basket_enrichment(fixture_env, monkeypatch, tmp_path):
    from ilgp.sekershook import SekerShookClient
    from tests.test_sekershook import CHEESE, page

    env = fixture_env
    responses = iter([OffResponse(0, b"", error="Timeout"), OffResponse(200, page().encode())])
    monkeypatch.setattr(
        cli, "SekerShookClient", lambda **kw: SekerShookClient(lambda *_: next(responses), env.clock)
    )
    env.price(CHEESE, "גבינה")
    env.fetcher.responses = [OffResponse(404, _v3_body(status="failure", result={"id": "product_not_found"}))]
    row = env.json("ingredients", CHEESE, "--sekershook", expect=1)[0]
    assert row["resolution"]["fetch"]["outcome"] == "error"
    assert "fetch_failed" in row["warnings"]
    basket = tmp_path / "basket.txt"
    basket.write_text(f"{CHEESE} 1\n")
    report = env.json("basket", str(basket), "--ingredients", "--sekershook", "--json")
    assert report["lines"][0]["ingredients"]["resolution"]["ingredients"]["source"] == "sekershook"


def test_config_rejects_string_switch_instead_of_enabling_network(env):
    with env.config.open("a") as config:
        config.write('\n[ingredients]\nsekershook = "false"\n')
    code, _, err = env.run("ingredients", HEBREW)
    assert code == 1 and "boolean" in err and not env.fetcher.calls


def test_secondary_refresh_rejects_mismatch_and_keeps_off_allergen_provenance(env, monkeypatch):
    from ilgp.sekershook import SekerShookClient
    from tests.test_sekershook import CHEESE, SLICES, page

    pages = iter([page(), page(SLICES)])
    monkeypatch.setattr(
        cli,
        "SekerShookClient",
        lambda **kw: SekerShookClient(lambda *_: OffResponse(200, next(pages).encode()), env.clock),
    )
    primary = OffResponse(200, _v3_body({"code": CHEESE, "allergens_tags": ["en:milk"]}))
    env.fetcher.responses = [primary, primary]
    first = env.json("ingredients", "--sekershook", CHEESE)[0]["resolution"]
    assert first["ingredients"]["source"] == "sekershook"
    assert first["allergens"]["contains"][0]["sources"][0]["source"] == "off"
    second = env.json("ingredients", "--sekershook", "--refresh", CHEESE)[0]["resolution"]
    assert second["ingredients"] is None and second["status"] == "no_ingredients"
    assert "source_code_mismatch" in second["warnings"]
    assert second["fetch"]["sources"]["sekershook"]["status"] == "code_mismatch"
