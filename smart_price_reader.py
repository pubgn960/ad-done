"""Smart announcement parser for Category A pricing.

Parsing is deliberately conservative: it extracts explicit values only and never
infers a missing price, offer detail, or delivery window.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

PRICE_RE = re.compile(r"(?:\$\s*)?(\d+(?:\.\d{1,2})?)\s*(?:USD)?", re.I)
CP_PRICE_RE = re.compile(
    r"(?P<cp>[\d,]+)\s*(?:CP)?\s*(?:→|➜|->|=|:|\s+)\s*\$?\s*(?P<price>\d+(?:\.\d{1,2})?)",
    re.I,
)
BONUS_TIER_RE = re.compile(r"(?<!\d)(10|20|30)\s*CP\b", re.I)
SPEED_RE = re.compile(r"\b(fast|normal|slow)\b", re.I)


def _money(value: str) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("Invalid price")
    if amount <= 0 or amount > Decimal("999999"):
        raise ValueError("Price out of range")
    return f"${format(amount.normalize(), 'f')}"


def parse_price_announcement(text: str) -> dict[str, Any]:
    """Return a reviewable draft; no database writes occur here."""
    if not isinstance(text, str) or not text.strip():
        return {"normal_prices": {}, "bonus_offers": [], "delivery_info": {}, "warnings": ["Announcement is empty."]}

    lines = [line.strip() for line in text.replace("\r", "").splitlines() if line.strip()]
    normal: dict[int, str] = {}
    offers: dict[int, dict[str, Any]] = {}
    delivery: dict[str, str] = {}
    warnings: list[str] = []
    section = "unknown"

    for line in lines:
        low = line.lower()
        if re.search(r"\b(normal|regular)\b.{0,20}\b(cp|price)", low):
            section = "normal"
        elif re.search(r"\b(bonus|offer|account)\b", low):
            section = "bonus"
        elif "delivery" in low or "speed" in low:
            section = "delivery"

        # Delivery windows are retained as written, not normalized or guessed.
        speed = SPEED_RE.search(line)
        if speed and (section == "delivery" or re.search(r"\b(delivery|hour|hr|day|maximum|max)\b", low)):
            delivery[speed.group(1).title()] = line
            continue

        # Bonus account offers are distinct from normal CP packs.
        tier = BONUS_TIER_RE.search(line)
        if tier and (section == "bonus" or "account" in low or "offer" in low):
            key = int(tier.group(1))
            entry = offers.setdefault(key, {"account_cp": key, "details": [], "price": None})
            price_match = re.search(r"(?:price\s*[:=]?\s*|for\s*|→|➜|->|=|:)\s*\$?\s*(\d+(?:\.\d{1,2})?)|\$\s*(\d+(?:\.\d{1,2})?)", line, re.I)
            if price_match:
                try:
                    entry["price"] = _money(price_match.group(1) or price_match.group(2))
                except ValueError:
                    warnings.append(f"Unrecognized offer price: {line}")
            detail = line
            if detail not in entry["details"]:
                entry["details"].append(detail)
            continue

        # Normal price lines accept common separators and comma-formatted CP.
        match = CP_PRICE_RE.search(line)
        if match and section != "bonus" and not tier:
            try:
                cp = int(match.group("cp").replace(",", ""))
                price = _money(match.group("price"))
            except (ValueError, InvalidOperation):
                warnings.append(f"Unrecognized CP price: {line}")
                continue
            if cp <= 0:
                warnings.append(f"Invalid CP amount: {line}")
            elif cp in normal:
                warnings.append(f"Duplicate CP entry ignored: {line}")
            else:
                normal[cp] = price

    if not normal:
        warnings.append("No explicit Normal CP price entries were found.")
    if not offers:
        warnings.append("No explicit 10/20/30 CP account offers were found.")
    if not delivery:
        warnings.append("No explicit delivery timing was found.")

    return {
        "normal_prices": normal,
        "bonus_offers": [offers[k] for k in sorted(offers)],
        "delivery_info": delivery,
        "warnings": warnings,
    }
