"""
Order Detection Keywords and CP Package Detector.
Contains dedicated keyword definitions and CP package normalization for detecting customer orders in Client Group messages.
"""

import re
from typing import List, Tuple, Optional
from config import Config

# Initial order detection is based only on a complete email address or an
# international phone number with an explicit country calling code.
INTERNATIONAL_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])\+(?:[1-9]\d{0,2})[ .()-]?(?:\d[ .()-]?){6,12}\d(?!\d)"
)


def contains_order_keyword(text: Optional[str]) -> Tuple[bool, Optional[str]]:
    """
    Detects the two permitted initial account identifiers:
    - A complete email address, regardless of provider/domain/TLD.
    - An international phone number with an explicit +country calling code.

    CP amounts, passwords, generic words, and a plus sign alone never trigger detection.
    Strict order validation (including supported CP package checks) remains separate.
    """
    if not text or is_calculation_summary(text):
        return False, None

    # Use the shared universal email parser; do not maintain a domain whitelist.
    from email_parser import extract_email
    email = extract_email(text)
    if email:
        return True, f"email:{email}"

    phone_match = INTERNATIONAL_PHONE_RE.search(text)
    if phone_match:
        digits = re.sub(r"\D", "", phone_match.group(0))
        if 8 <= len(digits) <= 15:
            return True, f"international_phone:{phone_match.group(0).strip()}"

    return False, None


def normalize_cp_text(text: Optional[str]) -> str:
    """
    Normalizes input text for CP package detection and parsing.
    Handles:
    - Escaped newlines ('\n' -> '\n')
    - Comma removal in numbers ('12,000' -> '12000')
    - 'k'/'K' notation ('12k' -> '12000', '10.8k' -> '10800')
    - Standardizing spacing before CP suffix ('12000CP' -> '12000 CP')
    """
    if not text:
        return ""

    # 1. Unescape literal escaped newlines
    normalized = text.replace("\n", "\n").replace("\r", "\r")

    # 2. Remove commas between digits (e.g. 12,000 -> 12000)
    normalized = re.sub(r'(\d+),(\d{3})', r'\1\2', normalized)

    # 3. Convert 'k'/'K' numbers (e.g. 12k -> 12000, 10.8k -> 10800, 12K cp -> 12000 CP)
    def k_replacer(match):
        num_str = match.group(1)
        try:
            val = float(num_str)
            int_val = int(round(val * 1000))
            return str(int_val)
        except ValueError:
            return match.group(0)

    normalized = re.sub(r'\b(\d+(?:\.\d+)?)\s*[kK]\b', k_replacer, normalized)

    # 4. Standardize number + CP/cp (e.g. 12000CP -> 12000 CP, 12000cp -> 12000 CP)
    normalized = re.sub(r'\b(\d+)\s*([cC][pP])\b', r'\1 CP', normalized)

    return normalized


def is_calculation_summary(text: Optional[str]) -> bool:
    """
    Detects if a message is a calculation summary message (e.g. balance/accounting updates posted by another bot).
    Filters out messages containing patterns such as 'Previous Total:', 'Added:', and 'New Total:'
    with flexible spacing, punctuation, and newlines.
    """
    if not text:
        return False

    text_lower = text.lower()

    # Search for key calculation summary field patterns
    has_prev_total = bool(re.search(r'\bprev(?:ious)?\s*total', text_lower))
    has_added = bool(re.search(r'\badded\b', text_lower))
    has_new_total = bool(re.search(r'\bnew\s*total', text_lower))

    # Match when all 3 calculation summary fields are present, OR when prev_total + new_total are present
    if (has_prev_total and has_added and has_new_total) or (has_prev_total and has_new_total):
        return True

    return False
