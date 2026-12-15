"""Exact money helpers.

Money is stored as integer minor units (paise for INR).  Floats are accepted
only at the outer boundary (forms, CSV cells, old JSON clients) and converted
immediately with Decimal, so no ledger arithmetic ever depends on binary
floating point.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENTS = Decimal("0.01")
CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


def to_minor(value) -> int:
    """Convert a major-unit amount (10.50) to integer minor units (1050)."""
    try:
        decimal_value = Decimal(str(value).strip() if isinstance(value, str) else str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid money amount: {value!r}") from exc
    if not decimal_value.is_finite():
        raise ValueError(f"invalid money amount: {value!r}")
    return int((decimal_value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_minor(minor: int) -> float:
    """Float major units for JSON display only. Never feed this back into maths."""
    return float(Decimal(int(minor)) / Decimal(100))


def major(minor: int) -> Decimal:
    return (Decimal(int(minor)) / Decimal(100)).quantize(CENTS)


def format_minor(minor: int, currency: str = "INR") -> str:
    symbol = CURRENCY_SYMBOLS.get(currency, currency + " ")
    return f"{symbol}{abs(int(minor)) / 100:,.2f}"


def emi_minor(principal_minor: int, annual_rate_pct: float, term_months: int) -> int:
    """Equated monthly instalment, rounded once to the nearest minor unit."""
    if term_months <= 0:
        raise ValueError("term_months must be positive")
    principal = Decimal(int(principal_minor)) / Decimal(100)
    monthly_rate = Decimal(str(annual_rate_pct)) / Decimal(1200)
    if monthly_rate == 0:
        amount = principal / Decimal(term_months)
    else:
        factor = (Decimal(1) + monthly_rate) ** int(term_months)
        amount = principal * monthly_rate * factor / (factor - Decimal(1))
    return int((amount.quantize(CENTS, rounding=ROUND_HALF_UP) * 100))


def emi(principal: float, annual_rate_pct: float, term_months: int) -> float:
    """Compatibility wrapper returning major units for display and old tests."""
    return from_minor(emi_minor(to_minor(principal), annual_rate_pct, term_months))


def pct_to_bps(annual_rate_pct: float) -> int:
    return int((Decimal(str(annual_rate_pct)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def bps_to_pct(bps: int) -> float:
    return float(Decimal(int(bps)) / Decimal(100))
