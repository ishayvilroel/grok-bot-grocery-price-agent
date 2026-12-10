"""Weekly store refresh and the daily PriceFull / PromoFull pull."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

from ilgp.chains import REGISTRY
from ilgp.config import AppConfig
from ilgp.db import (
    cache_hit,
    finish_run,
    list_store_refs,
    record_source,
    replace_stores,
    start_run,
    write_store_files,
)
from ilgp.errors import IlgpError, MissingFile, ParseError
from ilgp.models import PriceFile, StoreRef
from ilgp.parse import parse_prices, parse_promos, parse_stores
from ilgp.rawstore import prune_raw, store_raw
from ilgp.timeutil import now as now_jerusalem

logger = logging.getLogger("ilgp")


@dataclass
class Summary:
    command: str
    exit_code: int
    lines: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "\n".join(self.lines)


def _check_price_file(parsed: PriceFile, store: StoreRef) -> None:
    if parsed.store_id and parsed.store_id != store.store_id:
        raise ParseError(
            f"file is for store {parsed.store_id}, expected {store.store_id} ({parsed.store_id_raw})"
        )
    if parsed.subchain_id and store.subchain_id and parsed.subchain_id != store.subchain_id:
        raise ParseError(
            f"file subchain {parsed.subchain_id} does not match stored subchain {store.subchain_id}"
        )


def _failure_status(exc: BaseException) -> str:
    text = str(exc).lower()
    blocked_markers = (
        "timed out",
        "timeout",
        "connectionerror",
        "connection refused",
        "name or service not known",
        "network is unreachable",
        "temporary failure in name resolution",
    )
    if any(marker in text for marker in blocked_markers):
        return "blocked"
    return "failed"


def _mark_disabled(cfg: AppConfig, conn, moment: datetime) -> None:
    disabled = set(cfg.disabled_chains)
    for spec in REGISTRY:
        if spec.key not in disabled:
            continue
        record_source(
            conn,
            chain_key=spec.key,
            status="disabled",
            reason="disabled in config",
            now=moment,
            success=False,
        )


def update_stores(
    cfg: AppConfig, conn, clients: list, probes: list, *, now: datetime | None = None
) -> Summary:
    moment = now or now_jerusalem()
    run_id = start_run(conn, "update-stores", moment)
    prune_raw(cfg, today=moment.date())
    _mark_disabled(cfg, conn, moment)
    lines: list[str] = []
    ok: list[str] = []
    for client in clients:
        spec = client.spec
        try:
            fetched = client.fetch_stores()
            store_raw(
                cfg,
                when=moment,
                chain=spec.key,
                kind="stores",
                filename=fetched.filename,
                content=fetched.content,
            )
            parsed = parse_stores(fetched.content)
            if not parsed:
                raise ParseError("stores file contained no branches")
            region = [store for store in parsed if cfg.city_matches(store.city, store.city_id)]
            saved = replace_stores(conn, cfg, spec.key, region, moment)
            reason = (
                f"{saved} branches in the configured region "
                f"(of {len(parsed)} published), file {fetched.filename}"
            )
            record_source(
                conn,
                chain_key=spec.key,
                status="ok",
                reason=reason,
                now=moment,
                success=True,
                detail=fetched.filename,
            )
            ok.append(spec.key)
            lines.append(f"{spec.key}: {reason}")
            logger.info("%s", lines[-1])
        except IlgpError as exc:
            logger.warning("%s stores: %s", spec.key, exc)
            status = _failure_status(exc)
            record_source(
                conn,
                chain_key=spec.key,
                status=status,
                reason=str(exc),
                now=moment,
                success=False,
            )
            lines.append(f"{spec.key}: {status}: {exc}")
        except Exception as exc:
            logger.exception("%s stores failed", spec.key)
            record_source(
                conn,
                chain_key=spec.key,
                status="failed",
                reason=f"{exc.__class__.__name__}: {exc}",
                now=moment,
                success=False,
            )
            lines.append(f"{spec.key}: failed: {exc.__class__.__name__}: {exc}")
    for probe in probes:
        spec = probe.spec
        try:
            status, reason = probe.run()
        except Exception as exc:
            logger.exception("%s probe failed", spec.key)
            status, reason = "failed", f"{exc.__class__.__name__}: {exc}"
        record_source(
            conn,
            chain_key=spec.key,
            status=status,
            reason=reason,
            now=moment,
            success=status == "ok",
        )
        lines.append(f"{spec.key}: {status}: {reason}")
        logger.info("%s: %s", spec.key, status)
    exit_code = 1 if clients and not ok else 0
    if not clients and not probes:
        lines.append("no chains selected")
    summary = Summary("update-stores", exit_code, lines)
    finish_run(
        conn,
        run_id,
        status="ok" if exit_code == 0 else "failed",
        detail=summary.text(),
        now=moment,
    )
    return summary


def update_prices(
    cfg: AppConfig,
    conn,
    clients: list,
    *,
    force: bool = False,
    today: date | None = None,
    now: datetime | None = None,
) -> Summary:
    moment = now or now_jerusalem()
    day = (today or moment.date()).isoformat()
    run_id = start_run(conn, "update-prices", moment)
    prune_raw(cfg, today=moment.date())
    known = list_store_refs(conn)
    by_key = {client.spec.key: client for client in clients}
    targets = [store for store in known if store.chain_key in by_key]
    lines: list[str] = []
    if not known:
        lines.append("no branches in the database; run ilgp update-stores first")
        finish_run(conn, run_id, status="failed", detail=lines[0], now=moment)
        return Summary("update-prices", 1, lines)
    if not targets:
        lines.append("no stored branches for the selected chains in the configured region")
        finish_run(conn, run_id, status="ok", detail=lines[0], now=moment)
        return Summary("update-prices", 0, lines)

    saved = 0
    skipped = 0
    failed = 0
    for store in targets:
        client = by_key[store.chain_key]
        price_cached = not force and cache_hit(conn, store, "pricefull", day)
        promo_cached = not force and cache_hit(conn, store, "promofull", day)
        if price_cached and promo_cached:
            skipped += 1
            logger.info("cache hit %s %s", store.chain_key, store.store_id)
            continue
        items = None
        promos = None
        marks: list[tuple[str, str, bool, str]] = []
        price_file = ""
        promo_file = ""
        price_error: str | None = None
        promo_error: str | None = None
        if not price_cached:
            try:
                fetched = client.fetch_price(store)
                store_raw(
                    cfg,
                    when=moment,
                    chain=store.chain_key,
                    kind="pricefull",
                    filename=fetched.filename,
                    content=fetched.content,
                )
                parsed = parse_prices(fetched.content)
                _check_price_file(parsed, store)
                items = parsed.items
                price_file = fetched.filename
                marks.append(("pricefull", fetched.filename, True, ""))
            except MissingFile as exc:
                marks.append(("pricefull", "", True, str(exc)))
                price_error = str(exc)
                logger.warning("%s %s: %s", store.chain_key, store.store_id, exc)
            except IlgpError as exc:
                price_error = str(exc)
                logger.warning("%s %s price: %s", store.chain_key, store.store_id, exc)
        if not promo_cached:
            try:
                fetched = client.fetch_promo(store)
                store_raw(
                    cfg,
                    when=moment,
                    chain=store.chain_key,
                    kind="promofull",
                    filename=fetched.filename,
                    content=fetched.content,
                )
                promos = parse_promos(fetched.content)
                promo_file = fetched.filename
                marks.append(("promofull", fetched.filename, True, ""))
            except MissingFile as exc:
                promos = []
                marks.append(("promofull", "", True, str(exc)))
                logger.warning("%s %s: %s", store.chain_key, store.store_id, exc)
            except IlgpError as exc:
                promo_error = str(exc)
                logger.warning("%s %s promo: %s", store.chain_key, store.store_id, exc)
        if items is None and promos is None and not marks:
            failed += 1
            lines.append(
                f"{store.chain_key} {store.store_id}: failed: {price_error or ''} {promo_error or ''}".strip()
            )
            continue
        counts = write_store_files(
            conn,
            store,
            items=items,
            promos=promos,
            cache_marks=marks,
            local_date=day,
            now=moment,
            price_file=price_file,
            promo_file=promo_file,
        )
        saved += 1
        note = (
            f"{store.chain_key} {store.store_id}: "
            f"prices +{counts['inserted']} changed {counts['changed']} "
            f"unchanged {counts['unchanged']} closed {counts['closed']}"
        )
        if promos is not None:
            note += f", promos {counts['promos']}"
        if price_error or promo_error:
            note += f" (partial: {price_error or promo_error})"
        lines.append(note)
        logger.info("%s", note)
    if skipped:
        lines.append(f"cached today ({day}), skipped {skipped} branches")
    lines.insert(0, f"updated {saved}, failed {failed}, cache skips {skipped}")
    exit_code = 1 if saved == 0 and skipped == 0 else 0
    summary = Summary("update-prices", exit_code, lines)
    finish_run(
        conn,
        run_id,
        status="ok" if exit_code == 0 else "failed",
        detail=summary.text(),
        now=moment,
    )
    return summary
