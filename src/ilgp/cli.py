"""Command line: update-stores, update-prices, basket, ingredients (and its verbs), status."""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import ilgp.off as off
from ilgp import evidence
from ilgp import ingredients as service
from ilgp.basket import attach_ingredients, build_report, format_report
from ilgp.chains import REGISTRY
from ilgp.clients import build_clients
from ilgp.config import load_config
from ilgp.db import connect, load_branches, load_catalog
from ilgp.errors import BasketError, ConfigError, IlgpError
from ilgp.ingredients_view import format_text
from ilgp.match import match_basket, parse_basket_text
from ilgp.sanitize import clean_payload, clean_text
from ilgp.sekershook import SekerShookClient
from ilgp.status_view import format_status, status_json, status_payload
from ilgp.timeutil import now as now_jerusalem
from ilgp.update import update_prices, update_stores

INGREDIENT_VERBS = ("confirm-name", "revoke-name", "add-manual", "retract")
_FAILED = ("error", "deferred")


def _utcnow() -> datetime:
    # Module level so tests can pin the clock used by the verbs and by --offline lookups.
    return datetime.now(UTC)


def _route_verbs(argv: list[str]) -> list[str]:
    """Rewrite ``ingredients <verb>`` into the internal parser name ``ingredients-<verb>``.

    argparse cannot mix the ``nargs="*"`` codes of ``ingredients`` with subparsers, so the verb is routed
    before parsing. Global options before the command are skipped.
    """
    out = list(argv)
    index = 0
    while index < len(out):
        token = out[index]
        if token == "--config":
            index += 2
            continue
        if token.startswith("--config=") or token in ("-v", "--verbose"):
            index += 1
            continue
        if token == "ingredients" and index + 1 < len(out) and out[index + 1] in INGREDIENT_VERBS:
            out[index : index + 2] = [f"ingredients-{out[index + 1]}"]
        break
    return out


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )


def _selected_chains(names: list[str] | None) -> set[str] | None:
    if not names:
        return None
    known = {spec.key for spec in REGISTRY}
    unknown = sorted(set(names) - known)
    if unknown:
        raise ConfigError("unknown chain: " + ", ".join(unknown))
    return set(names)


def _read_basket(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    file_path = Path(path)
    if not file_path.is_file():
        raise BasketError(f"basket file not found: {path}")
    return file_path.read_text(encoding="utf-8")


def _secondary_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--sekershook",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="enable or disable the SekerShook fallback for exact GTINs (default from config, otherwise off)",
    )


def _add_ingredient_parsers(commands) -> None:
    ingredients = commands.add_parser(
        "ingredients",
        help="ingredients and allergens by barcode (Open Food Facts plus owner-entered evidence)",
    )
    _secondary_flag(ingredients)
    ingredients.add_argument("barcode", nargs="*", help="8-14 digit barcode (repeatable)")
    ingredients.add_argument("--file", help="barcode file; basket lines and # comments are accepted")
    ingredients.add_argument(
        "--name",
        dest="names",
        action="append",
        metavar="TEXT",
        help="look up by product name; only a confirm-name link reaches Open Food Facts (repeatable)",
    )
    ingredients.add_argument(
        "--internal",
        dest="internals",
        action="append",
        metavar="CHAIN:CODE",
        help="an internal chain code, resolved from owner-entered evidence only (repeatable)",
    )
    ingredients.add_argument(
        "--refresh",
        action="store_true",
        help="ignore the cache and fetch again",
    )
    ingredients.add_argument("--offline", action="store_true", help="use stored evidence only")
    output = ingredients.add_mutually_exclusive_group()
    output.add_argument(
        "--format",
        choices=("legacy", "envelope"),
        default=None,
        help="legacy (default): a bare JSON array; envelope: the ilgp.ingredients/1 object",
    )
    output.add_argument("--json", action="store_true", help="the legacy JSON array (same as the default)")
    output.add_argument("--text", action="store_true", help="Hebrew text")

    # Internal parser names reached through _route_verbs ("ilgp ingredients confirm-name ...").
    confirm = commands.add_parser("ingredients-confirm-name")
    confirm.add_argument("name")
    confirm.add_argument("gtin")
    confirm.add_argument("--by")
    confirm.add_argument("--note")

    revoke = commands.add_parser("ingredients-revoke-name")
    revoke.add_argument("name")
    revoke.add_argument("--by")
    revoke.add_argument("--note")

    manual = commands.add_parser("ingredients-add-manual")
    subject = manual.add_mutually_exclusive_group(required=True)
    subject.add_argument("--gtin")
    subject.add_argument("--internal", metavar="CHAIN:CODE")
    manual.add_argument("--origin", required=True, choices=service.ORIGINS)
    manual.add_argument("--verified", action="store_true")
    manual.add_argument("--by")
    manual.add_argument("--ingredients")
    manual.add_argument("--lang", default="he")
    manual.add_argument("--contains")
    manual.add_argument("--may-contain", dest="may_contain")
    manual.add_argument("--free-from", dest="free_from")
    manual.add_argument("--free-from-quote", dest="free_from_quote")
    manual.add_argument("--name")
    manual.add_argument("--brand")
    manual.add_argument("--photo")
    manual.add_argument("--note")
    manual.add_argument("--observed-on", dest="observed_on", metavar="YYYY-MM-DD")

    retract = commands.add_parser("ingredients-retract")
    retract.add_argument("evidence_id", type=int)
    retract.add_argument("--reason", required=True)
    retract.add_argument("--by")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ilgp",
        description="Compare Israeli grocery prices and check product ingredients using public data.",
    )
    parser.add_argument("--config", type=Path, help="TOML config (default: ./ilgp.toml if present)")
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)

    stores = commands.add_parser("update-stores", help="fetch Stores files and keep branches in your region")
    stores.add_argument("--chain", action="append", help="limit to this chain key (repeatable)")

    prices = commands.add_parser("update-prices", help="fetch PriceFull and PromoFull for stored branches")
    prices.add_argument("--force", action="store_true", help="download again even if today's cache hit")
    prices.add_argument("--chain", action="append", help="limit to this chain key (repeatable)")

    basket = commands.add_parser("basket", help="price a basket at each stored branch")
    basket.add_argument("file", help="basket file, or - to read stdin")
    club = basket.add_mutually_exclusive_group()
    club.add_argument(
        "--club",
        dest="club",
        action="store_true",
        help="rank by the club total (default)",
    )
    club.add_argument(
        "--no-club",
        dest="club",
        action="store_false",
        help="rank by promo prices without club deals",
    )
    basket.set_defaults(club=True)
    basket.add_argument("--json", action="store_true")
    basket.add_argument(
        "--ingredients",
        action="store_true",
        help="add ingredients and allergens for lines whose identity is safe to resolve",
    )

    _secondary_flag(basket)
    _add_ingredient_parsers(commands)

    status = commands.add_parser("status", help="show sources, coverage, and recent runs")
    status.add_argument("--json", action="store_true")

    args = parser.parse_args(_route_verbs(sys.argv[1:] if argv is None else list(argv)))
    _configure_logging(args.verbose)
    try:
        cfg = load_config(args.config)
        only = _selected_chains(getattr(args, "chain", None))
        conn = connect(cfg)
        try:
            return _dispatch(args, cfg, conn, only)
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        if not evidence.is_busy(exc):
            raise
        print(evidence.BUSY_MESSAGE, file=sys.stderr)
        return 1
    except IlgpError as exc:
        message = str(exc)
        if args.command.startswith("ingredients") or getattr(args, "ingredients", False) is True:
            message = clean_text(message) or "error"
        print(message, file=sys.stderr)
        return 1


def _dispatch(args: argparse.Namespace, cfg, conn, only: set[str] | None) -> int:
    if args.command == "status":
        payload = status_payload(conn, cfg)
        if args.json:
            print(status_json(payload))
        else:
            print(format_status(payload))
        return 0
    if args.command == "update-stores":
        downloads, probes = build_clients(cfg, only)
        summary = update_stores(cfg, conn, downloads, probes)
        print(summary.text())
        return summary.exit_code
    if args.command == "update-prices":
        downloads, _probes = build_clients(cfg, only)
        summary = update_prices(cfg, conn, downloads, force=args.force)
        print(summary.text())
        return summary.exit_code
    if args.command == "basket":
        return _basket_command(args, cfg, conn)
    if args.command == "ingredients":
        return _ingredients_command(args, cfg, conn)
    if args.command.startswith("ingredients-"):
        return _ingredients_verb(args, conn)
    print(f"unknown command {args.command}", file=sys.stderr)
    return 1


def _off_client(cfg) -> off.OffClient:
    # Looked up on the module so tests can replace the fetcher and the clock.
    return off.OffClient(off.requests_fetcher(cfg.timeout_seconds), off.Clock(), user_agent=off.USER_AGENT)


def _secondary_client(cfg, flag: bool | None, client: off.OffClient | None) -> SekerShookClient | None:
    enabled = cfg.sekershook if flag is None else flag
    return SekerShookClient(clock=client.clock if client else None) if enabled else None


def _print_json(payload: object) -> None:
    # clean_payload is the last step before any JSON of ingredient output.
    print(json.dumps(clean_payload(payload), ensure_ascii=False, indent=2))


def _basket_command(args: argparse.Namespace, cfg, conn) -> int:
    text = _read_basket(args.file)
    requested = parse_basket_text(text)
    catalog = load_catalog(conn)
    matched = match_basket(requested, catalog)
    branches = load_branches(conn)
    report = build_report(
        branches,
        matched,
        club=args.club,
        now=now_jerusalem(),
        home_label=cfg.home_label,
    )
    if args.ingredients:
        _enrich_basket(cfg, conn, report, catalog, args.sekershook)
        report = clean_payload(report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        home_label = (clean_text(cfg.home_label) or "") if args.ingredients else cfg.home_label
        print(format_report(report, home_label=home_label))
    if matched and all(line.method == "unmatched" for line in matched):
        return 1
    return 0


def _enrich_basket(cfg, conn, report: dict[str, object], catalog, sekershook: bool | None) -> None:
    """Identity per line, then one resolution pass. Exit codes are unchanged; failures go to stderr."""
    lines = report.get("lines")
    index = service.catalog_index(catalog)
    picks_by_query: dict[str, set[str]] = {}
    for branch in report["branches"]:
        for detail in branch["lines"]:
            if not detail["missing"]:
                picks_by_query.setdefault(detail["query"], set()).add(detail["barcode"])
    identities: list[service.Identity | None] = []
    for line in lines if isinstance(lines, list) else []:
        if not isinstance(line, dict):
            identities.append(None)
            continue
        picks = frozenset(picks_by_query.get(line.get("query"), ()))
        identities.append(service.identify_basket_line(conn, line, index, picks))
    client = _off_client(cfg)  # one client per invocation
    now = client.clock.now()
    present = [identity for identity in identities if identity is not None]
    results = iter(
        service.resolve_identities(
            conn,
            present,
            client=client,
            refresh=False,
            now=now,
            sekershook=_secondary_client(cfg, sekershook, client),
        )
    )
    stamp = off.utc_stamp(now)
    rows = [
        None if identity is None else service.legacy_row(next(results), now_stamp=stamp)
        for identity in identities
    ]
    attach_ingredients(report, clean_payload(rows))
    failed = sum(1 for row in rows if row is not None and row["resolution"]["fetch"]["outcome"] in _FAILED)
    if failed:
        print(f"ingredients: {failed} lookups failed or were deferred", file=sys.stderr)


def _ingredients_command(args: argparse.Namespace, cfg, conn) -> int:
    names = args.names or []
    internals = args.internals or []
    if args.file is None and not args.barcode and not names and not internals:
        print("no barcodes given", file=sys.stderr)
        return 1
    file_codes: list[str] = []
    warnings: list[str] = []
    if args.file is not None:
        file_codes, warnings = off.parse_barcode_file(_read_text_file(args.file))
    ordered = off.dedupe_barcodes([str(code).strip() for code in args.barcode] + file_codes)
    for warning in warnings:
        print(clean_text(warning) or "", file=sys.stderr)
    facts = service.batch_catalog_facts(conn, ordered)
    identities = [service.identify_code(code, facts[code]) for code in ordered]
    if names:
        catalog = load_catalog(conn)
        identities += [service.identify_name(conn, name, catalog) for name in names]
    identities += [service.identify_internal(spec) for spec in internals]
    # One OffClient per invocation: its rate-limit halt must never outlive the command.
    client = None if args.offline else _off_client(cfg)
    now = client.clock.now() if client is not None else _utcnow()
    results = service.resolve_identities(
        conn,
        identities,
        client=client,
        refresh=args.refresh,
        now=now,
        sekershook=_secondary_client(cfg, args.sekershook, client),
    )
    if args.text:
        print(format_text(clean_payload(results)))
    elif args.format == "envelope":
        _print_json(service.envelope(results, now=now))
    else:
        stamp = off.utc_stamp(now)
        _print_json([service.legacy_row(result, now_stamp=stamp) for result in results])
    if any(result["fetch"]["outcome"] in _FAILED for result in results):
        return 1
    return 0


def _ingredients_verb(args: argparse.Namespace, conn) -> int:
    now = _utcnow()
    if args.command == "ingredients-confirm-name":
        link_id = service.confirm_name(conn, args.name, args.gtin, by=args.by, note=args.note, now=now)
        _print_json({"link_id": link_id, "name_key": service.name_key(args.name), "gtin": args.gtin.strip()})
    elif args.command == "ingredients-revoke-name":
        link_id = service.revoke_name(conn, args.name, by=args.by, note=args.note, now=now)
        _print_json({"link_id": link_id, "name_key": service.name_key(args.name), "gtin": None})
    elif args.command == "ingredients-add-manual":
        evidence_id = service.add_manual(
            conn,
            now=now,
            gtin=args.gtin,
            internal=args.internal,
            origin=args.origin,
            verified=args.verified,
            by=args.by,
            ingredients=args.ingredients,
            lang=args.lang,
            contains=args.contains,
            may_contain=args.may_contain,
            free_from=args.free_from,
            free_from_quote=args.free_from_quote,
            name=args.name,
            brand=args.brand,
            photo=args.photo,
            note=args.note,
            observed_on=args.observed_on,
        )
        _print_json({"evidence_id": evidence_id})
    else:
        retraction_id = service.retract_evidence(
            conn, args.evidence_id, reason=args.reason, by=args.by, now=now
        )
        _print_json({"retraction_id": retraction_id, "evidence_id": args.evidence_id})
    return 0


def _read_text_file(path: str) -> str:
    file_path = Path(path)
    if not file_path.is_file():
        raise BasketError(f"ingredients file not found: {path}")
    try:
        return file_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise BasketError(f"ingredients file is not UTF-8: {path}") from exc
