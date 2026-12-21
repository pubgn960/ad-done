"""
Order Detection Keywords and CP Package Detector.
"""

import re
from typing import List, Tuple, Optional
from config import Config

INTERNATIONAL_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])\+(?:[1-9]\d{0,2})[ .()-]?(?:\d[ .()-]?){6,12}\d(?!\d)"
)


def contains_order_keyword(text: Optional[str]) -> Tuple[bool, Optional[str]]:
    """Broad first-pass detection; strict validation happens in validate_order_fields."""
    if not text or is_calculation_summary(text):
        return False, None

    from email_parser import extract_email, extract_valid_cp_package, extract_facebook_account

    normalized = normalize_cp_text(text)
    cp_match = re.search(r"(?<![.\-+\d])\b(\d+)\s*CP\b(?![.\-+\d])", normalized, re.I)
    if cp_match:
        value = int(cp_match.group(1))
        return True, (
            f"cp_package:{value}" if value in Config.KNOWN_CP_PACKAGES
            else f"unknown_cp_package:{value}"
        )

    email = extract_email(text)
    if email:
        package = extract_valid_cp_package(text)
        if package:
            value = re.search(r"\d+", package)
            if value:
                return True, f"cp_package:{value.group(0)}"
        return True, f"email:{email}"

    # Facebook uses local phone numbers and usernames as well as international numbers.
    if re.search(r"\b(?:facebook|fb)\b", text, re.I) and not re.search(r"\bactivision\b", text, re.I):
        account = extract_facebook_account(text)
        if account:
            return True, f"facebook_account:{account}"

    phone_match = INTERNATIONAL_PHONE_RE.search(text)
    if phone_match:
        digits = re.sub(r"\D", "", phone_match.group(0))
        if 8 <= len(digits) <= 15:
            return True, f"international_phone:{phone_match.group(0).strip()}"

    # Retain legacy labeled login formats; strict order validation still gates creation.
    if re.search(r"(?im)^\s*(?:login|email|uid|user(?:name)?)\s*:\s*\S+", text):
        return True, "login_identifier"

    return False, None


def normalize_cp_text(text: Optional[str]) -> str:
    """Normalize escaped newlines, comma-separated values, k notation and CP suffixes."""
    if not text:
        return ""

    normalized = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    normalized = re.sub(r"(\d+),(\d{3})", r"\1\2", normalized)

    def k_replacer(match):
        try:
            return str(int(round(float(match.group(1)) * 1000)))
        except ValueError:
            return match.group(0)

    normalized = re.sub(r"\b(\d+(?:\.\d+)?)\s*[kK]\b", k_replacer, normalized)
    normalized = re.sub(r"\b(\d+)\s*([cC][pP])\b", r"\1 CP", normalized)
    return normalized


def is_calculation_summary(text: Optional[str]) -> bool:
    """Detect accounting summaries so they are never treated as customer orders."""
    if not text:
        return False
    text_lower = text.lower()
    has_prev_total = bool(re.search(r"\bprev(?:ious)?\s*total", text_lower))
    has_added = bool(re.search(r"\badded\b", text_lower))
    has_new_total = bool(re.search(r"\bnew\s*total", text_lower))
    return (has_prev_total and has_added and has_new_total) or (has_prev_total and has_new_total)
