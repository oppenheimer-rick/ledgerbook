"""Phone number normalisation shared by the backup importer and mobile login.

GhostBook (and Indian mobile conventions) clean a 10-digit subscriber number to
``91XXXXXXXXXX`` and an 11-digit ``0XXXXXXXXXX`` number to ``91XXXXXXXXXX``.
Short/fictional numbers (for example the seeded ``555-0101`` contacts) are kept
as their digits so they never collide with real numbers.
"""
from __future__ import annotations


def digits_only(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def normalize_phone(value) -> str:
    """Return a stable comparison key for a phone number."""
    digits = digits_only(value)
    if not digits:
        return ""
    if len(digits) == 11 and digits.startswith("0"):
        digits = "91" + digits[1:]
    elif len(digits) == 10:
        digits = "91" + digits
    return digits


def phone_candidates(value) -> set[str]:
    """Accept full normalised numbers and their last 4/6 digits for matching."""
    digits = digits_only(value)
    normalized = normalize_phone(value)
    out: set[str] = {d for d in (digits, normalized) if d}
    for candidate in list(out):
        if len(candidate) >= 4:
            out.add(candidate[-4:])
        if len(candidate) >= 6:
            out.add(candidate[-6:])
    return out
