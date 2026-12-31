"""Flexible, conservative parser for Category A price announcements."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

CP_PRICE_PATTERNS = [
    # 4800 CP → $39, 4800cp = 39$, 4800: $39
    re.compile(r"(?P<cp>[\d,]+)\s*(?:CP)?\s*(?:→|➜|->|=|:)\s*\$?\s*(?P<price>\d+(?:\.\d{1,2})?)\s*\$?", re.I),
    # 4800 cp 39.00$ (Google Multiple Packs)
    re.compile(r"(?P<cp>[\d,]+)\s*CP\s+(?:\$\s*)?(?P<price>\d+(?:\.\d{1,2})?)\s*\$?", re.I),
    # 12000 - 96$ (dash form requires a trailing currency marker)
    re.compile(r"(?P<cp>[\d,]+)\s*-\s*\$?(?P<price>\d+(?:\.\d{1,2})?)\s*\$", re.I),
    # $39 for 4800 CP
    re.compile(r"\$?\s*(?P<price>\d+(?:\.\d{1,2})?)\s*\$?\s+for\s+(?P<cp>[\d,]+)\s*CP\b", re.I),
]
BONUS_TIER_RE = re.compile(r"(?<!\d)(10|20|30)\s*CP\s*(?:accounts?|accs?)?\b", re.I)
SPEED_RE = re.compile(r"\b(fast|normal|slow)\b", re.I)
PRICE_ONLY_RE = re.compile(r"\bprice\s*[:=]?\s*\$?\s*(\d+(?:\.\d{1,2})?)\s*\$?", re.I)


def _money(value: str) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid price") from exc
    if amount <= 0 or amount > Decimal("999999"):
        raise ValueError("Price out of range")
    return f"${format(amount.normalize(), 'f')}"


def parse_price_announcement(text: str) -> dict[str, Any]:
    """Extract explicit values from varied layouts without guessing missing data."""
    result: dict[str, Any] = {
        "normal_prices": {},
        "speed_prices": {"Fast": {}, "Normal": {}, "Slow": {}},
        "bonus_offers": [],
        "delivery_info": {},
        "account_type": None,
        "password_instruction": None,
        "warnings": [],
    }
    if not isinstance(text, str) or not text.strip():
        result["warnings"].append("Announcement is empty.")
        return result

    normal: dict[int, str] = {}
    speed_prices: dict[str, dict[int, str]] = {"Fast": {}, "Normal": {}, "Slow": {}}
    speed_section: str | None = None
    offers: dict[int, dict[str, Any]] = {}
    delivery: dict[str, str] = {}
    warnings: list[str] = []
    section = "unknown"
    pending_offer_price: str | None = None
    last_offer: dict[str, Any] | None = None

    for raw_line in text.replace("\r", "").splitlines():
        line = raw_line.strip().strip("•*- ")
        if not line:
            continue
        low = line.lower()

        # Identify account platform and security instructions wherever they appear.
        if re.search(r"activision", low) and re.search(r"facebook", low):
            result["account_type"] = "Activision and Facebook"
        elif re.search(r"activision", low):
            result["account_type"] = "Activision"
        elif re.search(r"facebook", low):
            result["account_type"] = "Facebook"

        if "password" in low and re.search(r"change|update|reset", low):
            result["password_instruction"] = re.sub(r"^[^A-Za-z0-9]+", "", line).strip()
            continue

        if re.search(r"\b(cp\s*prices?|normal\s*cp|regular\s*cp)\b", low):
            speed_section = None
            section = "normal"
            last_offer = None
            continue
        if re.search(r"\b(bonus|deal\s*offer|account\s*offers?)\b", low):
            speed_section = None
            section = "bonus"

        # Explicit speed price sections, e.g. "FAST PRICES" followed by CP price rows.
        speed_heading = re.match(r"^\s*(fast|normal|slow)(?:\s+(?:cp\s+)?prices?)\s*:?\s*$", line, re.I)
        if speed_heading:
            speed_section = speed_heading.group(1).title()
            section = "speed_prices"
            last_offer = None
            continue

        # Delivery lines can be split across multiple lines (e.g. Fast ... then maximum 24h).
        speed = SPEED_RE.search(line)
        if speed and re.search(r"delivery|speed|\d+\s*(?:h|hr|hour|day)", low):
            delivery[speed.group(1).title()] = line
            speed_section = None
            section = "delivery"
            continue
        if section == "delivery" and re.search(r"maximum|max\.?\s*\d|\d+\s*(?:h|hr|hour|day)", low):
            delivery["Maximum"] = line
            continue

        tier = BONUS_TIER_RE.search(line)
        if tier:
            key = int(tier.group(1))
            entry = offers.setdefault(key, {"account_cp": key, "details": [], "price": None})
            inline_price = re.search(r"(?:→|➜|->|=|:)\s*\$?\s*(\d+(?:\.\d{1,2})?)", line)
            if entry["price"] is None and inline_price:
                try:
                    entry["price"] = _money(inline_price.group(1))
                except ValueError:
                    warnings.append(f"Invalid offer price: {line}")
            elif pending_offer_price is not None and entry["price"] is None:
                entry["price"] = pending_offer_price
                pending_offer_price = None
            if line not in entry["details"]:
                entry["details"].append(line)
            last_offer = entry
            section = "bonus"
            continue

        # Standalone "Price 15.5$" lines belong to the next account tier.
        standalone_price = PRICE_ONLY_RE.search(line)
        if standalone_price and section != "normal":
            try:
                pending_offer_price = _money(standalone_price.group(1))
            except ValueError:
                warnings.append(f"Invalid offer price: {line}")
            continue

        # Capture bonus content following its account-tier heading.
        if last_offer is not None and section == "bonus":
            if re.search(r"\b(cp|skin|bundle|item|bonus|deal)\b", low):
                if line not in last_offer["details"]:
                    last_offer["details"].append(line)
                continue

        # Speed-tagged rows such as "Fast: 420 CP -> $5".
        inline_speed = re.match(r"^\s*(fast|normal|slow)\s*[:|]\s*(.+)$", line, re.I)
        price_line = inline_speed.group(2) if inline_speed else line
        active_speed = inline_speed.group(1).title() if inline_speed else speed_section
        match = next((m for pattern in CP_PRICE_PATTERNS if (m := pattern.search(price_line))), None)
        if match and section != "bonus" and "+" not in price_line and "double" not in low:
            try:
                cp = int(match.group("cp").replace(",", ""))
                price = _money(match.group("price"))
            except (ValueError, InvalidOperation):
                warnings.append(f"Unrecognized CP price: {line}")
                continue
            if cp <= 0:
                warnings.append(f"Invalid CP amount: {line}")
            elif active_speed:
                if cp in speed_prices[active_speed]:
                    warnings.append(f"Duplicate {active_speed} CP entry ignored: {line}")
                else:
                    speed_prices[active_speed][cp] = price
                section = "speed_prices"
            elif cp in normal:
                warnings.append(f"Duplicate CP entry ignored: {line}")
            else:
                normal[cp] = price
                section = "normal"
                last_offer = None
            continue

        # Ignore decorative separators and unrelated marketing text.
        if re.fullmatch(r"[━─—=_\s]+", line):
            continue

    if pending_offer_price is not None:
        warnings.append(f"Offer price {pending_offer_price} was not followed by a 10/20/30 CP account tier.")
    if not normal and not any(speed_prices.values()):
        warnings.append("No explicit Normal CP price entries were found.")
    if not offers:
        warnings.append("No explicit 10/20/30 CP account offers were found.")
    if not delivery:
        warnings.append("No explicit delivery timing was found.")

    result.update({
        "normal_prices": normal,
        "speed_prices": {name: values for name, values in speed_prices.items() if values},
        "bonus_offers": [offers[k] for k in sorted(offers)],
        "delivery_info": delivery,
        "warnings": warnings,
    })
    return result
