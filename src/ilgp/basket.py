"""Rank branches and a split across at most two of them."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from ilgp.barcodes import barcode_forms, find_item
from ilgp.config import display_city
from ilgp.ingredients_view import DISCLAIMER_HE, basket_note
from ilgp.match import MatchedLine, NameCandidate, is_barcode_key, resolve_branch_name
from ilgp.models import BranchState, ItemPrice, Promo
from ilgp.money import shekel_text
from ilgp.promo import REASON_TEXT, LinePrices, price_line


def _promos_for(state: BranchState, *codes: str) -> list[Promo]:
    found: list[Promo] = []
    seen: set[int] = set()
    keys: set[str] = set()
    for code in codes:
        if code:
            keys |= barcode_forms(code)
    for key in keys:
        for promo in state.promos_by_barcode.get(key, []):
            marker = id(promo)
            if marker in seen:
                continue
            seen.add(marker)
            found.append(promo)
    return found


def branch_label(state: BranchState, home_label: str) -> str:
    city = display_city(state.city, state.city_id)
    place = state.name or city or state.chain_name
    label = f"{state.chain_name} {place} ({state.store_id})"
    if state.is_home and home_label:
        label += f" · {home_label}"
    return " ".join(label.split())


def _qty_text(qty: Decimal) -> str:
    if qty == qty.to_integral_value():
        return str(int(qty))
    return format(qty.normalize(), "f")


def _candidate_dicts(candidates: tuple[NameCandidate, ...]) -> list[dict[str, object]]:
    return [
        {
            "barcode": cand.barcode,
            "name": cand.name,
            "score": cand.score,
            "chain": cand.chain_key,
            "weighted": cand.weighted,
        }
        for cand in candidates
    ]


def _lines_to_price(lines: list[MatchedLine]) -> list[MatchedLine]:
    """Name lines are priced per branch even when the catalog pick has no barcode."""
    selected: list[MatchedLine] = []
    for line in lines:
        if line.method == "unmatched" and not is_barcode_key(line.key):
            continue
        selected.append(line)
    return selected


def _lookup_code(line: MatchedLine) -> str:
    if is_barcode_key(line.key):
        return line.key
    return line.barcode or ""


def _line_view(line: MatchedLine, prices: LinePrices) -> dict[str, object]:
    return {
        "query": line.key,
        "barcode": line.barcode,
        "name": line.name or line.barcode or line.key,
        "qty": _qty_text(line.qty),
        "missing": prices.missing,
        "by": "name" if line.method in {"name", "ambiguous"} else "barcode",
        "ambiguous": False,
        "score": line.score,
        "candidates": [],
        "regular": None if prices.missing else shekel_text(prices.regular),
        "promo": None if prices.missing else shekel_text(prices.promo),
        "club": None if prices.missing else shekel_text(prices.club),
        "applied_promo": prices.promo_applied,
        "applied_club_promo": prices.club_applied,
        "complex": [
            {"description": desc, "reason": reason, "reason_he": REASON_TEXT.get(reason, reason)}
            for desc, reason in prices.complex
        ],
    }


def _mode_amount(prices: LinePrices, club: bool) -> int:
    return prices.club if club else prices.promo


def _blank_prices(line: MatchedLine, now: datetime) -> LinePrices:
    return price_line(None, line.qty, [], now)


def _price_item(
    state: BranchState,
    line: MatchedLine,
    item: ItemPrice | None,
    now: datetime,
) -> LinePrices:
    promos = _promos_for(state, line.key, line.barcode or "", item.barcode if item else "")
    return price_line(None if item is None else item.price_agorot, line.qty, promos, now)


def evaluate(branches: list[BranchState], lines: list[MatchedLine], now: datetime) -> list[dict[str, object]]:
    usable = _lines_to_price(lines)
    evaluated: list[dict[str, object]] = []
    for state in branches:
        regular = promo = club = 0
        found = 0
        missing: list[dict[str, str]] = []
        detail: list[dict[str, object]] = []
        by_line: dict[int, dict[str, object]] = {}
        for line in usable:
            if line.method in {"name", "ambiguous"}:
                decision = resolve_branch_name(line.key, state.chain_key, state.prices)
                if decision.status == "ambiguous":
                    priced = _blank_prices(line, now)
                    view = _line_view(line, priced)
                    view["missing"] = False
                    view["ambiguous"] = True
                    view["barcode"] = None
                    view["name"] = line.key
                    view["by"] = "name"
                    view["score"] = decision.score
                    view["candidates"] = _candidate_dicts(decision.candidates)
                    detail.append(view)
                    by_line[id(line)] = {"prices": priced, "barcode": "", "name": line.key}
                    continue
                item = state.prices.get(decision.barcode or "")
                if decision.status != "match" or item is None:
                    priced = _blank_prices(line, now)
                    view = _line_view(line, priced)
                    view["barcode"] = ""
                    view["name"] = line.name or line.key
                    view["by"] = "name"
                    detail.append(view)
                    missing.append({"barcode": "", "name": line.name or line.key})
                    by_line[id(line)] = {"prices": priced, "barcode": "", "name": line.name or line.key}
                    continue
                priced = price_line(item.price_agorot, line.qty, _promos_for(state, item.barcode), now)
                view = _line_view(line, priced)
                view["barcode"] = item.barcode
                view["name"] = item.name or decision.name or line.key
                view["by"] = "name"
                view["score"] = decision.score
                detail.append(view)
                by_line[id(line)] = {"prices": priced, "barcode": item.barcode, "name": view["name"]}
            else:
                code = _lookup_code(line)
                item = find_item(state, code) if code else None
                priced = _price_item(state, line, item, now)
                view = _line_view(line, priced)
                view["by"] = "barcode"
                if item is not None:
                    view["barcode"] = item.barcode
                    if item.name:
                        view["name"] = item.name
                elif priced.missing:
                    view["barcode"] = code or line.barcode
                detail.append(view)
                label = str(view["name"] or code or line.key)
                by_line[id(line)] = {
                    "prices": priced,
                    "barcode": str(view["barcode"] or ""),
                    "name": label,
                }
                if priced.missing:
                    missing.append({"barcode": code or line.barcode or "", "name": label})
                    continue
            if priced.missing:
                continue
            found += 1
            regular += priced.regular
            promo += priced.promo
            club += priced.club
        evaluated.append(
            {
                "chain": state.chain_key,
                "chain_name": state.chain_name,
                "store_id": state.store_id,
                "subchain_id": state.subchain_id,
                "name": state.name,
                "city": display_city(state.city, state.city_id),
                "address": state.address,
                "is_home": state.is_home,
                "label": branch_label(state, ""),
                "found": found,
                "items": len(usable),
                "regular": shekel_text(regular),
                "promo": shekel_text(promo),
                "club": shekel_text(club),
                "regular_agorot": regular,
                "promo_agorot": promo,
                "club_agorot": club,
                "missing": missing,
                "lines": detail,
                "by_line": by_line,
                "state": state,
            }
        )
    return evaluated


def _rank_key(row: dict[str, object], club: bool) -> tuple:
    total = int(row["club_agorot"] if club else row["promo_agorot"])
    state: BranchState = row["state"]  # type: ignore[assignment]
    return (-int(row["found"]), total, 0 if state.is_home else 1, state.chain_key, state.store_id)


def _mode_total(row: dict[str, object], club: bool) -> int:
    return int(row["club_agorot"] if club else row["promo_agorot"])


def cheapest_split(
    rows: list[dict[str, object]],
    lines: list[MatchedLine],
    *,
    club: bool,
) -> dict[str, object] | None:
    usable = _lines_to_price(lines)
    best: dict[str, object] | None = None
    best_key: tuple | None = None
    for index, left in enumerate(rows):
        for right in rows[index + 1 :]:
            found = 0
            regular = promo = club_total = 0
            assignment: list[dict[str, object]] = []
            left_lines: dict[int, dict[str, object]] = left["by_line"]  # type: ignore[assignment]
            right_lines: dict[int, dict[str, object]] = right["by_line"]  # type: ignore[assignment]
            for line in usable:
                left_info = left_lines[id(line)]
                right_info = right_lines[id(line)]
                left_prices: LinePrices = left_info["prices"]  # type: ignore[assignment]
                right_prices: LinePrices = right_info["prices"]  # type: ignore[assignment]
                left_cost = None if left_prices.missing else _mode_amount(left_prices, club)
                right_cost = None if right_prices.missing else _mode_amount(right_prices, club)
                if left_cost is None and right_cost is None:
                    continue
                found += 1
                choose_left = right_cost is None or (
                    left_cost is not None
                    and (left_cost < right_cost or (left_cost == right_cost and _prefer(left, right)))
                )
                chosen = left if choose_left else right
                chosen_info = left_info if choose_left else right_info
                priced = left_prices if choose_left else right_prices
                regular += priced.regular
                promo += priced.promo
                club_total += priced.club
                mode_agorot = _mode_amount(priced, club)
                assignment.append(
                    {
                        "barcode": chosen_info["barcode"] or line.barcode or line.key,
                        "name": chosen_info["name"] or line.name or line.key,
                        "qty": _qty_text(line.qty),
                        "chain": chosen["chain"],
                        "store_id": chosen["store_id"],
                        "price": shekel_text(mode_agorot),
                        "agorot": mode_agorot,
                        "line_id": id(line),
                    }
                )
            mode_total = club_total if club else promo
            home_bias = 0 if left["is_home"] or right["is_home"] else 1
            key = (
                -found,
                mode_total,
                home_bias,
                str(left["chain"]),
                str(left["store_id"]),
                str(right["chain"]),
                str(right["store_id"]),
            )
            if best_key is None or key < best_key:
                best_key = key
                best = {
                    "found": found,
                    "items": len(usable),
                    "regular": shekel_text(regular),
                    "promo": shekel_text(promo),
                    "club": shekel_text(club_total),
                    "total": shekel_text(mode_total),
                    "total_agorot": mode_total,
                    "branches": [
                        {
                            "chain": left["chain"],
                            "store_id": left["store_id"],
                            "label": left["label"],
                        },
                        {
                            "chain": right["chain"],
                            "store_id": right["store_id"],
                            "label": right["label"],
                        },
                    ],
                    "assignment": assignment,
                }
    return best


def _prefer(left: dict[str, object], right: dict[str, object]) -> bool:
    if bool(left["is_home"]) != bool(right["is_home"]):
        return bool(left["is_home"])
    return (str(left["chain"]), str(left["store_id"])) <= (
        str(right["chain"]),
        str(right["store_id"]),
    )


def _no_price_row(state: BranchState, home_label: str) -> dict[str, object]:
    return {
        "chain": state.chain_key,
        "chain_name": state.chain_name,
        "store_id": state.store_id,
        "name": state.name,
        "city": display_city(state.city, state.city_id),
        "label": branch_label(state, home_label),
        "status": "no price data",
    }


def _annotate_saving(single: dict[str, object], split: dict[str, object], club: bool) -> None:
    """Saving of the split versus the cheapest single branch on the items both cover."""
    by_line: dict[int, dict[str, object]] = single["by_line"]  # type: ignore[assignment]
    same_single = 0
    same_split = 0
    added = 0
    assignment = split["assignment"]
    assert isinstance(assignment, list)
    for item in assignment:
        info = by_line.get(int(item["line_id"]))
        priced = None if info is None else info.get("prices")
        if not isinstance(priced, LinePrices) or priced.missing:
            added += 1
            continue
        same_single += _mode_amount(priced, club)
        same_split += int(item["agorot"])
    saving = same_single - same_split
    split["saving"] = shekel_text(saving)
    split["same_items_single"] = shekel_text(same_single)
    split["added_coverage"] = added
    split["coverage_only"] = saving <= 0 and (added > 0 or int(split["found"]) > int(single["found"]))


def build_report(
    branches: list[BranchState],
    lines: list[MatchedLine],
    *,
    club: bool,
    now: datetime,
    home_label: str,
) -> dict[str, object]:
    priced_branches = [state for state in branches if state.prices]
    bare = [state for state in branches if not state.prices]
    rows = evaluate(priced_branches, lines, now)
    for row in rows:
        state: BranchState = row["state"]  # type: ignore[assignment]
        row["label"] = branch_label(state, home_label)
        row["city"] = display_city(state.city, state.city_id)
    ranked = sorted(rows, key=lambda row: _rank_key(row, club))
    single = next((row for row in ranked if int(row["found"]) > 0), None)
    split = cheapest_split(rows, lines, club=club)
    if split is not None and int(split["found"]) == 0:
        split = None
    beats = False
    if single is not None and split is not None:
        beats = int(split["found"]) > int(single["found"]) or (
            int(split["found"]) == int(single["found"])
            and int(split["total_agorot"]) < _mode_total(single, club)
        )
        split["beats_single"] = beats
        _annotate_saving(single, split, club)
    elif split is not None:
        split["beats_single"] = False

    def public_branch(row: dict[str, object]) -> dict[str, object]:
        return {
            "chain": row["chain"],
            "chain_name": row["chain_name"],
            "store_id": row["store_id"],
            "subchain_id": row["subchain_id"],
            "name": row["name"],
            "city": row["city"],
            "address": row["address"],
            "is_home": row["is_home"],
            "label": row["label"],
            "found": row["found"],
            "items": row["items"],
            "regular": row["regular"],
            "promo": row["promo"],
            "club": row["club"],
            "missing": row["missing"],
            "lines": row["lines"],
        }

    single_public = None
    if single is not None:
        single_public = {
            "chain": single["chain"],
            "store_id": single["store_id"],
            "label": single["label"],
            "total": single["club"] if club else single["promo"],
            "regular": single["regular"],
            "promo": single["promo"],
            "club": single["club"],
            "found": single["found"],
            "items": single["items"],
        }
    if split is not None:
        public_assignment = []
        for item in split["assignment"]:
            assert isinstance(item, dict)
            public_assignment.append(
                {key: value for key, value in item.items() if key not in {"agorot", "line_id"}}
            )
        split = {key: value for key, value in split.items() if key not in {"total_agorot"}}
        split["assignment"] = public_assignment
    return {
        "ranking": "club" if club else "promo",
        "lines": [
            {
                "input": line.raw,
                "query": line.key,
                "qty": _qty_text(line.qty),
                "barcode": line.barcode,
                "name": line.name,
                "method": line.method,
                "score": line.score,
                "ambiguous": line.ambiguous,
                "alternatives": list(line.alternatives),
                "candidates": [
                    {
                        "barcode": cand.barcode,
                        "name": cand.name,
                        "score": cand.score,
                        "chain": cand.chain_key,
                        "weighted": cand.weighted,
                    }
                    for cand in line.candidates
                ],
            }
            for line in lines
        ],
        "unmatched": [line.raw for line in lines if line.method == "unmatched"],
        "branches": [public_branch(row) for row in ranked],
        "no_price_data": [_no_price_row(state, home_label) for state in bare],
        "cheapest_single": single_public,
        "cheapest_split": split,
    }


INGREDIENTS_SCHEMA = "ilgp.ingredients/1"


def attach_ingredients(report: dict[str, object], rows: list[dict[str, object] | None]) -> None:
    """Attach one legacy ingredients row per report line (``None`` = nothing attached).

    Unmatched and ambiguous lines never get a row. The schema id and the Hebrew disclaimer are always
    set, so every ``--ingredients`` output carries the disclaimer even when no line is attachable.
    """
    report["ingredients_schema"] = INGREDIENTS_SCHEMA
    report["ingredients_disclaimer_he"] = DISCLAIMER_HE
    lines = report.get("lines")
    if not isinstance(lines, list):
        return
    for line, row in zip(lines, rows, strict=False):
        if not isinstance(line, dict) or not isinstance(row, dict):
            continue
        if line.get("method") in {"unmatched", "ambiguous"}:
            continue
        line["ingredients"] = row


def _ingredients_note(line: dict[str, object]) -> str | None:
    info = line.get("ingredients")
    if not isinstance(info, dict):
        return None
    result = info.get("resolution")
    if not isinstance(result, dict):
        return None
    return basket_note(result)


def format_report(report: dict[str, object], *, home_label: str) -> str:
    text = _format_body(report, home_label=home_label)
    if report.get("ingredients_disclaimer_he"):
        text += "\n\n" + DISCLAIMER_HE
    return text


def _format_body(report: dict[str, object], *, home_label: str) -> str:
    ranking = "מועדון" if report["ranking"] == "club" else "מבצע (בלי מועדון)"
    blocks = [f"דירוג לפי מחיר {ranking}. כיסוי קודם למחיר."]
    lines = report["lines"]
    assert isinstance(lines, list)
    if lines:
        blocks.append("")
        blocks.append("התאמות:")
        for line in lines:
            if line["method"] == "unmatched":
                blocks.append(f"  לא נמצא: {line['query']}")
                continue
            if line["method"] == "ambiguous":
                blocks.append(f"  לא חד-משמעי: {line['query']} × {line['qty']}")
                for cand in line["candidates"]:
                    blocks.append(f"    {cand['name']} ({cand['barcode']}) ציון {cand['score']:.0f}")
                continue
            score = "" if line["score"] is None else f" ציון {line['score']:.0f}"
            name = line["name"] or line["barcode"]
            blocks.append(f"  {line['query']} × {line['qty']} → {name} ({line['barcode']}){score}")
            note = _ingredients_note(line)
            if note:
                blocks.append(note)
            if line["ambiguous"] and line["candidates"]:
                blocks.append("    הקוד שונה בין הרשתות:")
                for cand in line["candidates"]:
                    chain = f"{cand['chain']} " if cand["chain"] else ""
                    blocks.append(f"    {chain}{cand['name']} ({cand['barcode']})")
    branches = report["branches"]
    assert isinstance(branches, list)
    bare = report.get("no_price_data") or []
    blocks.append("")
    if not branches:
        blocks.append("אין סניפים עם מחירון. הריצו ilgp update-prices.")
        if isinstance(bare, list) and bare:
            blocks.append("no price data:")
            for row in bare:
                blocks.append(f"  {row['label']} — {row['city']}")
        return "\n".join(blocks)
    header = f"{'סניף':<42} {'רגיל':>8} {'מבצע':>8} {'מועדון':>8} {'כיסוי':>7}"
    blocks.append(header)
    for row in branches:
        coverage = f"{row['found']}/{row['items']}"
        label = str(row["label"])
        if len(label) > 42:
            label = label[:41] + "…"
        blocks.append(f"{label:<42} {row['regular']:>8} {row['promo']:>8} {row['club']:>8} {coverage:>7}")
        missing = row["missing"]
        if missing:
            names = ", ".join(item["name"] or item["barcode"] for item in missing)
            blocks.append(f"    חסר: {names}")
        for detail in row["lines"]:
            if detail.get("ambiguous"):
                blocks.append(f"    לא חד-משמעי: {detail.get('query') or detail.get('name')}")
                for cand in detail.get("candidates") or []:
                    score = cand.get("score")
                    score_text = "" if not isinstance(score, (int, float)) else f" ציון {score:.0f}"
                    blocks.append(f"      {cand['name']} ({cand['barcode']}){score_text}")
            elif detail.get("by") == "name" and not detail.get("missing"):
                blocks.append(f"    {detail['query']} → {detail['name']} ({detail['barcode']})")
    if isinstance(bare, list) and bare:
        blocks.append("")
        blocks.append("no price data:")
        for row in bare:
            blocks.append(f"  {row['label']} — {row['city']}")
    single = report["cheapest_single"]
    blocks.append("")
    held = any(any(detail.get("ambiguous") for detail in row["lines"]) for row in branches)
    if not isinstance(single, dict):
        if not held:
            blocks.append("אף סניף לא מחזיק פריט מהסל.")
    else:
        blocks.append(
            f"הזול ביותר בסניף אחד: {single['label']} — {single['total']} ₪ "
            f"({single['found']}/{single['items']})"
        )
    split = report["cheapest_split"]
    if isinstance(split, dict):
        pair = " + ".join(item["label"] for item in split["branches"])
        if split.get("coverage_only"):
            lead = "הפיצול מוסיף כיסוי ואינו מוזיל את אותם הפריטים"
        elif split.get("beats_single"):
            lead = "הזול ביותר בשני סניפים"
        else:
            lead = "פיצול לשני סניפים לא מוזיל מעבר לסניף הבודד. הזול בזוג"
        saving = split.get("saving")
        saving_note = ""
        if isinstance(saving, str) and not split.get("coverage_only"):
            saving_note = f" חיסכון {saving} ₪ מול הסניף הבודד על אותם פריטים"
        blocks.append(f"{lead}: {pair} — {split['total']} ₪ ({split['found']}/{split['items']}){saving_note}")
        for item in split["assignment"]:
            blocks.append(
                f"  {item['name']} × {item['qty']} → {item['chain']} {item['store_id']} ({item['price']} ₪)"
            )
    elif len(branches) < 2:
        blocks.append("אין זוג סניפים לפיצול.")
    complex_lines: list[str] = []
    for row in branches:
        for detail in row["lines"]:
            for note in detail["complex"]:
                complex_lines.append(
                    f"  {row['chain']} {row['store_id']} / {detail['name']}: "
                    f"{note['reason_he']} — {note['description']}"
                )
    if complex_lines:
        blocks.append("")
        blocks.append("מבצעים מורכבים שלא הוחלו:")
        blocks.extend(complex_lines)
    if home_label:
        blocks.append("")
        blocks.append(f"סניף הבית מסומן · {home_label}.")
    return "\n".join(blocks)
